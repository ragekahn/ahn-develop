"""Hybrid AI intraday trading advisor (agy CLI / OpenAI / Anthropic / Ollama).

Provides structured 1-minute-bar decision calls for:
  1. Entry evaluation (``BUY`` / ``WAIT`` / ``SKIP``) — prefers early breakouts
     over already-overheated chasing.
  2. Mid-trade pullback / add-on evaluation (``ADD`` / ``HOLD`` / ``SELL``) —
     decides whether to scale in on healthy pullback/momentum, hold, or cut on
     distribution/selloff.
  3. Dynamic profit-exit evaluation (``HOLD`` / ``SELL``) — lets strong
     volume-backed winners run above +3% while locking gains when momentum fades.
  4. Soft stop-loss evaluation (``HOLD`` / ``SELL``) — distinguishes low-volume
     shakeouts from real panic breakdowns between -3% and -5%.

Fail-safe design:
  Any CLI/network/JSON/timeout error returns ``AIDecision(action="FALLBACK",
  used_ai=False)`` so the deterministic quantitative engine always retains safe
  control (hard stop-loss, trailing stop, and 15:15 EOD liquidation are never
  blocked by AI).
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from dataclasses import dataclass, field
from datetime import datetime, timezone, timedelta
from typing import Any, Callable, Dict, List, Optional, Sequence

from .logger import get_logger
from .models import Bar

_log = get_logger("stockbot.ai_advisor")
_KST = timezone(timedelta(hours=9))

_DEFAULT_AGY_MODEL = "Gemini Carbon (Low)"

_SYSTEM_PROMPT = (
    "당신은 한국 주식(KRX 코스피/코스닥) 당일매매(데이 트레이딩) 급등주 전담 AI 트레이더입니다.\n"
    "핵심 원칙:\n"
    "1. 장전 갭상승(+4% 이상)으로 이미 대부분 오른 뒤 장중(시가 대비) 추가 탄력 없이 횡보·소진된 종목이나, "
    "당일 과열 상한(예: +7% 전후)에 육박해 윗꼬리가 길거나 거래량이 꺾인 고점 추격(설거지)은 피하고, "
    "장중 실제 수급으로 시가 대비 상승 탄력이 붙은 돌파 초입(거래량 점증 + VWAP/5분선 지지)을 선호합니다.\n"
    "2. 중간 눌림목에서는 거래량이 마른 건전한 눌림+지지 반등인지(ADD/HOLD), "
    "거래량이 터지는 투매 이탈인지(SELL)를 1분봉으로 구분합니다.\n"
    "3. 수익 구간에서는 거래량 실린 강한 돌파면 홀딩(HOLD)해 수익을 키우고, "
    "윗꼬리 저항·거래량 급감·5분선/VWAP 이탈이 보이면 즉시 익절(SELL)합니다.\n"
    "4. 반드시 지정된 JSON 형식으로만 답하고 추가 설명이나 마크다운을 붙이지 마세요."
)


@dataclass
class AIDecision:
    """Structured decision returned by :class:`AIAdvisor`."""

    stage: str  # "entry" | "addon" | "profit_exit" | "soft_sl"
    symbol: str
    action: str  # stage-specific action or "FALLBACK"
    confidence: float = 0.0
    reason: str = ""
    used_ai: bool = False
    backend: str = ""
    model: str = ""
    duration_seconds: float = 0.0
    timestamp: Optional[str] = None
    raw: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "stage": self.stage,
            "symbol": self.symbol,
            "action": self.action,
            "confidence": round(float(self.confidence), 2),
            "reason": self.reason,
            "used_ai": self.used_ai,
            "backend": self.backend,
            "model": self.model,
            "duration_seconds": round(float(self.duration_seconds), 2),
            "timestamp": self.timestamp,
        }


def resolve_agy_binary(configured: str = "") -> Optional[str]:
    """Locate the ``agy`` CLI executable even under minimal launchd PATH."""
    candidates: List[str] = []
    if configured:
        candidates.append(os.path.expanduser(configured.strip()))
    found = shutil.which("agy")
    if found:
        candidates.append(found)
    candidates.extend(
        [
            os.path.expanduser("~/.local/bin/agy"),
            "/opt/homebrew/bin/agy",
            "/usr/local/bin/agy",
        ]
    )
    for path in candidates:
        if path and os.path.isfile(path) and os.access(path, os.X_OK):
            return path
    return None


def summarize_intraday_bars(bars: Sequence[Bar], max_bars: int = 18) -> str:
    """Compact 1-minute OHLCV table for LLM prompts."""
    tail = list(bars)[-max(1, int(max_bars)) :]
    if not tail:
        return "(1분봉 데이터 없음)"
    lines = ["시각  | 시가     고가     저가     종가     | 거래량   | 등락"]
    for b in tail:
        try:
            ts_str = b.timestamp.astimezone(_KST).strftime("%H:%M")
        except Exception:
            ts_str = "--:--"
        o, h, l, c, v = float(b.open), float(b.high), float(b.low), float(b.close), int(b.volume)
        candle_pct = ((c - o) / o * 100.0) if o > 0 else 0.0
        mark = "양" if c >= o else "음"
        lines.append(
            f"{ts_str} | {o:>7,.0f} {h:>7,.0f} {l:>7,.0f} {c:>7,.0f} | {v:>8,d} | {mark}{candle_pct:+.2f}%"
        )
    return "\n".join(lines)


def _extract_json_object(text: str) -> Optional[Dict[str, Any]]:
    """Robustly parse a JSON object from raw LLM text or fenced code blocks."""
    cleaned = (text or "").strip()
    if not cleaned:
        return None
    # Strip markdown ```json ... ``` fences if present
    fence = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", cleaned, flags=re.DOTALL | re.IGNORECASE)
    if fence:
        cleaned = fence.group(1).strip()
    try:
        obj = json.loads(cleaned)
        if isinstance(obj, dict):
            return obj
    except json.JSONDecodeError:
        pass
    # Fallback: find outermost { ... }
    start = cleaned.find("{")
    end = cleaned.rfind("}")
    if start != -1 and end > start:
        try:
            obj = json.loads(cleaned[start : end + 1])
            if isinstance(obj, dict):
                return obj
        except json.JSONDecodeError:
            pass
    return None


class AIAdvisor:
    """Pluggable AI trading advisor with ``agy`` CLI & ``llm_app`` backends."""

    def __init__(
        self,
        enabled: bool = True,
        backend: str = "agy",
        model: str = _DEFAULT_AGY_MODEL,
        timeout_seconds: int = 25,
        min_confidence: float = 0.60,
        agy_bin: str = "",
        prompt_runner: Optional[Callable[[str, str], str]] = None,
        now_fn: Optional[Callable[[], datetime]] = None,
    ) -> None:
        self.enabled = bool(enabled)
        self.backend = (backend or "agy").strip().lower()
        self.model = (model or _DEFAULT_AGY_MODEL).strip()
        self.timeout_seconds = max(5, int(timeout_seconds or 25))
        self.min_confidence = max(0.0, min(1.0, float(min_confidence)))
        self.agy_bin = agy_bin.strip()
        self._prompt_runner = prompt_runner
        self._now_fn = now_fn or (lambda: datetime.now(_KST))

    def _now_iso(self) -> str:
        return self._now_fn().isoformat()

    def _invoke_backend(self, prompt: str, system: str = _SYSTEM_PROMPT) -> tuple[str, float]:
        """Run the configured backend and return ``(response_text, duration_seconds)``."""
        t0 = datetime.now(timezone.utc)
        if self._prompt_runner is not None:
            raw = self._prompt_runner(system, prompt)
            elapsed = (datetime.now(timezone.utc) - t0).total_seconds()
            return (str(raw or ""), elapsed)

        if self.backend == "agy":
            return self._invoke_agy(prompt, system)

        if self.backend in ("openai", "anthropic", "ollama"):
            return self._invoke_llm_app(prompt, system)

        raise RuntimeError(f"Unsupported AI advisor backend: {self.backend}")

    def _invoke_agy(self, prompt: str, system: str) -> tuple[str, float]:
        exe = resolve_agy_binary(self.agy_bin)
        if not exe:
            raise RuntimeError("agy CLI binary not found")

        combined_prompt = f"{system}\n\n{prompt}"
        cmd = [
            exe,
            "--model",
            self.model or _DEFAULT_AGY_MODEL,
            "--output-format",
            "json",
            "--disable-slash-commands",
            "--print-timeout",
            f"{self.timeout_seconds}s",
            f"-p={combined_prompt}",
        ]
        env = dict(os.environ)
        home = os.path.expanduser("~")
        extra_paths = [f"{home}/.local/bin", "/opt/homebrew/bin", "/usr/local/bin"]
        cur_path = env.get("PATH", "")
        env["PATH"] = ":".join(extra_paths + ([cur_path] if cur_path else []))

        t0 = datetime.now(timezone.utc)
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=self.timeout_seconds + 10,
            env=env,
            check=False,
        )
        elapsed = (datetime.now(timezone.utc) - t0).total_seconds()

        stdout = (proc.stdout or "").strip()
        if proc.returncode != 0:
            err_msg = (proc.stderr or stdout or f"exit={proc.returncode}").strip()[:300]
            raise RuntimeError(f"agy CLI failed: {err_msg}")

        envelope = _extract_json_object(stdout)
        if envelope and "response" in envelope:
            if str(envelope.get("status", "")).upper() == "ERROR":
                raise RuntimeError(str(envelope.get("error") or "agy returned ERROR"))
            try:
                dur = float(envelope.get("duration_seconds") or elapsed)
            except (TypeError, ValueError):
                dur = elapsed
            return (str(envelope.get("response") or ""), dur)
        return (stdout, elapsed)

    def _invoke_llm_app(self, prompt: str, system: str) -> tuple[str, float]:
        from llm_app.client import LLMClient
        from llm_app.config import load_config

        cfg = load_config()
        cfg.provider = self.backend
        if self.model:
            cfg.model = self.model
        cfg.temperature = 0.1
        cfg.max_tokens = 256
        if hasattr(cfg, "timeout"):
            cfg.timeout = float(self.timeout_seconds)
        client = LLMClient(config=cfg)
        t0 = datetime.now(timezone.utc)
        text = client.chat([{"role": "user", "content": prompt}], system=system)
        elapsed = (datetime.now(timezone.utc) - t0).total_seconds()
        return (text, elapsed)

    def _ask_structured(
        self,
        *,
        stage: str,
        symbol: str,
        prompt: str,
        allowed_actions: Sequence[str],
    ) -> AIDecision:
        if not self.enabled:
            return AIDecision(
                stage=stage,
                symbol=symbol,
                action="FALLBACK",
                reason="AI 어드바이저 비활성화",
                used_ai=False,
                backend=self.backend,
                model=self.model,
                timestamp=self._now_iso(),
            )
        try:
            raw_text, dur = self._invoke_backend(prompt)
        except Exception as exc:
            _log.warning("AI advisor (%s/%s) failed for %s: %s", self.backend, stage, symbol, exc)
            return AIDecision(
                stage=stage,
                symbol=symbol,
                action="FALLBACK",
                reason=f"AI 호출 실패 -> 정량 규칙 폴백 ({exc})",
                used_ai=False,
                backend=self.backend,
                model=self.model,
                timestamp=self._now_iso(),
            )

        parsed = _extract_json_object(raw_text)
        allowed_upper = {a.upper() for a in allowed_actions}
        if not parsed:
            _log.warning("AI advisor returned non-JSON for %s (%s): %s", symbol, stage, raw_text[:200])
            return AIDecision(
                stage=stage,
                symbol=symbol,
                action="FALLBACK",
                reason="AI 응답 파싱 실패 -> 정량 규칙 폴백",
                used_ai=False,
                backend=self.backend,
                model=self.model,
                duration_seconds=dur,
                timestamp=self._now_iso(),
                raw=raw_text[:300],
            )

        act = str(parsed.get("action") or "").strip().upper()
        if act not in allowed_upper:
            return AIDecision(
                stage=stage,
                symbol=symbol,
                action="FALLBACK",
                reason=f"AI 알 수 없는 액션({act}) -> 정량 규칙 폴백",
                used_ai=False,
                backend=self.backend,
                model=self.model,
                duration_seconds=dur,
                timestamp=self._now_iso(),
                raw=raw_text[:300],
            )

        try:
            conf = max(0.0, min(1.0, float(parsed.get("confidence", 0.7))))
        except (TypeError, ValueError):
            conf = 0.7
        reason = str(parsed.get("reason") or "").strip() or f"AI {act} 판정"
        return AIDecision(
            stage=stage,
            symbol=symbol,
            action=act,
            confidence=conf,
            reason=reason,
            used_ai=True,
            backend=self.backend,
            model=self.model,
            duration_seconds=dur,
            timestamp=self._now_iso(),
            raw=raw_text[:300],
        )

    # -- 4 Intraday Decision Stages --------------------------------------
    def evaluate_entry(
        self,
        *,
        symbol: str,
        name: str,
        current_price: float,
        change_pct: float,
        volume: int,
        bars: Sequence[Bar],
        entry_quality_summary: str = "",
        tech_signals: Sequence[str] = (),
        daily_meta: Optional[Dict[str, Any]] = None,
        rank_index: int = 1,
        day_open: Optional[float] = None,
        day_high: Optional[float] = None,
        day_low: Optional[float] = None,
        prev_close: Optional[float] = None,
        max_return_pct: Optional[float] = None,
    ) -> AIDecision:
        """Judge whether *symbol* is an attractive early-breakout BUY, WAIT, or SKIP."""
        meta = daily_meta or {}
        rsi = meta.get("rsi_14")
        disp5 = meta.get("disparity_5d_pct")
        in_wl = bool(meta.get("in_evening_watchlist"))
        sector_name = str(meta.get("sector_name") or "").strip()
        sector_line = ""
        if sector_name:
            sec_order = int(meta.get("sector_order") or 0)
            sec_chg = float(meta.get("sector_change_pct") or 0.0)
            sec_ratio = float(meta.get("sector_rise_ratio") or 0.0)
            sec_leader = str(meta.get("sector_leader_name") or "").strip()
            sec_leader_chg = float(meta.get("sector_leader_change_pct") or 0.0)
            sec_rank = int(meta.get("sector_rank") or 0)
            order_prefix = f"[주도 #{sec_order}] " if sec_order > 0 else ""
            leader_part = f", 대장주 {sec_leader} {sec_leader_chg:+.1f}%" if sec_leader else ""
            rank_part = f", 섹터내 #{sec_rank}등주" if sec_rank > 0 else ""
            weak_warn = (
                " ⚠️ 섹터/대장주 강도 약함"
                if (sec_chg < 2.5 or (sec_leader and sec_leader_chg < 10.0))
                else ""
            )
            sector_line = (
                f"- 소속 주도 섹터: {order_prefix}{sector_name} ({sec_chg:+.2f}%, "
                f"상승비율 {sec_ratio:.0f}%{leader_part}{rank_part}){weak_warn}\n"
            )
        elif meta.get("sector_checked"):
            lead_today = str(meta.get("leading_sectors_today") or "").strip()
            lead_part = f" — 오늘 주도 섹터: {lead_today}" if lead_today else ""
            sector_line = (
                f"- 소속 주도 섹터: 미해당 (개별 단독 상승 종목{lead_part} → 단독 뻥카·설거지 여부 더 엄격 검증)\n"
            )
        sigs = ", ".join(list(tech_signals)[:5]) or "없음"
        bar_table = summarize_intraday_bars(bars, max_bars=18)

        eff_open = float(day_open) if (day_open is not None and float(day_open) > 0) else None
        eff_high = float(day_high) if (day_high is not None and float(day_high) > 0) else None
        eff_low = float(day_low) if (day_low is not None and float(day_low) > 0) else None
        eff_prev = float(prev_close) if (prev_close is not None and float(prev_close) > 0) else None
        gap_pct = ((eff_open - eff_prev) / eff_prev * 100.0) if (eff_open and eff_prev) else None
        intraday_from_open_pct = (
            ((float(current_price) - eff_open) / eff_open * 100.0)
            if (eff_open and current_price > 0)
            else None
        )
        from_high_pct = (
            ((eff_high - float(current_price)) / eff_high * 100.0)
            if (eff_high and current_price > 0)
            else None
        )
        pos_parts: List[str] = []
        if gap_pct is not None:
            pos_parts.append(f"장전 갭 {gap_pct:+.2f}%")
        if intraday_from_open_pct is not None:
            pos_parts.append(f"시가 대비 {intraday_from_open_pct:+.2f}%")
        ohlc_parts: List[str] = []
        if eff_open is not None:
            ohlc_parts.append(f"시가 {eff_open:,.0f}")
        if eff_low is not None:
            ohlc_parts.append(f"저가 {eff_low:,.0f}")
        if eff_high is not None:
            hi_txt = f"고가 {eff_high:,.0f}"
            if from_high_pct is not None:
                hi_txt += f" (고점대비 -{from_high_pct:.2f}%)"
            ohlc_parts.append(hi_txt)
        if ohlc_parts:
            pos_parts.append(" / ".join(ohlc_parts))
        intraday_pos_line = f"- 장중 위치: {' | '.join(pos_parts)}\n" if pos_parts else ""
        cap_part = (
            f" (설정 상한 +{float(max_return_pct):.1f}%)"
            if (max_return_pct is not None and float(max_return_pct) > 0)
            else ""
        )

        prompt = (
            f"[신규 1차 분할매수 진입 판단]\n"
            f"- 원칙: 꼭지 돌파 추격 금지, 눌림목 저점 지지 반등 초입만 진입 (적당한 자리가 없으면 억지 매수 없이 SKIP/WAIT → 다음 섹터 탐색 또는 관망)\n"
            f"- 종목: {name}({symbol}) | 스캔 순위: #{rank_index} | 사전관심후보: {'예' if in_wl else '아니오'}\n"
            f"{sector_line}"
            f"- 현재가: {current_price:,.0f}원 | 당일 등락률: {change_pct:+.2f}%{cap_part} | 누적거래량: {volume:,d}주\n"
            f"{intraday_pos_line}"
            f"- 일봉 차트 신호: {sigs} (RSI14={rsi}, 5일이격도={disp5}%)\n"
            f"- 정량 1분봉 필터: {entry_quality_summary or '통과'}\n"
            f"- 최근 1분봉:\n{bar_table}\n\n"
            f"판단 기준 (꼭지 돌파 추격 절대 금지!):\n"
            f"- BUY: 1차 상승 후 거래량이 줄며 고점 대비 -0.5%~-2.5% 눌린 뒤 VWAP·5분선 부근(VWAP +2% 이내)에서 지지가 확인되고 다시 반등하기 시작하는 초입 저점 자리 (강세 주도 섹터 평균 +2.5%↑·대장주 +10%↑ 동반 + 충분한 거래대금 위 2~3등주 초입 눌림목이면 수급 지속성 가점)\n"
            f"- WAIT: 방금 장대양봉으로 고점을 뚫었거나(추격 위험), VWAP에서 크게 벌어져 있어 눌림목이 올 때까지 기다려야 하는 자리\n"
            f"- SKIP: 꼭지 윗꼬리 설거지, 거래량 급감 이탈, 시가/VWAP 하향 이탈, 장전 갭으로 이미 대부분 오른 뒤 장중(시가 대비) 탄력 없이 횡보하는 소진 종목, 대장주·섹터 강도 약한 반짝 섹터/수급 얇은 종목, 이미 한 파동 끝난 단기 고점 피로 종목\n\n"
            f'반드시 JSON만 반환: {{"action":"BUY"|"WAIT"|"SKIP","confidence":0.0~1.0,"reason":"한국어 한 줄 사유"}}'
        )
        return self._ask_structured(
            stage="entry",
            symbol=symbol,
            prompt=prompt,
            allowed_actions=("BUY", "WAIT", "SKIP"),
        )

    def evaluate_pullback_addon(
        self,
        *,
        symbol: str,
        name: str,
        entry_price: float,
        current_price: float,
        bars: Sequence[Bar],
        addon_summary: str = "",
        trigger_type: str = "",
    ) -> AIDecision:
        """Judge mid-trade pullback/momentum add-on (ADD / HOLD / SELL)."""
        ret_pct = ((current_price - entry_price) / entry_price * 100.0) if entry_price > 0 else 0.0
        bar_table = summarize_intraday_bars(bars, max_bars=18)
        prompt = (
            f"[보유 중 눌림목 / 2차 분할 추가매수 개입 판단]\n"
            f"- 종목: {name}({symbol})\n"
            f"- 1차 매입가: {entry_price:,.0f}원 | 현재가: {current_price:,.0f}원 ({ret_pct:+.2f}%)\n"
            f"- 정량 신호: {trigger_type or 'PULLBACK'} — {addon_summary}\n"
            f"- 최근 1분봉:\n{bar_table}\n\n"
            f"판단 기준:\n"
            f"- ADD: 건강한 눌림목 반등(무거래량 조정 후 양봉·VWAP/5분선 지지) 또는 거래량 동반 추세 상승 확인 → 2차 50% 추가매수 실행\n"
            f"- HOLD: 아직 방향 불명확하므로 추가매수 보류하고 1차 물량만 유지 관망\n"
            f"- SELL: 거래량 터지는 투매·추세 붕괴가 확인되어 추가매수 대신 즉시 전량 손절 청산\n\n"
            f'반드시 JSON만 반환: {{"action":"ADD"|"HOLD"|"SELL","confidence":0.0~1.0,"reason":"한국어 한 줄 사유"}}'
        )
        return self._ask_structured(
            stage="addon",
            symbol=symbol,
            prompt=prompt,
            allowed_actions=("ADD", "HOLD", "SELL"),
        )

    def evaluate_profit_exit(
        self,
        *,
        symbol: str,
        name: str,
        avg_price: float,
        current_price: float,
        peak_price: float,
        bars: Sequence[Bar],
        profit_summary: str = "",
        ai_exit_override: bool = False,
        take_profit_pct: Optional[float] = None,
    ) -> AIDecision:
        """Judge dynamic profit exit above +3% (HOLD to ride momentum vs SELL to lock profit)."""
        ret_pct = ((current_price - avg_price) / avg_price * 100.0) if avg_price > 0 else 0.0
        peak_pct = ((peak_price - avg_price) / avg_price * 100.0) if avg_price > 0 else 0.0
        dd_pct = ((peak_price - current_price) / peak_price * 100.0) if peak_price > 0 else 0.0
        bar_table = summarize_intraday_bars(bars, max_bars=18)
        tp_ref = float(take_profit_pct) if (take_profit_pct is not None and float(take_profit_pct) > 0) else 5.0
        if ai_exit_override:
            override_line = (
                f"- 운용 모드: 목표가(+{tp_ref:.1f}%) 초과나 고점 대비 일부 눌림이 나와도 무조건 기계적 익절하지 않고, "
                f"1분봉 추세·거래량 기준으로 보유(HOLD)/익절(SELL)을 직접 결정합니다.\n"
            )
            hold_rule = "- HOLD: 매수 거래량 유지·고점 갱신 흐름·5분선/VWAP 위 지지 또는 무거래량 건전한 눌림 → +5% 이상이어도 보유해 추가 상승 극대화"
            sell_rule = "- SELL: 고점 윗꼬리 저항·거래량 터지는 매도 음봉·5분선/VWAP 이탈 등 추세 꺾임 확인 → 지금 수익 실현 익절"
        else:
            override_line = ""
            hold_rule = "- HOLD: 매수 거래량 유지·고점 갱신 흐름·5분선/VWAP 위 강세 → 추가 상승 추종 (트레일링 -1.5% 보호 중)"
            sell_rule = "- SELL: 고점 윗꼬리 출현·거래량 급감/매도 음봉·5분선 이탈 등 모멘텀 둔화 → 지금 수익 실현 익절"
        prompt = (
            f"[수익 구간 동적 익절(탈출 시점) 판단]\n"
            f"- 종목: {name}({symbol})\n"
            f"- 매입평단: {avg_price:,.0f}원 | 현재가: {current_price:,.0f}원 ({ret_pct:+.2f}%)\n"
            f"- 진입 후 최고가: {peak_price:,.0f}원 ({peak_pct:+.2f}%) | 고점 대비 밀림: -{dd_pct:.2f}%\n"
            f"{override_line}"
            f"- 정량 1분봉 요약: {profit_summary}\n"
            f"- 최근 1분봉:\n{bar_table}\n\n"
            f"판단 기준:\n"
            f"{hold_rule}\n"
            f"{sell_rule}\n\n"
            f'반드시 JSON만 반환: {{"action":"HOLD"|"SELL","confidence":0.0~1.0,"reason":"한국어 한 줄 사유"}}'
        )
        return self._ask_structured(
            stage="profit_exit",
            symbol=symbol,
            prompt=prompt,
            allowed_actions=("HOLD", "SELL"),
        )

    def evaluate_soft_stoploss(
        self,
        *,
        symbol: str,
        name: str,
        avg_price: float,
        current_price: float,
        bars: Sequence[Bar],
        sl_summary: str = "",
        breached_hard_sl: bool = False,
        hard_stop_loss_pct: Optional[float] = None,
        ai_exit_override: bool = False,
    ) -> AIDecision:
        """Judge soft/deep stop-loss zone shakeout HOLD vs breakdown SELL."""
        ret_pct = ((current_price - avg_price) / avg_price * 100.0) if avg_price > 0 else 0.0
        bar_table = summarize_intraday_bars(bars, max_bars=18)
        hard_ref = float(hard_stop_loss_pct) if (hard_stop_loss_pct is not None and float(hard_stop_loss_pct) > 0) else 5.0
        if breached_hard_sl:
            header = f"[하락 구간(-{hard_ref:.1f}% 이하 포함) AI 손절/보유 판단]"
            mode_line = (
                f"- 기준선 이탈: 손절 기준선(-{hard_ref:.1f}%) 하회 상태이지만 무조건 손절하지 말고, "
                f"1분봉 기준으로 거래량 급감·지지 반등 여지가 뚜렷하면 HOLD, 투매 거래량 동반·지지선 완전 붕괴·연속 장대음봉이면 추가 손실 방지를 위해 즉시 SELL 하세요.\n"
            )
            hold_rule = "- HOLD: 투매 거래량 없이 과매도 눌림·하단 지지 반등(아랫꼬리/양봉 전환) 시그널이 뚜렷하여 보유 후 반등 대기"
            sell_rule = "- SELL: 투매 거래량 동반·지지선 완전 붕괴·연속 음봉 하락 등 추세 이탈 확실 → 추가 급락 방지를 위해 즉시 손절"
        else:
            header = "[소프트 손절 구간(-3%~-5%) 개입 판단]"
            mode_line = ""
            hold_note = (
                "(AI 분봉 지속 감시 · 추가 급락 시 즉시 재판단)"
                if ai_exit_override
                else "(하드 손절 -5% 보호 유지)"
            )
            hold_rule = f"- HOLD: 거래량이 급감한 무거래량 눌림목/흔들기이며 반등 여지가 있음 {hold_note}"
            sell_rule = "- SELL: 투매 거래량 동반·지지선 완전 붕괴·연속 장대음봉 등 추세 이탈 확실 → 즉시 손절"

        prompt = (
            f"{header}\n"
            f"- 종목: {name}({symbol})\n"
            f"- 매입평단: {avg_price:,.0f}원 | 현재가: {current_price:,.0f}원 ({ret_pct:+.2f}%)\n"
            f"{mode_line}"
            f"- 정량 1분봉 손절 분석: {sl_summary}\n"
            f"- 최근 1분봉:\n{bar_table}\n\n"
            f"판단 기준:\n"
            f"{hold_rule}\n"
            f"{sell_rule}\n\n"
            f'반드시 JSON만 반환: {{"action":"HOLD"|"SELL","confidence":0.0~1.0,"reason":"한국어 한 줄 사유"}}'
        )
        return self._ask_structured(
            stage="soft_sl",
            symbol=symbol,
            prompt=prompt,
            allowed_actions=("HOLD", "SELL"),
        )
