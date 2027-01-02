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
import math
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


def is_krx_new_year_opening_day(now_kst: datetime) -> bool:
    """Return True on the first KRX weekday after Jan 1 (연초 개장식 10:00 KST 지연 개장일)."""
    if now_kst.month != 1 or now_kst.weekday() >= 5:
        return False
    return now_kst.day == 2 or (now_kst.day in (3, 4) and now_kst.weekday() == 0)


def is_krx_etf_trading_window(now: Optional[datetime] = None) -> bool:
    """Return True during KRX regular trading window (Mon-Fri 09:05 ~ 15:19 KST; 10:05 on New Year opening day)."""
    if now is None:
        now_kst = datetime.now(_KST)
    elif now.tzinfo is None:
        now_kst = now.replace(tzinfo=_KST)
    else:
        now_kst = now.astimezone(_KST)
    if now_kst.weekday() >= 5:
        return False
    t = now_kst.time()
    open_t = dtime(10, 5) if is_krx_new_year_opening_day(now_kst) else dtime(9, 5)
    return open_t <= t <= dtime(15, 19)


DEFAULT_SAFE_SYMBOL = "423160"
DEFAULT_SAFE_NAME = "KODEX KOFR금리액티브(합성)"


@dataclass
class KREtfConfig:
    universe: Dict[str, str] = field(default_factory=lambda: dict(DEFAULT_ETF_UNIVERSE))
    strategy_mode: str = "r8"  # "r8" (1m+3m vol-adj momentum, 50MA, 10d, KOFR safe) or legacy "r7"
    safe_symbol: str = DEFAULT_SAFE_SYMBOL
    safe_name: str = DEFAULT_SAFE_NAME
    r8_ma_days: int = 50
    r8_rebalance_days: int = 10
    r8_overheat_21d_pct: float = 35.0
    r8_hard_sl_pct: float = 8.0
    r8_trailing_stop_pct: float = 10.0
    r8_ma_close_based: bool = False
    r8_ma_exit_buf_pct: float = 0.0
    r8_ma_entry_buf_pct: float = 0.0
    quant_play_enabled: bool = False
    quant_er_weight: float = 0.20
    quant_hysteresis_ratio: float = 1.15
    quant_overheat_21d_pct: float = 45.0
    quant_vol_scaled_stops: bool = True
    quant_beat_safe_hurdle: bool = True
    momentum_days: int = 5
    fast_ma_days: int = 5
    slow_ma_days: int = 20
    ma5_break_buffer_pct: float = 0.5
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

        raw_mode = os.getenv("KR_ETF_STRATEGY_MODE", "r8").strip().lower()
        strategy_mode = raw_mode if raw_mode in ("r8", "r7") else "r8"
        safe_sym = os.getenv("KR_ETF_SAFE_SYMBOL", DEFAULT_SAFE_SYMBOL).strip()
        safe_name = os.getenv("KR_ETF_SAFE_NAME", DEFAULT_SAFE_NAME).strip() or DEFAULT_SAFE_NAME

        return cls(
            universe=universe,
            strategy_mode=strategy_mode,
            safe_symbol=safe_sym,
            safe_name=safe_name,
            r8_ma_days=int(os.getenv("KR_ETF_R8_MA_DAYS", "50")),
            r8_rebalance_days=int(os.getenv("KR_ETF_R8_REBAL_DAYS", "10")),
            r8_overheat_21d_pct=float(os.getenv("KR_ETF_R8_OVERHEAT_21D_PCT", "35.0")),
            r8_hard_sl_pct=float(os.getenv("KR_ETF_R8_HARD_SL_PCT", "8.0")),
            r8_trailing_stop_pct=float(os.getenv("KR_ETF_R8_TRAILING_STOP_PCT", "10.0")),
            r8_ma_close_based=_bool("KR_ETF_R8_MA_CLOSE_BASED", False),
            r8_ma_exit_buf_pct=float(os.getenv("KR_ETF_R8_MA_EXIT_BUF_PCT", "0.0") or "0.0"),
            r8_ma_entry_buf_pct=float(os.getenv("KR_ETF_R8_MA_ENTRY_BUF_PCT", "0.0") or "0.0"),
            quant_play_enabled=_bool("KR_ETF_QUANT_PLAY_ENABLED", False),
            quant_er_weight=float(os.getenv("KR_ETF_QUANT_ER_WEIGHT", "0.20") or "0.20"),
            quant_hysteresis_ratio=float(os.getenv("KR_ETF_QUANT_HYSTERESIS_RATIO", "1.15") or "1.15"),
            quant_overheat_21d_pct=float(os.getenv("KR_ETF_QUANT_OVERHEAT_21D_PCT", "45.0") or "45.0"),
            quant_vol_scaled_stops=_bool("KR_ETF_QUANT_VOL_SCALED_STOPS", True),
            quant_beat_safe_hurdle=_bool("KR_ETF_QUANT_BEAT_SAFE_HURDLE", True),
            momentum_days=int(os.getenv("KR_ETF_MOM_DAYS", "5")),
            fast_ma_days=int(os.getenv("KR_ETF_FAST_MA", "5")),
            slow_ma_days=int(os.getenv("KR_ETF_SLOW_MA", "20")),
            ma5_break_buffer_pct=float(os.getenv("KR_ETF_MA5_BREAK_BUFFER_PCT", "0.5")),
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
        self.r8_close_peak: float = 0.0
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
            self.r8_close_peak = float(data.get("r8_close_peak", self.peak_price) or 0.0)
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
            "r8_close_peak": round(self.r8_close_peak, 2),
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

    def _symbol_name(self, symbol: str) -> str:
        if symbol in self.cfg.universe:
            return self.cfg.universe[symbol]
        if self.cfg.safe_symbol and symbol == self.cfg.safe_symbol:
            return self.cfg.safe_name or symbol
        return symbol

    def _allowed_symbols(self) -> Dict[str, str]:
        allowed = dict(self.cfg.universe)
        if self.cfg.strategy_mode == "r8" and self.cfg.safe_symbol:
            allowed[self.cfg.safe_symbol] = self.cfg.safe_name or self.cfg.safe_symbol
        # Keep active_symbol managed across quarterly universe swaps so held ETFs are never orphaned
        if self.active_symbol and self.active_symbol not in allowed:
            allowed[self.active_symbol] = self._symbol_name(self.active_symbol)
        return allowed

    def _get_daily_closes_and_last_date(
        self, symbol: str, force: bool = False
    ) -> tuple[List[float], Optional[str]]:
        now_ts = time.time()
        cached = self._daily_cache.get(symbol)
        if not force and cached and (now_ts - cached[0]) < self.cfg.daily_cache_seconds:
            return cached[1], cached[2]
        if self._uses_default_daily:
            if self.cfg.quant_play_enabled:
                range_str = "1y"
            else:
                range_str = "6mo" if self.cfg.strategy_mode == "r8" else "3mo"
            pairs = fetch_kr_etf_daily_closes_with_dates(symbol, range_str=range_str)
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

    def _r8_vol_stop_multiplier(self, vol20_pct: float) -> float:
        if not (self.cfg.quant_play_enabled and self.cfg.quant_vol_scaled_stops):
            return 1.0
        v = (vol20_pct / 100.0) if vol20_pct > 0 else 0.22
        return max(1.0, min(1.8, v / 0.22))

    def _compute_safe_hurdle_pct(self, force_daily: bool, ref_today: str) -> float:
        if not (self.cfg.quant_play_enabled and self.cfg.quant_beat_safe_hurdle and self.cfg.safe_symbol):
            return 0.0
        try:
            shist, slast = self._get_daily_closes_and_last_date(self.cfg.safe_symbol, force=force_daily)
            spx = self._get_live_price(self.cfg.safe_symbol)
            if spx <= 0 and shist:
                spx = float(shist[-1])
            if spx <= 0 or not shist:
                return 0.0
            sser = (list(shist[:-1]) + [spx]) if (slast is None or slast == ref_today) else (list(shist) + [spx])
            if len(sser) < 64:
                return 0.0
            sr21 = ((spx / sser[-22]) - 1.0) * 100.0
            sr63 = ((spx / sser[-64]) - 1.0) * 100.0
            if len(sser) >= 127:
                sr126 = ((spx / sser[-127]) - 1.0) * 100.0
                return max(0.0, 0.45 * sr21 + 0.35 * sr63 + 0.20 * sr126)
            return max(0.0, 0.50 * sr21 + 0.50 * sr63)
        except Exception:
            return 0.0

    def score_universe_r8(self, force_daily: bool = False, today_str: Optional[str] = None) -> List[Dict[str, Any]]:
        """Score KR 8 sector ETFs using R8 / V2.1 Smart R8+ vol-adjusted multi-factor momentum & 50MA filter."""
        rankings: List[Dict[str, Any]] = []
        ref_today = today_str or self._now_fn().astimezone(_KST).strftime("%Y-%m-%d")
        ma_n = max(10, int(self.cfg.r8_ma_days))
        quant_on = bool(self.cfg.quant_play_enabled)
        eff_overheat = self.cfg.quant_overheat_21d_pct if quant_on else self.cfg.r8_overheat_21d_pct
        safe_hurdle = self._compute_safe_hurdle_pct(force_daily=force_daily, ref_today=ref_today)
        for sym, name in self.cfg.universe.items():
            try:
                hist, last_dt = self._get_daily_closes_and_last_date(sym, force=force_daily)
                live_px = self._get_live_price(sym)
                if live_px <= 0:
                    continue
                if last_dt is None or last_dt == ref_today:
                    completed = list(hist[:-1]) if (last_dt == ref_today and len(hist) >= 2) else list(hist)
                    series = list(hist[:-1]) + [live_px]
                else:
                    completed = list(hist)
                    series = list(hist) + [live_px]
                if len(series) < max(ma_n, 64):
                    continue
                ma_val = sum(series[-ma_n:]) / ma_n
                completed_close = float(completed[-1]) if completed else live_px
                completed_ma = (sum(completed[-ma_n:]) / ma_n) if len(completed) >= ma_n else ma_val
                r21 = ((live_px / series[-22]) - 1.0) * 100.0
                r63 = ((live_px / series[-64]) - 1.0) * 100.0
                r126: Optional[float] = None
                if quant_on and len(series) >= 127:
                    r126 = ((live_px / series[-127]) - 1.0) * 100.0
                    blend_mom = 0.45 * r21 + 0.35 * r63 + 0.20 * r126
                else:
                    blend_mom = 0.5 * r21 + 0.5 * r63
                drets = [(series[j] / series[j - 1]) - 1.0 for j in range(len(series) - 20, len(series))]
                mean_r = sum(drets) / len(drets)
                var_r = sum((x - mean_r) ** 2 for x in drets) / max(1, len(drets) - 1)
                vol20 = max(0.08, math.sqrt(var_r) * math.sqrt(252.0))
                score = (blend_mom / 100.0) / vol20

                er20 = 0.5
                if quant_on and len(series) >= 21:
                    net_chg = abs(series[-1] - series[-21])
                    path_chg = sum(abs(series[j] - series[j - 1]) for j in range(len(series) - 20, len(series)))
                    er20 = (net_chg / path_chg) if path_chg > 1e-12 else 0.0
                    if blend_mom > 0 and self.cfg.quant_er_weight > 0:
                        w = max(0.0, min(0.5, float(self.cfg.quant_er_weight)))
                        score *= (1.0 - w) + w * (2.0 * er20)

                ma_floor = (
                    ma_val * (1.0 - max(0.0, float(self.cfg.r8_ma_exit_buf_pct)) / 100.0)
                    if sym == self.active_symbol
                    else ma_val * (1.0 + max(0.0, float(self.cfg.r8_ma_entry_buf_pct)) / 100.0)
                )
                reasons: List[str] = []
                if live_px < ma_floor:
                    reasons.append(f"{ma_n}MA 이탈({live_px:,.0f}<{ma_floor:,.0f})")
                if blend_mom <= safe_hurdle:
                    if safe_hurdle > 0:
                        reasons.append(f"KOFR허들 미달({blend_mom:+.1f}%<={safe_hurdle:+.1f}%)")
                    else:
                        reasons.append(f"복합모멘텀 음수({blend_mom:+.1f}%)")
                if eff_overheat > 0 and r21 >= eff_overheat:
                    reasons.append(f"단기과열(21d {r21:+.1f}%>={eff_overheat:.0f}%)")
                eligible = len(reasons) == 0
                rankings.append({
                    "symbol": sym,
                    "name": name,
                    "price": round(live_px, 2),
                    "completed_close": round(completed_close, 2),
                    "ma50": round(ma_val, 2),
                    "completed_ma50": round(completed_ma, 2),
                    "ret21_pct": round(r21, 2),
                    "ret63_pct": round(r63, 2),
                    "ret126_pct": round(r126, 2) if r126 is not None else None,
                    "blend_mom_pct": round(blend_mom, 2),
                    "safe_hurdle_pct": round(safe_hurdle, 2),
                    "er20": round(er20, 3),
                    "vol20_pct": round(vol20 * 100.0, 1),
                    "score": round(score, 4),
                    "eligible": eligible,
                    "reason": "적격" if eligible else ", ".join(reasons),
                })
            except Exception as exc:
                self.log.warning("KR ETF R8 score failed for %s (%s): %s", sym, name, exc)
        rankings.sort(key=lambda x: (x["eligible"], x["score"]), reverse=True)
        self.last_rankings = rankings
        return rankings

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
        name = self._symbol_name(symbol)
        tag = "KR ETF R8" if self.cfg.strategy_mode == "r8" else "KR ETF R7"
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
        self.last_event = f"[{tag}] {side.upper()} {name}({symbol}) {qty}주 @ {price:,.0f}원 ({reason})"
        self.log.info(self.last_event)
        prefix = "[DRY-RUN] " if self.cfg.dry_run else ""
        pnl_txt = f" | 손익 {pnl:+,.0f}원 ({return_pct:+.2f}%)" if pnl is not None and return_pct is not None else ""
        kr_tag = "국내 ETF R8" if self.cfg.strategy_mode == "r8" else "국내 ETF R7"
        self._notify(f"{prefix}[{kr_tag}] {side.upper()} {name}({symbol}) {qty}주 @ {price:,.0f}원{pnl_txt}\n사유: {reason}")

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
                # Pending order just filled -> refresh account & positions snapshot for remainder of tick
                account = self.broker.get_account()
                positions = self.broker.get_positions()

            allowed = self._allowed_symbols()
            held_etfs = [s for s in allowed if s in positions and positions[s].quantity > 0]
            if len(held_etfs) > 1:
                self.log.warning("KR ETF holding multiple whitelisted ETFs: %s", held_etfs)

            # Sync internal state with broker
            if not held_etfs:
                self.active_symbol = None
                self.peak_price = 0.0
                self.r8_close_peak = 0.0
                self.entry_date = None
                self.held_dates = []
            else:
                cur_sym = held_etfs[0]
                pos = positions[cur_sym]
                if self.active_symbol != cur_sym:
                    self.active_symbol = cur_sym
                    live_px = self._get_live_price(cur_sym)
                    self.peak_price = max(pos.avg_price, live_px) if live_px > 0 else pos.avg_price
                    self.r8_close_peak = self.peak_price
                    self.entry_date = today_str
                    self.held_dates = [today_str]
                elif today_str not in self.held_dates:
                    self.held_dates.append(today_str)

            # R8 strategy mode (default)
            if self.cfg.strategy_mode == "r8":
                return self._tick_r8(today_str, account, positions, held_etfs)

            scores = self.score_universe(today_str=today_str)
            score_map = {s.symbol: s for s in scores}
            eligible = [s for s in scores if s.eligible and self.stop_cooldown_dates.get(s.symbol) != today_str]
            top1 = eligible[0] if eligible else None

            # 1) Manage held ETF position
            if held_etfs:
                sym = held_etfs[0]
                pos = positions[sym]
                if sym not in self.cfg.universe:
                    px_out = self._get_live_price(sym) or pos.avg_price
                    next_dest = top1.name if top1 is not None else "현금"
                    res = self._execute_sell(
                        sym, pos, px_out,
                        f"UNIVERSE_SWAP_OUT ({sym} 유니버스 제외 -> {next_dest} 교체 청산)",
                        urgent=False,
                    )
                    self._save_state()
                    return res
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

                # 1b. 5MA trend break (with anti-whipsaw buffer & normal slippage)
                ma5_buf = max(0.0, float(self.cfg.ma5_break_buffer_pct))
                ma5_exit_px = sc.ma5 * (1.0 - ma5_buf / 100.0) if sc else 0.0
                if sc and px < ma5_exit_px:
                    res = self._execute_sell(
                        sym, pos, px,
                        f"MA5_BREAK (현재가 {px:,.0f}원 < 5MA-{ma5_buf:.1f}% {ma5_exit_px:,.0f}원, 5MA {sc.ma5:,.0f}원)",
                        urgent=False,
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

    def _tick_r8(
        self,
        today_str: str,
        account: Any,
        positions: Dict[str, Position],
        held_etfs: List[str],
    ) -> Dict[str, Any]:
        rankings = self.score_universe_r8(today_str=today_str)
        rank_map = {r["symbol"]: r for r in rankings}
        eligible = [
            r for r in rankings
            if r["eligible"] and self.stop_cooldown_dates.get(r["symbol"]) != today_str
        ]
        top1 = eligible[0] if eligible else None
        safe_sym = self.cfg.safe_symbol

        # 1) Manage held ETF position
        if held_etfs:
            sym = held_etfs[0]
            pos = positions[sym]
            is_safe = bool(safe_sym and sym == safe_sym)

            if is_safe:
                if top1 is not None:
                    px = self._get_live_price(sym) or pos.avg_price
                    res = self._execute_sell(
                        sym, pos, px,
                        f"R8_RISK_ON ({self._symbol_name(sym)} -> {top1['name']} score={top1['score']:.2f}, 1m={top1['ret21_pct']:+.1f}%/3m={top1['ret63_pct']:+.1f}%)",
                        urgent=False,
                    )
                    self._save_state()
                    return res
                px = self._get_live_price(sym) or pos.avg_price
                self.last_event = f"HOLD SAFE {self._symbol_name(sym)}({sym}) {int(pos.quantity)}주 @ {px:,.0f}원 (적격 공격 ETF 없음 -> 안전자산 대기)"
                self._save_state()
                return {"action": "hold_safe", "symbol": sym, "price": px}

            if sym not in self.cfg.universe:
                px_out = self._get_live_price(sym) or pos.avg_price
                next_dest = top1["name"] if top1 is not None else (self._symbol_name(safe_sym) if safe_sym else "현금")
                res = self._execute_sell(
                    sym, pos, px_out,
                    f"R8_UNIVERSE_SWAP_OUT ({sym} 유니버스 제외 -> {next_dest} 교체 청산)",
                    urgent=False,
                )
                self._save_state()
                return res

            sc = rank_map.get(sym)
            px = float(sc["price"]) if sc else self._get_live_price(sym)
            if px <= 0:
                self.last_event = f"HOLD {sym}: live quote unavailable, skipping exit evaluation"
                self._save_state()
                return {"action": "quote_unavailable", "symbol": sym}
            if px > self.peak_price:
                self.peak_price = px
            dd_from_peak = ((px / self.peak_price) - 1.0) * 100.0 if self.peak_price > 0 else 0.0
            ret_pct = ((px - pos.avg_price) / pos.avg_price * 100.0) if pos.avg_price > 0 else 0.0
            v_mult = self._r8_vol_stop_multiplier(float(sc.get("vol20_pct", 0.0)) if sc else 0.0)
            eff_hard_sl = self.cfg.r8_hard_sl_pct * v_mult
            eff_trail_sl = self.cfg.r8_trailing_stop_pct * v_mult

            # 1a. Hard Stop-Loss (intraday protection, vol-scaled when Smart R8+ enabled)
            if eff_hard_sl > 0 and ret_pct <= -eff_hard_sl:
                res = self._execute_sell(
                    sym, pos, px,
                    f"R8_HARD_SL (평단 {pos.avg_price:,.0f}원 대비 {ret_pct:+.2f}% <= -{eff_hard_sl:.1f}%)",
                    urgent=True,
                    cooldown_today=today_str,
                )
                self._save_state()
                return res

            # 1b. Trailing Stop (close-based with Day-1 guard when Smart R8+ vol_scaled_stops active)
            completed_close = float(sc["completed_close"]) if (sc and sc.get("completed_close")) else 0.0
            if eff_trail_sl > 0:
                if self.cfg.quant_play_enabled and self.cfg.quant_vol_scaled_stops:
                    if len(self.held_dates) >= 2 and completed_close > 0:
                        if self.r8_close_peak <= 0:
                            self.r8_close_peak = max(pos.avg_price, completed_close)
                        elif completed_close > self.r8_close_peak:
                            self.r8_close_peak = completed_close
                        close_dd = ((completed_close / self.r8_close_peak) - 1.0) * 100.0 if self.r8_close_peak > 0 else 0.0
                        if close_dd <= -eff_trail_sl:
                            res = self._execute_sell(
                                sym, pos, px,
                                f"R8_TRAILING_STOP (종가고점 {self.r8_close_peak:,.0f}원 대비 {close_dd:+.2f}% <= -{eff_trail_sl:.1f}%)",
                                urgent=True,
                                cooldown_today=today_str,
                            )
                            self._save_state()
                            return res
                elif dd_from_peak <= -eff_trail_sl:
                    res = self._execute_sell(
                        sym, pos, px,
                        f"R8_TRAILING_STOP (고점 {self.peak_price:,.0f}원 대비 {dd_from_peak:+.2f}% <= -{eff_trail_sl:.1f}%)",
                        urgent=True,
                        cooldown_today=today_str,
                    )
                    self._save_state()
                    return res

            # 1c. 50MA trend break (close-based + buffer when r8_ma_close_based enabled; legacy intraday otherwise)
            if sc is not None:
                exit_buf = max(0.0, float(self.cfg.r8_ma_exit_buf_pct))
                if self.cfg.r8_ma_close_based:
                    if len(self.held_dates) >= 2 and completed_close > 0:
                        ma_ref = float(sc.get("completed_ma50") or sc["ma50"])
                        ma_trig = ma_ref * (1.0 - exit_buf / 100.0)
                        if completed_close < ma_trig:
                            res = self._execute_sell(
                                sym, pos, px,
                                f"R8_MA{self.cfg.r8_ma_days}_BREAK (종가 {completed_close:,.0f}원 < {self.cfg.r8_ma_days}MA {ma_ref:,.0f}원 -{exit_buf:.1f}%)",
                                urgent=False,
                                cooldown_today=today_str,
                            )
                            self._save_state()
                            return res
                else:
                    ma_trig = float(sc["ma50"]) * (1.0 - exit_buf / 100.0)
                    if px < ma_trig:
                        res = self._execute_sell(
                            sym, pos, px,
                            f"R8_MA{self.cfg.r8_ma_days}_BREAK (현재가 {px:,.0f}원 < {self.cfg.r8_ma_days}MA {sc['ma50']:,.0f}원)",
                            urgent=False,
                            cooldown_today=today_str,
                        )
                        self._save_state()
                        return res

            # 1d. 10-trading-day periodic rotation (with 15% hysteresis when Smart R8+ enabled)
            if len(self.held_dates) >= self.cfg.r8_rebalance_days:
                if top1 is None:
                    res = self._execute_sell(
                        sym, pos, px,
                        f"R8_RISK_OFF ({len(self.held_dates)}거래일 보유, 적격 공격 ETF 없음 -> {self._symbol_name(safe_sym) if safe_sym else '현금'})",
                        urgent=False,
                    )
                    self._save_state()
                    return res
                if top1["symbol"] != sym:
                    cur_sc = float(sc["score"]) if (sc and sc.get("eligible")) else -999.0
                    hyst = max(1.0, float(self.cfg.quant_hysteresis_ratio)) if self.cfg.quant_play_enabled else 1.0
                    if cur_sc <= 0.0 or float(top1["score"]) >= cur_sc * hyst:
                        res = self._execute_sell(
                            sym, pos, px,
                            f"R8_ROTATE_OUT ({len(self.held_dates)}거래일 보유 -> 새 1등 {top1['name']} score={top1['score']:.2f} vs {self._symbol_name(sym)} {cur_sc:.2f})",
                            urgent=False,
                        )
                        self._save_state()
                        return res

            name = self._symbol_name(sym)
            ma_txt = f", MA{self.cfg.r8_ma_days} {sc['ma50']:,.0f}원" if sc else ""
            self.last_event = (
                f"HOLD {name}({sym}) {int(pos.quantity)}주 @ {px:,.0f}원 "
                f"(평단 {pos.avg_price:,.0f}원, {ret_pct:+.2f}%, 고점대비 {dd_from_peak:+.2f}%{ma_txt}, {len(self.held_dates)}/{self.cfg.r8_rebalance_days}일차)"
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
                "score": sc["score"] if sc else None,
            }

        # 2) Flat -> Enter Top-1 eligible ETF, or KOFR safe ETF if none eligible
        if top1 is not None:
            res = self._execute_buy(
                top1["symbol"],
                account.cash,
                float(top1["price"]),
                f"R8 TOP1 진입 | score={top1['score']:.2f} (1m {top1['ret21_pct']:+.1f}% / 3m {top1['ret63_pct']:+.1f}%, vol {top1['vol20_pct']:.0f}%)",
                today_str,
            )
            self._save_state()
            return res

        if safe_sym:
            safe_px = self._get_live_price(safe_sym)
            if safe_px > 0:
                res = self._execute_buy(
                    safe_sym,
                    account.cash,
                    safe_px,
                    f"R8 SAFE 진입 (적격 공격 ETF 없음 -> {self._symbol_name(safe_sym)} 안전자산 대피)",
                    today_str,
                )
                self._save_state()
                return res

        self.last_event = "R8 적격 ETF 없음 -> 100% 현금 관망"
        self._save_state()
        return {"action": "cash_wait", "eligible_count": 0}

    def _update_trade_log_on_fill(
        self,
        order_id: str,
        side: str,
        fill_px: float,
        pnl: Optional[float] = None,
        return_pct: Optional[float] = None,
    ) -> None:
        if not order_id:
            return
        for entry in self.trade_log:
            if str(entry.get("order_id") or "") == order_id and entry.get("side") == side:
                if fill_px > 0:
                    entry["price"] = round(fill_px, 2)
                reason = str(entry.get("reason") or "")
                if reason.startswith("[PENDING] "):
                    entry["reason"] = reason[len("[PENDING] "):]
                if pnl is not None:
                    entry["pnl"] = round(pnl, 0)
                if return_pct is not None:
                    entry["return_pct"] = round(return_pct, 2)
                return

    def _query_actual_fill_price(self, order_id: str, trade_ymd: Optional[str] = None) -> Optional[float]:
        if not order_id or not hasattr(self.broker, "get_order_fill_price"):
            return None
        try:
            px = self.broker.get_order_fill_price(order_id, trade_date=trade_ymd)
            return float(px) if (px is not None and float(px) > 0) else None
        except TypeError:
            try:
                px = self.broker.get_order_fill_price(order_id)
                return float(px) if (px is not None and float(px) > 0) else None
            except Exception:
                return None
        except Exception as exc:
            self.log.debug("KR ETF get_order_fill_price fallback (%s): %s", order_id, exc)
            return None

    def _complete_pending_buy_fill(
        self,
        po: Dict[str, Any],
        positions: Dict[str, Position],
        sym: str,
        order_id: str,
        cur_qty: int,
        today_str: str,
    ) -> None:
        actual_px = self._query_actual_fill_price(order_id, trade_ymd=today_str.replace("-", ""))
        if actual_px and actual_px > 0:
            fill_px = actual_px
        elif sym in positions and positions[sym].avg_price > 0:
            fill_px = positions[sym].avg_price
        else:
            fill_px = float(po.get("price", 0.0))
        self.active_symbol = sym
        self.peak_price = max(fill_px, self._get_live_price(sym))
        self.r8_close_peak = fill_px
        self.entry_date = today_str
        self.held_dates = [today_str]
        self._update_trade_log_on_fill(order_id, "buy", fill_px)
        self.pending_order = None
        self.last_event = f"Pending BUY filled: {sym} ({cur_qty}주 @ {fill_px:,.0f}원)"

    def _complete_pending_sell_fill(
        self,
        po: Dict[str, Any],
        sym: str,
        order_id: str,
        ordered_qty: int,
        cur_qty: int,
        today_str: str,
    ) -> None:
        avg_px = float(po.get("avg_price", 0.0))
        actual_px = self._query_actual_fill_price(order_id, trade_ymd=today_str.replace("-", ""))
        fill_px = actual_px if (actual_px and actual_px > 0) else (float(po.get("price", 0.0)) or self._get_live_price(sym))
        pnl: Optional[float] = None
        ret_pct: Optional[float] = None
        if avg_px > 0 and fill_px > 0 and ordered_qty > 0:
            pnl = (fill_px - avg_px) * ordered_qty
            ret_pct = ((fill_px - avg_px) / avg_px) * 100.0
        self._update_trade_log_on_fill(order_id, "sell", fill_px, pnl=pnl, return_pct=ret_pct)
        if cur_qty <= 0:
            self.active_symbol = None
            self.peak_price = 0.0
            self.r8_close_peak = 0.0
            self.entry_date = None
            self.held_dates = []
        if po.get("cooldown_today"):
            self.stop_cooldown_dates[sym] = str(po["cooldown_today"])
        self.pending_order = None
        name = self._symbol_name(sym)
        if pnl is not None and ret_pct is not None:
            kr_tag = "국내 ETF R8" if self.cfg.strategy_mode == "r8" else "국내 ETF R7"
            self.last_event = f"Pending SELL filled: {name}({sym}) {ordered_qty}주 @ {fill_px:,.0f}원 (손익 {pnl:+,.0f}원 / {ret_pct:+.2f}%)"
            self._notify(f"[{kr_tag}] 체결완료 SELL {name}({sym}) {ordered_qty}주 @ {fill_px:,.0f}원 | 손익 {pnl:+,.0f}원 ({ret_pct:+.2f}%)")
        else:
            self.last_event = f"Pending SELL filled: {sym}"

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
            self._complete_pending_buy_fill(po, positions, sym, order_id, cur_qty, today_str)
            return None
        if side == "sell" and cur_qty <= max(0, prev_qty - ordered_qty):
            self._complete_pending_sell_fill(po, sym, order_id, ordered_qty, cur_qty, today_str)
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
            cancel_failed_gone = False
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
                            cancel_failed_gone = True
                        except Exception:
                            return {"action": "pending_cancel_failed", "symbol": sym, "order_id": order_id}
            if cancel_failed_gone:
                try:
                    if hasattr(self.broker, "invalidate_balance_cache"):
                        self.broker.invalidate_balance_cache()
                    positions = self.broker.get_positions()
                    cur_qty = int(positions[sym].quantity) if sym in positions else 0
                except Exception:
                    pass
                if side == "buy" and ordered_qty > 0 and cur_qty >= prev_qty + ordered_qty:
                    self._complete_pending_buy_fill(po, positions, sym, order_id, cur_qty, today_str)
                    return None
                if side == "sell" and cur_qty <= max(0, prev_qty - ordered_qty):
                    self._complete_pending_sell_fill(po, sym, order_id, ordered_qty, cur_qty, today_str)
                    return None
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
        # Hard compliance guard: NEVER buy anything outside the whitelisted ETFs (+ KOFR safe ETF in R8)
        if symbol not in self._allowed_symbols():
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
            self.r8_close_peak = price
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
            self.r8_close_peak = fill_px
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
        setattr(order, "_reference_price", float(price))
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
                "avg_price": float(pos.avg_price),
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
            for sym in self._allowed_symbols():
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
            allowed = self._allowed_symbols()
            pos_list = []
            for sym, pos in positions.items():
                px = self._get_live_price(sym) if sym in allowed else pos.avg_price
                ret_pct = ((px - pos.avg_price) / pos.avg_price * 100.0) if pos.avg_price > 0 else 0.0
                pos_list.append({
                    "symbol": sym,
                    "name": self._symbol_name(sym),
                    "is_whitelisted_etf": sym in allowed,
                    "quantity": pos.quantity,
                    "avg_price": round(pos.avg_price, 2),
                    "current_price": round(px, 2),
                    "market_value": round(pos.quantity * px, 0),
                    "unrealized_pnl": round((px - pos.avg_price) * pos.quantity, 0),
                    "return_pct": round(ret_pct, 2),
                    "peak_price": self.peak_price if sym == self.active_symbol else 0.0,
                    "held_days": len(self.held_dates) if sym == self.active_symbol else 0,
                })
            is_r8 = self.cfg.strategy_mode == "r8"
            return {
                "strategy": (
                    "KR ETF R8 Balanced Sector Vol-Adjusted Momentum Rotation (8 ETFs + KOFR)"
                    if is_r8
                    else "KR ETF R7 Momentum Swing (8 Regular ETFs Only)"
                ),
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
                "rules": (
                    {
                        "strategy_mode": "r8",
                        "whitelist_count": len(self.cfg.universe),
                        "safe_symbol": self.cfg.safe_symbol or None,
                        "r8_ma_days": self.cfg.r8_ma_days,
                        "r8_rebalance_days": self.cfg.r8_rebalance_days,
                        "r8_overheat_21d_pct": (
                            self.cfg.quant_overheat_21d_pct if self.cfg.quant_play_enabled else self.cfg.r8_overheat_21d_pct
                        ),
                        "r8_hard_sl_pct": self.cfg.r8_hard_sl_pct,
                        "r8_trailing_stop_pct": self.cfg.r8_trailing_stop_pct,
                        "r8_ma_close_based": self.cfg.r8_ma_close_based,
                        "r8_ma_exit_buf_pct": self.cfg.r8_ma_exit_buf_pct,
                        "r8_ma_entry_buf_pct": self.cfg.r8_ma_entry_buf_pct,
                        "quant_play_enabled": self.cfg.quant_play_enabled,
                        "quant_er_weight": self.cfg.quant_er_weight if self.cfg.quant_play_enabled else None,
                        "quant_hysteresis_ratio": self.cfg.quant_hysteresis_ratio if self.cfg.quant_play_enabled else None,
                        "quant_vol_scaled_stops": self.cfg.quant_vol_scaled_stops if self.cfg.quant_play_enabled else None,
                        "quant_beat_safe_hurdle": self.cfg.quant_beat_safe_hurdle if self.cfg.quant_play_enabled else None,
                    }
                    if is_r8
                    else {
                        "strategy_mode": "r7",
                        "whitelist_count": len(self.cfg.universe),
                        "momentum_days": self.cfg.momentum_days,
                        "fast_ma_days": self.cfg.fast_ma_days,
                        "slow_ma_days": self.cfg.slow_ma_days,
                        "ma5_break_buffer_pct": self.cfg.ma5_break_buffer_pct,
                        "trailing_stop_pct": self.cfg.trailing_stop_pct,
                        "overheat_5d_pct": self.cfg.overheat_5d_pct,
                        "rebalance_trading_days": self.cfg.rebalance_trading_days,
                    }
                ),
                "trade_log": self.trade_log[:30],
            }
