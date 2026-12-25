"""Korean Sector ETF Momentum Swing Trader (R7 Strategy — 8 Regular ETFs).

Strictly trades ONLY a fixed whitelist of 8 high-liquidity non-leveraged KRX
sector ETFs (zero individual stocks, zero 10M KRW leverage base-deposit rule):
  - 449450: PLUS K방산
  - 466920: SOL 조선TOP3플러스
  - 396500: TIGER 반도체TOP10
  - 487240: KODEX AI전력핵심설비
  - 305720: KODEX 2차전지산업
  - 244580: KODEX 바이오
  - 138540: TIGER 현대차그룹+펀더멘털
  - 091170: KODEX 은행

R7 Rules (2-year backtest: +121.7%, 2025 +110.0%, 2026 +5.6%):
  1. Eligible ETFs: live_price >= 20MA AND live_price >= 5MA AND 0 < 5d_mom < 30%.
  2. Focus TOP-1 highest 5-day momentum ETF (all-in cash allocation, 0% ETF tax).
  3. Intraday real-time defense (09:05 ~ 15:20 KST):
       - Trailing stop: -5.0% from highest price since entry -> immediate exit.
       - Fast trend break: live_price < 5MA -> immediate exit.
  4. Rotation: every 3 trading days, if a stronger #1 ETF emerges, rotate cleanly.
  5. Bear protection: when no ETF passes 20MA & 5MA & positive momentum -> hold 100% cash.
"""
from __future__ import annotations

import json
import os
import threading
import time
import urllib.parse
import urllib.request
from dataclasses import asdict, dataclass, field
from datetime import datetime, time as dtime
from typing import Any, Callable, Dict, List, Optional
from zoneinfo import ZoneInfo

from .http_utils import urlopen as _urlopen
from .logger import get_logger
from .models import Order, OrderStatus, OrderType, Position, Side
from .state_utils import atomic_write_json

_KST = ZoneInfo("Asia/Seoul")
_USER_AGENT = "Mozilla/5.0 (compatible; stockbot-kr-etf/1.0)"

DEFAULT_ETF_UNIVERSE: Dict[str, str] = {
    "449450": "PLUS K방산",
    "466920": "SOL 조선TOP3플러스",
    "396500": "TIGER 반도체TOP10",
    "487240": "KODEX AI전력핵심설비",
    "305720": "KODEX 2차전지산업",
    "244580": "KODEX 바이오",
    "138540": "TIGER 현대차그룹+펀더멘털",
    "091170": "KODEX 은행",
}


def fetch_kr_etf_daily_closes_with_dates(
    symbol: str, range_str: str = "3mo", timeout: float = 12.0
) -> List[tuple[str, float]]:
    """Fetch KRX ETF daily (YYYY-MM-DD KST, close) pairs via Yahoo Finance v8 chart API."""
    yahoo_sym = f"{symbol}.KS" if not symbol.endswith((".KS", ".KQ")) else symbol
    url = (
        f"https://query1.finance.yahoo.com/v8/finance/chart/{urllib.parse.quote(yahoo_sym)}"
        f"?range={range_str}&interval=1d"
    )
    req = urllib.request.Request(url, headers={"User-Agent": _USER_AGENT})
    with _urlopen(req, timeout=timeout) as resp:
        payload = json.loads(resp.read().decode("utf-8"))
    res = (payload.get("chart") or {}).get("result") or []
    if not res:
        raise RuntimeError(f"Yahoo daily closes empty for {yahoo_sym}")
    item = res[0]
    timestamps = item.get("timestamp") or []
    closes = ((item.get("indicators") or {}).get("quote") or [{}])[0].get("close") or []
    out: List[tuple[str, float]] = []
    for ts, c in zip(timestamps, closes):
        if c is not None and c > 0:
            day_str = datetime.fromtimestamp(float(ts), tz=_KST).strftime("%Y-%m-%d")
            out.append((day_str, float(c)))
    return out


def fetch_kr_etf_daily_closes(symbol: str, range_str: str = "3mo", timeout: float = 12.0) -> List[float]:
    """Fetch KRX ETF daily closes via Yahoo Finance v8 chart API (<symbol>.KS)."""
    return [c for _, c in fetch_kr_etf_daily_closes_with_dates(symbol, range_str=range_str, timeout=timeout)]


def is_krx_etf_trading_window(now: Optional[datetime] = None) -> bool:
    """Return True during KRX regular trading window (Mon-Fri 09:05 ~ 15:19 KST)."""
    if now is None:
        now_kst = datetime.now(_KST)
    elif now.tzinfo is None:
        now_kst = now.replace(tzinfo=_KST)
    else:
        now_kst = now.astimezone(_KST)
    if now_kst.weekday() >= 5:
        return False
    t = now_kst.time()
    return dtime(9, 5) <= t <= dtime(15, 19)


@dataclass
class KREtfConfig:
    universe: Dict[str, str] = field(default_factory=lambda: dict(DEFAULT_ETF_UNIVERSE))
    momentum_days: int = 5
    fast_ma_days: int = 5
    slow_ma_days: int = 20
    trailing_stop_pct: float = 5.0
    overheat_5d_pct: float = 30.0
    rebalance_trading_days: int = 3
    cash_buffer_ratio: float = 0.992  # leave tiny margin for ETF limit/market fee
    pending_order_timeout_seconds: int = 60
    daily_cache_seconds: int = 1800
    state_path: str = "data/kr_etf_r7_state.json"
    dry_run: bool = False
    telegram_bot_token: str = ""
    telegram_chat_id: str = ""

    @classmethod
    def from_env(cls) -> "KREtfConfig":
        def _bool(key: str, default: bool) -> bool:
            raw = os.getenv(key)
            if raw is None:
                return default
            return raw.strip().lower() in ("1", "true", "yes", "on")

        raw_univ = os.getenv("KR_ETF_UNIVERSE", "").strip()
        universe: Dict[str, str] = {}
        if raw_univ:
            for item in raw_univ.split(","):
                part = item.strip()
                if not part:
                    continue
                if ":" in part:
                    code, name = part.split(":", 1)
                    code = code.strip()
                    name = name.strip() or DEFAULT_ETF_UNIVERSE.get(code, code)
                else:
                    code = part
                    name = DEFAULT_ETF_UNIVERSE.get(code, code)
                if len(code) == 6 and code.isdigit():
                    universe[code] = name
        if not universe:
            universe = dict(DEFAULT_ETF_UNIVERSE)

        return cls(
            universe=universe,
            momentum_days=int(os.getenv("KR_ETF_MOM_DAYS", "5")),
            fast_ma_days=int(os.getenv("KR_ETF_FAST_MA", "5")),
            slow_ma_days=int(os.getenv("KR_ETF_SLOW_MA", "20")),
            trailing_stop_pct=float(os.getenv("KR_ETF_TRAIL_STOP_PCT", "5.0")),
            overheat_5d_pct=float(os.getenv("KR_ETF_OVERHEAT_5D_PCT", "30.0")),
            rebalance_trading_days=int(os.getenv("KR_ETF_REBAL_DAYS", "3")),
            state_path=os.getenv("KR_ETF_STATE_PATH", "data/kr_etf_r7_state.json").strip(),
            dry_run=_bool("KR_ETF_DRY_RUN", False),
            telegram_bot_token=os.getenv("TELEGRAM_BOT_TOKEN", "").strip(),
            telegram_chat_id=os.getenv("TELEGRAM_CHAT_ID", "").strip(),
        )


@dataclass
class ETFScore:
    symbol: str
    name: str
    price: float
    ma5: float
    ma20: float
    mom5d_pct: float
    eligible: bool
    reason: str


class KREtfMomentumTrader:
    """R7 Korean Sector & Leverage ETF Momentum Swing Trader."""

    def __init__(
        self,
        broker: Any,
        config: Optional[KREtfConfig] = None,
        daily_closes_fn: Optional[Callable[[str], List[float]]] = None,
        quote_fn: Optional[Callable[[str], float]] = None,
        now_fn: Optional[Callable[[], datetime]] = None,
    ) -> None:
        self.log = get_logger()
        self.broker = broker
        self.cfg = config or KREtfConfig.from_env()
        self._daily_closes_fn = daily_closes_fn or fetch_kr_etf_daily_closes
        self._quote_fn = quote_fn
        self._now_fn = now_fn or (lambda: datetime.now(_KST))
        self._lock = threading.RLock()

        # Persisted state
        self.active_symbol: Optional[str] = None
        self.peak_price: float = 0.0
        self.entry_date: Optional[str] = None
        self.held_dates: List[str] = []
        self.pending_order: Optional[Dict[str, Any]] = None
        self.stop_cooldown_dates: Dict[str, str] = {}
        self.paused: bool = False
        self.trade_log: List[Dict[str, Any]] = []
        self.last_event: str = "Initialized (KR ETF R7)"
        self.last_tick_at: Optional[str] = None
        self.last_rankings: List[Dict[str, Any]] = []
        self._last_alert_ts: Dict[str, float] = {}

        # Daily closes cache (symbol -> (ts, closes, last_bar_date))
        self._daily_cache: Dict[str, tuple[float, List[float], Optional[str]]] = {}
        self._uses_default_daily = daily_closes_fn is None
        self._load_state()

    # -- Persistence -----------------------------------------------------
    def _load_state(self) -> None:
        if not self.cfg.state_path or not os.path.exists(self.cfg.state_path):
            return
        try:
            with open(self.cfg.state_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            self.active_symbol = data.get("active_symbol")
            self.peak_price = float(data.get("peak_price", 0.0))
            self.entry_date = data.get("entry_date")
            self.held_dates = list(data.get("held_dates", []))
            self.pending_order = data.get("pending_order")
            self.stop_cooldown_dates = dict(data.get("stop_cooldown_dates") or {})
            self.paused = bool(data.get("paused", False))
            self.trade_log = list(data.get("trade_log", []))[-200:]
            self.last_event = str(data.get("last_event", "Restored"))
        except Exception as exc:
            self.log.warning("Failed to load KR ETF state: %s", exc)

    def _save_state(self) -> None:
        if not self.cfg.state_path:
            return
        payload = {
            "active_symbol": self.active_symbol,
            "peak_price": round(self.peak_price, 2),
            "entry_date": self.entry_date,
            "held_dates": self.held_dates[-30:],
            "pending_order": self.pending_order,
            "stop_cooldown_dates": self.stop_cooldown_dates,
            "paused": self.paused,
            "last_event": self.last_event,
            "last_tick_at": self.last_tick_at,
            "trade_log": self.trade_log[-200:],
        }
        atomic_write_json(self.cfg.state_path, payload)

    def set_paused(self, paused: bool) -> bool:
        with self._lock:
            self.paused = bool(paused)
            self._save_state()
            return self.paused

    def get_health(self) -> Dict[str, Any]:
        return {
            "ok": True,
            "dry_run": self.cfg.dry_run,
            "paused": self.paused,
            "active_symbol": self.active_symbol,
            "pending_order": bool(self.pending_order),
            "last_event": self.last_event,
            "last_tick_at": self.last_tick_at,
        }

    def _notify(self, text: str) -> None:
        if not self.cfg.telegram_bot_token or not self.cfg.telegram_chat_id:
            return
        try:
            url = f"https://api.telegram.org/bot{self.cfg.telegram_bot_token}/sendMessage"
            data = urllib.parse.urlencode({"chat_id": self.cfg.telegram_chat_id, "text": text}).encode("utf-8")
            req = urllib.request.Request(url, data=data, method="POST")
            with _urlopen(req, timeout=8):
                pass
        except Exception as exc:
            self.log.warning("KR ETF Telegram notify failed: %s", exc)

    def _notify_error_throttled(self, key: str, text: str, cooldown_sec: int = 900) -> None:
        now_ts = time.time()
        if now_ts - self._last_alert_ts.get(key, 0.0) >= cooldown_sec:
            self._last_alert_ts[key] = now_ts
            self._notify(text)

    # -- Market data & scoring -------------------------------------------
    def _get_live_quote_dict(self, symbol: str) -> Dict[str, Any]:
        if self._quote_fn is not None:
            return {"price": float(self._quote_fn(symbol))}
        if hasattr(self.broker, "get_quote"):
            q = self.broker.get_quote(symbol)
            if isinstance(q, dict) and float(q.get("price", 0.0)) > 0:
                return q
            if hasattr(q, "price") and float(q.price) > 0:
                return {"price": float(q.price)}
        return {}

    def _get_live_price(self, symbol: str) -> float:
        q = self._get_live_quote_dict(symbol)
        px = float(q.get("price", 0.0) or 0.0)
        return px if px > 0 else 0.0

    def _get_daily_closes_and_last_date(
        self, symbol: str, force: bool = False
    ) -> tuple[List[float], Optional[str]]:
        now_ts = time.time()
        cached = self._daily_cache.get(symbol)
        if not force and cached and (now_ts - cached[0]) < self.cfg.daily_cache_seconds:
            return cached[1], cached[2]
        if self._uses_default_daily:
            pairs = fetch_kr_etf_daily_closes_with_dates(symbol)
            closes = [c for _, c in pairs]
            last_dt = pairs[-1][0] if pairs else None
        else:
            closes = self._daily_closes_fn(symbol)
            last_dt = None
        self._daily_cache[symbol] = (now_ts, closes, last_dt)
        return closes, last_dt

    def _get_daily_closes(self, symbol: str, force: bool = False) -> List[float]:
        closes, _ = self._get_daily_closes_and_last_date(symbol, force=force)
        return closes

    def score_universe(self, force_daily: bool = False, today_str: Optional[str] = None) -> List[ETFScore]:
        scores: List[ETFScore] = []
        ref_today = today_str or self._now_fn().astimezone(_KST).strftime("%Y-%m-%d")
        for sym, name in self.cfg.universe.items():
            try:
                hist, last_dt = self._get_daily_closes_and_last_date(sym, force=force_daily)
                live_px = self._get_live_price(sym)
                if live_px <= 0 or len(hist) < self.cfg.slow_ma_days:
                    continue
                # Only replace hist[-1] when it is already today's partial bar (or custom date-less fixture)
                if last_dt is None or last_dt == ref_today:
                    series = list(hist[:-1]) + [live_px]
                else:
                    series = list(hist) + [live_px]
                ma5 = sum(series[-self.cfg.fast_ma_days :]) / self.cfg.fast_ma_days
                ma20 = sum(series[-self.cfg.slow_ma_days :]) / self.cfg.slow_ma_days
                base_idx = -(self.cfg.momentum_days + 1)
                base_px = series[base_idx] if len(series) >= abs(base_idx) else series[0]
                mom5d = ((live_px / base_px) - 1.0) * 100.0 if base_px > 0 else 0.0

                reasons = []
                if live_px < ma20:
                    reasons.append(f"20MA 이탈({live_px:,.0f}<{ma20:,.0f})")
                if live_px < ma5:
                    reasons.append(f"5MA 이탈({live_px:,.0f}<{ma5:,.0f})")
                if mom5d <= 0:
                    reasons.append(f"5일 모멘텀 음수({mom5d:+.1f}%)")
                if mom5d >= self.cfg.overheat_5d_pct:
                    reasons.append(f"단기 과열({mom5d:+.1f}%>={self.cfg.overheat_5d_pct:.0f}%)")

                eligible = len(reasons) == 0
                scores.append(
                    ETFScore(
                        symbol=sym,
                        name=name,
                        price=round(live_px, 2),
                        ma5=round(ma5, 2),
                        ma20=round(ma20, 2),
                        mom5d_pct=round(mom5d, 2),
                        eligible=eligible,
                        reason="적격" if eligible else ", ".join(reasons),
                    )
                )
            except Exception as exc:
                self.log.warning("KR ETF score failed for %s (%s): %s", sym, name, exc)
        scores.sort(key=lambda x: (x.eligible, x.mom5d_pct), reverse=True)
        self.last_rankings = [asdict(s) for s in scores]
        return scores

    def _record_trade(
        self,
        symbol: str,
        side: str,
        qty: int,
        price: float,
        reason: str,
        order_id: str = "",
        pnl: Optional[float] = None,
        return_pct: Optional[float] = None,
    ) -> None:
        name = self.cfg.universe.get(symbol, symbol)
        entry = {
            "timestamp": self._now_fn().astimezone(_KST).isoformat(),
            "symbol": symbol,
            "name": name,
            "side": side,
            "quantity": qty,
            "price": round(price, 2),
            "reason": reason,
            "order_id": order_id,
            "pnl": round(pnl, 0) if pnl is not None else None,
            "return_pct": round(return_pct, 2) if return_pct is not None else None,
        }
        self.trade_log.insert(0, entry)
        self.trade_log = self.trade_log[:200]
        self.last_event = f"[KR ETF R7] {side.upper()} {name}({symbol}) {qty}주 @ {price:,.0f}원 ({reason})"
        self.log.info(self.last_event)
        prefix = "[DRY-RUN] " if self.cfg.dry_run else ""
        pnl_txt = f" | 손익 {pnl:+,.0f}원 ({return_pct:+.2f}%)" if pnl is not None and return_pct is not None else ""
        self._notify(f"{prefix}[국내 ETF R7] {side.upper()} {name}({symbol}) {qty}주 @ {price:,.0f}원{pnl_txt}\n사유: {reason}")

    # -- Core Tick -------------------------------------------------------
    def tick(self) -> Dict[str, Any]:
        with self._lock:
            now = self._now_fn().astimezone(_KST)
            today_str = now.strftime("%Y-%m-%d")
            self.last_tick_at = now.isoformat()

            if self.paused:
                self.last_event = "Paused by user"
                self._save_state()
                return {"action": "paused"}

            if not is_krx_etf_trading_window(now):
                self.last_event = "KRX ETF trading window closed (09:05~15:19 KST)"
                return {"action": "closed"}

            # KRX public holiday check via KIS CTCA0903R (if broker supports it)
            if hasattr(self.broker, "is_market_open_day"):
                try:
                    if self.broker.is_market_open_day(now.strftime("%Y%m%d")) is False:
                        self.last_event = f"KRX holiday ({today_str})"
                        return {"action": "holiday"}
                except Exception as exc:
                    self.log.debug("KR ETF holiday check skipped: %s", exc)

            # Prune expired stop cooldowns from prior days
            self.stop_cooldown_dates = {
                s: d for s, d in self.stop_cooldown_dates.items() if d == today_str
            }

            account = self.broker.get_account()
            positions = self.broker.get_positions()

            # 0) Reconcile pending order before making any new decision
            if self.pending_order is not None:
                pend_res = self._reconcile_pending_order(now, positions, today_str)
                if pend_res is not None:
                    self._save_state()
                    return pend_res

            scores = self.score_universe(today_str=today_str)
            score_map = {s.symbol: s for s in scores}
            eligible = [s for s in scores if s.eligible and self.stop_cooldown_dates.get(s.symbol) != today_str]
            top1 = eligible[0] if eligible else None

            held_etfs = [s for s in self.cfg.universe if s in positions and positions[s].quantity > 0]
            if len(held_etfs) > 1:
                self.log.warning("KR ETF R7 holding multiple whitelisted ETFs: %s", held_etfs)

            # Sync internal state with broker
            if not held_etfs:
                self.active_symbol = None
                self.peak_price = 0.0
                self.entry_date = None
                self.held_dates = []
            else:
                cur_sym = held_etfs[0]
                pos = positions[cur_sym]
                if self.active_symbol != cur_sym:
                    self.active_symbol = cur_sym
                    live_px = self._get_live_price(cur_sym)
                    self.peak_price = max(pos.avg_price, live_px) if live_px > 0 else pos.avg_price
                    self.entry_date = today_str
                    self.held_dates = [today_str]
                elif today_str not in self.held_dates:
                    self.held_dates.append(today_str)

            # 1) Manage held ETF position
            if held_etfs:
                sym = held_etfs[0]
                pos = positions[sym]
                sc = score_map.get(sym)
                px = sc.price if sc else self._get_live_price(sym)
                if px <= 0:
                    self.last_event = f"HOLD {sym}: live quote unavailable, skipping exit evaluation"
                    self._save_state()
                    return {"action": "quote_unavailable", "symbol": sym}
                if px > self.peak_price:
                    self.peak_price = px
                dd_from_peak = ((px / self.peak_price) - 1.0) * 100.0 if self.peak_price > 0 else 0.0
                ret_pct = ((px - pos.avg_price) / pos.avg_price * 100.0) if pos.avg_price > 0 else 0.0

                # 1a. Trailing Stop (-5.0% from peak)
                if dd_from_peak <= -self.cfg.trailing_stop_pct:
                    res = self._execute_sell(
                        sym, pos, px,
                        f"TRAILING_STOP (고점 {self.peak_price:,.0f}원 대비 {dd_from_peak:+.2f}% <= -{self.cfg.trailing_stop_pct:.1f}%)",
                        urgent=True,
                        cooldown_today=today_str,
                    )
                    self._save_state()
                    return res

                # 1b. 5MA trend break
                if sc and px < sc.ma5:
                    res = self._execute_sell(
                        sym, pos, px,
                        f"MA5_BREAK (현재가 {px:,.0f}원 < 5MA {sc.ma5:,.0f}원)",
                        urgent=True,
                        cooldown_today=today_str,
                    )
                    self._save_state()
                    return res

                # 1c. 3-trading-day rotation to stronger TOP-1 ETF (only when held ETF score is valid)
                if len(self.held_dates) >= self.cfg.rebalance_trading_days and top1 and top1.symbol != sym and sc is not None:
                    if top1.mom5d_pct > sc.mom5d_pct + 1.0:
                        res = self._execute_sell(
                            sym, pos, px,
                            f"ROTATE_OUT ({len(self.held_dates)}거래일 보유 -> 새 1등 {top1.name} +{top1.mom5d_pct:.1f}% vs 현재 +{sc.mom5d_pct:.1f}%)",
                        )
                        self._save_state()
                        return res

                name = self.cfg.universe.get(sym, sym)
                self.last_event = (
                    f"HOLD {name}({sym}) {int(pos.quantity)}주 @ {px:,.0f}원 "
                    f"(평단 {pos.avg_price:,.0f}원, {ret_pct:+.2f}%, 고점대비 {dd_from_peak:+.2f}%, {len(self.held_dates)}일차)"
                )
                self._save_state()
                return {
                    "action": "hold",
                    "symbol": sym,
                    "name": name,
                    "price": px,
                    "return_pct": round(ret_pct, 2),
                    "dd_from_peak_pct": round(dd_from_peak, 2),
                    "held_days": len(self.held_dates),
                }

            # 2) Flat -> Enter TOP-1 eligible ETF (strictly from whitelist!)
            if top1 is None:
                self.last_event = "적격 ETF 없음 (전 종목 20MA/5MA 이탈·과열·당일손절 쿨다운) -> 100% 현금 관망"
                self._save_state()
                return {"action": "cash_wait", "eligible_count": 0}

            res = self._execute_buy(
                top1.symbol,
                account.cash,
                top1.price,
                f"TOP1 진입 | 5일 모멘텀 {top1.mom5d_pct:+.2f}% (5MA {top1.ma5:,.0f} / 20MA {top1.ma20:,.0f})",
                today_str,
            )
            self._save_state()
            return res

    def _reconcile_pending_order(
        self, now: datetime, positions: Dict[str, Position], today_str: str
    ) -> Optional[Dict[str, Any]]:
        po = self.pending_order
        if not po:
            return None
        sym = str(po.get("symbol") or "")
        side = str(po.get("side") or "")
        order_id = str(po.get("order_id") or "")
        ordered_qty = int(po.get("quantity", 0))
        prev_qty = int(po.get("prev_qty", 0))
        cur_qty = int(positions[sym].quantity) if sym in positions else 0

        if side == "buy" and ordered_qty > 0 and cur_qty >= prev_qty + ordered_qty:
            fill_px = positions[sym].avg_price if (sym in positions and positions[sym].avg_price > 0) else float(po.get("price", 0.0))
            self.active_symbol = sym
            self.peak_price = max(fill_px, self._get_live_price(sym))
            self.entry_date = today_str
            self.held_dates = [today_str]
            self.pending_order = None
            self.last_event = f"Pending BUY filled: {sym} ({cur_qty}주)"
            return None
        if side == "sell" and cur_qty <= max(0, prev_qty - ordered_qty):
            if cur_qty <= 0:
                self.active_symbol = None
                self.peak_price = 0.0
                self.entry_date = None
                self.held_dates = []
            if po.get("cooldown_today"):
                self.stop_cooldown_dates[sym] = str(po["cooldown_today"])
            self.pending_order = None
            self.last_event = f"Pending SELL filled: {sym}"
            return None

        elapsed = 0.0
        try:
            placed = datetime.fromisoformat(str(po.get("placed_at")))
            if now.tzinfo is not None and placed.tzinfo is None:
                placed = placed.replace(tzinfo=now.tzinfo)
            elapsed = (now - placed).total_seconds()
        except Exception:
            elapsed = float(self.cfg.pending_order_timeout_seconds)

        if elapsed >= self.cfg.pending_order_timeout_seconds:
            if order_id and hasattr(self.broker, "cancel_order"):
                try:
                    self.broker.cancel_order(order_id)
                except Exception as exc:
                    self.log.warning("KR ETF pending cancel failed (%s): %s", order_id, exc)
                    if hasattr(self.broker, "get_open_orders"):
                        try:
                            still = any(str(o.get("order_id") or "") == order_id for o in self.broker.get_open_orders())
                            if still:
                                self.last_event = f"Cancel failed for {side.upper()} {sym} #{order_id} (lock kept)"
                                return {"action": "pending_cancel_failed", "symbol": sym, "order_id": order_id}
                        except Exception:
                            return {"action": "pending_cancel_failed", "symbol": sym, "order_id": order_id}
            # Reconcile partial buy if any shares filled before cancel
            if side == "buy" and cur_qty > prev_qty:
                self.active_symbol = sym
                self.peak_price = max(positions[sym].avg_price, self._get_live_price(sym))
                self.entry_date = today_str
                self.held_dates = [today_str]
            self.pending_order = None
            self._record_trade(
                sym, f"cancel_{side}", max(1, ordered_qty), float(po.get("price", 0.0)),
                f"UNFILLED_TIMEOUT ({int(elapsed)}s >= {self.cfg.pending_order_timeout_seconds}s 자동취소)",
                order_id,
            )
            return {"action": "pending_cancelled", "symbol": sym, "order_id": order_id}

        self.last_event = f"Waiting pending {side.upper()} {sym} #{order_id} ({int(elapsed)}s/{self.cfg.pending_order_timeout_seconds}s)"
        return {"action": "pending_wait", "symbol": sym, "order_id": order_id}

    @staticmethod
    def _etf_tick_round(price: float, upper_limit: float = 0.0, lower_limit: float = 0.0) -> float:
        tick = 1.0 if price < 2000.0 else 5.0
        px = max(tick, round(price / tick) * tick)
        if upper_limit > 0:
            px = min(px, (int(upper_limit) // int(tick)) * tick)
        if lower_limit > 0:
            px = max(px, lower_limit)
        return float(px)

    def _execute_buy(self, symbol: str, cash: float, price: float, reason: str, today_str: str) -> Dict[str, Any]:
        # Hard compliance guard: NEVER buy anything outside the 8-ETF whitelist
        if symbol not in self.cfg.universe:
            self.last_event = f"BLOCKED non-ETF symbol {symbol}"
            return {"action": "blocked_non_etf", "symbol": symbol}

        q = self._get_live_quote_dict(symbol)
        limit_px = self._etf_tick_round(
            price * 1.003,
            upper_limit=float(q.get("upper_limit", 0.0) or 0.0),
            lower_limit=float(q.get("lower_limit", 0.0) or 0.0),
        )
        usable_cash = cash * self.cfg.cash_buffer_ratio
        qty = int(usable_cash // limit_px) if limit_px > 0 else 0
        if not self.cfg.dry_run and hasattr(self.broker, "get_buyable_info"):
            try:
                info = self.broker.get_buyable_info(symbol, price=limit_px, order_type=OrderType.LIMIT)
                if isinstance(info, dict):
                    b_qty = info.get("nrcvb_buy_qty")
                    if b_qty is not None:
                        qty = min(qty, int(b_qty)) if qty > 0 else int(b_qty)
            except Exception as exc:
                self.log.debug("KR ETF get_buyable_info fallback: %s", exc)
        if qty <= 0:
            self.last_event = f"Skip BUY {symbol}: insufficient cash ({cash:,.0f}원 < {limit_px:,.0f}원)"
            return {"action": "insufficient_cash", "symbol": symbol, "cash": cash, "price": price}

        if self.cfg.dry_run:
            self.active_symbol = symbol
            self.peak_price = price
            self.entry_date = today_str
            self.held_dates = [today_str]
            self._record_trade(symbol, "buy", qty, price, f"[DRY-RUN] {reason}", "DRY-BUY")
            return {"action": "buy", "symbol": symbol, "quantity": qty, "price": price, "dry_run": True}

        prev_pos = self.broker.get_positions().get(symbol)
        prev_qty = int(prev_pos.quantity) if prev_pos else 0
        order = Order(symbol=symbol, side=Side.BUY, quantity=qty, order_type=OrderType.LIMIT, limit_price=limit_px)
        result = self.broker.place_order(order)
        if result.status == OrderStatus.FILLED:
            fill_px = result.filled_price or price
            self.active_symbol = symbol
            self.peak_price = fill_px
            self.entry_date = today_str
            self.held_dates = [today_str]
            self._record_trade(symbol, "buy", result.quantity, fill_px, reason, result.order_id or "")
            return {"action": "buy", "symbol": symbol, "quantity": result.quantity, "price": fill_px, "order_id": result.order_id}
        if result.status == OrderStatus.PENDING:
            fill_px = result.filled_price or limit_px
            self.pending_order = {
                "order_id": result.order_id or "",
                "symbol": symbol,
                "side": "buy",
                "quantity": int(result.quantity),
                "prev_qty": prev_qty,
                "price": fill_px,
                "placed_at": self._now_fn().astimezone(_KST).isoformat(),
            }
            self._record_trade(symbol, "buy", result.quantity, fill_px, f"[PENDING] {reason}", result.order_id or "")
            return {"action": "buy_pending", "symbol": symbol, "quantity": result.quantity, "price": fill_px, "order_id": result.order_id}
        self.last_event = f"BUY {symbol} rejected: {result.error}"
        return {"action": "rejected", "symbol": symbol, "error": result.error}

    def _execute_sell(
        self,
        symbol: str,
        pos: Position,
        price: float,
        reason: str,
        urgent: bool = False,
        cooldown_today: Optional[str] = None,
    ) -> Dict[str, Any]:
        qty = int(pos.quantity)
        pnl = (price - pos.avg_price) * qty
        ret_pct = ((price - pos.avg_price) / pos.avg_price * 100.0) if pos.avg_price > 0 else 0.0

        if self.cfg.dry_run:
            self.active_symbol = None
            self.peak_price = 0.0
            self.entry_date = None
            self.held_dates = []
            if cooldown_today:
                self.stop_cooldown_dates[symbol] = cooldown_today
            self._record_trade(symbol, "sell", qty, price, f"[DRY-RUN] {reason}", "DRY-SELL", pnl=pnl, return_pct=ret_pct)
            return {"action": "sell", "symbol": symbol, "quantity": qty, "price": price, "pnl": round(pnl, 0), "dry_run": True}

        q = self._get_live_quote_dict(symbol)
        slip = 0.992 if urgent else 0.997
        limit_px = self._etf_tick_round(
            price * slip,
            upper_limit=float(q.get("upper_limit", 0.0) or 0.0),
            lower_limit=float(q.get("lower_limit", 0.0) or 0.0),
        )
        order = Order(symbol=symbol, side=Side.SELL, quantity=qty, order_type=OrderType.LIMIT, limit_price=limit_px)
        result = self.broker.place_order(order)
        if result.status == OrderStatus.FILLED:
            fill_px = result.filled_price or price
            pnl = (fill_px - pos.avg_price) * qty
            ret_pct = ((fill_px - pos.avg_price) / pos.avg_price * 100.0) if pos.avg_price > 0 else 0.0
            self.active_symbol = None
            self.peak_price = 0.0
            self.entry_date = None
            self.held_dates = []
            if cooldown_today:
                self.stop_cooldown_dates[symbol] = cooldown_today
            self._record_trade(symbol, "sell", qty, fill_px, reason, result.order_id or "", pnl=pnl, return_pct=ret_pct)
            return {"action": "sell", "symbol": symbol, "quantity": qty, "price": fill_px, "pnl": round(pnl, 0), "return_pct": round(ret_pct, 2), "order_id": result.order_id}
        if result.status == OrderStatus.PENDING:
            fill_px = result.filled_price or limit_px
            self.pending_order = {
                "order_id": result.order_id or "",
                "symbol": symbol,
                "side": "sell",
                "quantity": qty,
                "prev_qty": int(pos.quantity),
                "price": fill_px,
                "cooldown_today": cooldown_today,
                "placed_at": self._now_fn().astimezone(_KST).isoformat(),
            }
            self._record_trade(symbol, "sell", qty, fill_px, f"[PENDING] {reason}", result.order_id or "")
            return {"action": "sell_pending", "symbol": symbol, "quantity": qty, "price": fill_px, "order_id": result.order_id}
        self.last_event = f"SELL {symbol} rejected: {result.error}"
        return {"action": "rejected", "symbol": symbol, "error": result.error}

    def manual_flatten(self) -> Dict[str, Any]:
        with self._lock:
            if self.pending_order is not None:
                oid = str(self.pending_order.get("order_id") or "")
                if oid and hasattr(self.broker, "cancel_order"):
                    try:
                        self.broker.cancel_order(oid)
                    except Exception as exc:
                        self.log.warning("KR ETF manual_flatten cancel failed (%s): %s", oid, exc)
                self.pending_order = None
            positions = self.broker.get_positions()
            results = []
            for sym in self.cfg.universe:
                pos = positions.get(sym)
                if pos and pos.quantity > 0:
                    px = self._get_live_price(sym) or pos.avg_price
                    results.append(self._execute_sell(sym, pos, px, "MANUAL_FLATTEN", urgent=True))
            self._save_state()
            return {"flattened": results}

    def get_status(self) -> Dict[str, Any]:
        with self._lock:
            now = self._now_fn().astimezone(_KST)
            account = self.broker.get_account()
            positions = self.broker.get_positions()
            pos_list = []
            for sym, pos in positions.items():
                px = self._get_live_price(sym) if sym in self.cfg.universe else pos.avg_price
                ret_pct = ((px - pos.avg_price) / pos.avg_price * 100.0) if pos.avg_price > 0 else 0.0
                pos_list.append({
                    "symbol": sym,
                    "name": self.cfg.universe.get(sym, sym),
                    "is_whitelisted_etf": sym in self.cfg.universe,
                    "quantity": pos.quantity,
                    "avg_price": round(pos.avg_price, 2),
                    "current_price": round(px, 2),
                    "market_value": round(pos.quantity * px, 0),
                    "unrealized_pnl": round((px - pos.avg_price) * pos.quantity, 0),
                    "return_pct": round(ret_pct, 2),
                    "peak_price": self.peak_price if sym == self.active_symbol else 0.0,
                    "held_days": len(self.held_dates) if sym == self.active_symbol else 0,
                })
            return {
                "strategy": "KR ETF R7 Momentum Swing (8 Regular ETFs Only)",
                "dry_run": self.cfg.dry_run,
                "paused": self.paused,
                "trading_window_open": is_krx_etf_trading_window(now),
                "now_kst": now.isoformat(),
                "cash_krw": round(account.cash, 0),
                "equity_krw": round(account.equity, 0),
                "positions": pos_list,
                "rankings": self.last_rankings,
                "last_event": self.last_event,
                "last_tick_at": self.last_tick_at,
                "rules": {
                    "whitelist_count": len(self.cfg.universe),
                    "momentum_days": self.cfg.momentum_days,
                    "fast_ma_days": self.cfg.fast_ma_days,
                    "slow_ma_days": self.cfg.slow_ma_days,
                    "trailing_stop_pct": self.cfg.trailing_stop_pct,
                    "overheat_5d_pct": self.cfg.overheat_5d_pct,
                    "rebalance_trading_days": self.cfg.rebalance_trading_days,
                },
                "trade_log": self.trade_log[:30],
            }
