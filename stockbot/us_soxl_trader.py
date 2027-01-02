"""US SOXL / SOXS Asymmetric Trend Switching & DCA Trading Engine (S4b).

Implements the backtest-validated unidirectional switching strategy:
  1. **Daily Regime Filter** (``SOXX`` 20-day SMA + 14-day RSI):
       - ``SOXX >= 20MA`` (BULL): primary ``SOXL`` (short-term ``SOXS`` only if ``RSI > 72``)
       - ``SOXX <  20MA`` (BEAR): primary ``SOXS`` (short-term ``SOXL`` only if ``RSI < 30``)
  2. **Unidirectional Single-Position Switching**:
       - Never holds ``SOXL`` and ``SOXS`` simultaneously.
  3. **Asymmetric DCA Tranches**:
       - ``SOXL``: up to 4 tranches (25% equity each), add-on every ``-5.0%`` from last fill.
       - ``SOXS``: up to 3 tranches (33.3% equity each), add-on every ``-5.0%`` from last fill.
  4. **Take Profit & Hard Stop-Loss**:
       - Take profit: ``+4.0%`` above average price -> full exit -> re-evaluate regime on next tick.
       - ``SOXL`` hard stop: ``-10.0%`` after reaching max tranches (4/4).
       - ``SOXS`` inverse stop: ``-8.0%`` at any tranche (protects against 3x inverse melt-up).
  5. **24h Session Support (Daytime + Pre + Regular + After)**:
       - Spread guard skips entry/add-on when bid/ask spread exceeds ``max_spread_pct``.
"""
from __future__ import annotations

import inspect
import json
import math
import os
import re
import subprocess
import threading
import time
import urllib.parse
import urllib.request
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta
from typing import Any, Callable, Dict, List, Optional
from zoneinfo import ZoneInfo

from .ai_advisor import resolve_agy_binary
from .broker.kis_us import (
    USMarketSession,
    USPaperBroker,
    USQuote,
    detect_us_session,
    fetch_yahoo_daily_closes,
    fetch_yahoo_daily_closes_with_dates,
)
from .http_utils import urlopen as _urlopen
from .logger import get_logger
from .models import Order, OrderStatus, OrderType, Position, Side
from .state_utils import atomic_write_json

_ET = ZoneInfo("America/New_York")
_KST = ZoneInfo("Asia/Seoul")
_USER_AGENT = "Mozilla/5.0 (compatible; stockbot-us/1.0)"


def _calc_ema_last(vals: List[float], period: int) -> float:
    if not vals:
        return 0.0
    k = 2.0 / (period + 1)
    ema = float(vals[0])
    for v in vals[1:]:
        ema = float(v) * k + ema * (1.0 - k)
    return round(ema, 4)


def fetch_yahoo_intraday_closes(
    symbol: str, interval: str = "5m", range_str: str = "2d", timeout: float = 10.0
) -> List[float]:
    """Fetch recent intraday (default 5-minute, incl. pre/post) closes from Yahoo Finance."""
    url = (
        f"https://query1.finance.yahoo.com/v8/finance/chart/{urllib.parse.quote(symbol)}"
        f"?range={range_str}&interval={interval}&includePrePost=true"
    )
    req = urllib.request.Request(url, headers={"User-Agent": _USER_AGENT})
    with _urlopen(req, timeout=timeout) as resp:
        payload = json.loads(resp.read().decode("utf-8"))
    res = (payload.get("chart") or {}).get("result") or []
    if not res:
        raise RuntimeError(f"Intraday bars empty for {symbol}")
    closes = [
        float(c)
        for c in (((res[0].get("indicators") or {}).get("quote") or [{}])[0].get("close") or [])
        if c is not None and c > 0
    ]
    return closes


def fetch_live_proxy_snapshot(symbol: str = "BTC-USD", timeout: float = 12.0) -> Dict[str, Any]:
    """Fetch 24/7 live 1-hour candles for real-time market momentum (e.g. BTC-USD)."""
    url = (
        f"https://query1.finance.yahoo.com/v8/finance/chart/{urllib.parse.quote(symbol)}"
        "?range=7d&interval=1h"
    )
    req = urllib.request.Request(url, headers={"User-Agent": _USER_AGENT})
    with _urlopen(req, timeout=timeout) as resp:
        payload = json.loads(resp.read().decode("utf-8"))
    res = (payload.get("chart") or {}).get("result") or []
    if not res:
        raise RuntimeError(f"Live proxy bars empty for {symbol}")
    closes = [
        float(c)
        for c in (((res[0].get("indicators") or {}).get("quote") or [{}])[0].get("close") or [])
        if c is not None and c > 0
    ]
    if len(closes) < 25:
        raise RuntimeError(f"Insufficient 1h bars for {symbol}: {len(closes)}")
    px = closes[-1]
    c1h = closes[-2]
    c4h = closes[-5] if len(closes) >= 5 else closes[0]
    c24h = closes[-25] if len(closes) >= 25 else closes[0]
    recent_5d = closes[-120:] if len(closes) >= 120 else closes
    lo5, hi5 = min(recent_5d), max(recent_5d)
    pos5 = ((px - lo5) / (hi5 - lo5) * 100.0) if hi5 > lo5 else 50.0
    return {
        "symbol": symbol,
        "price": round(px, 2),
        "chg_1h_pct": round((px / c1h - 1.0) * 100.0, 2),
        "chg_4h_pct": round((px / c4h - 1.0) * 100.0, 2),
        "chg_24h_pct": round((px / c24h - 1.0) * 100.0, 2),
        "ema12_1h": round(_calc_ema_last(closes, 12), 2),
        "ema48_1h": round(_calc_ema_last(closes, 48), 2),
        "rsi_1h": compute_rsi(closes, 14),
        "low_5d": round(lo5, 2),
        "high_5d": round(hi5, 2),
        "pos_5d_pct": round(pos5, 1),
    }


DEFAULT_US_ROTATION_UNIVERSE: List[str] = [
    "QQQM",
    "SOXX",
    "CIBR",
    "XBI",
    "URA",
    "XLE",
    "GLDM",
    "GDX",
]


@dataclass
class USSoxlConfig:
    strategy_mode: str = "s4b"  # "s4b" | "trend_flip" | "ai_momentum" | "us_1x_r8" | "h1_r8_hybrid"
    bull_symbol: str = "SOXL"
    bear_symbol: str = "SOXS"
    regime_symbol: str = "SOXX"
    rotation_universe: List[str] = field(default_factory=lambda: list(DEFAULT_US_ROTATION_UNIVERSE))
    safe_symbol: str = "SGOV"
    rotation_ma_days: int = 50
    rotation_rebalance_days: int = 10
    rotation_overheat_21d_pct: float = 35.0
    r8_hard_sl_pct: float = 8.0
    r8_trailing_stop_pct: float = 10.0
    r8_ma_close_based: bool = False
    r8_ma_exit_buf_pct: float = 0.0
    r8_ma_entry_buf_pct: float = 0.0
    h1_fast_ma_period: int = 10
    h1_mid_ma_period: int = 20
    h1_slow_ma_period: int = 60
    h1_hard_sl_pct: float = 12.0
    h1_nml_exit: bool = False
    after_market_sl_only: bool = True
    start_date: str = ""  # Optional YYYY-MM-DD (ET) before which trading waits
    live_proxy_symbol: str = "BTC-USD"
    ai_model: str = "Gemini Carbon (Low)"
    ai_refresh_seconds: int = 1800
    ai_min_confidence: float = 0.65
    fast_sl_pct: float = 4.0
    hard_sl_ai_pct: float = 6.0
    regime_ma_period: int = 20
    regime_rsi_period: int = 14
    rsi_overbought: float = 72.0
    rsi_oversold: float = 30.0
    tp_pct: float = 4.0
    tp_trailing_stop_pct: float = 0.0  # >0: activate trailing stop after +tp_pct instead of fixed TP
    dca_step_pct: float = 5.0
    max_tranches_bull: int = 4
    max_tranches_bear: int = 3
    hard_sl_bull_pct: float = 10.0
    hard_sl_bear_pct: float = 8.0
    cooldown_minutes_after_sl: int = 120
    cooldown_minutes_after_tp: int = 0
    entry_intraday_filter: bool = False
    entry_intraday_rsi_max: float = 70.0
    pending_order_timeout_seconds: int = 90
    max_spread_pct: float = 0.40
    allow_daytime: bool = True
    allow_pre_market: bool = True
    allow_after_market: bool = True
    regime_refresh_seconds: int = 1800
    state_path: str = "data/us_soxl_state.json"
    dry_run: bool = True
    max_capital_usd: float = 0.0  # Optional per-bot USD budget cap (0 = unlimited)
    telegram_bot_token: str = ""
    telegram_chat_id: str = ""
    # V2 WTI Oil $80 x Trend Dynamic Beta Regime Filter (opt-in; default False preserves legacy behavior)
    oil_filter_enabled: bool = False
    oil_symbol: str = "CL=F"
    oil_fallback_symbol: str = "USO"
    oil_high_enter: float = 81.0
    oil_high_exit: float = 79.0
    oil_sma_days: int = 3
    oil_fast_ma_period: int = 20
    oil_slow_ma_period: int = 60
    oil_pre_spike_floor: float = 68.0
    oil_pre_spike_roc20_pct: float = 15.0
    oil_stage2_scale: float = 0.85
    oil_stage3_scale: float = 0.75
    oil_stage4_scale: float = 0.50
    oil_high_extra_universe: List[str] = field(default_factory=list)
    oil_low_return_days: int = 5
    oil_high_max_beta: float = 1.15
    oil_hedge_min_corr: float = 0.15
    # V2 Multi-Factor Quant Play (Smart R8+, opt-in; default False preserves legacy R8 behavior)
    quant_play_enabled: bool = False
    quant_benchmark_symbol: str = "SPY"
    quant_er_weight: float = 0.20
    quant_hysteresis_ratio: float = 1.15
    quant_overheat_21d_pct: float = 45.0
    quant_vol_scaled_stops: bool = True
    quant_beat_safe_hurdle: bool = True
    # Peer 2-bot rebalancing drift alert (opt-in; e.g. Bot #1 monitors Bot #2 on 50:50 target +/-10%p band)
    peer_rebal_url: str = ""
    peer_rebal_label: str = "Bot #2"
    peer_rebal_target_pct: float = 50.0
    peer_rebal_drift_pct: float = 10.0
    peer_rebal_cooldown_hours: float = 24.0
    peer_rebal_check_minutes: float = 10.0

    @classmethod
    def from_env(cls) -> "USSoxlConfig":
        def _bool(key: str, default: bool) -> bool:
            raw = os.getenv(key)
            if raw is None:
                return default
            return raw.strip().lower() in ("1", "true", "yes", "on")

        raw_univ = os.getenv("US_ROTATION_UNIVERSE", "").strip()
        rot_univ = (
            [s.strip().upper() for s in raw_univ.split(",") if s.strip()]
            if raw_univ
            else list(DEFAULT_US_ROTATION_UNIVERSE)
        )
        raw_oil_extra = os.getenv("US_OIL_HIGH_EXTRA_UNIVERSE", "").strip()
        oil_extra_univ = [s.strip().upper() for s in raw_oil_extra.split(",") if s.strip()] if raw_oil_extra else []
        return cls(
            strategy_mode=os.getenv("US_STRATEGY_MODE", "s4b").strip().lower(),
            bull_symbol=os.getenv("US_BULL_SYMBOL", "SOXL").strip().upper(),
            bear_symbol=os.getenv("US_BEAR_SYMBOL", "SOXS").strip().upper(),
            regime_symbol=os.getenv("US_REGIME_SYMBOL", "SOXX").strip().upper(),
            rotation_universe=rot_univ,
            safe_symbol=os.getenv("US_SAFE_SYMBOL", "SGOV").strip().upper(),
            rotation_ma_days=int(os.getenv("US_ROTATION_MA_DAYS", "50")),
            rotation_rebalance_days=int(os.getenv("US_ROTATION_REBALANCE_DAYS", "10")),
            rotation_overheat_21d_pct=float(os.getenv("US_ROTATION_OVERHEAT_21D_PCT", "35.0")),
            r8_hard_sl_pct=float(os.getenv("US_R8_HARD_SL_PCT", "8.0")),
            r8_trailing_stop_pct=float(os.getenv("US_R8_TRAILING_STOP_PCT", "10.0")),
            r8_ma_close_based=_bool("US_R8_MA_CLOSE_BASED", False),
            r8_ma_exit_buf_pct=float(os.getenv("US_R8_MA_EXIT_BUF_PCT", "0.0") or "0.0"),
            r8_ma_entry_buf_pct=float(os.getenv("US_R8_MA_ENTRY_BUF_PCT", "0.0") or "0.0"),
            h1_fast_ma_period=int(os.getenv("US_H1_FAST_MA_PERIOD", "10")),
            h1_mid_ma_period=int(os.getenv("US_H1_MID_MA_PERIOD", "20")),
            h1_slow_ma_period=int(os.getenv("US_H1_SLOW_MA_PERIOD", "60")),
            h1_hard_sl_pct=float(os.getenv("US_H1_HARD_SL_PCT", "12.0")),
            h1_nml_exit=_bool("US_H1_NML_EXIT", False),
            after_market_sl_only=_bool("US_AFTER_MARKET_SL_ONLY", True),
            start_date=os.getenv("US_START_DATE", "").strip(),
            live_proxy_symbol=os.getenv("US_LIVE_PROXY_SYMBOL", "BTC-USD").strip().upper(),
            ai_model=os.getenv("US_AI_MODEL", "Gemini Carbon (Low)").strip(),
            ai_refresh_seconds=int(os.getenv("US_AI_REFRESH_SECONDS", "1800")),
            ai_min_confidence=float(os.getenv("US_AI_MIN_CONFIDENCE", "0.65")),
            fast_sl_pct=float(os.getenv("US_FAST_SL_PCT", "4.0")),
            hard_sl_ai_pct=float(os.getenv("US_HARD_SL_AI_PCT", "6.0")),
            regime_ma_period=int(os.getenv("US_REGIME_MA_PERIOD", "20")),
            regime_rsi_period=int(os.getenv("US_REGIME_RSI_PERIOD", "14")),
            rsi_overbought=float(os.getenv("US_RSI_OVERBOUGHT", "72.0")),
            rsi_oversold=float(os.getenv("US_RSI_OVERSOLD", "30.0")),
            tp_pct=float(os.getenv("US_TP_PCT", "4.0")),
            tp_trailing_stop_pct=float(os.getenv("US_TP_TRAILING_STOP_PCT", "0.0") or "0.0"),
            dca_step_pct=float(os.getenv("US_DCA_STEP_PCT", "5.0")),
            max_tranches_bull=int(os.getenv("US_MAX_TRANCHES_BULL", "4")),
            max_tranches_bear=int(os.getenv("US_MAX_TRANCHES_BEAR", "3")),
            hard_sl_bull_pct=float(os.getenv("US_HARD_SL_BULL_PCT", "10.0")),
            hard_sl_bear_pct=float(os.getenv("US_HARD_SL_BEAR_PCT", "8.0")),
            cooldown_minutes_after_sl=int(os.getenv("US_COOLDOWN_MINUTES_AFTER_SL", "120")),
            cooldown_minutes_after_tp=int(os.getenv("US_COOLDOWN_MINUTES_AFTER_TP", "0") or "0"),
            entry_intraday_filter=_bool("US_ENTRY_INTRADAY_FILTER", False),
            entry_intraday_rsi_max=float(os.getenv("US_ENTRY_INTRADAY_RSI_MAX", "70.0") or "70.0"),
            pending_order_timeout_seconds=int(os.getenv("US_PENDING_ORDER_TIMEOUT_SECONDS", "90")),
            max_spread_pct=float(os.getenv("US_MAX_SPREAD_PCT", "0.40")),
            allow_daytime=_bool("US_ALLOW_DAYTIME", True),
            allow_pre_market=_bool("US_ALLOW_PRE_MARKET", True),
            allow_after_market=_bool("US_ALLOW_AFTER_MARKET", True),
            regime_refresh_seconds=int(os.getenv("US_REGIME_REFRESH_SECONDS", "1800")),
            state_path=os.getenv("US_STATE_PATH", "data/us_soxl_state.json").strip(),
            dry_run=_bool("US_DRY_RUN", True),
            max_capital_usd=float(os.getenv("US_MAX_CAPITAL_USD", "0") or "0"),
            telegram_bot_token=os.getenv("US_TELEGRAM_BOT_TOKEN", "").strip(),
            telegram_chat_id=os.getenv("US_TELEGRAM_CHAT_ID", "").strip(),
            oil_filter_enabled=_bool("US_OIL_FILTER_ENABLED", False),
            oil_symbol=os.getenv("US_OIL_SYMBOL", "CL=F").strip().upper(),
            oil_fallback_symbol=os.getenv("US_OIL_FALLBACK_SYMBOL", "USO").strip().upper(),
            oil_high_enter=float(os.getenv("US_OIL_HIGH_ENTER", "81.0") or "81.0"),
            oil_high_exit=float(os.getenv("US_OIL_HIGH_EXIT", "79.0") or "79.0"),
            oil_sma_days=int(os.getenv("US_OIL_SMA_DAYS", "3") or "3"),
            oil_fast_ma_period=int(os.getenv("US_OIL_FAST_MA", "20") or "20"),
            oil_slow_ma_period=int(os.getenv("US_OIL_SLOW_MA", "60") or "60"),
            oil_pre_spike_floor=float(os.getenv("US_OIL_PRE_SPIKE_FLOOR", "68.0") or "68.0"),
            oil_pre_spike_roc20_pct=float(os.getenv("US_OIL_PRE_SPIKE_ROC20_PCT", "15.0") or "15.0"),
            oil_stage2_scale=float(os.getenv("US_OIL_STAGE2_SCALE", "0.85") or "0.85"),
            oil_stage3_scale=float(os.getenv("US_OIL_STAGE3_SCALE", "0.75") or "0.75"),
            oil_stage4_scale=float(os.getenv("US_OIL_STAGE4_SCALE", "0.50") or "0.50"),
            oil_high_extra_universe=oil_extra_univ,
            oil_low_return_days=int(os.getenv("US_OIL_LOW_RETURN_DAYS", "5") or "5"),
            oil_high_max_beta=float(os.getenv("US_OIL_HIGH_MAX_BETA", "1.15") or "1.15"),
            oil_hedge_min_corr=float(os.getenv("US_OIL_HEDGE_MIN_CORR", "0.15") or "0.15"),
            quant_play_enabled=_bool("US_QUANT_PLAY_ENABLED", False),
            quant_benchmark_symbol=os.getenv("US_QUANT_BENCHMARK_SYMBOL", "SPY").strip().upper(),
            quant_er_weight=float(os.getenv("US_QUANT_ER_WEIGHT", "0.20") or "0.20"),
            quant_hysteresis_ratio=float(os.getenv("US_QUANT_HYSTERESIS_RATIO", "1.15") or "1.15"),
            quant_overheat_21d_pct=float(os.getenv("US_QUANT_OVERHEAT_21D_PCT", "45.0") or "45.0"),
            quant_vol_scaled_stops=_bool("US_QUANT_VOL_SCALED_STOPS", True),
            quant_beat_safe_hurdle=_bool("US_QUANT_BEAT_SAFE_HURDLE", True),
            peer_rebal_url=os.getenv("US_PEER_REBAL_URL", "").strip(),
            peer_rebal_label=os.getenv("US_PEER_REBAL_LABEL", "Bot #2").strip() or "Bot #2",
            peer_rebal_target_pct=float(os.getenv("US_PEER_REBAL_TARGET_PCT", "50.0") or "50.0"),
            peer_rebal_drift_pct=float(os.getenv("US_PEER_REBAL_DRIFT_PCT", "10.0") or "10.0"),
            peer_rebal_cooldown_hours=float(os.getenv("US_PEER_REBAL_COOLDOWN_HOURS", "24.0") or "24.0"),
            peer_rebal_check_minutes=float(os.getenv("US_PEER_REBAL_CHECK_MINUTES", "10.0") or "10.0"),
        )


@dataclass
class RegimeSnapshot:
    symbol: str
    close: float
    sma: float
    rsi: float
    regime: str  # "BULL" or "BEAR"
    target_symbol: str
    reason: str
    updated_at: str


def compute_rsi(closes: List[float], period: int = 14) -> float:
    if len(closes) < period + 1:
        return 50.0
    gains: List[float] = []
    losses: List[float] = []
    for i in range(1, period + 1):
        diff = closes[i] - closes[i - 1]
        gains.append(max(diff, 0.0))
        losses.append(max(-diff, 0.0))
    avg_g = sum(gains) / period
    avg_l = sum(losses) / period
    for i in range(period + 1, len(closes)):
        diff = closes[i] - closes[i - 1]
        avg_g = (avg_g * (period - 1) + max(diff, 0.0)) / period
        avg_l = (avg_l * (period - 1) + max(-diff, 0.0)) / period
    if avg_l <= 1e-12:
        return 100.0
    rs = avg_g / avg_l
    return round(100.0 - (100.0 / (1.0 + rs)), 2)


class USSoxlSoxsTrader:
    """Standalone unidirectional SOXL/SOXS asymmetric trend-switching trader."""

    def __init__(
        self,
        broker: Any,
        config: Optional[USSoxlConfig] = None,
        daily_closes_fn: Optional[Callable[[str], List[float]]] = None,
        intraday_closes_fn: Optional[Callable[[str], List[float]]] = None,
        live_proxy_fn: Optional[Callable[[str], Dict[str, Any]]] = None,
        ai_eval_fn: Optional[Callable[[Dict[str, Any]], Dict[str, Any]]] = None,
        now_fn: Optional[Callable[[], datetime]] = None,
        peer_status_fn: Optional[Callable[[str], Dict[str, Any]]] = None,
    ) -> None:
        self.log = get_logger()
        self.broker = broker
        self.cfg = config or USSoxlConfig.from_env()
        if self.cfg.quant_play_enabled or self.cfg.oil_filter_enabled:
            default_range = "1y"
        elif self.cfg.strategy_mode in ("us_1x_r8", "h1_r8_hybrid"):
            default_range = "6mo"
        else:
            default_range = "3mo"
        self._default_daily_range = default_range
        self._uses_default_daily = daily_closes_fn is None
        self._daily_closes_fn = daily_closes_fn or (lambda sym: fetch_yahoo_daily_closes(sym, range_str=default_range))
        self._intraday_closes_fn = intraday_closes_fn or (lambda sym: fetch_yahoo_intraday_closes(sym, interval="5m", range_str="2d"))
        self._live_proxy_fn = live_proxy_fn or fetch_live_proxy_snapshot
        self._ai_eval_fn = ai_eval_fn
        self._now_fn = now_fn or (lambda: datetime.now(_ET))
        self._peer_status_fn = peer_status_fn or self._fetch_peer_status
        self._lock = threading.RLock()

        # Persisted trading state
        self.tranches: int = 0
        self.last_buy_price: float = 0.0
        self.peak_price: float = 0.0
        self.r8_close_peak: float = 0.0
        self.oil_high_regime: bool = False
        self.tp_trail_active: bool = False
        self.realized_pnl_usd: float = 0.0
        self.active_symbol: Optional[str] = None
        self.held_dates: List[str] = []
        self.stop_cooldown_dates: Dict[str, str] = {}
        self.cooldown_until: Optional[str] = None
        self.pending_order: Optional[Dict[str, Any]] = None
        self.unfilled_retry_count: int = 0
        self.paused: bool = False
        self.trade_log: List[Dict[str, Any]] = []
        self.last_event: str = "Initialized"
        self.last_tick_at: Optional[str] = None
        self.last_rankings: List[Dict[str, Any]] = []

        # Cached daily regime & live AI momentum decision
        self._regime: Optional[RegimeSnapshot] = None
        self._regime_fetched_ts: float = 0.0
        self._rotation_daily_cache: Dict[str, tuple[float, List[float], Optional[str]]] = {}
        self._rotation_daily_dates_cache: Dict[str, List[str]] = {}
        self._oil_snapshot: Optional[Dict[str, Any]] = None
        self._ai_decision: Optional[Dict[str, Any]] = None
        self._ai_fetched_ts: float = 0.0
        self._last_proxy: Optional[Dict[str, Any]] = None
        self._last_alert_ts: Dict[str, float] = {}
        self.last_peer_rebal_alert_ts: float = 0.0
        self._peer_rebal_checked_ts: float = 0.0
        self._peer_rebal_snapshot: Optional[Dict[str, Any]] = None

        self._load_state()

    # -- Persistence -----------------------------------------------------
    def _load_state(self) -> None:
        if not self.cfg.state_path or not os.path.exists(self.cfg.state_path):
            return
        try:
            with open(self.cfg.state_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            self.tranches = int(data.get("tranches", 0))
            self.last_buy_price = float(data.get("last_buy_price", 0.0))
            self.peak_price = float(data.get("peak_price", 0.0))
            self.r8_close_peak = float(data.get("r8_close_peak", 0.0))
            self.oil_high_regime = bool(data.get("oil_high_regime", False))
            self.tp_trail_active = bool(data.get("tp_trail_active", False))
            self.active_symbol = data.get("active_symbol")
            self.held_dates = list(data.get("held_dates", []))[-60:]
            self.stop_cooldown_dates = dict(data.get("stop_cooldown_dates") or {})
            self.cooldown_until = data.get("cooldown_until")
            self.pending_order = data.get("pending_order")
            self.unfilled_retry_count = int(data.get("unfilled_retry_count", 0))
            self.paused = bool(data.get("paused", False))
            self.trade_log = list(data.get("trade_log", []))[-200:]
            if "realized_pnl_usd" in data and data["realized_pnl_usd"] is not None:
                self.realized_pnl_usd = float(data["realized_pnl_usd"])
            else:
                self.realized_pnl_usd = round(
                    sum(
                        float(t["pnl_usd"])
                        for t in self.trade_log
                        if isinstance(t, dict)
                        and t.get("pnl_usd") is not None
                        and not str(t.get("reason") or "").startswith("[PENDING]")
                    ),
                    4,
                )
            self.last_event = str(data.get("last_event", "Restored"))
            self.last_peer_rebal_alert_ts = float(data.get("last_peer_rebal_alert_ts", 0.0) or 0.0)
        except Exception as exc:
            self.log.warning("Failed to load US SOXL state: %s", exc)

    def _save_state(self) -> None:
        if not self.cfg.state_path:
            return
        payload = {
            "tranches": self.tranches,
            "last_buy_price": round(self.last_buy_price, 4),
            "peak_price": round(self.peak_price, 4),
            "r8_close_peak": round(self.r8_close_peak, 4),
            "oil_high_regime": self.oil_high_regime,
            "tp_trail_active": self.tp_trail_active,
            "realized_pnl_usd": round(self.realized_pnl_usd, 4),
            "active_symbol": self.active_symbol,
            "held_dates": self.held_dates[-60:],
            "stop_cooldown_dates": self.stop_cooldown_dates,
            "cooldown_until": self.cooldown_until,
            "pending_order": self.pending_order,
            "unfilled_retry_count": self.unfilled_retry_count,
            "paused": self.paused,
            "last_event": self.last_event,
            "last_tick_at": self.last_tick_at,
            "last_peer_rebal_alert_ts": round(self.last_peer_rebal_alert_ts, 2),
            "trade_log": self.trade_log[-200:],
        }
        atomic_write_json(self.cfg.state_path, payload)

    def set_paused(self, paused: bool) -> bool:
        with self._lock:
            self.paused = bool(paused)
            self._save_state()
            return self.paused

    def reset_paper(self, cash_usd: Optional[float] = None) -> None:
        with self._lock:
            if not isinstance(self.broker, USPaperBroker):
                raise ValueError("reset_paper is only available in dry-run mode")
            self.broker.reset(cash_usd)
            self.active_symbol = None
            self.tranches = 0
            self.last_buy_price = 0.0
            self.peak_price = 0.0
            self.r8_close_peak = 0.0
            self.oil_high_regime = False
            self._oil_snapshot = None
            self.tp_trail_active = False
            self.realized_pnl_usd = 0.0
            self.cooldown_until = None
            self.pending_order = None
            self.unfilled_retry_count = 0
            self._ai_decision = None
            self._ai_fetched_ts = 0.0
            self.trade_log = []
            self.last_event = "Paper account reset"
            self._save_state()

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

    # -- Telegram notification (isolated optional channel) ---------------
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
            self.log.warning("US Telegram notify failed: %s", exc)

    def _notify_error_throttled(self, key: str, text: str, cooldown_sec: int = 1800) -> None:
        now_ts = time.time()
        last = self._last_alert_ts.get(key, 0.0)
        if now_ts - last >= cooldown_sec:
            self._last_alert_ts[key] = now_ts
            self._notify(text)

    @staticmethod
    def _fetch_peer_status(url: str) -> Dict[str, Any]:
        req = urllib.request.Request(url, headers={"User-Agent": _USER_AGENT})
        with _urlopen(req, timeout=4) as resp:
            return json.loads(resp.read().decode("utf-8"))

    def _compute_own_bot_equity(
        self,
        account: Any,
        positions: Dict[str, Position],
        quote_prices: Optional[Dict[str, float]] = None,
    ) -> float:
        """Return this bot's isolated USD equity (safe for both dry-run and live shared-account bots)."""
        if self.cfg.max_capital_usd > 0 and not self.cfg.dry_run:
            managed_unrl = 0.0
            for sym in self._managed_symbols():
                pos = positions.get(sym)
                if not pos or pos.quantity < 1.0:
                    continue
                cur_px = (quote_prices or {}).get(sym, 0.0)
                if cur_px <= 0:
                    cur_px = pos.current_price or pos.avg_price
                    if cur_px <= 0:
                        try:
                            cur_px = self.broker.get_quote(sym).price
                        except Exception:
                            cur_px = pos.avg_price
                managed_unrl += (cur_px - pos.avg_price) * pos.quantity
            return round(max(0.0, self.cfg.max_capital_usd + self.realized_pnl_usd + managed_unrl), 2)
        return round(float(account.equity), 2)

    def check_peer_rebalance(self, force: bool = False) -> Optional[Dict[str, Any]]:
        """Check 2-bot equity weight drift against peer bot and send a throttled Telegram rebalancing alert."""
        if not self.cfg.peer_rebal_url:
            return None
        now_ts = time.time()
        min_interval = max(1.0, float(self.cfg.peer_rebal_check_minutes)) * 60.0
        if not force and self._peer_rebal_snapshot is not None and (now_ts - self._peer_rebal_checked_ts) < min_interval:
            return self._peer_rebal_snapshot
        try:
            account = self.broker.get_account()
            positions = self.broker.get_positions()
            self_eq = self._compute_own_bot_equity(account, positions)
            peer = self._peer_status_fn(self.cfg.peer_rebal_url) or {}
            peer_eq = float(peer.get("bot_equity_usd") if peer.get("bot_equity_usd") is not None else (peer.get("equity_usd") or 0.0))
            total_eq = self_eq + peer_eq
            if total_eq <= 0:
                return self._peer_rebal_snapshot

            target_pct = max(5.0, min(95.0, float(self.cfg.peer_rebal_target_pct)))
            drift_limit = max(1.0, float(self.cfg.peer_rebal_drift_pct))
            self_pct = (self_eq / total_eq) * 100.0
            peer_pct = 100.0 - self_pct
            drift_pct = self_pct - target_pct
            needs_rebalance = abs(drift_pct) >= drift_limit

            target_self_usd = total_eq * (target_pct / 100.0)
            target_peer_usd = total_eq - target_self_usd
            transfer_usd = self_eq - target_self_usd  # >0: self -> peer, <0: peer -> self

            snap: Dict[str, Any] = {
                "checked_at": self._now_fn().astimezone(_KST).isoformat(),
                "peer_label": self.cfg.peer_rebal_label,
                "self_equity_usd": round(self_eq, 2),
                "peer_equity_usd": round(peer_eq, 2),
                "total_equity_usd": round(total_eq, 2),
                "self_weight_pct": round(self_pct, 2),
                "peer_weight_pct": round(peer_pct, 2),
                "target_pct": round(target_pct, 1),
                "drift_pct": round(drift_pct, 2),
                "drift_limit_pct": round(drift_limit, 1),
                "needs_rebalance": needs_rebalance,
                "suggested_self_capital_usd": round(target_self_usd, 0),
                "suggested_peer_capital_usd": round(target_peer_usd, 0),
                "transfer_self_to_peer_usd": round(transfer_usd, 2),
            }
            self._peer_rebal_snapshot = snap
            self._peer_rebal_checked_ts = now_ts

            cooldown_sec = max(1.0, float(self.cfg.peer_rebal_cooldown_hours)) * 3600.0
            if needs_rebalance and (now_ts - self.last_peer_rebal_alert_ts) >= cooldown_sec:
                direction = (
                    f"1번({self.cfg.bull_symbol}) → 2번({self.cfg.peer_rebal_label})"
                    if transfer_usd > 0
                    else f"2번({self.cfg.peer_rebal_label}) → 1번({self.cfg.bull_symbol})"
                )
                prefix = "[DRY-RUN] " if self.cfg.dry_run else ""
                msg = (
                    f"⚖️ {prefix}[토스 2-봇 비중 리밸런싱 알림]\n"
                    f"목표 비중({target_pct:.0f}:{100.0 - target_pct:.0f}) 대비 ±{drift_limit:.1f}%p 이탈 감지!\n\n"
                    f"• 1번 봇 ({self.cfg.bull_symbol}+R8): ${self_eq:,.2f} ({self_pct:.1f}%)\n"
                    f"• 2번 봇 ({self.cfg.peer_rebal_label}): ${peer_eq:,.2f} ({peer_pct:.1f}%)\n"
                    f"• 합산 평가액: ${total_eq:,.2f} (이탈 {drift_pct:+.1f}%p)\n\n"
                    f"📌 권장 리밸런싱:\n"
                    f"• 예산 이동: {direction} ${abs(transfer_usd):,.2f}\n"
                    f"• 권장 US_MAX_CAPITAL_USD: 1번 ${target_self_usd:,.0f} / 2번 ${target_peer_usd:,.0f}\n"
                    f"  (적용 시 양 봇 state의 realized_pnl_usd를 0으로 초기화)"
                )
                self._notify(msg)
                self.last_peer_rebal_alert_ts = now_ts
                self._save_state()
                snap["alert_sent"] = True
            return snap
        except Exception as exc:
            self.log.warning("Peer rebalance check failed (%s): %s", self.cfg.peer_rebal_url, exc)
            return self._peer_rebal_snapshot

    # -- Session & Regime ------------------------------------------------
    def is_session_allowed(self, session: USMarketSession) -> bool:
        if session == USMarketSession.REGULAR:
            return True
        if session == USMarketSession.US_DAYTIME:
            return self.cfg.allow_daytime
        if session == USMarketSession.PRE_MARKET:
            return self.cfg.allow_pre_market
        if session == USMarketSession.AFTER_MARKET:
            return self.cfg.allow_after_market
        return False

    def refresh_regime(self, force: bool = False) -> RegimeSnapshot:
        now_ts = time.time()
        if not force and self._regime is not None and (now_ts - self._regime_fetched_ts) < self.cfg.regime_refresh_seconds:
            return self._regime

        closes = self._daily_closes_fn(self.cfg.regime_symbol)
        if len(closes) < self.cfg.regime_ma_period:
            raise RuntimeError(
                f"Insufficient daily bars for {self.cfg.regime_symbol}: {len(closes)} < {self.cfg.regime_ma_period}"
            )
        last_close = float(closes[-1])
        sma = sum(closes[-self.cfg.regime_ma_period :]) / self.cfg.regime_ma_period
        rsi = compute_rsi(closes, self.cfg.regime_rsi_period)

        if last_close >= sma:
            regime = "BULL"
            if self.cfg.strategy_mode != "trend_flip" and rsi > self.cfg.rsi_overbought:
                target = self.cfg.bear_symbol
                reason = f"BULL({self.cfg.regime_symbol} {last_close:.2f}>=MA{self.cfg.regime_ma_period} {sma:.2f}) 과열 RSI {rsi:.1f}>{self.cfg.rsi_overbought:.0f} -> {target} 단기전환"
            else:
                target = self.cfg.bull_symbol
                reason = f"BULL({self.cfg.regime_symbol} {last_close:.2f}>=MA{self.cfg.regime_ma_period} {sma:.2f}, RSI {rsi:.1f}) -> {target}"
        else:
            regime = "BEAR"
            if self.cfg.strategy_mode != "trend_flip" and rsi < self.cfg.rsi_oversold:
                target = self.cfg.bull_symbol
                reason = f"BEAR({self.cfg.regime_symbol} {last_close:.2f}<MA{self.cfg.regime_ma_period} {sma:.2f}) 과매도 RSI {rsi:.1f}<{self.cfg.rsi_oversold:.0f} -> {target} 단기전환"
            else:
                target = self.cfg.bear_symbol
                reason = f"BEAR({self.cfg.regime_symbol} {last_close:.2f}<MA{self.cfg.regime_ma_period} {sma:.2f}, RSI {rsi:.1f}) -> {target}"

        snap = RegimeSnapshot(
            symbol=self.cfg.regime_symbol,
            close=round(last_close, 2),
            sma=round(sma, 2),
            rsi=round(rsi, 2),
            regime=regime,
            target_symbol=target,
            reason=reason,
            updated_at=self._now_fn().astimezone(_KST).isoformat(),
        )
        self._regime = snap
        self._regime_fetched_ts = now_ts
        return snap

    # -- AI Live Market-Momentum Regime (LONG / SHORT / CASH) ------------
    def _quant_fallback_ai(self, ctx: Dict[str, Any]) -> Dict[str, Any]:
        proxy = ctx["proxy"]
        ema_up = proxy["ema12_1h"] > proxy["ema48_1h"]
        chg24 = proxy["chg_24h_pct"]
        chg4 = proxy["chg_4h_pct"]
        if ema_up and chg24 >= 1.5 and chg4 >= -0.5:
            return {"action": "LONG", "confidence": 0.72, "reason": f"Quant fallback: 1h EMA상승 + 24h {chg24:+.1f}%", "used_ai": False}
        if (not ema_up) and chg24 <= -1.5 and chg4 <= 0.5:
            return {"action": "SHORT", "confidence": 0.72, "reason": f"Quant fallback: 1h EMA하락 + 24h {chg24:+.1f}%", "used_ai": False}
        return {"action": "CASH", "confidence": 0.60, "reason": f"Quant fallback: 방향 혼조 (24h {chg24:+.1f}%) -> 관망", "used_ai": False}

    def _call_agy_market_ai(self, ctx: Dict[str, Any]) -> Dict[str, Any]:
        exe = resolve_agy_binary()
        if not exe:
            return self._quant_fallback_ai(ctx)
        p = ctx["proxy"]
        r = ctx["regime"]
        pos_txt = ctx.get("position_summary") or "NONE (100% CASH)"
        prompt = (
            f"You are a fast-reacting short-term ETF ({self.cfg.bull_symbol} long / {self.cfg.bear_symbol} short) momentum trader. "
            "Do NOT lag behind sudden trend reversals using slow 20MA alone. "
            f"Choose exactly one action: LONG (buy/hold {self.cfg.bull_symbol}), SHORT (buy/hold {self.cfg.bear_symbol}), or CASH (stay flat during choppy/reversal uncertainty).\n"
            f"Live 24/7 {p['symbol']}: price=${p['price']}, 1h={p['chg_1h_pct']:+.2f}%, 4h={p['chg_4h_pct']:+.2f}%, 24h={p['chg_24h_pct']:+.2f}%, "
            f"1h_EMA12=${p['ema12_1h']} vs 1h_EMA48=${p['ema48_1h']}, 1h_RSI={p['rsi_1h']}, 5d_range_pos={p['pos_5d_pct']}% (${p['low_5d']}~${p['high_5d']}).\n"
            f"Daily {r['symbol']}: close=${r['close']}, MA20=${r['sma']}, daily_RSI={r['rsi']}.\n"
            f"Current position: {pos_txt}.\n"
            "Rules:\n"
            "- Never SHORT into an oversold bounce (daily RSI < 32 and 24h > +2%).\n"
            "- Never LONG into an overbought dump (daily RSI > 72 and 24h < -2%).\n"
            "- If direction is unclear or mid-reversal, choose CASH.\n"
            'Reply ONLY with JSON: {"action":"LONG|SHORT|CASH","confidence":0.0-1.0,"reason":"Korean 1-sentence reason"}'
        )
        cmd = [
            exe,
            "--model",
            self.cfg.ai_model or "Gemini Carbon (Low)",
            "--output-format",
            "json",
            "--disable-slash-commands",
            "--print-timeout",
            "25s",
            f"-p={prompt}",
        ]
        env = dict(os.environ)
        home = os.path.expanduser("~")
        extra_paths = [f"{home}/.local/bin", "/opt/homebrew/bin", "/usr/local/bin"]
        cur_path = env.get("PATH", "")
        env["PATH"] = ":".join(extra_paths + ([cur_path] if cur_path else []))
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=35, env=env, check=False)
            raw = (proc.stdout or "").strip()
            if proc.returncode != 0 or not raw:
                raise RuntimeError((proc.stderr or raw or f"rc={proc.returncode}")[:200])
            # Extract JSON object from agy JSON wrapper or raw text
            text_out = raw
            try:
                outer = json.loads(raw)
                if isinstance(outer, dict):
                    text_out = str(outer.get("result") or outer.get("response") or outer.get("text") or raw)
            except Exception:
                pass
            parsed = None
            decoder = json.JSONDecoder()
            idx = text_out.find("{")
            while idx != -1:
                try:
                    obj, _ = decoder.raw_decode(text_out[idx:])
                    if isinstance(obj, dict) and "action" in obj:
                        parsed = obj
                        break
                except Exception:
                    pass
                idx = text_out.find("{", idx + 1)
            if parsed is None:
                parsed = json.loads(text_out)
            act = str(parsed.get("action") or "CASH").strip().upper()
            if act not in ("LONG", "SHORT", "CASH"):
                act = "CASH"
            conf = max(0.0, min(1.0, float(parsed.get("confidence", 0.5))))
            reason = str(parsed.get("reason") or "AI 판단")
            return {"action": act, "confidence": round(conf, 2), "reason": reason, "used_ai": True}
        except Exception as exc:
            self.log.warning("US AI momentum call failed -> quant fallback: %s", exc)
            fb = self._quant_fallback_ai(ctx)
            fb["ai_error"] = str(exc)[:160]
            return fb

    def evaluate_ai_momentum(
        self,
        regime: RegimeSnapshot,
        position_summary: str = "NONE",
        force: bool = False,
        proxy: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        now_ts = time.time()
        if proxy is None:
            proxy = self._live_proxy_fn(self.cfg.live_proxy_symbol)
        self._last_proxy = proxy
        min_force_gap = min(180.0, float(self.cfg.ai_refresh_seconds)) if self.cfg.ai_refresh_seconds > 0 else 0.0
        elapsed_ai = now_ts - self._ai_fetched_ts
        if self._ai_decision is not None:
            if not force and elapsed_ai < self.cfg.ai_refresh_seconds:
                return self._ai_decision
            if force and min_force_gap > 0 and elapsed_ai < min_force_gap:
                return self._ai_decision

        ctx = {"proxy": proxy, "regime": asdict(regime), "position_summary": position_summary}
        raw_dec = self._ai_eval_fn(ctx) if self._ai_eval_fn is not None else self._call_agy_market_ai(ctx)
        act = str(raw_dec.get("action") or "CASH").upper()
        conf = float(raw_dec.get("confidence", 0.0))
        reason = str(raw_dec.get("reason") or "")

        # Hard safety guardrails (never short an oversold bounce; never long an overbought dump)
        if act == "SHORT" and regime.rsi < 32.0 and proxy["chg_24h_pct"] > 2.0:
            act = "CASH"
            reason = f"가드차단(과매도 RSI {regime.rsi:.1f} + 24h {proxy['chg_24h_pct']:+.1f}% 반등 중 숏 금지) | 원안: {reason}"
        elif act == "LONG" and regime.rsi > 72.0 and proxy["chg_24h_pct"] < -2.0:
            act = "CASH"
            reason = f"가드차단(과열 RSI {regime.rsi:.1f} + 24h {proxy['chg_24h_pct']:+.1f}% 급락 중 롱 금지) | 원안: {reason}"
        elif act in ("LONG", "SHORT") and conf < self.cfg.ai_min_confidence:
            act = "CASH"
            reason = f"신뢰도 부족({conf:.2f} < {self.cfg.ai_min_confidence:.2f}) -> 현금 관망 | 원안: {reason}"

        decision = {
            "action": act,
            "confidence": round(conf, 2),
            "reason": reason,
            "used_ai": bool(raw_dec.get("used_ai", False)),
            "proxy_price": proxy["price"],
            "proxy_chg_24h": proxy["chg_24h_pct"],
            "updated_at": self._now_fn().astimezone(_KST).isoformat(),
        }
        self._ai_decision = decision
        self._ai_fetched_ts = now_ts
        return decision

    def _max_tranches_for(self, sym: str) -> int:
        return self.cfg.max_tranches_bull if sym == self.cfg.bull_symbol else self.cfg.max_tranches_bear

    def _hard_sl_for(self, sym: str) -> float:
        return self.cfg.hard_sl_bull_pct if sym == self.cfg.bull_symbol else self.cfg.hard_sl_bear_pct

    def _in_cooldown(self, now: datetime) -> bool:
        if not self.cooldown_until:
            return False
        try:
            until = datetime.fromisoformat(self.cooldown_until)
            if now.tzinfo is not None and until.tzinfo is None:
                until = until.replace(tzinfo=now.tzinfo)
            return now < until
        except Exception:
            return False

    def _record_trade(
        self,
        symbol: str,
        side: str,
        qty: float,
        price: float,
        reason: str,
        session: USMarketSession,
        order_id: str = "",
        pnl_usd: Optional[float] = None,
        return_pct: Optional[float] = None,
    ) -> None:
        if pnl_usd is not None and side in ("sell", "sell_filled") and not reason.startswith("[PENDING]"):
            self.realized_pnl_usd = round(self.realized_pnl_usd + float(pnl_usd), 4)
        entry = {
            "timestamp": self._now_fn().astimezone(_KST).isoformat(),
            "symbol": symbol,
            "side": side,
            "quantity": qty,
            "price": round(price, 4),
            "session": session.value,
            "reason": reason,
            "order_id": order_id,
            "pnl_usd": round(pnl_usd, 2) if pnl_usd is not None else None,
            "return_pct": round(return_pct, 2) if return_pct is not None else None,
        }
        self.trade_log.insert(0, entry)
        self.trade_log = self.trade_log[:200]
        self.last_event = f"[{session.value}] {side.upper()} {symbol} {qty}주 @ ${price:.2f} ({reason})"
        self.log.info("US_SOXL_TRADER %s", self.last_event)
        prefix = "[DRY-RUN] " if self.cfg.dry_run else ""
        pnl_txt = f" | PnL: ${pnl_usd:+.2f} ({return_pct:+.2f}%)" if pnl_usd is not None and return_pct is not None else ""
        self._notify(f"{prefix}[US {session.value}] {side.upper()} {symbol} {int(qty)}주 @ ${price:.2f}{pnl_txt}\n사유: {reason}")

    def _managed_symbols(self) -> List[str]:
        if self.cfg.strategy_mode == "us_1x_r8":
            syms = list(self.cfg.rotation_universe)
            for s in self.cfg.oil_high_extra_universe:
                if s and s not in syms:
                    syms.append(s)
            if self.cfg.safe_symbol and self.cfg.safe_symbol not in syms:
                syms.append(self.cfg.safe_symbol)
            # Keep tracking active_symbol even after a quarterly universe swap so held shares are never orphaned
            if self.active_symbol and self.active_symbol not in syms:
                syms.append(self.active_symbol)
            return syms
        if self.cfg.strategy_mode == "h1_r8_hybrid":
            syms = [self.cfg.bull_symbol]
            if self.cfg.bear_symbol and self.cfg.bear_symbol not in syms:
                syms.append(self.cfg.bear_symbol)
            for s in self.cfg.rotation_universe:
                if s not in syms:
                    syms.append(s)
            for s in self.cfg.oil_high_extra_universe:
                if s and s not in syms:
                    syms.append(s)
            if self.cfg.safe_symbol and self.cfg.safe_symbol not in syms:
                syms.append(self.cfg.safe_symbol)
            if self.active_symbol and self.active_symbol not in syms:
                syms.append(self.active_symbol)
            return syms
        syms = [self.cfg.bull_symbol, self.cfg.bear_symbol]
        if self.active_symbol and self.active_symbol not in syms:
            syms.append(self.active_symbol)
        return syms

    # -- Core Evaluation Tick --------------------------------------------
    def tick(self) -> Dict[str, Any]:
        with self._lock:
            now = self._now_fn()
            now_et = now.astimezone(_ET) if now.tzinfo is not None else now.replace(tzinfo=_ET)
            today_et = now_et.strftime("%Y-%m-%d")
            self.last_tick_at = now.astimezone(_KST).isoformat()
            session = detect_us_session(now)

            # Peer 2-bot rebalancing drift monitor (throttled; runs even outside regular session)
            if self.cfg.peer_rebal_url:
                self.check_peer_rebalance()

            if self.paused:
                self.last_event = "Paused by user"
                self._save_state()
                return {"action": "paused", "session": session.value}

            if self.cfg.start_date and today_et < self.cfg.start_date:
                self.last_event = f"Waiting start_date {self.cfg.start_date} (today ET: {today_et})"
                return {"action": "waiting_start_date", "start_date": self.cfg.start_date, "session": session.value}

            if self.cfg.strategy_mode == "us_1x_r8":
                if session != USMarketSession.REGULAR:
                    self.last_event = f"US 1x R8 waits for REGULAR session (current: {session.value})"
                    return {"action": "closed", "session": session.value}
            elif self.cfg.strategy_mode == "h1_r8_hybrid":
                allow_am = self.cfg.allow_after_market and session == USMarketSession.AFTER_MARKET
                if session != USMarketSession.REGULAR and not allow_am:
                    self.last_event = f"H1+R8 waits for REGULAR session (current: {session.value})"
                    return {"action": "closed", "session": session.value}
            elif not self.is_session_allowed(session):
                self.last_event = f"Market session {session.value} not active"
                self._save_state()
                return {"action": "closed", "session": session.value}

            if (
                not self.cfg.dry_run
                and session == USMarketSession.US_DAYTIME
                and getattr(self.broker, "is_toss_broker", False)
                and hasattr(self.broker, "is_toss_daytime_transition_gap")
                and self.broker.is_toss_daytime_transition_gap(now)
            ):
                self.last_event = "Toss US day-market transition window (03:50~04:00 ET)"
                return {"action": "closed", "session": session.value, "reason": "toss_daytime_transition"}

            account = self.broker.get_account()
            positions = self.broker.get_positions()

            # 0) Pending-order duplicate prevention & auto-cancel timeout guard
            #    Runs BEFORE refresh_regime() so Yahoo failures never block order cancellation!
            if self.pending_order is not None:
                pend_res = self._reconcile_pending_order(now, positions, session)
                if pend_res is not None:
                    self._save_state()
                    return pend_res
                # Pending order just filled -> refresh account & positions snapshot for remainder of tick
                account = self.broker.get_account()
                positions = self.broker.get_positions()

            # Filter only managed symbols with >= 1 whole tradable share (prevents <1 fractional dust sell-rejection loops)
            managed = self._managed_symbols()
            held_syms = [
                s for s in managed
                if s in positions and positions[s].quantity >= 1.0
            ]
            if len(held_syms) > 1:
                self.log.warning("US_SOXL_TRADER holding multiple managed symbols simultaneously: %s", held_syms)

            # Prune expired per-symbol stop cooldowns from prior ET dates
            self.stop_cooldown_dates = {
                s: d for s, d in self.stop_cooldown_dates.items() if d == today_et
            }

            # Sync internal tranche/held_dates state if broker position changed externally
            if not held_syms:
                self.active_symbol = None
                self.tranches = 0
                self.last_buy_price = 0.0
                self.peak_price = 0.0
                self.r8_close_peak = 0.0
                self.tp_trail_active = False
                self.held_dates = []
            else:
                sym = held_syms[0]
                pos = positions[sym]
                if self.active_symbol != sym:
                    self.active_symbol = sym
                    self.tranches = 1
                    self.last_buy_price = pos.avg_price
                    self.peak_price = pos.avg_price
                    self.r8_close_peak = pos.avg_price
                    self.tp_trail_active = False
                    self.held_dates = [today_et]
                else:
                    if self.tranches <= 0:
                        self.tranches = 1
                        self.last_buy_price = pos.avg_price
                    if self.peak_price <= 0:
                        self.peak_price = pos.avg_price
                    if today_et not in self.held_dates:
                        self.held_dates.append(today_et)

            # 0a) US 1x R8 Balanced High-Beta Sector Rotation (REGULAR session only)
            if self.cfg.strategy_mode == "us_1x_r8":
                return self._tick_us_1x_r8(now, today_et, session, account, positions, held_syms)

            # 0a2) H1 3x Trend-Ride (Bull) + R8 Strong Sector Rotation (Bear/Chop) Hybrid
            if self.cfg.strategy_mode == "h1_r8_hybrid":
                return self._tick_h1_r8_hybrid(now, today_et, session, account, positions, held_syms)

            # Fetch daily regime with graceful fallback to cached regime on Yahoo errors
            regime: Optional[RegimeSnapshot] = None
            try:
                regime = self.refresh_regime()
            except Exception as exc:
                if self._regime is not None:
                    self.log.warning("US regime refresh failed -> using cached regime: %s", exc)
                    regime = self._regime
                elif held_syms:
                    # Still enforce hard stop-loss even if regime fetch fails on cold start
                    sym = held_syms[0]
                    pos = positions[sym]
                    quote = self.broker.get_quote(sym)
                    px = quote.price
                    ret_pct = ((px - pos.avg_price) / pos.avg_price * 100.0) if pos.avg_price > 0 else 0.0
                    sl_limit = self.cfg.hard_sl_ai_pct if self.cfg.strategy_mode == "ai_momentum" else self._hard_sl_for(sym)
                    if ret_pct <= -sl_limit:
                        res = self._execute_sell(
                            sym, pos, px, session,
                            f"EMERGENCY_HARD_SL ({ret_pct:+.2f}% <= -{sl_limit:.1f}%, regime unavailable)",
                            set_cooldown=True, now=now, bid_price=quote.bid, is_urgent_exit=True,
                        )
                        self._save_state()
                        return res
                    raise
                else:
                    raise

            # 0b) AI Live Market-Momentum Mode (LONG / SHORT / CASH)
            if self.cfg.strategy_mode == "ai_momentum":
                return self._tick_ai_momentum(now, session, regime, account, positions, held_syms)

            # 1) Manage open position (trend_flip vs S4b TP/SL/DCA)
            if held_syms:
                sym = held_syms[0]
                pos = positions[sym]
                quote: USQuote = self.broker.get_quote(sym)
                px = quote.price
                ret_pct = ((px - pos.avg_price) / pos.avg_price * 100.0) if pos.avg_price > 0 else 0.0
                max_t = self._max_tranches_for(sym)
                hard_sl = self._hard_sl_for(sym)

                # 1-tf. Trend-Flip mode: hold until 20MA regime flips to opposite symbol
                if self.cfg.strategy_mode == "trend_flip":
                    if regime.target_symbol != sym:
                        res = self._execute_sell(
                            sym,
                            pos,
                            px,
                            session,
                            f"TREND_FLIP ({regime.reason})",
                            bid_price=quote.bid,
                            is_urgent_exit=True,
                        )
                        self._save_state()
                        return res
                    self.last_event = (
                        f"HOLD {sym} {int(pos.quantity)}주 (20MA 추세유지) "
                        f"@ ${px:.2f} (평단 ${pos.avg_price:.2f}, {ret_pct:+.2f}%)"
                    )
                    self._save_state()
                    return {
                        "action": "hold",
                        "session": session.value,
                        "symbol": sym,
                        "price": px,
                        "return_pct": round(ret_pct, 2),
                        "regime": regime.regime,
                    }

                # 1a. Take Profit: fixed (+tp_pct) OR trailing stop after +tp_pct
                if self.peak_price <= 0:
                    self.peak_price = max(pos.avg_price, px)
                elif px > self.peak_price:
                    self.peak_price = px
                dd_from_peak = ((px / self.peak_price) - 1.0) * 100.0 if self.peak_price > 0 else 0.0

                if self.cfg.tp_trailing_stop_pct > 0:
                    if ret_pct >= self.cfg.tp_pct:
                        self.tp_trail_active = True
                    if self.tp_trail_active:
                        tp_floor_pct = min(0.5, self.cfg.tp_pct * 0.25)
                        if dd_from_peak <= -self.cfg.tp_trailing_stop_pct:
                            res = self._execute_sell(
                                sym, pos, px, session,
                                f"TRAILING_TAKE_PROFIT (고점 ${self.peak_price:.2f} 대비 {dd_from_peak:+.2f}% <= -{self.cfg.tp_trailing_stop_pct:.1f}%, 수익률 {ret_pct:+.2f}%)",
                                cooldown_minutes=self.cfg.cooldown_minutes_after_tp,
                                now=now,
                                bid_price=quote.bid,
                            )
                            self._save_state()
                            return res
                        if ret_pct <= tp_floor_pct:
                            res = self._execute_sell(
                                sym, pos, px, session,
                                f"TRAILING_TP_PROFIT_FLOOR (익절활성 +{self.cfg.tp_pct:.1f}% 도달 후 반락 -> 수익보존 {ret_pct:+.2f}% <= +{tp_floor_pct:.2f}%, 고점 ${self.peak_price:.2f})",
                                cooldown_minutes=self.cfg.cooldown_minutes_after_tp,
                                now=now,
                                bid_price=quote.bid,
                            )
                            self._save_state()
                            return res
                elif ret_pct >= self.cfg.tp_pct:
                    res = self._execute_sell(
                        sym, pos, px, session,
                        f"TAKE_PROFIT ({ret_pct:+.2f}% >= +{self.cfg.tp_pct:.1f}%)",
                        cooldown_minutes=self.cfg.cooldown_minutes_after_tp,
                        now=now,
                        bid_price=quote.bid,
                    )
                    self._save_state()
                    return res

                # 1b. Hard Stop-Loss (SOXS immediate inverse guard; SOXL after max tranches)
                is_inverse = sym == self.cfg.bear_symbol
                if ret_pct <= -hard_sl and (is_inverse or self.tranches >= max_t):
                    tag = "INVERSE_STOP_LOSS" if is_inverse else "HARD_STOP_LOSS"
                    res = self._execute_sell(
                        sym,
                        pos,
                        px,
                        session,
                        f"{tag} ({ret_pct:+.2f}% <= -{hard_sl:.1f}%, {self.tranches}/{max_t}차)",
                        set_cooldown=True,
                        now=now,
                        bid_price=quote.bid,
                        is_urgent_exit=True,
                    )
                    self._save_state()
                    return res

                # 1c. DCA Add-on (-5.0% from last buy price)
                if self.tranches < max_t and self.last_buy_price > 0:
                    drop_pct = (px - self.last_buy_price) / self.last_buy_price * 100.0
                    if drop_pct <= -self.cfg.dca_step_pct:
                        skip_res = self._check_entry_quote_safety(sym, quote, session, "DCA")
                        if skip_res is not None:
                            self._save_state()
                            return skip_res
                        res = self._execute_buy(
                            sym,
                            account.cash,
                            account.equity,
                            px,
                            max_t,
                            session,
                            f"DCA {self.tranches + 1}/{max_t}차 (직전가 ${self.last_buy_price:.2f} 대비 {drop_pct:+.2f}%)",
                            ask_price=quote.ask,
                        )
                        self._save_state()
                        return res

                self.last_event = (
                    f"HOLD {sym} {int(pos.quantity)}주 ({self.tranches}/{max_t}차) "
                    f"@ ${px:.2f} (평단 ${pos.avg_price:.2f}, {ret_pct:+.2f}%)"
                )
                self._save_state()
                return {
                    "action": "hold",
                    "session": session.value,
                    "symbol": sym,
                    "price": px,
                    "return_pct": round(ret_pct, 2),
                    "tranches": self.tranches,
                    "max_tranches": max_t,
                }

            # 2) Flat -> Enter according to S4b regime (unless in post-SL cooldown)
            if self._in_cooldown(now):
                self.last_event = f"Cooldown until {self.cooldown_until}"
                self._save_state()
                return {"action": "cooldown", "session": session.value, "until": self.cooldown_until}

            target = regime.target_symbol
            quote = self.broker.get_quote(target)
            skip_res = self._check_entry_quote_safety(target, quote, session, "Entry")
            if skip_res is not None:
                self._save_state()
                return skip_res

            intraday_skip = self._check_intraday_entry_filter(target)
            if intraday_skip is not None:
                self._save_state()
                return intraday_skip

            max_t = self._max_tranches_for(target)
            res = self._execute_buy(
                target,
                account.cash,
                account.equity,
                quote.price,
                max_t,
                session,
                f"1/{max_t}차 진입 | {regime.reason}",
                ask_price=quote.ask,
            )
            self._save_state()
            return res

    def _check_entry_quote_safety(
        self, sym: str, quote: USQuote, session: USMarketSession, label: str
    ) -> Optional[Dict[str, Any]]:
        if (
            not self.cfg.dry_run
            and session != USMarketSession.REGULAR
            and quote.source.startswith("yahoo")
            and not getattr(self.broker, "allow_yahoo_extended_quotes", False)
        ):
            self.last_event = f"{label} skipped ({sym} stale Yahoo fallback in {session.value})"
            return {"action": "stale_quote_skip", "symbol": sym, "source": quote.source}
        if quote.spread_pct > self.cfg.max_spread_pct:
            self.last_event = f"{label} skipped ({sym} spread {quote.spread_pct:.2f}% > {self.cfg.max_spread_pct:.2f}%)"
            return {"action": "spread_skip", "symbol": sym, "spread_pct": quote.spread_pct}
        return None

    def _check_intraday_entry_filter(self, sym: str) -> Optional[Dict[str, Any]]:
        """Guard 1st entry against 5m RSI overbought spikes and falling-knife candles."""
        if not self.cfg.entry_intraday_filter:
            return None
        try:
            closes = self._intraday_closes_fn(sym)
        except Exception as exc:
            self.log.warning("US 5m intraday filter fetch failed for %s (allowing entry): %s", sym, exc)
            return None
        if len(closes) < 16:
            return None
        rsi_5m = compute_rsi(closes[-60:], 14)
        ema5_5m = _calc_ema_last(closes[-30:], 5)
        last_px = float(closes[-1])
        prev_px = float(closes[-2])
        if rsi_5m > self.cfg.entry_intraday_rsi_max:
            self.last_event = (
                f"Entry wait ({sym} 5분봉 과열 RSI {rsi_5m:.1f} > {self.cfg.entry_intraday_rsi_max:.0f})"
            )
            return {"action": "intraday_overbought_skip", "symbol": sym, "rsi_5m": rsi_5m}
        if last_px < ema5_5m and last_px < prev_px:
            self.last_event = (
                f"Entry wait ({sym} 5분봉 하락 칼날: ${last_px:.2f} < EMA5 ${ema5_5m:.2f}, RSI {rsi_5m:.1f})"
            )
            return {
                "action": "intraday_falling_skip",
                "symbol": sym,
                "price_5m": last_px,
                "ema5_5m": ema5_5m,
                "rsi_5m": rsi_5m,
            }
        return None

    # -- US 1x R8 Volatility-Adjusted Dual-Momentum Rotation -------------
    def _get_rotation_daily_closes_and_last_date(
        self, symbol: str
    ) -> tuple[List[float], Optional[str]]:
        now_ts = time.time()
        cached = self._rotation_daily_cache.get(symbol)
        if cached and (now_ts - cached[0]) < self.cfg.regime_refresh_seconds:
            return cached[1], cached[2]
        if self._uses_default_daily:
            pairs = fetch_yahoo_daily_closes_with_dates(symbol, range_str=self._default_daily_range)
            closes = [c for _, c in pairs]
            dates = [d for d, _ in pairs]
            last_dt = dates[-1] if dates else None
            self._rotation_daily_dates_cache[symbol] = dates
        else:
            closes = self._daily_closes_fn(symbol)
            last_dt = None
            self._rotation_daily_dates_cache.pop(symbol, None)
        self._rotation_daily_cache[symbol] = (now_ts, closes, last_dt)
        return closes, last_dt

    def _get_rotation_daily_closes(self, symbol: str) -> List[float]:
        closes, _ = self._get_rotation_daily_closes_and_last_date(symbol)
        return closes

    def _get_completed_daily_series_with_dates(
        self, symbol: str, ref_today: str
    ) -> tuple[List[float], Optional[List[str]]]:
        hist, last_dt = self._get_rotation_daily_closes_and_last_date(symbol)
        raw_dates = self._rotation_daily_dates_cache.get(symbol)
        if last_dt is not None and last_dt == ref_today and len(hist) > 1:
            closes = list(hist[:-1])
            dates = list(raw_dates[:-1]) if (raw_dates and len(raw_dates) == len(hist)) else None
        else:
            closes = list(hist)
            dates = list(raw_dates) if (raw_dates and len(raw_dates) == len(hist)) else None
        return closes, dates

    @staticmethod
    def _calc_efficiency_ratio(series: List[float], period: int = 20) -> float:
        if len(series) < period + 1:
            return 0.5
        net = abs(series[-1] - series[-(period + 1)])
        path = sum(abs(series[j] - series[j - 1]) for j in range(len(series) - period, len(series)))
        return (net / path) if path > 1e-12 else 0.0

    @staticmethod
    def _aligned_daily_returns(
        sym_closes: List[float],
        sym_dates: Optional[List[str]],
        ref_closes: List[float],
        ref_dates: Optional[List[str]],
        period: int = 60,
    ) -> tuple[List[float], List[float]]:
        if sym_dates and ref_dates:
            ref_map = {d: c for d, c in zip(ref_dates, ref_closes) if c > 0}
            aligned_s: List[float] = []
            aligned_r: List[float] = []
            for d, sc in zip(sym_dates, sym_closes):
                rc = ref_map.get(d)
                if sc > 0 and rc is not None:
                    aligned_s.append(sc)
                    aligned_r.append(rc)
        else:
            n = min(len(sym_closes), len(ref_closes))
            aligned_s = [float(x) for x in sym_closes[-n:]]
            aligned_r = [float(x) for x in ref_closes[-n:]]
        if len(aligned_s) < 16:
            return [], []
        use_n = min(len(aligned_s) - 1, period)
        rs: List[float] = []
        rr: List[float] = []
        start_k = len(aligned_s) - use_n
        for k in range(start_k, len(aligned_s)):
            s0, s1 = aligned_s[k - 1], aligned_s[k]
            r0, r1 = aligned_r[k - 1], aligned_r[k]
            if s0 > 0 and s1 > 0 and r0 > 0 and r1 > 0:
                rs.append((s1 / s0) - 1.0)
                rr.append((r1 / r0) - 1.0)
        return rs, rr

    @classmethod
    def _calc_beta_and_corr(
        cls,
        sym_closes: List[float],
        sym_dates: Optional[List[str]],
        bench_closes: List[float],
        bench_dates: Optional[List[str]],
        oil_closes: Optional[List[float]] = None,
        oil_dates: Optional[List[str]] = None,
        period: int = 60,
    ) -> tuple[float, float]:
        beta = 1.0
        rs_b, rb = cls._aligned_daily_returns(sym_closes, sym_dates, bench_closes, bench_dates, period)
        if len(rs_b) >= 15:
            ms = sum(rs_b) / len(rs_b)
            mb = sum(rb) / len(rb)
            cov = sum((a - ms) * (b - mb) for a, b in zip(rs_b, rb))
            var_b = sum((b - mb) ** 2 for b in rb)
            if var_b > 1e-12:
                beta = cov / var_b

        oil_corr = 0.0
        if oil_closes:
            rs_o, ro = cls._aligned_daily_returns(sym_closes, sym_dates, oil_closes, oil_dates, period)
            if len(rs_o) >= 15:
                ms2 = sum(rs_o) / len(rs_o)
                mo2 = sum(ro) / len(ro)
                cov2 = sum((a - ms2) * (b - mo2) for a, b in zip(rs_o, ro))
                vs2 = sum((a - ms2) ** 2 for a in rs_o)
                vo2 = sum((b - mo2) ** 2 for b in ro)
                if vs2 > 1e-12 and vo2 > 1e-12:
                    oil_corr = cov2 / math.sqrt(vs2 * vo2)
        return beta, oil_corr

    def _evaluate_oil_regime(self, today_et: Optional[str] = None) -> Dict[str, Any]:
        """Evaluate WTI Oil $80 stateful hysteresis + 20MA/60MA structural trend regime."""
        ref_today = today_et or self._now_fn().astimezone(_ET).strftime("%Y-%m-%d")
        if not self.cfg.oil_filter_enabled:
            snap = {
                "enabled": False,
                "symbol": self.cfg.oil_symbol,
                "oil_high_regime": False,
                "stage": 1,
                "stage_label": "DISABLED",
                "exposure_scale": 1.0,
                "beta_tilt": 0.0,
                "wti_rising": False,
                "struct_uptrend": False,
                "updated_at": self._now_fn().astimezone(_KST).isoformat(),
            }
            self._oil_snapshot = snap
            return snap

        sma_n = max(1, int(self.cfg.oil_sma_days))
        fast_n = max(5, int(self.cfg.oil_fast_ma_period))
        slow_n = max(fast_n + 1, int(self.cfg.oil_slow_ma_period))
        try:
            raw_series, _ = self._get_completed_daily_series_with_dates(self.cfg.oil_symbol, ref_today)
            pos_series = [float(c) for c in raw_series if c is not None and float(c) > 0]
            if len(pos_series) < fast_n + 1:
                raise RuntimeError(f"Insufficient {self.cfg.oil_symbol} bars: {len(pos_series)}")

            wti_close = pos_series[-1]
            wti_sma = sum(pos_series[-sma_n:]) / min(len(pos_series), sma_n)
            wti_ma20 = sum(pos_series[-fast_n:]) / min(len(pos_series), fast_n)
            wti_ma60 = sum(pos_series[-slow_n:]) / min(len(pos_series), slow_n)
            roc20_pct = (
                ((wti_close / pos_series[-21]) - 1.0) * 100.0
                if (len(pos_series) >= 21 and pos_series[-21] > 0)
                else 0.0
            )

            prev_high = self.oil_high_regime
            if not self.oil_high_regime and wti_sma >= self.cfg.oil_high_enter:
                self.oil_high_regime = True
            elif self.oil_high_regime and wti_sma <= self.cfg.oil_high_exit:
                self.oil_high_regime = False
            if self.oil_high_regime != prev_high:
                self.log.info(
                    "US_OIL_REGIME transition %s -> %s (%s %dd_SMA=$%.2f, enter=$%.1f/exit=$%.1f)",
                    "HIGH" if prev_high else "LOW",
                    "HIGH" if self.oil_high_regime else "LOW",
                    self.cfg.oil_symbol,
                    sma_n,
                    wti_sma,
                    self.cfg.oil_high_enter,
                    self.cfg.oil_high_exit,
                )
                self._save_state()

            wti_rising = wti_sma > wti_ma20
            struct_uptrend = (wti_ma20 > wti_ma60) and wti_rising

            if not self.oil_high_regime:
                if (
                    wti_sma >= self.cfg.oil_pre_spike_floor
                    and roc20_pct >= self.cfg.oil_pre_spike_roc20_pct
                    and wti_rising
                ):
                    stage = 2
                    stage_label = "STAGE2_PRE_SPIKE"
                    exp_scale = self.cfg.oil_stage2_scale
                    beta_tilt = 0.25
                else:
                    stage = 1
                    stage_label = "STAGE1_LOW_OIL"
                    exp_scale = 1.0
                    beta_tilt = 0.0
            else:
                if struct_uptrend:
                    stage = 4
                    stage_label = "STAGE4_HIGH_OIL_SHOCK"
                    exp_scale = self.cfg.oil_stage4_scale
                    beta_tilt = 1.15
                else:
                    stage = 3
                    stage_label = "STAGE3_HIGH_OIL_COOLING"
                    exp_scale = self.cfg.oil_stage3_scale
                    beta_tilt = 0.55

            snap = {
                "enabled": True,
                "symbol": self.cfg.oil_symbol,
                "source": "primary",
                "wti_close": round(wti_close, 2),
                "wti_sma": round(wti_sma, 2),
                "wti_ma_fast": round(wti_ma20, 2),
                "wti_ma_slow": round(wti_ma60, 2),
                "roc20_pct": round(roc20_pct, 2),
                "oil_high_regime": self.oil_high_regime,
                "stage": stage,
                "stage_label": stage_label,
                "exposure_scale": round(float(exp_scale), 2),
                "beta_tilt": round(float(beta_tilt), 2),
                "wti_rising": wti_rising,
                "struct_uptrend": struct_uptrend,
                "updated_at": self._now_fn().astimezone(_KST).isoformat(),
            }
            self._oil_snapshot = snap
            return snap
        except Exception as exc:
            self.log.warning("US oil regime fetch failed for %s -> fallback: %s", self.cfg.oil_symbol, exc)
            if self._oil_snapshot is not None and self._oil_snapshot.get("enabled"):
                cached_snap = dict(self._oil_snapshot)
                cached_snap["source"] = "cached_fallback"
                cached_snap["fallback_error"] = str(exc)[:120]
                self._oil_snapshot = cached_snap
                return cached_snap

            # Cold-start fallback: preserve persisted oil_high_regime; use USO only for relative trend direction
            wti_rising = False
            struct_uptrend = False
            if self.cfg.oil_fallback_symbol:
                try:
                    fb_raw, _ = self._get_completed_daily_series_with_dates(self.cfg.oil_fallback_symbol, ref_today)
                    fb_pos = [float(c) for c in fb_raw if c is not None and float(c) > 0]
                    if len(fb_pos) >= fast_n + 1:
                        fb_sma = sum(fb_pos[-sma_n:]) / min(len(fb_pos), sma_n)
                        fb_ma20 = sum(fb_pos[-fast_n:]) / min(len(fb_pos), fast_n)
                        fb_ma60 = sum(fb_pos[-slow_n:]) / min(len(fb_pos), slow_n)
                        wti_rising = fb_sma > fb_ma20
                        struct_uptrend = (fb_ma20 > fb_ma60) and wti_rising
                except Exception as fb_exc:
                    self.log.warning("US oil fallback (%s) also failed: %s", self.cfg.oil_fallback_symbol, fb_exc)

            if self.oil_high_regime:
                stage = 4 if struct_uptrend else 3
                stage_label = "STAGE4_HIGH_OIL_SHOCK" if struct_uptrend else "STAGE3_HIGH_OIL_COOLING"
                exp_scale = self.cfg.oil_stage4_scale if struct_uptrend else self.cfg.oil_stage3_scale
                beta_tilt = 1.15 if struct_uptrend else 0.55
            else:
                stage = 1
                stage_label = "STAGE1_LOW_OIL"
                exp_scale = 1.0
                beta_tilt = 0.0
            snap = {
                "enabled": True,
                "symbol": self.cfg.oil_symbol,
                "source": "persisted_state_fallback",
                "fallback_error": str(exc)[:120],
                "oil_high_regime": self.oil_high_regime,
                "stage": stage,
                "stage_label": stage_label,
                "exposure_scale": round(float(exp_scale), 2),
                "beta_tilt": round(float(beta_tilt), 2),
                "wti_rising": wti_rising,
                "struct_uptrend": struct_uptrend,
                "updated_at": self._now_fn().astimezone(_KST).isoformat(),
            }
            self._oil_snapshot = snap
            return snap

    def _active_r8_universe(self, oil_high_active: bool) -> List[str]:
        active = list(self.cfg.rotation_universe)
        if oil_high_active:
            for s in self.cfg.oil_high_extra_universe:
                if s and s not in active:
                    active.append(s)
        return active

    def score_us_1x_r8(
        self,
        today_et: Optional[str] = None,
        oil_snap: Optional[Dict[str, Any]] = None,
    ) -> List[Dict[str, Any]]:
        """Score the 1x US sector ETF universe (supports V2 Multi-Factor Quant Play & Oil-$80 Beta Gating)."""
        rankings: List[Dict[str, Any]] = []
        ma_n = max(10, int(self.cfg.rotation_ma_days))
        ref_today = today_et or self._now_fn().astimezone(_ET).strftime("%Y-%m-%d")
        if oil_snap is None and self.cfg.oil_filter_enabled:
            oil_snap = self._evaluate_oil_regime(today_et=ref_today)
        oil_high_on = bool(self.cfg.oil_filter_enabled and oil_snap and oil_snap.get("oil_high_regime"))
        quant_on = bool(self.cfg.quant_play_enabled)

        active_univ = self._active_r8_universe(oil_high_on)
        eval_syms = list(active_univ)
        if (
            self.active_symbol
            and self.active_symbol not in eval_syms
            and self.active_symbol != self.cfg.safe_symbol
        ):
            eval_syms.append(self.active_symbol)

        # Pre-load benchmark (SPY), WTI oil (CL=F), and safe-asset (SGOV/BIL) series when Quant/Oil features are active
        bench_closes: List[float] = []
        bench_dates: Optional[List[str]] = None
        oil_closes: List[float] = []
        oil_dates: Optional[List[str]] = None
        if quant_on or oil_high_on:
            try:
                bench_closes, bench_dates = self._get_completed_daily_series_with_dates(
                    self.cfg.quant_benchmark_symbol, ref_today
                )
            except Exception as exc:
                self.log.warning("Quant benchmark (%s) fetch failed: %s", self.cfg.quant_benchmark_symbol, exc)
            if self.cfg.oil_filter_enabled:
                try:
                    oil_closes, oil_dates = self._get_completed_daily_series_with_dates(self.cfg.oil_symbol, ref_today)
                except Exception:
                    oil_closes, oil_dates = [], None

        safe_hurdle_pct = 0.0
        if quant_on and self.cfg.quant_beat_safe_hurdle and self.cfg.safe_symbol:
            try:
                shist, slast_dt = self._get_rotation_daily_closes_and_last_date(self.cfg.safe_symbol)
                s_series = list(shist[:-1]) if (slast_dt is not None and slast_dt == ref_today and len(shist) > 1) else list(shist)
                try:
                    sq = self.broker.get_quote(self.cfg.safe_symbol)
                    if sq and sq.price > 0:
                        s_series = s_series + [sq.price]
                except Exception:
                    pass
                if len(s_series) >= 127:
                    sr21 = ((s_series[-1] / s_series[-22]) - 1.0) * 100.0
                    sr63 = ((s_series[-1] / s_series[-64]) - 1.0) * 100.0
                    sr126 = ((s_series[-1] / s_series[-127]) - 1.0) * 100.0
                    safe_hurdle_pct = max(0.0, 0.45 * sr21 + 0.35 * sr63 + 0.20 * sr126)
                elif len(s_series) >= 64:
                    sr21 = ((s_series[-1] / s_series[-22]) - 1.0) * 100.0
                    sr63 = ((s_series[-1] / s_series[-64]) - 1.0) * 100.0
                    safe_hurdle_pct = max(0.0, (0.45 / 0.80) * sr21 + (0.35 / 0.80) * sr63)
            except Exception as exc:
                self.log.debug("Safe hurdle (%s) calc fallback to 0%%: %s", self.cfg.safe_symbol, exc)

        overheat_cap = self.cfg.quant_overheat_21d_pct if quant_on else self.cfg.rotation_overheat_21d_pct

        for sym in eval_syms:
            in_universe = sym in active_univ
            try:
                hist, last_dt = self._get_rotation_daily_closes_and_last_date(sym)
                quote: USQuote = self.broker.get_quote(sym)
                live_px = quote.price
                if live_px <= 0:
                    continue
                if last_dt is None or last_dt == ref_today:
                    series = list(hist[:-1]) + [live_px]
                else:
                    series = list(hist) + [live_px]
                if len(series) < max(ma_n, 64):
                    continue
                ma_val = sum(series[-ma_n:]) / ma_n
                r21 = ((live_px / series[-22]) - 1.0) * 100.0
                r63 = ((live_px / series[-64]) - 1.0) * 100.0
                r126: Optional[float] = None
                if quant_on:
                    if len(series) >= 127:
                        r126 = ((live_px / series[-127]) - 1.0) * 100.0
                        blend_mom = 0.45 * r21 + 0.35 * r63 + 0.20 * r126
                    else:
                        blend_mom = (0.45 / 0.80) * r21 + (0.35 / 0.80) * r63
                else:
                    blend_mom = 0.5 * r21 + 0.5 * r63

                # 20-day annualized realized volatility
                drets = [(series[j] / series[j - 1]) - 1.0 for j in range(len(series) - 20, len(series))]
                mean_r = sum(drets) / len(drets)
                var_r = sum((x - mean_r) ** 2 for x in drets) / max(1, len(drets) - 1)
                vol20 = max(0.08, math.sqrt(var_r) * math.sqrt(252.0))
                score = (blend_mom / 100.0) / vol20

                er20: Optional[float] = None
                beta_60d: Optional[float] = None
                oil_corr_60d: Optional[float] = None
                is_oil_hedge = False

                if quant_on:
                    er20 = self._calc_efficiency_ratio(series, 20)
                    if blend_mom > 0 and self.cfg.quant_er_weight > 0:
                        w_er = self.cfg.quant_er_weight
                        score *= (1.0 - w_er) + w_er * (2.0 * er20)

                if (quant_on or oil_high_on) and bench_closes:
                    comp_closes, comp_dates = self._get_completed_daily_series_with_dates(sym, ref_today)
                    beta_60d, oil_corr_60d = self._calc_beta_and_corr(
                        comp_closes,
                        comp_dates,
                        bench_closes,
                        bench_dates,
                        oil_closes if oil_closes else None,
                        oil_dates,
                        period=60,
                    )
                    if oil_high_on and oil_snap is not None:
                        clamped_beta = max(0.45, min(2.00, beta_60d))
                        is_oil_hedge = bool(oil_snap.get("wti_rising")) and (
                            oil_corr_60d >= self.cfg.oil_hedge_min_corr
                        )
                        if score > 0:
                            if is_oil_hedge:
                                score *= 1.0 + 0.35 * min(0.70, oil_corr_60d)
                            else:
                                tilt = float(oil_snap.get("beta_tilt", 0.0))
                                if tilt > 0:
                                    score /= clamped_beta ** (0.75 * tilt)

                reasons: List[str] = []
                if not in_universe:
                    reasons.append("유니버스 교체 제외(청산 대상)")
                entry_ma_floor = ma_val * (1.0 + max(0.0, float(self.cfg.r8_ma_entry_buf_pct)) / 100.0)
                if sym == self.active_symbol:
                    exit_ma_floor = ma_val * (1.0 - max(0.0, float(self.cfg.r8_ma_exit_buf_pct)) / 100.0)
                    if live_px < exit_ma_floor:
                        reasons.append(f"{ma_n}MA 이탈(${live_px:.2f}<${exit_ma_floor:.2f})")
                elif live_px < entry_ma_floor:
                    reasons.append(f"{ma_n}MA 이탈(${live_px:.2f}<${entry_ma_floor:.2f})")
                if quant_on and self.cfg.quant_beat_safe_hurdle:
                    if blend_mom <= safe_hurdle_pct:
                        reasons.append(f"단기채허들 미달({blend_mom:+.1f}%<={safe_hurdle_pct:+.1f}%)")
                elif blend_mom <= 0:
                    reasons.append(f"복합모멘텀 음수({blend_mom:+.1f}%)")
                if overheat_cap > 0 and r21 >= overheat_cap:
                    reasons.append(f"단기과열(21d {r21:+.1f}%>={overheat_cap:.0f}%)")
                if (
                    oil_high_on
                    and oil_snap is not None
                    and int(oil_snap.get("stage", 1)) == 4
                    and beta_60d is not None
                    and not is_oil_hedge
                    and beta_60d > self.cfg.oil_high_max_beta
                ):
                    reasons.append(f"고유가 고베타 제한(Beta60 {beta_60d:.2f}>{self.cfg.oil_high_max_beta:.2f})")

                eligible = len(reasons) == 0
                row: Dict[str, Any] = {
                    "symbol": sym,
                    "price": round(live_px, 4),
                    "bid": round(quote.bid, 4),
                    "ask": round(quote.ask, 4),
                    "ma50": round(ma_val, 2),
                    "ret21_pct": round(r21, 2),
                    "ret63_pct": round(r63, 2),
                    "blend_mom_pct": round(blend_mom, 2),
                    "vol20_pct": round(vol20 * 100.0, 1),
                    "score": round(score, 4),
                    "eligible": eligible,
                    "reason": "적격" if eligible else ", ".join(reasons),
                }
                if r126 is not None:
                    row["ret126_pct"] = round(r126, 2)
                if er20 is not None:
                    row["er20"] = round(er20, 3)
                if beta_60d is not None:
                    row["beta_60d"] = round(beta_60d, 2)
                if oil_corr_60d is not None:
                    row["oil_corr_60d"] = round(oil_corr_60d, 2)
                if quant_on and self.cfg.quant_beat_safe_hurdle:
                    row["safe_hurdle_pct"] = round(safe_hurdle_pct, 2)
                rankings.append(row)
            except Exception as exc:
                self.log.warning("US 1x R8 score failed for %s: %s", sym, exc)
        rankings.sort(key=lambda x: (x["eligible"], x["score"]), reverse=True)
        self.last_rankings = [r for r in rankings if r["symbol"] in active_univ]
        return rankings

    def _r8_vol_stop_multiplier(self, symbol: str, ref_today: str, fallback_vol_pct: Optional[float] = None) -> float:
        if not (self.cfg.quant_play_enabled and self.cfg.quant_vol_scaled_stops):
            return 1.0
        vol20_dec = (fallback_vol_pct / 100.0) if (fallback_vol_pct and fallback_vol_pct > 0) else 0.0
        if vol20_dec <= 0:
            try:
                comp, _ = self._get_completed_daily_series_with_dates(symbol, ref_today)
                if len(comp) >= 21:
                    drets = [(comp[j] / comp[j - 1]) - 1.0 for j in range(len(comp) - 20, len(comp))]
                    mean_r = sum(drets) / len(drets)
                    var_r = sum((x - mean_r) ** 2 for x in drets) / max(1, len(drets) - 1)
                    vol20_dec = max(0.08, math.sqrt(var_r) * math.sqrt(252.0))
            except Exception:
                vol20_dec = 0.22
        if vol20_dec <= 0:
            return 1.0
        return max(1.0, min(1.8, vol20_dec / 0.22))

    def _tick_us_1x_r8(
        self,
        now: datetime,
        today_et: str,
        session: USMarketSession,
        account: Any,
        positions: Dict[str, Position],
        held_syms: List[str],
        oil_snap: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        if oil_snap is None and self.cfg.oil_filter_enabled:
            oil_snap = self._evaluate_oil_regime(today_et=today_et)
        oil_high_on = bool(self.cfg.oil_filter_enabled and oil_snap and oil_snap.get("oil_high_regime"))
        active_univ = self._active_r8_universe(oil_high_on)

        rankings = self.score_us_1x_r8(today_et=today_et, oil_snap=oil_snap)
        rank_map = {r["symbol"]: r for r in rankings}
        eligible = [
            r for r in rankings
            if r["eligible"] and self.stop_cooldown_dates.get(r["symbol"]) != today_et
        ]
        top1 = eligible[0] if eligible else None
        safe_sym = self.cfg.safe_symbol

        # 1) Manage held position
        if held_syms:
            sym = held_syms[0]
            pos = positions[sym]
            is_safe = bool(safe_sym and sym == safe_sym)

            if is_safe:
                # Holding SGOV/BIL (safe asset): exit as soon as an eligible offensive leader emerges
                if top1 is not None:
                    q = self.broker.get_quote(sym)
                    res = self._execute_sell(
                        sym, pos, q.price, session,
                        f"R8_RISK_ON ({sym} -> {top1['symbol']} score={top1['score']:.2f}, 1m={top1['ret21_pct']:+.1f}%/3m={top1['ret63_pct']:+.1f}%)",
                        bid_price=q.bid,
                    )
                    self._save_state()
                    return res
                q = self.broker.get_quote(sym)
                self.last_event = f"HOLD SAFE {sym} {int(pos.quantity)}주 @ ${q.price:.2f} (적격 공격 ETF 없음 -> 안전자산 대기)"
                self._save_state()
                return {"action": "hold_safe", "session": session.value, "symbol": sym, "price": q.price}

            # Holding an offensive sector ETF (including any retired symbol or high-oil extra overlay symbol)
            if sym not in active_univ:
                if sym in self.cfg.oil_high_extra_universe:
                    sc_extra = rank_map.get(sym)
                    ma_broken = sc_extra is not None and float(sc_extra["price"]) < float(sc_extra["ma50"])
                    if len(self.held_dates) >= max(1, int(self.cfg.oil_low_return_days)) or sc_extra is None or ma_broken:
                        q_out = self.broker.get_quote(sym)
                        next_dest = top1["symbol"] if top1 is not None else (safe_sym or "CASH")
                        res = self._execute_sell(
                            sym, pos, q_out.price, session,
                            f"R8_OIL_LOW_RETURN ({sym} 고유가 해제 복귀 -> {next_dest} 교체 청산)",
                            bid_price=q_out.bid,
                        )
                        self._save_state()
                        return res
                else:
                    q_out = self.broker.get_quote(sym)
                    next_dest = top1["symbol"] if top1 is not None else (safe_sym or "CASH")
                    res = self._execute_sell(
                        sym, pos, q_out.price, session,
                        f"R8_UNIVERSE_SWAP_OUT ({sym} 유니버스 제외 -> {next_dest} 교체 청산)",
                        bid_price=q_out.bid,
                    )
                    self._save_state()
                    return res

            sc = rank_map.get(sym)
            if sc is None:
                self.last_event = f"HOLD {sym}: score unavailable, skipping exit evaluation"
                self._save_state()
                return {"action": "hold", "session": session.value, "symbol": sym}

            px = float(sc["price"])
            bid = float(sc["bid"])
            ma_val = float(sc["ma50"])
            ret_pct = ((px - pos.avg_price) / pos.avg_price * 100.0) if pos.avg_price > 0 else 0.0
            if self.peak_price <= 0:
                self.peak_price = max(pos.avg_price, px)
            elif px > self.peak_price:
                self.peak_price = px
            dd_from_peak = ((px / self.peak_price) - 1.0) * 100.0 if self.peak_price > 0 else 0.0

            v_mult = self._r8_vol_stop_multiplier(sym, today_et, float(sc.get("vol20_pct", 0.0)))
            eff_hard_sl = self.cfg.r8_hard_sl_pct * v_mult
            eff_trail_sl = self.cfg.r8_trailing_stop_pct * v_mult

            # 1a. Hard Stop-Loss (intraday protection, vol-scaled when Smart R8+ enabled)
            if eff_hard_sl > 0 and ret_pct <= -eff_hard_sl:
                res = self._execute_sell(
                    sym, pos, px, session,
                    f"R8_HARD_SL (평단 ${pos.avg_price:.2f} 대비 {ret_pct:+.2f}% <= -{eff_hard_sl:.1f}%)",
                    bid_price=bid,
                    is_urgent_exit=True,
                    cooldown_today=today_et,
                )
                self._save_state()
                return res

            # 1b. Trailing Stop (close-based when Smart R8+ vol_scaled_stops active to filter intraday noise wicks)
            comp_c_for_stops: Optional[List[float]] = None
            if eff_trail_sl > 0:
                if self.cfg.quant_play_enabled and self.cfg.quant_vol_scaled_stops:
                    # Only evaluate completed-close trailing stop after >= 2 held trading days
                    # so Day-1 entry never compares against pre-entry yesterday's close!
                    if len(self.held_dates) >= 2:
                        comp_c_for_stops, _ = self._get_completed_daily_series_with_dates(sym, today_et)
                        last_cl = float(comp_c_for_stops[-1]) if comp_c_for_stops else px
                        if self.r8_close_peak <= 0:
                            self.r8_close_peak = max(pos.avg_price, last_cl)
                        elif last_cl > self.r8_close_peak:
                            self.r8_close_peak = last_cl
                        close_dd = ((last_cl / self.r8_close_peak) - 1.0) * 100.0 if self.r8_close_peak > 0 else 0.0
                        if close_dd <= -eff_trail_sl:
                            res = self._execute_sell(
                                sym, pos, px, session,
                                f"R8_TRAILING_STOP (종가고점 ${self.r8_close_peak:.2f} 대비 종가 ${last_cl:.2f} {close_dd:+.2f}% <= -{eff_trail_sl:.1f}%)",
                                bid_price=bid,
                                is_urgent_exit=True,
                                cooldown_today=today_et,
                            )
                            self._save_state()
                            return res
                elif dd_from_peak <= -eff_trail_sl:
                    res = self._execute_sell(
                        sym, pos, px, session,
                        f"R8_TRAILING_STOP (고점 ${self.peak_price:.2f} 대비 {dd_from_peak:+.2f}% <= -{eff_trail_sl:.1f}%)",
                        bid_price=bid,
                        is_urgent_exit=True,
                        cooldown_today=today_et,
                    )
                    self._save_state()
                    return res

            # 1c. Exit on 50MA trend break (completed-close + buffer when r8_ma_close_based=True to prevent intraday whipsaws)
            ma_exit_floor = ma_val * (1.0 - max(0.0, float(self.cfg.r8_ma_exit_buf_pct)) / 100.0)
            if self.cfg.r8_ma_close_based:
                if len(self.held_dates) >= 2:
                    if comp_c_for_stops is None:
                        comp_c_for_stops, _ = self._get_completed_daily_series_with_dates(sym, today_et)
                    ma_ref_px = float(comp_c_for_stops[-1]) if comp_c_for_stops else px
                    ma_ref_val = (
                        sum(comp_c_for_stops[-self.cfg.rotation_ma_days :]) / self.cfg.rotation_ma_days
                        if (comp_c_for_stops and len(comp_c_for_stops) >= self.cfg.rotation_ma_days)
                        else ma_val
                    )
                    ma_close_floor = ma_ref_val * (1.0 - max(0.0, float(self.cfg.r8_ma_exit_buf_pct)) / 100.0)
                    if ma_ref_px < ma_close_floor:
                        res = self._execute_sell(
                            sym, pos, px, session,
                            f"R8_MA{self.cfg.rotation_ma_days}_BREAK (종가 ${ma_ref_px:.2f} < MA{self.cfg.rotation_ma_days} ${ma_ref_val:.2f} -{self.cfg.r8_ma_exit_buf_pct:.1f}% 버퍼 ${ma_close_floor:.2f})",
                            bid_price=bid,
                            is_urgent_exit=True,
                            cooldown_today=today_et,
                        )
                        self._save_state()
                        return res
            elif px < ma_exit_floor:
                res = self._execute_sell(
                    sym, pos, px, session,
                    f"R8_MA{self.cfg.rotation_ma_days}_BREAK (${px:.2f} < MA{self.cfg.rotation_ma_days} ${ma_val:.2f})",
                    bid_price=bid,
                    is_urgent_exit=True,
                    cooldown_today=today_et,
                )
                self._save_state()
                return res

            # 1d. Periodic rotation after holding >= rotation_rebalance_days (default 10 trading days)
            if len(self.held_dates) >= self.cfg.rotation_rebalance_days:
                if top1 is None:
                    res = self._execute_sell(
                        sym, pos, px, session,
                        f"R8_RISK_OFF ({len(self.held_dates)}거래일 보유, 적격 공격 ETF 없음 -> {safe_sym or 'CASH'})",
                        bid_price=bid,
                    )
                    self._save_state()
                    return res
                if top1["symbol"] != sym:
                    cur_score = float(sc["score"]) if sc.get("eligible") else -999.0
                    hyst_ratio = self.cfg.quant_hysteresis_ratio if self.cfg.quant_play_enabled else 1.0
                    if cur_score <= 0 or float(top1["score"]) >= cur_score * hyst_ratio:
                        res = self._execute_sell(
                            sym, pos, px, session,
                            f"R8_ROTATE_OUT ({len(self.held_dates)}거래일 보유 -> 새 1등 {top1['symbol']} score={top1['score']:.2f} vs {sym} {sc['score']:.2f})",
                            bid_price=bid,
                        )
                        self._save_state()
                        return res

            self.last_event = (
                f"HOLD {sym} {int(pos.quantity)}주 @ ${px:.2f} (평단 ${pos.avg_price:.2f}, {ret_pct:+.2f}%, "
                f"고점대비 {dd_from_peak:+.2f}%, MA{self.cfg.rotation_ma_days} ${ma_val:.2f}, {len(self.held_dates)}/{self.cfg.rotation_rebalance_days}일차)"
            )
            self._save_state()
            return {
                "action": "hold",
                "session": session.value,
                "symbol": sym,
                "price": px,
                "return_pct": round(ret_pct, 2),
                "dd_from_peak_pct": round(dd_from_peak, 2),
                "held_days": len(self.held_dates),
                "score": sc["score"],
            }

        # 2) Flat -> Enter Top-1 eligible ETF (always 100% budget), or safe_symbol (SGOV/BIL) if none eligible
        if top1 is not None:
            target = str(top1["symbol"])
            quote = self.broker.get_quote(target)
            skip_res = self._check_entry_quote_safety(target, quote, session, "R8 Entry")
            if skip_res is not None:
                self._save_state()
                return skip_res
            res = self._execute_buy(
                target,
                account.cash,
                account.equity,
                quote.price,
                1,
                session,
                f"R8 TOP1 진입 | score={top1['score']:.2f} (1m {top1['ret21_pct']:+.1f}% / 3m {top1['ret63_pct']:+.1f}%, vol {top1['vol20_pct']:.0f}%)",
                ask_price=quote.ask,
                exposure_scale=1.0,
            )
            self._save_state()
            return res

        if safe_sym:
            quote = self.broker.get_quote(safe_sym)
            res = self._execute_buy(
                safe_sym,
                account.cash,
                account.equity,
                quote.price,
                1,
                session,
                f"R8 SAFE 진입 (적격 공격 ETF 없음 -> {safe_sym} 안전자산 대피)",
                ask_price=quote.ask,
                exposure_scale=1.0,
            )
            self._save_state()
            return res

        self.last_event = "R8 적격 ETF 없음 -> 100% USD 현금 관망"
        self._save_state()
        return {"action": "cash_wait", "session": session.value}

    def _evaluate_h1_regime(self, today_et: Optional[str] = None) -> Dict[str, Any]:
        """Evaluate H1 3x Bull trend-ride regime on completed daily closes: MA10 > MA20 and close >= MA20 and close >= MA60."""
        fast_n = max(2, int(self.cfg.h1_fast_ma_period))
        mid_n = max(fast_n + 1, int(self.cfg.h1_mid_ma_period))
        slow_n = max(mid_n + 1, int(self.cfg.h1_slow_ma_period))
        closes, last_dt = self._get_rotation_daily_closes_and_last_date(self.cfg.regime_symbol)
        ref_today = today_et or self._now_fn().astimezone(_ET).strftime("%Y-%m-%d")
        # Exclude today's unclosed Yahoo intraday bar so H1 evaluates strictly on completed daily closes
        series = list(closes[:-1]) if (last_dt is not None and last_dt == ref_today) else list(closes)
        if len(series) < slow_n:
            raise RuntimeError(
                f"Insufficient daily bars for H1 regime {self.cfg.regime_symbol}: {len(series)} < {slow_n}"
            )
        rc = float(series[-1])
        ma_fast = sum(series[-fast_n:]) / fast_n
        ma_mid = sum(series[-mid_n:]) / mid_n
        ma_slow = sum(series[-slow_n:]) / slow_n
        rsi = compute_rsi(series, self.cfg.regime_rsi_period)

        h1_bull = (ma_fast > ma_mid) and (rc >= ma_mid) and (rc >= ma_slow)
        h1_dead_cross = ma_fast < ma_mid
        h1_nml_exit = bool(self.cfg.h1_nml_exit and (rc < ma_mid * 0.995) and (rc < ma_slow))

        if h1_bull:
            regime_str = "H1_BULL"
            target = self.cfg.bull_symbol
            reason = (
                f"H1_BULL ({self.cfg.regime_symbol} ${rc:.2f} >= MA{mid_n} ${ma_mid:.2f} & MA{slow_n} ${ma_slow:.2f}, "
                f"MA{fast_n} ${ma_fast:.2f} > MA{mid_n} ${ma_mid:.2f}) -> {target}"
            )
        else:
            regime_str = "H1_BEAR_R8"
            target = "R8_ROTATION"
            reason = (
                f"H1_BEAR_R8 ({self.cfg.regime_symbol} ${rc:.2f}, MA{fast_n} ${ma_fast:.2f}, "
                f"MA{mid_n} ${ma_mid:.2f}, MA{slow_n} ${ma_slow:.2f}) -> 강세 섹터 로테이션(R8)"
            )

        self._regime = RegimeSnapshot(
            symbol=self.cfg.regime_symbol,
            close=round(rc, 2),
            sma=round(ma_mid, 2),
            rsi=round(rsi, 2),
            regime=regime_str,
            target_symbol=target,
            reason=reason,
            updated_at=self._now_fn().astimezone(_KST).isoformat(),
        )
        self._regime_fetched_ts = time.time()
        return {
            "close": rc,
            "ma_fast": ma_fast,
            "ma_mid": ma_mid,
            "ma_slow": ma_slow,
            "rsi": rsi,
            "h1_bull": h1_bull,
            "h1_dead_cross": h1_dead_cross,
            "h1_nml_exit": h1_nml_exit,
            "reason": reason,
        }

    def _tick_h1_r8_hybrid(
        self,
        now: datetime,
        today_et: str,
        session: USMarketSession,
        account: Any,
        positions: Dict[str, Position],
        held_syms: List[str],
    ) -> Dict[str, Any]:
        """H1 3x Bull trend-ride in uptrend + R8 strong 1x sector rotation in downtrend/chop."""
        bull_sym = self.cfg.bull_symbol
        safe_sym = self.cfg.safe_symbol
        sl_only_after = (session == USMarketSession.AFTER_MARKET) and self.cfg.after_market_sl_only

        # After-market SL-only guard: never enter or rotate on thin after-hours quotes, only defend hard SL
        if sl_only_after:
            if not held_syms:
                self.last_event = "AFTER_MARKET (SL-only): 미보유 -> 정규장 대기"
                self._save_state()
                return {"action": "hold_after_market", "session": session.value}
            sym = held_syms[0]
            pos = positions[sym]
            if safe_sym and sym == safe_sym:
                self.last_event = f"AFTER_MARKET (SL-only): HOLD SAFE {sym} {int(pos.quantity)}주"
                self._save_state()
                return {"action": "hold_after_market", "session": session.value, "symbol": sym}
            q = self.broker.get_quote(sym)
            px = q.price
            ret_pct = ((px - pos.avg_price) / pos.avg_price * 100.0) if pos.avg_price > 0 else 0.0
            if sym == bull_sym:
                sl_limit = self.cfg.h1_hard_sl_pct
            else:
                sl_limit = self.cfg.r8_hard_sl_pct * self._r8_vol_stop_multiplier(sym, today_et)
            if sl_limit > 0 and ret_pct <= -sl_limit:
                res = self._execute_sell(
                    sym, pos, px, session,
                    f"AFTER_MARKET_HARD_SL ({sym} {ret_pct:+.2f}% <= -{sl_limit:.1f}%)",
                    bid_price=q.bid,
                    is_urgent_exit=True,
                    cooldown_today=today_et,
                )
                self._save_state()
                return res
            self.last_event = (
                f"AFTER_MARKET (SL-only): HOLD {sym} {int(pos.quantity)}주 @ ${px:.2f} "
                f"(평단 ${pos.avg_price:.2f}, {ret_pct:+.2f}%, SL -{sl_limit:.1f}%)"
            )
            self._save_state()
            return {"action": "hold_after_market", "session": session.value, "symbol": sym, "return_pct": round(ret_pct, 2)}

        # Regular session: evaluate H1 regime & WTI Oil $80 regime on completed daily closes
        h1 = self._evaluate_h1_regime(today_et=today_et)
        oil_snap = self._evaluate_oil_regime(today_et=today_et)
        h1_bull = bool(h1["h1_bull"])
        h1_dead_cross = bool(h1["h1_dead_cross"])
        h1_nml_exit = bool(h1.get("h1_nml_exit", False))
        bull_cooled = self.stop_cooldown_dates.get(bull_sym) == today_et

        # 1) Manage held position
        if held_syms:
            sym = held_syms[0]
            pos = positions[sym]

            # 1a. Holding H1 3x Bull symbol (e.g. SOXL / CURE): ride trend until MA10 < MA20 or -12% Hard SL
            #     (No mid-hold oil rebalancing so compounding winners are never cannibalized)
            if sym == bull_sym:
                q = self.broker.get_quote(sym)
                px = q.price
                ret_pct = ((px - pos.avg_price) / pos.avg_price * 100.0) if pos.avg_price > 0 else 0.0
                if self.peak_price <= 0:
                    self.peak_price = max(pos.avg_price, px)
                elif px > self.peak_price:
                    self.peak_price = px
                dd_from_peak = ((px / self.peak_price) - 1.0) * 100.0 if self.peak_price > 0 else 0.0

                if self.cfg.h1_hard_sl_pct > 0 and ret_pct <= -self.cfg.h1_hard_sl_pct:
                    res = self._execute_sell(
                        sym, pos, px, session,
                        f"H1_HARD_SL ({sym} {ret_pct:+.2f}% <= -{self.cfg.h1_hard_sl_pct:.1f}%)",
                        bid_price=q.bid,
                        is_urgent_exit=True,
                        cooldown_today=today_et,
                    )
                    self._save_state()
                    return res

                if h1_dead_cross or h1_nml_exit:
                    exit_reason = (
                        f"H1_TREND_EXIT ({self.cfg.regime_symbol} MA{self.cfg.h1_fast_ma_period} ${h1['ma_fast']:.2f} < MA{self.cfg.h1_mid_ma_period} ${h1['ma_mid']:.2f} -> R8 전환)"
                        if h1_dead_cross
                        else f"H1_NML_EXIT ({self.cfg.regime_symbol} ${h1['close']:.2f} < MA{self.cfg.h1_mid_ma_period} ${h1['ma_mid']:.2f} & MA{self.cfg.h1_slow_ma_period} ${h1['ma_slow']:.2f} -> R8 전환)"
                    )
                    res = self._execute_sell(
                        sym, pos, px, session,
                        exit_reason,
                        bid_price=q.bid,
                        is_urgent_exit=True,
                    )
                    self._save_state()
                    return res

                self.last_event = (
                    f"HOLD H1 {sym} {int(pos.quantity)}주 @ ${px:.2f} (평단 ${pos.avg_price:.2f}, {ret_pct:+.2f}%, "
                    f"고점대비 {dd_from_peak:+.2f}%, {self.cfg.regime_symbol} MA{self.cfg.h1_fast_ma_period} ${h1['ma_fast']:.2f} / MA{self.cfg.h1_mid_ma_period} ${h1['ma_mid']:.2f})"
                )
                self._save_state()
                return {
                    "action": "hold_h1",
                    "session": session.value,
                    "symbol": sym,
                    "price": px,
                    "return_pct": round(ret_pct, 2),
                    "dd_from_peak_pct": round(dd_from_peak, 2),
                }

            # 1b. Legacy bear symbol (e.g. LABD/SOXS from prior s4b mode): exit cleanly to transition
            if (
                sym not in self.cfg.rotation_universe
                and sym not in self.cfg.oil_high_extra_universe
                and (not safe_sym or sym != safe_sym)
            ):
                q = self.broker.get_quote(sym)
                res = self._execute_sell(
                    sym, pos, q.price, session,
                    f"H1_R8_LEGACY_EXIT ({sym} 기존 포지션 정리 -> H1/R8 전환)",
                    bid_price=q.bid,
                )
                self._save_state()
                return res

            # 1c. Holding an R8 sector/safe ETF while H1 Bull just triggered -> switch into H1 3x Bull
            if h1_bull and not bull_cooled:
                q = self.broker.get_quote(sym)
                res = self._execute_sell(
                    sym, pos, q.price, session,
                    f"H1_BULL_SWITCH ({sym} 청산 -> {bull_sym} 상승추세 전환 | {h1['reason']})",
                    bid_price=q.bid,
                )
                self._save_state()
                return res

            # 1d. Still in non-H1 regime -> manage held R8/safe position via R8 logic
            return self._tick_us_1x_r8(now, today_et, session, account, positions, held_syms, oil_snap=oil_snap)

        # 2) Flat -> Enter H1 3x Bull (scaled at entry by WTI Oil $80 x Trend stage), else rotate into R8
        if h1_bull and not bull_cooled:
            quote = self.broker.get_quote(bull_sym)
            skip_res = self._check_entry_quote_safety(bull_sym, quote, session, "H1 Entry")
            if skip_res is not None:
                self._save_state()
                return skip_res
            h1_scale = float(oil_snap.get("exposure_scale", 1.0)) if self.cfg.oil_filter_enabled else 1.0
            oil_tag = ""
            if self.cfg.oil_filter_enabled:
                w_txt = f" ${oil_snap['wti_sma']:.2f}" if "wti_sma" in oil_snap else ""
                oil_tag = f" [WTI{w_txt} {oil_snap.get('stage_label', '')} 비중 {int(round(h1_scale * 100))}%]"
            res = self._execute_buy(
                bull_sym,
                account.cash,
                account.equity,
                quote.price,
                1,
                session,
                f"H1_BULL 진입{oil_tag} | {h1['reason']}",
                ask_price=quote.ask,
                exposure_scale=h1_scale,
            )
            self._save_state()
            return res

        return self._tick_us_1x_r8(now, today_et, session, account, positions, held_syms, oil_snap=oil_snap)

    def _tick_ai_momentum(
        self,
        now: datetime,
        session: USMarketSession,
        regime: RegimeSnapshot,
        account: Any,
        positions: Dict[str, Position],
        held_syms: List[str],
    ) -> Dict[str, Any]:
        # 1) Manage open position with fast adverse-move protection + AI regime
        if held_syms:
            sym = held_syms[0]
            pos = positions[sym]
            quote: USQuote = self.broker.get_quote(sym)
            px = quote.price
            ret_pct = ((px - pos.avg_price) / pos.avg_price * 100.0) if pos.avg_price > 0 else 0.0
            is_bull = sym == self.cfg.bull_symbol

            # 1a. Unconditional hard stop-loss
            if ret_pct <= -self.cfg.hard_sl_ai_pct:
                res = self._execute_sell(
                    sym, pos, px, session,
                    f"AI_HARD_SL ({ret_pct:+.2f}% <= -{self.cfg.hard_sl_ai_pct:.1f}%)",
                    set_cooldown=True, now=now, bid_price=quote.bid, is_urgent_exit=True,
                )
                self._ai_decision = None
                self._save_state()
                return res

            # 1b. Check live proxy & decide whether to force immediate AI re-eval
            proxy = self._live_proxy_fn(self.cfg.live_proxy_symbol)
            self._last_proxy = proxy
            adverse_btc = (not is_bull and proxy["chg_24h_pct"] >= 3.0) or (is_bull and proxy["chg_24h_pct"] <= -3.0)
            force_ai = (ret_pct <= -self.cfg.fast_sl_pct) or adverse_btc
            pos_summary = f"{sym} ({'LONG' if is_bull else 'SHORT'}) {int(pos.quantity)}주 @ avg ${pos.avg_price:.2f}, now ${px:.2f} ({ret_pct:+.2f}%)"
            dec = self.evaluate_ai_momentum(regime, position_summary=pos_summary, force=force_ai, proxy=proxy)
            want_sym = self.cfg.bull_symbol if dec["action"] == "LONG" else (self.cfg.bear_symbol if dec["action"] == "SHORT" else None)

            # Fast SL (-4% ~ -12%): ALWAYS consult live BTC trend + AI before exiting
            if ret_pct <= -self.cfg.fast_sl_pct and not (want_sym == sym and dec["confidence"] >= 0.72):
                res = self._execute_sell(
                    sym, pos, px, session,
                    f"AI_TREND_SL ({ret_pct:+.2f}% | AI={dec['action']} {dec['confidence']:.0%}: {dec['reason']})",
                    set_cooldown=False, now=now, bid_price=quote.bid, is_urgent_exit=True,
                )
                self._save_state()
                return res

            # AI regime flip (to CASH or opposite side) -> exit now
            if want_sym != sym:
                res = self._execute_sell(
                    sym, pos, px, session,
                    f"AI_SWITCH ({sym}->{dec['action']} {dec['confidence']:.0%}: {dec['reason']})",
                    bid_price=quote.bid, is_urgent_exit=True,
                )
                self._save_state()
                return res

            self.last_event = (
                f"HOLD {sym} {int(pos.quantity)}주 @ ${px:.2f} ({ret_pct:+.2f}%) | "
                f"BTC ${proxy['price']:,.0f} ({proxy['chg_24h_pct']:+.1f}%) | AI={dec['action']}({dec['confidence']:.0%})"
            )
            self._save_state()
            return {"action": "hold", "session": session.value, "symbol": sym, "price": px, "return_pct": round(ret_pct, 2), "ai": dec}

        # 2) Flat -> evaluate AI momentum (unless in cooldown)
        if self._in_cooldown(now):
            self.last_event = f"Cooldown until {self.cooldown_until}"
            self._save_state()
            return {"action": "cooldown", "session": session.value, "until": self.cooldown_until}

        dec = self.evaluate_ai_momentum(regime, position_summary="NONE (100% CASH)")
        if dec["action"] == "CASH":
            self.last_event = f"CASH 관망 | BTC ${dec['proxy_price']:,.0f} ({dec['proxy_chg_24h']:+.1f}%) | {dec['reason']}"
            self._save_state()
            return {"action": "cash_wait", "session": session.value, "ai": dec}

        target = self.cfg.bull_symbol if dec["action"] == "LONG" else self.cfg.bear_symbol
        quote = self.broker.get_quote(target)
        skip_res = self._check_entry_quote_safety(target, quote, session, "Entry")
        if skip_res is not None:
            self._save_state()
            return skip_res

        res = self._execute_buy(
            target,
            account.cash,
            account.equity,
            quote.price,
            1,
            session,
            f"AI {dec['action']}({dec['confidence']:.0%}) | {dec['reason']}",
            ask_price=quote.ask,
        )
        self._save_state()
        return res

    def _cancel_broker_order(
        self,
        order_id: str,
        symbol: str,
        qty: int,
        is_daytime: bool,
    ) -> None:
        fn = self.broker.cancel_order
        supports_meta = False
        try:
            sig = inspect.signature(fn)
            supports_meta = "symbol" in sig.parameters
        except (TypeError, ValueError):
            supports_meta = False
        if supports_meta:
            fn(order_id, symbol=symbol, qty=qty, is_daytime=is_daytime)
        else:
            fn(order_id)

    def _is_order_still_open_on_broker(self, order_id: str, symbol: str) -> Optional[float]:
        """Return remaining open qty if broker confirms order is open, 0.0 if confirmed absent, None if unavailable."""
        if not order_id or not hasattr(self.broker, "get_open_orders"):
            return None
        try:
            open_orders = self.broker.get_open_orders(symbol)
            for item in open_orders:
                if str(item.get("order_id") or "") == order_id:
                    return float(item.get("remaining_qty") or item.get("order_qty") or 0.0)
            return 0.0
        except Exception as exc:
            self.log.warning("US open-order check failed (%s): %s", order_id, exc)
            return None

    def _query_actual_fill_price(self, order_id: str) -> Optional[float]:
        if not order_id or not hasattr(self.broker, "get_order_fill_price"):
            return None
        try:
            px = self.broker.get_order_fill_price(order_id)
            return float(px) if (px is not None and float(px) > 0) else None
        except Exception as exc:
            self.log.debug("US get_order_fill_price fallback (%s): %s", order_id, exc)
            return None

    def _complete_pending_buy_fill(
        self,
        po: Dict[str, Any],
        positions: Dict[str, Position],
        sym: str,
        order_id: str,
        prev_qty: float,
        cur_qty: float,
    ) -> None:
        actual_px = self._query_actual_fill_price(order_id)
        if actual_px and actual_px > 0:
            fill_px = actual_px
        elif sym in positions and prev_qty <= 1e-9 and positions[sym].avg_price > 0:
            fill_px = positions[sym].avg_price
        else:
            fill_px = float(po.get("price", 0.0))
        self.active_symbol = sym
        self.tranches = int(po.get("target_tranches", self.tranches + 1))
        self.last_buy_price = fill_px
        if self.tranches == 1 or self.peak_price <= 0:
            self.peak_price = fill_px
            self.r8_close_peak = fill_px
        self.tp_trail_active = False
        self.pending_order = None
        self.unfilled_retry_count = 0
        self.last_event = f"Pending BUY filled: {sym} (qty {prev_qty:.0f}->{cur_qty:.0f}, {self.tranches}차)"

    def _complete_pending_sell_fill(
        self,
        po: Dict[str, Any],
        now: datetime,
        session: USMarketSession,
        sym: str,
        order_id: str,
        ordered_qty: float,
        cur_qty: float,
    ) -> None:
        avg_px = float(po.get("avg_price", 0.0))
        actual_px = self._query_actual_fill_price(order_id)
        fill_px = actual_px if (actual_px and actual_px > 0) else float(po.get("price", 0.0))
        if avg_px > 0 and ordered_qty > 0:
            pnl_usd = (fill_px - avg_px) * ordered_qty
            ret_pct = (fill_px - avg_px) / avg_px * 100.0
            self._record_trade(
                sym, "sell_filled", ordered_qty, fill_px,
                str(po.get("reason") or "FILLED"), session, order_id,
                pnl_usd=pnl_usd, return_pct=ret_pct,
            )
        if cur_qty < 1.0:
            self.active_symbol = None
            self.tranches = 0
            self.last_buy_price = 0.0
            self.peak_price = 0.0
            self.r8_close_peak = 0.0
            self.tp_trail_active = False
            self.held_dates = []
        if po.get("cooldown_today"):
            self.stop_cooldown_dates[sym] = str(po["cooldown_today"])
        cd_mins = int(po.get("cooldown_minutes") or 0)
        if cd_mins > 0:
            self.cooldown_until = (now + timedelta(minutes=cd_mins)).isoformat()
        elif po.get("set_cooldown") and self.cfg.cooldown_minutes_after_sl > 0:
            self.cooldown_until = (now + timedelta(minutes=self.cfg.cooldown_minutes_after_sl)).isoformat()
        self.pending_order = None
        self.unfilled_retry_count = 0
        self.last_event = f"Pending SELL filled: {sym} (flat)"

    def _reconcile_pending_order(
        self, now: datetime, positions: Dict[str, Position], session: USMarketSession
    ) -> Optional[Dict[str, Any]]:
        po = self.pending_order
        if not po:
            return None
        sym = str(po.get("symbol") or "")
        side = str(po.get("side") or "")
        order_id = str(po.get("order_id") or "")
        ordered_qty = float(po.get("quantity", 0.0))
        cur_qty = positions[sym].quantity if sym in positions else 0.0
        prev_qty = float(po.get("prev_qty", 0.0))
        is_daytime = bool(po.get("is_daytime", session == USMarketSession.US_DAYTIME))

        # Check if order is FULLY filled on broker
        if side == "buy":
            target_qty = prev_qty + ordered_qty
            if ordered_qty > 0 and cur_qty >= target_qty - 1e-9:
                self._complete_pending_buy_fill(po, positions, sym, order_id, prev_qty, cur_qty)
                return None
            remaining_qty = max(1, int(round(target_qty - cur_qty)))
        elif side == "sell":
            target_qty = max(0.0, prev_qty - ordered_qty)
            if cur_qty <= target_qty + 1e-9:
                self._complete_pending_sell_fill(po, now, session, sym, order_id, ordered_qty, cur_qty)
                return None
            remaining_qty = max(1, int(round(cur_qty - target_qty)))
        else:
            self.pending_order = None
            return None

        # Not fully filled yet -> check timeout
        elapsed = 0.0
        try:
            placed = datetime.fromisoformat(str(po.get("placed_at")))
            if now.tzinfo is not None and placed.tzinfo is None:
                placed = placed.replace(tzinfo=now.tzinfo)
            elapsed = (now - placed).total_seconds()
        except Exception:
            elapsed = float(self.cfg.pending_order_timeout_seconds)

        if elapsed >= self.cfg.pending_order_timeout_seconds:
            broker_rem = self._is_order_still_open_on_broker(order_id, sym)
            if broker_rem is not None and broker_rem > 0:
                remaining_qty = max(1, int(round(broker_rem)))

            cancel_failed_gone = False
            cancel_ok = True
            if order_id and (broker_rem is None or broker_rem > 0):
                try:
                    self._cancel_broker_order(order_id, sym, remaining_qty, is_daytime)
                except Exception as exc:
                    cancel_ok = False
                    self.log.warning("US pending order cancel failed (%s): %s", order_id, exc)
                    # Verify with broker whether the order is actually still open
                    still_open = self._is_order_still_open_on_broker(order_id, sym)
                    if still_open is None or still_open > 0:
                        self.last_event = f"Cancel failed for {side.upper()} {sym} #{order_id} (keeping pending lock to prevent duplicate)"
                        self._notify_error_throttled(
                            f"cancel_fail:{order_id}",
                            f"⚠️ [US {session.value}] 미체결 취소 실패 ({sym} #{order_id})\n중복 주문 방지를 위해 대기 유지: {exc}",
                            cooldown_sec=300,
                        )
                        return {"action": "pending_cancel_failed", "symbol": sym, "order_id": order_id, "error": str(exc)}
                    # Broker confirmed order is no longer open (likely filled right before cancel!)
                    cancel_ok = True
                    cancel_failed_gone = True

            if cancel_ok:
                # Re-fetch fresh positions if cancel failed because order disappeared or broker_rem == 0
                if cancel_failed_gone or (broker_rem is not None and broker_rem <= 0):
                    try:
                        sig = inspect.signature(self.broker.get_positions)
                        if "force_refresh" in sig.parameters:
                            positions = self.broker.get_positions(force_refresh=True)
                        else:
                            positions = self.broker.get_positions()
                        cur_qty = positions[sym].quantity if sym in positions else 0.0
                    except Exception:
                        pass
                    if side == "buy" and ordered_qty > 0 and cur_qty >= target_qty - 1e-9:
                        self._complete_pending_buy_fill(po, positions, sym, order_id, prev_qty, cur_qty)
                        return None
                    if side == "sell" and cur_qty <= target_qty + 1e-9:
                        self._complete_pending_sell_fill(po, now, session, sym, order_id, ordered_qty, cur_qty)
                        return None

                # Reconcile partial fill if some shares filled before cancellation
                if side == "buy" and cur_qty > prev_qty:
                    self.active_symbol = sym
                    self.tranches = int(po.get("target_tranches", self.tranches + 1))
                    self.last_buy_price = positions[sym].avg_price if sym in positions else float(po.get("price", 0.0))
                self.pending_order = None
                self.unfilled_retry_count = min(self.unfilled_retry_count + 1, 5)
                self._record_trade(
                    sym,
                    f"cancel_{side}",
                    float(remaining_qty),
                    float(po.get("price", 0.0)),
                    f"UNFILLED_TIMEOUT ({int(elapsed)}s >= {self.cfg.pending_order_timeout_seconds}s 자동취소)",
                    session,
                    order_id,
                )
                return {"action": "pending_cancelled", "symbol": sym, "order_id": order_id, "elapsed_sec": int(elapsed)}

        self.last_event = (
            f"Waiting pending {side.upper()} {sym} #{order_id} "
            f"({int(elapsed)}s/{self.cfg.pending_order_timeout_seconds}s)"
        )
        return {"action": "pending_wait", "symbol": sym, "order_id": order_id, "elapsed_sec": int(elapsed)}

    def _limit_offset_pct(self, is_urgent_exit: bool = False) -> float:
        # Progressive marketable-limit buffer (works across daytime/pre/regular/after where KIS allows limit 00 only):
        if is_urgent_exit:
            if self.unfilled_retry_count >= 3:
                return 0.040
            if self.unfilled_retry_count == 2:
                return 0.025
            if self.unfilled_retry_count == 1:
                return 0.010
            return 0.003
        if self.unfilled_retry_count >= 3:
            return 0.015
        if self.unfilled_retry_count == 2:
            return 0.010
        if self.unfilled_retry_count == 1:
            return 0.005
        return 0.002

    def _execute_buy(
        self,
        symbol: str,
        cash: float,
        equity: float,
        price: float,
        max_tranches: int,
        session: USMarketSession,
        reason: str,
        ask_price: float = 0.0,
        exposure_scale: float = 1.0,
    ) -> Dict[str, Any]:
        buf = self._limit_offset_pct(is_urgent_exit=False)
        if self.cfg.dry_run:
            limit_px = price
        elif ask_price > 0:
            limit_px = round(ask_price * (1.0 + buf), 2)
        else:
            limit_px = round(price * (1.0 + max(buf, 0.003)), 2)

        all_positions = self.broker.get_positions()
        eff_cash = cash
        eff_equity = equity
        if self.cfg.max_capital_usd > 0:
            # Adjust per-bot budget ceiling by this bot's own realized PnL so shared-account bots never eat each other's cash
            bot_budget_cap = max(0.0, self.cfg.max_capital_usd + self.realized_pnl_usd)
            managed_cost = 0.0
            managed_mv = 0.0
            for msym in self._managed_symbols():
                mpos = all_positions.get(msym)
                if mpos and mpos.quantity >= 1.0:
                    mpx = price if msym == symbol else (mpos.current_price or mpos.avg_price)
                    managed_cost += mpos.quantity * (mpos.avg_price or mpx)
                    managed_mv += mpos.quantity * mpx
            budget_rem = max(0.0, bot_budget_cap - managed_cost)
            eff_cash = min(cash, budget_rem)
            sub_equity = (budget_rem + managed_mv) if managed_cost > 0 else bot_budget_cap
            eff_equity = min(equity, sub_equity, bot_budget_cap)

        scale = max(0.05, min(1.0, float(exposure_scale)))
        alloc = min(eff_cash, (eff_equity / max(1, max_tranches)) * scale)
        effective_alloc = alloc if self.cfg.dry_run else (alloc * 0.995)
        qty = int(effective_alloc / limit_px) if limit_px > 0 else 0
        if qty <= 0 and limit_px > 0 and eff_cash >= limit_px * 1.002:
            qty = 1
        if qty <= 0:
            self.last_event = f"Skip BUY {symbol}: insufficient budget/cash (${eff_cash:.2f}) for 1 share @ ${limit_px:.2f}"
            return {"action": "insufficient_cash", "symbol": symbol, "cash": eff_cash, "price": price}

        prev_pos = all_positions.get(symbol)
        prev_qty = float(prev_pos.quantity) if prev_pos else 0.0
        order = Order(
            symbol=symbol,
            side=Side.BUY,
            quantity=qty,
            order_type=OrderType.LIMIT,
            limit_price=limit_px,
        )
        result = self.broker.place_order(order)
        if result.status == OrderStatus.FILLED:
            fill_px = result.filled_price or price
            self.active_symbol = symbol
            self.tranches += 1
            self.last_buy_price = fill_px
            if self.tranches == 1 or self.peak_price <= 0:
                self.peak_price = fill_px
                self.r8_close_peak = fill_px
            self.tp_trail_active = False
            self.unfilled_retry_count = 0
            self._record_trade(symbol, "buy", result.quantity, fill_px, reason, session, result.order_id or "")
            return {
                "action": "buy",
                "symbol": symbol,
                "quantity": result.quantity,
                "price": fill_px,
                "tranches": self.tranches,
                "order_id": result.order_id,
            }
        if result.status == OrderStatus.PENDING:
            fill_px = result.filled_price or limit_px or price
            self.pending_order = {
                "order_id": result.order_id or "",
                "symbol": symbol,
                "side": "buy",
                "quantity": result.quantity,
                "price": fill_px,
                "prev_qty": prev_qty,
                "target_tranches": self.tranches + 1,
                "is_daytime": session == USMarketSession.US_DAYTIME,
                "reason": reason,
                "placed_at": self._now_fn().isoformat(),
            }
            self._record_trade(symbol, "buy", result.quantity, fill_px, f"[PENDING] {reason}", session, result.order_id or "")
            return {
                "action": "buy_pending",
                "symbol": symbol,
                "quantity": result.quantity,
                "price": fill_px,
                "order_id": result.order_id,
            }
        self.last_event = f"BUY {symbol} rejected: {result.error}"
        self._notify_error_throttled(
            f"buy_rej:{symbol}:{str(result.error)[:40]}",
            f"⚠️ [US {session.value}] BUY {symbol} 주문 거절\n사유: {result.error}",
        )
        return {"action": "rejected", "symbol": symbol, "error": result.error}

    def _execute_sell(
        self,
        symbol: str,
        pos: Position,
        price: float,
        session: USMarketSession,
        reason: str,
        set_cooldown: bool = False,
        cooldown_minutes: int = 0,
        now: Optional[datetime] = None,
        bid_price: float = 0.0,
        is_urgent_exit: bool = False,
        cooldown_today: Optional[str] = None,
    ) -> Dict[str, Any]:
        qty = int(pos.quantity)
        if qty <= 0:
            self.active_symbol = None
            self.tranches = 0
            self.last_buy_price = 0.0
            self.peak_price = 0.0
            self.r8_close_peak = 0.0
            self.tp_trail_active = False
            self.held_dates = []
            self.last_event = f"Skip fractional dust {symbol} ({pos.quantity:.4f} < 1 whole share)"
            return {"action": "fractional_dust_skip", "symbol": symbol, "quantity": pos.quantity}
        buf = self._limit_offset_pct(is_urgent_exit=is_urgent_exit)
        if self.cfg.dry_run:
            sell_limit = price
        elif bid_price > 0:
            sell_limit = round(bid_price * (1.0 - buf), 2)
        else:
            sell_limit = round(price * (1.0 - max(buf, 0.003)), 2)
        order = Order(
            symbol=symbol,
            side=Side.SELL,
            quantity=qty,
            order_type=OrderType.LIMIT,
            limit_price=sell_limit,
        )
        result = self.broker.place_order(order)
        if result.status == OrderStatus.FILLED:
            fill_px = result.filled_price or price
            pnl_usd = (fill_px - pos.avg_price) * qty
            ret_pct = ((fill_px - pos.avg_price) / pos.avg_price * 100.0) if pos.avg_price > 0 else 0.0
            self.active_symbol = None
            self.tranches = 0
            self.last_buy_price = 0.0
            self.peak_price = 0.0
            self.r8_close_peak = 0.0
            self.tp_trail_active = False
            self.held_dates = []
            self.unfilled_retry_count = 0
            if cooldown_today:
                self.stop_cooldown_dates[symbol] = cooldown_today
            eff_cd_mins = cooldown_minutes if cooldown_minutes > 0 else (
                self.cfg.cooldown_minutes_after_sl if set_cooldown else 0
            )
            if eff_cd_mins > 0:
                ref = now or self._now_fn()
                self.cooldown_until = (ref + timedelta(minutes=eff_cd_mins)).isoformat()
            self._record_trade(
                symbol, "sell", qty, fill_px, reason, session, result.order_id or "", pnl_usd=pnl_usd, return_pct=ret_pct
            )
            return {
                "action": "sell",
                "symbol": symbol,
                "quantity": qty,
                "price": fill_px,
                "pnl_usd": round(pnl_usd, 2),
                "return_pct": round(ret_pct, 2),
                "order_id": result.order_id,
            }
        if result.status == OrderStatus.PENDING:
            fill_px = result.filled_price or sell_limit or price
            self.pending_order = {
                "order_id": result.order_id or "",
                "symbol": symbol,
                "side": "sell",
                "quantity": qty,
                "price": fill_px,
                "avg_price": pos.avg_price,
                "prev_qty": float(pos.quantity),
                "set_cooldown": set_cooldown,
                "cooldown_minutes": cooldown_minutes if cooldown_minutes > 0 else (
                    self.cfg.cooldown_minutes_after_sl if set_cooldown else 0
                ),
                "cooldown_today": cooldown_today,
                "is_daytime": session == USMarketSession.US_DAYTIME,
                "reason": reason,
                "placed_at": (now or self._now_fn()).isoformat(),
            }
            # Do NOT record phantom realized PnL while order is merely PENDING
            self._record_trade(
                symbol, "sell", qty, fill_px, f"[PENDING] {reason}", session, result.order_id or ""
            )
            return {
                "action": "sell_pending",
                "symbol": symbol,
                "quantity": qty,
                "price": fill_px,
                "order_id": result.order_id,
            }
        self.last_event = f"SELL {symbol} rejected: {result.error}"
        self._notify_error_throttled(
            f"sell_rej:{symbol}:{str(result.error)[:40]}",
            f"⚠️ [US {session.value}] SELL {symbol} 주문 거절\n사유: {result.error}",
        )
        return {"action": "rejected", "symbol": symbol, "error": result.error}

    def manual_flatten(self) -> Dict[str, Any]:
        with self._lock:
            now = self._now_fn()
            session = detect_us_session(now)
            # Cancel any tracked pending order first so locked shares/cash are freed
            if self.pending_order is not None:
                po = self.pending_order
                oid = str(po.get("order_id") or "")
                if oid:
                    try:
                        self._cancel_broker_order(
                            oid,
                            str(po.get("symbol") or ""),
                            max(1, int(round(float(po.get("quantity", 1))))),
                            bool(po.get("is_daytime", session == USMarketSession.US_DAYTIME)),
                        )
                    except Exception as exc:
                        self.log.warning("US manual_flatten pending cancel failed (%s): %s", oid, exc)
                self.pending_order = None
            positions = self.broker.get_positions()
            results = []
            for sym in self._managed_symbols():
                pos = positions.get(sym)
                if pos and int(pos.quantity) >= 1:
                    q = self.broker.get_quote(sym)
                    results.append(
                        self._execute_sell(
                            sym, pos, q.price, session, "MANUAL_FLATTEN",
                            bid_price=q.bid, is_urgent_exit=True,
                        )
                    )
            self._save_state()
            return {"flattened": results}

    def get_status(self) -> Dict[str, Any]:
        with self._lock:
            now = self._now_fn()
            session = detect_us_session(now)
            if self.cfg.oil_filter_enabled and self._oil_snapshot is None:
                try:
                    self._evaluate_oil_regime()
                except Exception:
                    pass
            account = self.broker.get_account()
            positions = self.broker.get_positions()
            pos_list = []
            quote_prices: Dict[str, float] = {}
            for sym, pos in positions.items():
                try:
                    cur_px = self.broker.get_quote(sym).price
                except Exception:
                    cur_px = pos.avg_price
                quote_prices[sym] = cur_px
                ret_pct = ((cur_px - pos.avg_price) / pos.avg_price * 100.0) if pos.avg_price > 0 else 0.0
                pos_list.append({
                    "symbol": sym,
                    "quantity": pos.quantity,
                    "avg_price": round(pos.avg_price, 4),
                    "current_price": round(cur_px, 4),
                    "market_value": round(pos.quantity * cur_px, 2),
                    "unrealized_pnl_usd": round((cur_px - pos.avg_price) * pos.quantity, 2),
                    "return_pct": round(ret_pct, 2),
                    "tranches": self.tranches if sym == self.active_symbol else 0,
                    "max_tranches": self._max_tranches_for(sym),
                    "last_buy_price": self.last_buy_price if sym == self.active_symbol else 0.0,
                    "peak_price": round(self.peak_price, 4) if sym == self.active_symbol else 0.0,
                })
            own_bot_eq = self._compute_own_bot_equity(account, positions, quote_prices=quote_prices)
            if self.cfg.peer_rebal_url and self._peer_rebal_snapshot is None:
                self.check_peer_rebalance()
            return {
                "dry_run": self.cfg.dry_run,
                "paused": self.paused,
                "session": session.value,
                "session_allowed": self.is_session_allowed(session),
                "now_et": now.astimezone(_ET).isoformat(),
                "now_kst": now.astimezone(_KST).isoformat(),
                "cash_usd": account.cash,
                "equity_usd": account.equity,
                "bot_equity_usd": own_bot_eq,
                "realized_pnl_usd": round(self.realized_pnl_usd, 2),
                "peer_rebalance": self._peer_rebal_snapshot if self.cfg.peer_rebal_url else None,
                "positions": pos_list,
                "regime": asdict(self._regime) if self._regime else None,
                "oil_regime": self._oil_snapshot if self.cfg.oil_filter_enabled else None,
                "rankings": self.last_rankings if self.cfg.strategy_mode in ("us_1x_r8", "h1_r8_hybrid") else None,
                "held_days": len(self.held_dates),
                "start_date": self.cfg.start_date or None,
                "live_proxy": self._last_proxy,
                "ai_decision": self._ai_decision,
                "cooldown_until": self.cooldown_until,
                "tp_trail_active": self.tp_trail_active,
                "pending_order": self.pending_order,
                "last_event": self.last_event,
                "last_tick_at": self.last_tick_at,
                "rules": {
                    "strategy": (
                        f"H1 3x Trend-Ride ({self.cfg.bull_symbol}) + R8 Sector Rotation (Bear/Chop)"
                        if self.cfg.strategy_mode == "h1_r8_hybrid"
                        else (
                            "US 1x R8 Balanced Sector Vol-Adjusted Momentum Rotation"
                            if self.cfg.strategy_mode == "us_1x_r8"
                            else (
                                "AI Live Momentum Long/Short/Cash"
                                if self.cfg.strategy_mode == "ai_momentum"
                                else ("20MA Trend-Flip Long/Short" if self.cfg.strategy_mode == "trend_flip" else "S4b Asymmetric Trend Switching & DCA")
                            )
                        )
                    ),
                    "strategy_mode": self.cfg.strategy_mode,
                    "rotation_universe": list(self.cfg.rotation_universe) if self.cfg.strategy_mode in ("us_1x_r8", "h1_r8_hybrid") else None,
                    "safe_symbol": self.cfg.safe_symbol if self.cfg.strategy_mode in ("us_1x_r8", "h1_r8_hybrid") else None,
                    "rotation_ma_days": self.cfg.rotation_ma_days if self.cfg.strategy_mode in ("us_1x_r8", "h1_r8_hybrid") else None,
                    "rotation_rebalance_days": self.cfg.rotation_rebalance_days if self.cfg.strategy_mode in ("us_1x_r8", "h1_r8_hybrid") else None,
                    "rotation_overheat_21d_pct": (
                        (self.cfg.quant_overheat_21d_pct if self.cfg.quant_play_enabled else self.cfg.rotation_overheat_21d_pct)
                        if self.cfg.strategy_mode in ("us_1x_r8", "h1_r8_hybrid")
                        else None
                    ),
                    "r8_hard_sl_pct": self.cfg.r8_hard_sl_pct if self.cfg.strategy_mode in ("us_1x_r8", "h1_r8_hybrid") else None,
                    "r8_trailing_stop_pct": self.cfg.r8_trailing_stop_pct if self.cfg.strategy_mode in ("us_1x_r8", "h1_r8_hybrid") else None,
                    "r8_ma_close_based": self.cfg.r8_ma_close_based if self.cfg.strategy_mode in ("us_1x_r8", "h1_r8_hybrid") else None,
                    "r8_ma_exit_buf_pct": self.cfg.r8_ma_exit_buf_pct if self.cfg.strategy_mode in ("us_1x_r8", "h1_r8_hybrid") else None,
                    "r8_ma_entry_buf_pct": self.cfg.r8_ma_entry_buf_pct if self.cfg.strategy_mode in ("us_1x_r8", "h1_r8_hybrid") else None,
                    "h1_fast_ma_period": self.cfg.h1_fast_ma_period if self.cfg.strategy_mode == "h1_r8_hybrid" else None,
                    "h1_mid_ma_period": self.cfg.h1_mid_ma_period if self.cfg.strategy_mode == "h1_r8_hybrid" else None,
                    "h1_slow_ma_period": self.cfg.h1_slow_ma_period if self.cfg.strategy_mode == "h1_r8_hybrid" else None,
                    "h1_hard_sl_pct": self.cfg.h1_hard_sl_pct if self.cfg.strategy_mode == "h1_r8_hybrid" else None,
                    "h1_nml_exit": self.cfg.h1_nml_exit if self.cfg.strategy_mode == "h1_r8_hybrid" else None,
                    "after_market_sl_only": self.cfg.after_market_sl_only if self.cfg.strategy_mode == "h1_r8_hybrid" else None,
                    "bull_symbol": self.cfg.bull_symbol,
                    "bear_symbol": self.cfg.bear_symbol,
                    "regime_symbol": self.cfg.regime_symbol,
                    "ma_period": self.cfg.regime_ma_period,
                    "rsi_overbought": self.cfg.rsi_overbought,
                    "rsi_oversold": self.cfg.rsi_oversold,
                    "tp_pct": self.cfg.tp_pct,
                    "tp_trailing_stop_pct": self.cfg.tp_trailing_stop_pct if self.cfg.tp_trailing_stop_pct > 0 else None,
                    "dca_step_pct": self.cfg.dca_step_pct,
                    "max_tranches_bull": self.cfg.max_tranches_bull,
                    "max_tranches_bear": self.cfg.max_tranches_bear,
                    "hard_sl_bull_pct": self.cfg.hard_sl_bull_pct,
                    "hard_sl_bear_pct": self.cfg.hard_sl_bear_pct,
                    "max_spread_pct": self.cfg.max_spread_pct,
                    "allow_daytime": self.cfg.allow_daytime,
                    "max_capital_usd": self.cfg.max_capital_usd if self.cfg.max_capital_usd > 0 else None,
                    "entry_intraday_filter": self.cfg.entry_intraday_filter,
                    "entry_intraday_rsi_max": self.cfg.entry_intraday_rsi_max if self.cfg.entry_intraday_filter else None,
                    "cooldown_minutes_after_tp": self.cfg.cooldown_minutes_after_tp if self.cfg.cooldown_minutes_after_tp > 0 else None,
                    "oil_filter_enabled": self.cfg.oil_filter_enabled,
                    "oil_symbol": self.cfg.oil_symbol if self.cfg.oil_filter_enabled else None,
                    "oil_high_enter": self.cfg.oil_high_enter if self.cfg.oil_filter_enabled else None,
                    "oil_high_exit": self.cfg.oil_high_exit if self.cfg.oil_filter_enabled else None,
                    "oil_high_extra_universe": list(self.cfg.oil_high_extra_universe) if self.cfg.oil_filter_enabled else None,
                    "quant_play_enabled": self.cfg.quant_play_enabled,
                    "quant_er_weight": self.cfg.quant_er_weight if self.cfg.quant_play_enabled else None,
                    "quant_hysteresis_ratio": self.cfg.quant_hysteresis_ratio if self.cfg.quant_play_enabled else None,
                    "quant_vol_scaled_stops": self.cfg.quant_vol_scaled_stops if self.cfg.quant_play_enabled else None,
                },
                "trade_log": self.trade_log[:30],
            }
