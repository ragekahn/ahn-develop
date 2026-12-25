"""Quarterly Sector Rotation Review (KR ETF R7 & US 1x R8).

Evaluates ALL active sector ETFs on equal footing (no sacred/fixed core sectors)
while capping quarterly churn to at most ``max_replacements`` (default: 2) swaps:

  * **Exit rule**: ``price < 200MA`` AND bottom 6-month (126d) return among active ETFs.
  * **Entry rule**: Reserve-pool 1x ETF with ``price >= 200MA`` AND positive 3m+6m
    composite trend, ranked highest.
  * **Re-entry allowed**: Any retired ETF remains in the reserve pool and can be
    promoted back in a future quarter once it reclaims 200MA and leads in trend.

Usage:
    .venv/bin/python -m stockbot.quarterly_sector_review --market all
    .venv/bin/python -m stockbot.quarterly_sector_review --market us
    .venv/bin/python -m stockbot.quarterly_sector_review --market kr
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import threading
import time
import urllib.parse
import urllib.request
from dataclasses import asdict, dataclass
from datetime import datetime
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple
from zoneinfo import ZoneInfo

from .http_utils import urlopen as _urlopen
from .kr_etf_trader import DEFAULT_ETF_UNIVERSE, KREtfConfig
from .logger import get_logger
from .state_utils import atomic_write_json
from .us_soxl_server import load_us_env
from .us_soxl_trader import DEFAULT_US_ROTATION_UNIVERSE, USSoxlConfig

_KST = ZoneInfo("Asia/Seoul")
_USER_AGENT = "Mozilla/5.0 (compatible; stockbot-quarterly/1.0)"
_DEFAULT_STATE_PATH = "data/quarterly_review_state.json"

# Pre-verified 1x high-liquidity US ETF master pool (all KIS exchange-mapped)
US_MASTER_POOL: Dict[str, str] = {
    "QQQM": "Invesco NASDAQ 100",
    "SOXX": "iShares Semiconductor",
    "CIBR": "First Trust Cybersecurity",
    "XBI": "SPDR S&P Biotech",
    "IGV": "iShares Expanded Tech-Software",
    "XLC": "Communication Services",
    "URA": "Global X Uranium/Nuclear",
    "XLE": "Energy Select Sector",
    "XLI": "Industrial Select Sector",
    "XLF": "Financial Select Sector",
    "PAVE": "Global X US Infrastructure",
    "GLDM": "SPDR Gold MiniShares",
    "SLV": "iShares Silver Trust",
    "GDX": "VanEck Gold Miners",
    "COPX": "Global X Copper Miners",
}

# 1x non-leveraged KRX sector ETF master pool (zero leverage deposit rule)
KR_MASTER_POOL: Dict[str, str] = {
    **DEFAULT_ETF_UNIVERSE,
    "465580": "ACE 미국빅테크TOP7 Plus",
    "445290": "KODEX 로봇액티브",
    "434730": "HANARO 원자력iSelect",
    "228790": "TIGER 화장품",
    "228800": "TIGER 여행레저",
    "139260": "TIGER 200 IT",
    "091180": "KODEX 자동차",
    "140710": "KODEX 운송",
    "453850": "ACE 인도Nifty50",
    "411060": "ACE KRX금현물",
}


@dataclass
class SectorEval:
    symbol: str
    name: str
    is_active: bool
    price: float
    ma200: float
    above_ma200: bool
    ret_3m_pct: float
    ret_6m_pct: float
    trend_score: float


@dataclass
class SwapProposal:
    out_symbol: str
    out_name: str
    out_ret_6m_pct: float
    in_symbol: str
    in_name: str
    in_ret_6m_pct: float
    in_trend_score: float


def fetch_daily_closes_1y(symbol: str, is_kr: bool = False, timeout: float = 12.0) -> List[float]:
    yahoo_sym = f"{symbol}.KS" if (is_kr and not symbol.endswith((".KS", ".KQ"))) else symbol
    url = (
        f"https://query1.finance.yahoo.com/v8/finance/chart/{urllib.parse.quote(yahoo_sym)}"
        "?range=1y&interval=1d"
    )
    req = urllib.request.Request(url, headers={"User-Agent": _USER_AGENT})
    with _urlopen(req, timeout=timeout) as resp:
        payload = json.loads(resp.read().decode("utf-8"))
    res = (payload.get("chart") or {}).get("result") or []
    if not res:
        raise RuntimeError(f"Empty Yahoo 1y closes for {yahoo_sym}")
    closes = ((res[0].get("indicators") or {}).get("quote") or [{}])[0].get("close") or []
    return [float(c) for c in closes if c is not None and c > 0]


def evaluate_quarterly_rotation(
    active_symbols: Sequence[str],
    master_pool: Dict[str, str],
    closes_fn: Callable[[str], List[float]],
    max_replacements: int = 2,
    ma_days: int = 200,
) -> Dict[str, object]:
    """Evaluate all active & reserve ETFs equally and propose up to ``max_replacements`` swaps."""
    active_set = [s.strip().upper() for s in active_symbols if s.strip()]
    active_lookup = set(active_set)
    all_syms = list(dict.fromkeys(active_set + [s.strip().upper() for s in master_pool.keys()]))

    evals: List[SectorEval] = []
    errors: Dict[str, str] = {}
    for sym in all_syms:
        name = master_pool.get(sym, sym)
        try:
            closes = closes_fn(sym)
            if len(closes) < max(ma_days, 127):
                errors[sym] = f"insufficient bars ({len(closes)})"
                continue
            px = float(closes[-1])
            ma200 = sum(closes[-ma_days:]) / ma_days
            ret_3m = ((px / closes[-64]) - 1.0) * 100.0
            ret_6m = ((px / closes[-127]) - 1.0) * 100.0
            trend_score = 0.5 * ret_3m + 0.5 * ret_6m
            evals.append(
                SectorEval(
                    symbol=sym,
                    name=name,
                    is_active=sym in active_lookup,
                    price=round(px, 2),
                    ma200=round(ma200, 2),
                    above_ma200=(px >= ma200),
                    ret_3m_pct=round(ret_3m, 2),
                    ret_6m_pct=round(ret_6m, 2),
                    trend_score=round(trend_score, 2),
                )
            )
        except Exception as exc:
            errors[sym] = str(exc)[:120]

    active_evals = sorted(
        [e for e in evals if e.is_active],
        key=lambda e: (e.above_ma200, e.ret_6m_pct),
    )
    reserve_evals = sorted(
        [e for e in evals if not e.is_active],
        key=lambda e: (e.above_ma200, e.trend_score),
        reverse=True,
    )

    # Exit candidates: strictly below 200MA, worst 6m return first (no sacred core!)
    exit_candidates = [e for e in active_evals if not e.above_ma200]
    # Entry candidates: strictly above 200MA with positive 3m+6m composite trend
    entry_candidates = [e for e in reserve_evals if e.above_ma200 and e.trend_score > 0.0]

    swaps: List[SwapProposal] = []
    limit = max(0, int(max_replacements))
    for out_e, in_e in zip(exit_candidates[:limit], entry_candidates[:limit]):
        if in_e.trend_score > out_e.trend_score:
            swaps.append(
                SwapProposal(
                    out_symbol=out_e.symbol,
                    out_name=out_e.name,
                    out_ret_6m_pct=out_e.ret_6m_pct,
                    in_symbol=in_e.symbol,
                    in_name=in_e.name,
                    in_ret_6m_pct=in_e.ret_6m_pct,
                    in_trend_score=in_e.trend_score,
                )
            )

    out_syms = {s.out_symbol for s in swaps}
    new_universe = [s for s in active_set if s not in out_syms] + [s.in_symbol for s in swaps]
    return {
        "active": [asdict(e) for e in active_evals],
        "reserve": [asdict(e) for e in reserve_evals],
        "swaps": [asdict(s) for s in swaps],
        "proposed_universe": new_universe,
        "errors": errors,
    }


def _print_report(title: str, result: Dict[str, object]) -> None:
    print(f"\n=== {title} ===")
    print("[현재 활성 8종 — 200MA & 6개월 수익률 하위순]")
    for e in result["active"]:  # type: ignore[index]
        flag = "OK  " if e["above_ma200"] else "WEAK"
        print(
            f"  [{flag}] {e['symbol']:6s} ({e['name']:<24s}) | "
            f"px={e['price']:8.2f} / 200MA={e['ma200']:8.2f} | 3m={e['ret_3m_pct']:+6.1f}% | 6m={e['ret_6m_pct']:+6.1f}%"
        )
    print("[예비 후보군 상위 5종]")
    for e in list(result["reserve"])[:5]:  # type: ignore[index]
        flag = "OK  " if e["above_ma200"] else "WEAK"
        print(
            f"  [{flag}] {e['symbol']:6s} ({e['name']:<24s}) | "
            f"px={e['price']:8.2f} / 200MA={e['ma200']:8.2f} | 3m={e['ret_3m_pct']:+6.1f}% | 6m={e['ret_6m_pct']:+6.1f}% | score={e['trend_score']:+6.1f}"
        )
    swaps = result["swaps"]  # type: ignore[index]
    if swaps:
        print(f"[권장 교체안 (최대 2건): {len(swaps)}건]")
        for s in swaps:
            print(
                f"  OUT {s['out_symbol']}({s['out_name']}, 6m {s['out_ret_6m_pct']:+.1f}%) "
                f"-> IN {s['in_symbol']}({s['in_name']}, 6m {s['in_ret_6m_pct']:+.1f}%, score {s['in_trend_score']:+.1f})"
            )
    else:
        print("[권장 교체안] 교체 대상 없음 (전 활성 섹터가 200MA 이상 유지 중)")


def quarter_key(dt: datetime) -> str:
    q = ((dt.month - 1) // 3) + 1
    return f"{dt.year}Q{q}"


def is_quarter_end_window(dt: datetime) -> bool:
    """True during the last week of each quarter (Mar/Jun/Sep/Dec 25th..end)."""
    return dt.month in (3, 6, 9, 12) and dt.day >= 25


def _upsert_env_var(env_path: str, key: str, value: str) -> None:
    """Safely update or append KEY=VALUE in a dotenv file without touching secrets."""
    lines: List[str] = []
    if os.path.exists(env_path):
        with open(env_path, "r", encoding="utf-8") as f:
            lines = f.read().splitlines()
    replaced = False
    out_lines: List[str] = []
    prefix = f"{key}="
    for line in lines:
        if line.strip().startswith(prefix):
            out_lines.append(f"{key}={value}")
            replaced = True
        else:
            out_lines.append(line)
    if not replaced:
        out_lines.append(f"{key}={value}")
    tmp_path = f"{env_path}.tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        f.write("\n".join(out_lines) + "\n")
        f.flush()
        os.fsync(f.fileno())
    try:
        st = os.stat(env_path)
        os.chmod(tmp_path, st.st_mode)
    except OSError:
        pass
    os.replace(tmp_path, env_path)


def format_proposal_telegram(qkey: str, us_res: Optional[Dict[str, Any]], kr_res: Optional[Dict[str, Any]]) -> str:
    lines = [
        f"📊 [{qkey} 분기 섹터 교체 점검]",
        "(전 섹터 동일 기준 · 분기 최대 2건 · 승인 전 자동 반영 안 함)",
        "",
    ]
    if us_res is not None:
        us_swaps = us_res.get("swaps") or []
        lines.append("🇺🇸 미장 (US 1x R8):")
        if us_swaps:
            for s in us_swaps:
                lines.append(
                    f"  • OUT {s['out_symbol']}(6m {s['out_ret_6m_pct']:+.1f}%) → IN {s['in_symbol']}(6m {s['in_ret_6m_pct']:+.1f}%)"
                )
        else:
            lines.append("  • 교체 대상 없음 (전 종목 양호)")
        lines.append("")
    if kr_res is not None:
        kr_swaps = kr_res.get("swaps") or []
        lines.append("🇰🇷 국장 (KR ETF R7):")
        if kr_swaps:
            for s in kr_swaps:
                lines.append(
                    f"  • OUT {s['out_symbol']} {s['out_name']}(6m {s['out_ret_6m_pct']:+.1f}%) → IN {s['in_symbol']} {s['in_name']}(6m {s['in_ret_6m_pct']:+.1f}%)"
                )
        else:
            lines.append("  • 교체 대상 없음 (전 종목 양호)")
        lines.append("")
    has_any = bool((us_res or {}).get("swaps")) or bool((kr_res or {}).get("swaps"))
    if has_any:
        lines.extend([
            "✅ 허락(승인) 시에만 교체됩니다:",
            "/qreview approve all — 국장+미장 모두 적용",
            "/qreview approve us — 미장만 적용",
            "/qreview approve kr — 국장만 적용",
            "/qreview reject — 이번 분기 유지(거절)",
        ])
    else:
        lines.append("✅ 이번 분기는 교체 없이 현재 구성을 유지합니다.")
    return "\n".join(lines)


class QuarterlyReviewManager:
    """Manages quarterly review proposals, Telegram approval, and safe env updates."""

    def __init__(
        self,
        state_path: str = _DEFAULT_STATE_PATH,
        us_env_path: str = ".env.us",
        kr_env_path: str = ".env",
        min_quarter: str = "2027Q1",
        max_replacements: int = 2,
        now_fn: Optional[Callable[[], datetime]] = None,
        us_closes_fn: Optional[Callable[[str], List[float]]] = None,
        kr_closes_fn: Optional[Callable[[str], List[float]]] = None,
        restart_fn: Optional[Callable[[str], Tuple[bool, str]]] = None,
    ) -> None:
        self.log = get_logger()
        self.state_path = state_path
        self.us_env_path = us_env_path
        self.kr_env_path = kr_env_path
        self.min_quarter = min_quarter
        self.max_replacements = max_replacements
        self._now_fn = now_fn or (lambda: datetime.now(_KST))
        self._us_closes_fn = us_closes_fn or (lambda s: fetch_daily_closes_1y(s, is_kr=False))
        self._kr_closes_fn = kr_closes_fn or (lambda s: fetch_daily_closes_1y(s, is_kr=True))
        self._restart_fn = restart_fn or self._default_restart_service
        self._lock = threading.RLock()

    def _load_state(self) -> Dict[str, Any]:
        if not self.state_path or not os.path.exists(self.state_path):
            return {}
        try:
            with open(self.state_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    def _save_state(self, state: Dict[str, Any]) -> None:
        if self.state_path:
            atomic_write_json(self.state_path, state)

    @staticmethod
    def _default_restart_service(label: str) -> Tuple[bool, str]:
        try:
            uid = os.getuid()
            proc = subprocess.run(
                ["launchctl", "kickstart", "-k", f"gui/{uid}/{label}"],
                capture_output=True,
                text=True,
                timeout=15,
                check=False,
            )
            if proc.returncode == 0:
                return True, f"{label} 재시작 완료"
            return False, (proc.stderr or proc.stdout or f"rc={proc.returncode}").strip()[:120]
        except Exception as exc:
            return False, str(exc)[:120]

    def _read_us_universe(self) -> List[str]:
        if os.path.exists(self.us_env_path):
            with open(self.us_env_path, "r", encoding="utf-8") as f:
                for raw in f:
                    line = raw.strip()
                    if line.startswith("US_ROTATION_UNIVERSE="):
                        val = line.split("=", 1)[1].strip().strip('"').strip("'")
                        syms = [s.strip().upper() for s in val.split(",") if s.strip()]
                        if syms:
                            return syms
        return list(DEFAULT_US_ROTATION_UNIVERSE)

    def _read_kr_universe(self) -> List[str]:
        if os.path.exists(self.kr_env_path):
            with open(self.kr_env_path, "r", encoding="utf-8") as f:
                for raw in f:
                    line = raw.strip()
                    if line.startswith("KR_ETF_UNIVERSE="):
                        val = line.split("=", 1)[1].strip().strip('"').strip("'")
                        syms = []
                        for item in val.split(","):
                            code = item.split(":", 1)[0].strip()
                            if len(code) == 6 and code.isdigit():
                                syms.append(code)
                        if syms:
                            return syms
        return list(DEFAULT_ETF_UNIVERSE.keys())

    def run_review(self, force: bool = False) -> Optional[str]:
        """Run quarterly review and return Telegram notification text if triggered."""
        with self._lock:
            now = self._now_fn()
            qkey = quarter_key(now)
            state = self._load_state()
            if not force:
                if self.min_quarter and qkey < self.min_quarter:
                    return None
                if not is_quarter_end_window(now):
                    return None
                if state.get("notified_quarter") == qkey:
                    return None

            us_res = evaluate_quarterly_rotation(
                active_symbols=self._read_us_universe(),
                master_pool=US_MASTER_POOL,
                closes_fn=self._us_closes_fn,
                max_replacements=self.max_replacements,
            )
            kr_res = evaluate_quarterly_rotation(
                active_symbols=self._read_kr_universe(),
                master_pool=KR_MASTER_POOL,
                closes_fn=self._kr_closes_fn,
                max_replacements=self.max_replacements,
            )
            state["notified_quarter"] = qkey
            state["pending"] = {
                "quarter": qkey,
                "created_at": now.isoformat(),
                "status": "pending",
                "us": {
                    "swaps": us_res["swaps"],
                    "proposed_universe": us_res["proposed_universe"],
                },
                "kr": {
                    "swaps": kr_res["swaps"],
                    "proposed_universe": kr_res["proposed_universe"],
                },
            }
            self._save_state(state)
            return format_proposal_telegram(qkey, us_res, kr_res)

    def approve(self, scope: str = "all") -> str:
        """Apply pending proposal after explicit user approval."""
        with self._lock:
            scope = scope.strip().lower()
            if scope not in ("all", "us", "kr"):
                return "사용법: /qreview approve all | us | kr"
            state = self._load_state()
            pend = state.get("pending")
            if not isinstance(pend, dict) or pend.get("status") != "pending":
                return "현재 승인 대기 중인 분기 교체안이 없습니다. (/qreview 로 수동 점검 가능)"

            applied: List[str] = []
            if scope in ("all", "us"):
                us_info = pend.get("us") or {}
                us_swaps = us_info.get("swaps") or []
                us_univ = us_info.get("proposed_universe") or []
                if us_swaps and us_univ:
                    _upsert_env_var(self.us_env_path, "US_ROTATION_UNIVERSE", ",".join(us_univ))
                    ok, msg = self._restart_fn("com.stockbot.ussoxl")
                    applied.append(f"🇺🇸 미장 적용 완료 ({','.join(us_univ)}) | {msg if ok else '재시작 필요: ' + msg}")
                else:
                    applied.append("🇺🇸 미장: 교체 대상 없음")

            if scope in ("all", "kr"):
                kr_info = pend.get("kr") or {}
                kr_swaps = kr_info.get("swaps") or []
                kr_univ = kr_info.get("proposed_universe") or []
                if kr_swaps and kr_univ:
                    entries = [f"{c}:{KR_MASTER_POOL.get(c, c)}" for c in kr_univ]
                    _upsert_env_var(self.kr_env_path, "KR_ETF_UNIVERSE", ",".join(entries))
                    ok, msg = self._restart_fn("com.stockbot.kretf")
                    applied.append(f"🇰🇷 국장 적용 완료 ({','.join(kr_univ)}) | {msg if ok else '재시작 필요: ' + msg}")
                else:
                    applied.append("🇰🇷 국장: 교체 대상 없음")

            pend["status"] = f"approved:{scope}"
            pend["resolved_at"] = self._now_fn().isoformat()
            state["pending"] = pend
            self._save_state(state)
            return "✅ 분기 섹터 교체 승인·반영 완료:\n" + "\n".join(applied)

    def reject(self) -> str:
        with self._lock:
            state = self._load_state()
            pend = state.get("pending")
            if not isinstance(pend, dict) or pend.get("status") != "pending":
                return "현재 승인 대기 중인 분기 교체안이 없습니다."
            pend["status"] = "rejected"
            pend["resolved_at"] = self._now_fn().isoformat()
            state["pending"] = pend
            self._save_state(state)
            return f"❎ [{pend.get('quarter')}] 분기 섹터 교체를 거절했습니다. 현재 종목 구성을 유지합니다."

    def handle_command(self, text: str) -> Optional[str]:
        parts = text.strip().split()
        if not parts:
            return None
        cmd = parts[0].lower().split("@")[0]
        if cmd != "/qreview":
            return None
        sub = parts[1].lower() if len(parts) > 1 else "status"
        if sub == "approve":
            scope = parts[2].lower() if len(parts) > 2 else "all"
            return self.approve(scope)
        if sub in ("reject", "cancel", "no"):
            return self.reject()
        if sub in ("run", "check", "now", "status"):
            return self.run_review(force=True)
        return "사용법:\n/qreview — 분기 섹터 즉시 점검\n/qreview approve all|us|kr — 승인 적용\n/qreview reject — 거절(유지)"


class QuarterlyReviewTelegramWatcher:
    """Background daemon that sends quarter-end proposals and listens for /qreview commands."""

    def __init__(
        self,
        manager: QuarterlyReviewManager,
        bot_token: str,
        allowed_chat_ids: Sequence[str],
        check_interval_seconds: int = 3600,
    ) -> None:
        self.log = get_logger()
        self.manager = manager
        self.bot_token = bot_token.strip()
        self.allowed_chat_ids = [str(c).strip() for c in allowed_chat_ids if str(c).strip()]
        self.check_interval_seconds = max(60, int(check_interval_seconds))
        self._stop_evt = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._offset: int = 0
        self._last_check_ts: float = 0.0

    @property
    def enabled(self) -> bool:
        return bool(self.bot_token and self.allowed_chat_ids)

    def start(self) -> None:
        if not self.enabled or (self._thread and self._thread.is_alive()):
            return
        self._stop_evt.clear()
        self._thread = threading.Thread(target=self._loop, name="qreview-tg-watcher", daemon=True)
        self._thread.start()
        self.log.info("Quarterly review Telegram watcher started (min_quarter=%s)", self.manager.min_quarter)

    def stop(self) -> None:
        self._stop_evt.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=5)

    def _tg_api(self, method: str, payload: Dict[str, Any], timeout: float = 25.0) -> Dict[str, Any]:
        url = f"https://api.telegram.org/bot{self.bot_token}/{method}"
        data = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"}, method="POST")
        with _urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8", errors="replace"))

    def send_message(self, text: str, chat_id: Optional[str] = None) -> None:
        target = chat_id or (self.allowed_chat_ids[0] if self.allowed_chat_ids else "")
        if not target:
            return
        try:
            self._tg_api("sendMessage", {"chat_id": target, "text": text}, timeout=10.0)
        except Exception as exc:
            self.log.warning("Quarterly review Telegram send failed: %s", exc)

    def _loop(self) -> None:
        while not self._stop_evt.is_set():
            # 1) Periodic quarter-end check (every check_interval_seconds)
            now_ts = time.time()
            if now_ts - self._last_check_ts >= self.check_interval_seconds:
                self._last_check_ts = now_ts
                try:
                    msg = self.manager.run_review(force=False)
                    if msg:
                        self.send_message(msg)
                except Exception as exc:
                    self.log.warning("Quarterly review scheduled check error: %s", exc)

            # 2) Long-poll Telegram for /qreview commands (fail-closed whitelist)
            try:
                resp = self._tg_api(
                    "getUpdates",
                    {"offset": self._offset, "timeout": 15, "allowed_updates": ["message"]},
                    timeout=25.0,
                )
                for upd in resp.get("result", []) or []:
                    upd_id = int(upd.get("update_id", 0))
                    if upd_id >= self._offset:
                        self._offset = upd_id + 1
                    msg = upd.get("message") or {}
                    chat_id = str((msg.get("chat") or {}).get("id") or "").strip()
                    text = str(msg.get("text") or "").strip()
                    if not chat_id or not text:
                        continue
                    if not self.allowed_chat_ids or chat_id not in self.allowed_chat_ids:
                        continue
                    if not text.strip().lower().startswith("/qreview"):
                        continue
                    try:
                        reply = self.manager.handle_command(text)
                        if reply:
                            self.send_message(reply, chat_id=chat_id)
                    except Exception as cmd_exc:
                        self.log.warning("Quarterly review command error: %s", cmd_exc)
                        self.send_message(f"⚠️ 분기 점검 명령 오류: {str(cmd_exc)[:150]}", chat_id=chat_id)
            except Exception as exc:
                self.log.debug("Quarterly review Telegram poll error: %s", exc)
                self._stop_evt.wait(5.0)


def main() -> None:
    parser = argparse.ArgumentParser(description="Quarterly sector rotation review (KR & US)")
    parser.add_argument("--market", choices=["all", "us", "kr"], default="all")
    parser.add_argument("--max-replacements", type=int, default=2)
    args = parser.parse_args()

    if args.market in ("all", "us"):
        load_us_env(".env.us")
        us_cfg = USSoxlConfig.from_env()
        us_res = evaluate_quarterly_rotation(
            active_symbols=us_cfg.rotation_universe,
            master_pool=US_MASTER_POOL,
            closes_fn=lambda s: fetch_daily_closes_1y(s, is_kr=False),
            max_replacements=args.max_replacements,
        )
        _print_report("US 1x R8 분기 섹터 점검 (전 종목 동일 기준)", us_res)

    if args.market in ("all", "kr"):
        kr_cfg = KREtfConfig.from_env()
        kr_res = evaluate_quarterly_rotation(
            active_symbols=list(kr_cfg.universe.keys()),
            master_pool=KR_MASTER_POOL,
            closes_fn=lambda s: fetch_daily_closes_1y(s, is_kr=True),
            max_replacements=args.max_replacements,
        )
        _print_report("KR ETF R7 분기 섹터 점검 (전 종목 동일 기준)", kr_res)


if __name__ == "__main__":
    main()
