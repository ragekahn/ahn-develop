"""Telegram push notifier & interactive manual-command bot for stockbot.

Designed to work cleanly in TWO modes:
  1. **Hermes Agent Co-existence Mode (Recommended)**:
     * ``TelegramNotifier`` sends push alerts via ``sendMessage`` (08:00/09:00
       TOP 10 scan results, morning auto-buys, +5% TP / -3% SL exits, 15:15
       liquidation). Because it never calls ``getUpdates``, it co-exists cleanly
       with **Hermes Agent's** Telegram gateway using the same Bot Token!
     * Hermes Agent handles natural-language manual commands by calling
       stockbot's local REST API (``http://127.0.0.1:8501/api/...``) via the
       provided ``hermes/stockbot/SKILL.md``.
  2. **Standalone Telegram Bot Mode** (when not using Hermes Gateway):
     * ``TelegramCommandBot`` polls ``getUpdates`` in a background thread and
       executes manual commands (``/holdings``, ``/scan``, ``/status``,
       ``/buy``, ``/sell``, ``/liquidate``, ``/mode``) strictly for whitelisted
       ``TELEGRAM_ALLOWED_CHAT_IDS``.
"""
from __future__ import annotations

import json
import threading
import urllib.error
import urllib.request
from typing import TYPE_CHECKING, Any, Callable, Dict, Iterable, List, Optional, Set

from .http_utils import urlopen as _urlopen
from .logger import get_logger
from .models import DayTradeRecord, OrderStatus, ScanSnapshot, Side

if TYPE_CHECKING:
    from .daytrader import DayTrader
    from .portfolio import PortfolioSummary

_log = get_logger()


def _telegram_api_call(
    token: str,
    method: str,
    payload: Optional[Dict[str, Any]] = None,
    timeout: float = 20.0,
) -> Dict[str, Any]:
    url = f"https://api.telegram.org/bot{token}/{method}"
    data = json.dumps(payload or {}).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=data,
        headers={"Content-Type": "application/json; charset=utf-8"},
        method="POST",
    )
    try:
        with _urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:  # pragma: no cover - network
        detail = exc.read().decode("utf-8", "replace") if exc.fp else ""
        raise RuntimeError(f"Telegram {method} HTTP {exc.code}: {detail}") from None
    except urllib.error.URLError as exc:  # pragma: no cover - network
        raise RuntimeError(f"Telegram {method} network error: {exc.reason}") from None
    return json.loads(raw) if raw else {}


class TelegramNotifier:
    """Push-only Telegram notifier (safe to run alongside Hermes Gateway)."""

    def __init__(
        self,
        bot_token: str = "",
        chat_id: str = "",
        api_call: Optional[Callable[..., Dict[str, Any]]] = None,
    ) -> None:
        self.bot_token = (bot_token or "").strip()
        self.chat_id = str(chat_id or "").strip()
        self._api_call = api_call or _telegram_api_call

    @property
    def enabled(self) -> bool:
        return bool(self.bot_token and self.chat_id)

    def send(self, text: str, chat_id: Optional[str] = None) -> bool:
        target = str(chat_id or self.chat_id).strip()
        if not self.bot_token or not target:
            return False
        # Telegram single-message limit is 4096 chars
        msg = text if len(text) <= 4000 else text[:3990] + "\n…(생략)"
        try:
            self._api_call(
                self.bot_token,
                "sendMessage",
                {"chat_id": target, "text": msg, "disable_web_page_preview": True},
                timeout=15.0,
            )
            return True
        except Exception as exc:
            _log.warning("Telegram send failed: %s", exc)
            return False

    # -- domain formatters -----------------------------------------------
    def notify_scan(self, snapshot: ScanSnapshot) -> bool:
        if not self.enabled:
            return False
        lines = [
            f"📊 [급등주 TOP {len(snapshot.stocks)}] ({snapshot.label} | {snapshot.scanned_at.strftime('%H:%M KST')} | {snapshot.source})",
            "",
        ]
        for idx, s in enumerate(snapshot.stocks[:10], start=1):
            sigs = ", ".join(s.tech_signals[:2]) if s.tech_signals else ""
            sig_str = f" | {sigs}" if sigs else ""
            lines.append(
                f"{idx}. {s.name}({s.symbol}) {s.price:,.0f}원 ({s.change_pct:+.2f}%, {s.volume:,d}주){sig_str}"
            )
        if not snapshot.stocks:
            lines.append("조건을 충족하는 급등 종목이 없습니다.")
        return self.send("\n".join(lines))

    def notify_trades(self, title: str, records: Iterable[DayTradeRecord]) -> bool:
        items = list(records)
        if not self.enabled or not items:
            return False
        lines = [f"🔔 [{title}]"]
        for r in items:
            side_kor = "매수" if r.side.value == "buy" else "매도"
            pnl_str = ""
            if r.pnl is not None and r.return_pct is not None:
                pnl_str = f" | 손익 {r.pnl:+,.0f}원 ({r.return_pct:+.2f}%)"
            lines.append(
                f"- {side_kor} {r.name or r.symbol}({r.symbol}) "
                f"{r.quantity}주 @ {r.price:,.0f}원 [{r.status.value}]{pnl_str}\n  사유: {r.reason}"
            )
        return self.send("\n".join(lines))

    def format_daily_summary(
        self,
        date_str: str,
        broker: str,
        dry_run: bool,
        records: Iterable[DayTradeRecord],
        portfolio: Optional["PortfolioSummary"] = None,
    ) -> str:
        """Build a concise post-market Korean daily investment summary message."""
        items = list(records)
        mode_tag = "DRY_RUN (모의)" if dry_run else "LIVE (실주문)"

        active = [r for r in items if r.status in (OrderStatus.FILLED, OrderStatus.PENDING)]
        rejected = [r for r in items if r.status == OrderStatus.REJECTED]
        buys = [r for r in active if r.side == Side.BUY]
        sells = [r for r in active if r.side == Side.SELL]

        pnl_sells = [r for r in sells if r.pnl is not None]
        realized_pnl = sum(float(r.pnl or 0.0) for r in pnl_sells)
        wins = sum(1 for r in pnl_sells if (r.pnl or 0.0) > 0)
        losses = sum(1 for r in pnl_sells if (r.pnl or 0.0) < 0)

        lines = [
            f"📈 [장 마감 투자 결과 요약] ({date_str})",
            f"- 브로커: {broker} | 모드: {mode_tag}",
            "",
            f"📌 오늘 매매 현황: 매수 {len(buys)}건 / 매도 {len(sells)}건"
            + (f" / 거절 {len(rejected)}건" if rejected else ""),
        ]

        if pnl_sells:
            win_rate = (wins / len(pnl_sells)) * 100.0
            pnl_label = "예상 실현손익(모의)" if dry_run else "당일 실현손익"
            lines.append(
                f"- {pnl_label}: {realized_pnl:+,.0f}원 "
                f"(익절 {wins} · 손절 {losses} | 승률 {win_rate:.0f}%)"
            )
        elif not items:
            lines.append("- 오늘 당일매매 체결 내역이 없습니다.")

        if items:
            lines.append("")
            lines.append("📝 체결·주문 내역:")
            for r in items[:15]:
                side_kor = "매수" if r.side == Side.BUY else "매도"
                pnl_str = ""
                if r.pnl is not None and r.return_pct is not None:
                    pnl_str = f" | {r.pnl:+,.0f}원 ({r.return_pct:+.2f}%)"
                lines.append(
                    f"· {side_kor} {r.name or r.symbol}({r.symbol}) "
                    f"{r.quantity}주 @ {r.price:,.0f}원 [{r.status.value}]{pnl_str}"
                )
            if len(items) > 15:
                lines.append(f"  …외 {len(items) - 15}건")

        if portfolio is not None:
            day_cnt = sum(1 for h in portfolio.holdings if h.category == "daytrade")
            lt_cnt = sum(1 for h in portfolio.holdings if h.category != "daytrade")
            lines.extend(
                [
                    "",
                    "💼 마감 계좌 현황:",
                    f"- 예수금: {portfolio.cash:,.0f} {portfolio.currency}",
                    f"- 국내 평가금액: {portfolio.total_market_value:,.0f}원 | 총 자산: {portfolio.equity:,.0f}원",
                    f"- 국내 평가손익: {portfolio.total_unrealized_pnl:+,.0f}원 ({portfolio.total_return_pct:+.2f}%)",
                    f"- 보유종목: 총 {len(portfolio.holdings)}종목 (당일 {day_cnt} · 장기 {lt_cnt})",
                ]
            )
            if portfolio.usd_market_value > 0:
                lines.append(f"- 해외(USD) 평가: ${portfolio.usd_market_value:,.2f}")

        return "\n".join(lines)

    def notify_daily_summary(
        self,
        date_str: str,
        broker: str,
        dry_run: bool,
        records: Iterable[DayTradeRecord],
        portfolio: Optional["PortfolioSummary"] = None,
    ) -> bool:
        if not self.enabled:
            return False
        text = self.format_daily_summary(
            date_str=date_str,
            broker=broker,
            dry_run=dry_run,
            records=records,
            portfolio=portfolio,
        )
        return self.send(text)


class TelegramCommandBot:
    """Standalone long-polling Telegram bot for manual commands (when not using Hermes)."""

    def __init__(
        self,
        daytrader: "DayTrader",
        bot_token: str,
        allowed_chat_ids: Iterable[str],
        api_call: Optional[Callable[..., Dict[str, Any]]] = None,
    ) -> None:
        self.daytrader = daytrader
        self.bot_token = (bot_token or "").strip()
        self.allowed_chat_ids: Set[str] = {str(c).strip() for c in allowed_chat_ids if str(c).strip()}
        self._api_call = api_call or _telegram_api_call
        self._notifier = TelegramNotifier(self.bot_token, "", api_call=self._api_call)
        self._offset: int = 0
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None

    @property
    def is_running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def start(self) -> bool:
        if not self.bot_token or self.is_running:
            return False
        self._stop_event.clear()
        self._thread = threading.Thread(
            target=self._poll_loop, name="stockbot-telegram", daemon=True
        )
        self._thread.start()
        _log.info("TelegramCommandBot started (allowed_chats=%d)", len(self.allowed_chat_ids))
        return True

    def stop(self) -> None:
        self._stop_event.set()
        if self._thread is not None:
            self._thread.join(timeout=3.0)
            self._thread = None

    def _poll_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                resp = self._api_call(
                    self.bot_token,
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
                    try:
                        reply = self.handle_command(chat_id, text)
                    except Exception as cmd_exc:
                        _log.warning("Telegram command error (%s): %s", text[:40], cmd_exc)
                        reply = f"⚠️ 명령 처리 중 오류: {str(cmd_exc)[:150]}"
                    if reply:
                        self._notifier.send(reply, chat_id=chat_id)
            except Exception as exc:
                _log.warning("Telegram poll error: %s", exc)
                self._stop_event.wait(3.0)

    def handle_command(self, chat_id: str, text: str) -> str:
        """Process a single incoming Telegram message and return the reply text."""
        if not self.allowed_chat_ids or str(chat_id).strip() not in self.allowed_chat_ids:
            return "⛔ 허용되지 않은 사용자입니다. (.env TELEGRAM_ALLOWED_CHAT_IDS 확인)"

        parts = text.strip().split()
        if not parts:
            return ""
        cmd = parts[0].lower().split("@")[0]
        args = parts[1:]

        if cmd in ("/start", "/help"):
            return (
                "🤖 stockbot 텔레그램 수동 명령어\n"
                "/status — 현재 상태 · 모드 · 스케줄러\n"
                "/holdings — 내 보유종목 (당일/장기 구분)\n"
                "/price <종목코드> — 실시간 현재가 조회 (KIS KRX+NXT 통합)\n"
                "/scan [08:00|09:00] — 급등주 TOP 10 + 차트 신호\n"
                "/buy <종목코드> [수량] — 수동 매수\n"
                "/sell <종목코드> [수량] — 수동 매도\n"
                "/monitor — 익절(+5%)/2단계 손절(-3% 분석·-5% 강제) 즉시 점검\n"
                "/prep — 저녁 사전 일봉 캐시 & 내일 관심후보 생성\n"
                "/liquidate — 당일 매수 종목 전량 청산\n"
                "/summary — 오늘 투자 결과 요약 알림\n"
                "/mode dry|live — 모의(DRY_RUN) / 실주문 전환"
            )

        if cmd == "/status":
            st = self.daytrader.status_dict()
            td = st["today"]
            rules = st.get("rules") or {}
            af_pre = rules.get("afternoon_prescan_time")
            af_time = rules.get("afternoon_buy_time")
            af_end = rules.get("afternoon_buy_end_time")
            af_rng = f"{af_time}~{af_end}" if (af_time and af_end) else af_time
            af_pre_str = f" 점심({af_pre}:{'✓' if td.get('afternoon_prescan_done') else '·'})" if af_pre else ""
            af_str = f"{af_pre_str} 오후({af_rng}:{'✓' if td.get('afternoon_buy_done') else '·'})" if af_time else af_pre_str
            m_exit = rules.get("morning_exit_time")
            m_str = f" 오전종료({m_exit}:{'✓' if td.get('morning_closed') else '·'})" if m_exit else ""
            cache_info = td.get("daily_cache") or {}
            cache_str = (
                f"\n- 사전캐시: {cache_info.get('cached_count', 0)}종목 / 관심후보 {cache_info.get('watchlist_count', 0)}종목 ({cache_info.get('prepared_date') or '없음'})"
                if cache_info
                else ""
            )
            addon_cnt = len(td.get("pending_split_addons") or [])
            ai_on = bool(rules.get("ai_advisor_enabled"))
            cont_on = bool(rules.get("continuous_trading_enabled"))
            ai_line = (
                f"\n- AI 하이브리드: ON ({rules.get('ai_advisor_backend')}/{rules.get('ai_advisor_model')})"
                if ai_on
                else ""
            )
            if cont_on:
                progress_line = (
                    f"- 진행: 장중상시({rules.get('continuous_start_time')}~{rules.get('continuous_end_time')}) "
                    f"회전 {td.get('daily_trades_used', 0)}/{rules.get('max_daily_trades', 3)}회 "
                    f"{'[일일손실중단] ' if td.get('daily_loss_halted') else ''}"
                    f"청산({'✓' if td['liquidated'] else '·'}){cache_str}"
                )
            else:
                progress_line = (
                    f"- 진행: 8시({'✓' if td['first_scan_done'] else '·'}) 9시({'✓' if td['second_scan_done'] else '·'}) "
                    f"매수({'✓' if td['morning_buy_done'] else '·'}){m_str}{af_str} 청산({'✓' if td['liquidated'] else '·'}){cache_str}"
                )
            return (
                f"📌 stockbot 상태\n"
                f"- 브로커: {st['broker']}\n"
                f"- 주문모드: {'DRY_RUN (모의)' if st['dry_run'] else 'LIVE (실주문)'}\n"
                f"- 스케줄러: {'실행 중' if st['scheduler_running'] else '중지'}{ai_line}\n"
                f"- 당일매매 종목: {len(td['day_symbols'])}개 (2차 추가매수 대기 {addon_cnt}건) | 장기보유: {td['long_term_count']}개\n"
                f"{progress_line}\n"
                f"- 최근 이벤트: {st['last_event']}"
            )

        if cmd == "/holdings":
            summary = self.daytrader.get_holdings()
            lines = [
                f"💼 보유종목 현황 ({len(summary.holdings)}종목)",
                f"예수금: {summary.cash:,.0f} {summary.currency} | 국내평가: {summary.total_market_value:,.0f}원",
            ]
            if summary.usd_market_value > 0:
                lines.append(f"해외(USD) 평가: ${summary.usd_market_value:,.2f}")
            lines.append("")
            for h in summary.holdings[:20]:
                tag = "[당일]" if h.category == "daytrade" else "[장기]"
                p_str = f"{h.current_price:,.0f}원" if h.currency == "KRW" else f"${h.current_price:,.2f}"
                lines.append(
                    f"{tag} {h.name or h.symbol}({h.symbol}) {h.quantity}주 @ {p_str} ({h.return_pct:+.2f}%)"
                )
            if not summary.holdings:
                lines.append("보유 중인 종목이 없습니다.")
            return "\n".join(lines)

        if cmd in ("/price", "/quote"):
            if not args:
                return "사용법: /price <6자리 종목코드>  (예: /price 005930)"
            q = self.daytrader.get_realtime_quote(args[0])
            if not q.get("price"):
                return f"❌ {args[0]} 실시간 시세를 조회하지 못했습니다."
            chg = q.get("change_pct")
            chg_str = f" ({chg:+.2f}%)" if isinstance(chg, (int, float)) else ""
            vol = q.get("volume")
            vol_str = f" | 거래량 {int(vol):,d}주" if vol else ""
            return (
                f"💹 {q.get('name') or q['symbol']} ({q['symbol']})\n"
                f"- 현재가: {float(q['price']):,.0f}원{chg_str}{vol_str}\n"
                f"- 세션: {q.get('session')} | 소스: {q.get('source')}"
            )

        if cmd == "/scan":
            label = args[0] if args else "manual"
            snap = self.daytrader.run_scan(label=label)
            lines = [f"📊 급등주 TOP {len(snap.stocks)} [{snap.label}]"]
            for idx, s in enumerate(snap.stocks[:10], start=1):
                sigs = ", ".join(s.tech_signals[:2]) if s.tech_signals else ""
                lines.append(
                    f"{idx}. {s.name}({s.symbol}) {s.price:,.0f}원 ({s.change_pct:+.2f}%) {sigs}"
                )
            return "\n".join(lines)

        if cmd == "/buy":
            if not args:
                return "사용법: /buy <종목코드> [수량]  (예: /buy 005930 5)"
            sym = args[0].upper()
            qty = int(args[1]) if len(args) >= 2 and args[1].isdigit() else None
            rec = self.daytrader.buy_symbol(sym, quantity=qty, reason="TELEGRAM_BUY")
            return (
                f"🟢 매수 결과: {rec.name or rec.symbol}({rec.symbol}) "
                f"{rec.quantity}주 @ {rec.price:,.0f}원 [{rec.status.value}]\n사유: {rec.reason}"
            )

        if cmd == "/sell":
            if not args:
                return "사용법: /sell <종목코드> [수량]  (예: /sell 005930)"
            sym = args[0].upper()
            qty = int(args[1]) if len(args) >= 2 and args[1].isdigit() else None
            rec = self.daytrader.sell_symbol(sym, quantity=qty, reason="TELEGRAM_SELL")
            return (
                f"🔵 매도 결과: {rec.name or rec.symbol}({rec.symbol}) "
                f"{rec.quantity}주 @ {rec.price:,.0f}원 [{rec.status.value}]\n사유: {rec.reason}"
            )

        if cmd == "/monitor":
            recs = self.daytrader.monitor_positions()
            if not recs:
                holds = list(getattr(self.daytrader, "_soft_sl_holds", {}).values())
                if holds:
                    lines = ["⚠️ 소프트 손절 보류 중인 종목:"]
                    for h in holds:
                        summary = (h.get("analysis") or {}).get("summary", "")
                        lines.append(
                            f"- {h.get('name') or h.get('symbol')}({h.get('symbol')}) "
                            f"{float(h.get('return_pct', 0.0)):+.2f}% | {summary}"
                        )
                    return "\n".join(lines)
                return "✅ 익절/손절 도달한 당일매매 종목이 없습니다."
            return "\n".join(
                f"- 매도 {r.name or r.symbol}({r.symbol}) {r.quantity}주 [{r.status.value}] {r.reason}"
                for r in recs
            )

        if cmd == "/prep":
            summary = self.daytrader.run_evening_prep(notify=False)
            top = summary.get("top_watchlist") or []
            lines = [
                f"🌙 저녁 사전 분석 완료 ({summary.get('elapsed_seconds', 0)}초)",
                f"- 일봉 캐시: {summary.get('cached_count', 0)}종목 | 관심후보: {summary.get('watchlist_count', 0)}종목",
            ]
            for idx, item in enumerate(top[:5], start=1):
                sigs = ", ".join((item.get("signals") or [])[:2])
                lines.append(
                    f"{idx}. {item.get('name')}({item.get('symbol')}) {float(item.get('close') or 0):,.0f}원 | {sigs}"
                )
            return "\n".join(lines)

        if cmd == "/liquidate":
            recs = self.daytrader.liquidate_day_positions()
            if not recs:
                return "✅ 청산할 당일매매 종목이 없습니다. (장기보유 종목은 보호됨)"
            return f"🧹 당일매매 종목 {len(recs)}건 청산 완료 (장기보유 종목은 보호됨)"

        if cmd == "/summary":
            res = self.daytrader.send_daily_summary(notify=False)
            return str(res.get("text") or "요약 생성 실패")

        if cmd == "/mode":
            if not args or args[0].lower() not in ("dry", "live"):
                return "사용법: /mode dry 또는 /mode live"
            is_dry = args[0].lower() == "dry"
            self.daytrader.config.dry_run = is_dry
            return f"⚙️ 주문 모드 변경됨: {'DRY_RUN (모의)' if is_dry else 'LIVE (실주문)'}"

        return "알 수 없는 명령어입니다. /help 를 입력해 주세요."
