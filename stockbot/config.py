"""Configuration loaded from environment / .env."""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import List, Optional

try:
    from dotenv import load_dotenv as _dotenv_load
except ImportError:  # pragma: no cover - optional fallback for zero-dep runs
    _dotenv_load = None


_PROJECT_ROOT = Path(__file__).resolve().parent.parent


def _load_dotenv_file(dotenv_path: Optional[str] = None) -> None:
    """Load environment variables from ``.env`` (CWD or repository root)."""
    target: Optional[Path] = None
    if dotenv_path:
        target = Path(dotenv_path).expanduser()
    else:
        cwd_env = Path.cwd() / ".env"
        root_env = _PROJECT_ROOT / ".env"
        if cwd_env.is_file():
            target = cwd_env
        elif root_env.is_file():
            target = root_env

    if _dotenv_load is not None:
        if target is not None:
            _dotenv_load(str(target))
        else:
            _dotenv_load()
        return

    if target is None or not target.is_file():
        return
    try:
        for raw_line in target.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, val = line.split("=", 1)
            key = key.strip()
            val = val.strip().strip('"').strip("'")
            if key and key not in os.environ:
                os.environ[key] = val
    except OSError:
        pass


def _expand_path(raw: str) -> str:
    cleaned = (raw or "").strip()
    return os.path.expanduser(cleaned) if cleaned else ""


def _env_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "y", "on"}


def _env_float(name: str, default: float) -> float:
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    return float(raw)


def _env_int(name: str, default: int) -> int:
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    return int(raw)


@dataclass
class Config:
    """Runtime configuration for the trading engine."""

    broker: str = "paper"  # paper | kis | tossinvest | kiwoom | ibkr
    symbols: List[str] = field(default_factory=list)
    interval: str = "1d"
    lookback: int = 60
    bars_limit: int = 60
    max_order_value: Optional[float] = None  # optional notional cap per order (None = full available cash)
    cash_fee_buffer_pct: float = 0.002  # 0.2% fee/margin safety reserve when sizing against full cash

    initial_cash: float = 10_000_000.0  # default 10M KRW for KRX paper trading
    max_position_pct: float = 0.25  # per-symbol exposure as % of equity
    max_positions: int = 5
    take_profit_pct: float = 0.05  # +5% triggers intraday take-profit sell
    stop_loss_pct: float = 0.03  # -3% triggers 1st-tier soft stop-loss (evaluated with intraday analysis)
    hard_stop_loss_pct: float = 0.05  # -5% triggers 2nd-tier unconditional market stop-loss (<=0 disables tier-2)
    stop_loss_analysis_enabled: bool = True  # analyze intraday VWAP/MA/volume/support at soft stop-loss
    stop_loss_min_signals: int = 2  # minimum intraday breakdown signals (1~4) required to execute soft stop-loss
    stop_loss_require_volume: bool = True  # require high-volume bearish selloff (투매) to trigger soft stop-loss
    order_type: str = "limit"  # "limit" (KRX marketable limit w/ slippage guard) | "market"
    slippage_pct: float = 0.008  # +/- 0.8% marketable limit buffer (used for SELL limit or BUY if buy_limit_offset_pct is None)
    buy_limit_offset_pct: Optional[float] = None  # optional signed BUY limit offset (e.g. -0.002 = 0.2% pullback bid; None -> +slippage_pct)

    dry_run: bool = True  # when True, signals are logged but no orders placed

    # --- Surge Screener & Day-Trading Schedule (KST) ---
    timezone: str = "Asia/Seoul"
    scan_times: List[str] = field(default_factory=lambda: ["08:35", "09:07"])
    morning_exit_time: str = ""  # optional KST HH:MM to close morning positions (e.g. "10:30", "" disables)
    afternoon_prescan_time: str = ""  # optional KST HH:MM midday pre-scan for 12:30->13:00 afternoon momentum comparison
    afternoon_buy_time: str = ""  # optional KST HH:MM for 2nd intraday scan+buy start (e.g. "13:00", "" disables)
    afternoon_buy_end_time: str = ""  # optional KST HH:MM end of afternoon entry window (e.g. "14:00")
    afternoon_max_buy_count: int = 0  # <=0 falls back to max_buy_count
    afternoon_max_order_value: Optional[float] = None  # optional notional cap for afternoon buy (None -> max_order_value)
    liquidation_time: str = "15:15"  # liquidate day-traded positions before 15:20 close
    nxt_aftermarket_enabled: bool = False  # if True, carry NXT-tradable positions past KRX close and liquidate on NXT (15:40~20:00)
    nxt_liquidation_time: str = "19:50"  # NXT after-market limit liquidation time (KST, before 20:00 close)
    summary_time: str = "15:35"  # post-market daily investment summary notification (KST)
    evening_prep_time: str = ""  # optional KST HH:MM for evening daily-bar cache & watchlist prep (e.g. "18:00")
    daily_cache_path: str = ""  # optional JSON path for pre-cached 80d daily bars & watchlist
    evening_universe_size: int = 250  # number of active KRX stocks to pre-cache each evening
    evening_watchlist_size: int = 50  # number of top technical watchlist candidates saved each evening
    watchlist_bonus: float = 0.15  # score bonus for stocks in the evening pre-screened watchlist
    top_n: int = 10
    max_buy_count: int = 3  # max surging stocks to auto-buy after 2nd morning scan
    min_volume: int = 100_000  # minimum daily volume filter
    min_trading_value: float = 0.0  # minimum daily KRW trading value filter (e.g. 3_000_000_000 = 30억; <=0 disables)
    min_return_pct: float = 2.0  # minimum intraday return % filter
    max_return_pct: float = 15.0  # upper intraday return % cap to avoid chasing near limit-up (<=0 disables)
    min_price: float = 1_000.0  # exclude sub-1,000 KRW penny stocks
    max_price: Optional[float] = None  # optional upper share price cap (e.g. 50000 for 50/50 split on 100k cap)
    split_buy_enabled: bool = False  # if True, buy split_first_ratio (50%) first and add rest on intraday confirmation
    split_first_ratio: float = 0.50  # initial buy tranche ratio (0.1~0.9)
    split_addon_delay_seconds: int = 60  # minimum seconds after 1st fill before 2nd tranche add-on can trigger
    exclude_etf_spac: bool = True
    require_both_scans: bool = False  # if True, only buy stocks present in BOTH scans
    enable_technical_analysis: bool = True  # analyze daily chart (정배열/신고가/거래량급증/RSI/MACD)
    require_technical_signal: bool = False  # if True, strict filter requiring 정배열/골든크로스/신고가
    technical_weight: float = 0.40  # weight of chart technical score in final ranking (0.0~1.0)
    tech_pool_size: int = 25  # top N volume/return candidates to run daily chart analysis on
    max_rsi: Optional[float] = None  # optional RSI(14) ceiling to hard-exclude overbought stocks (e.g. 78.0)
    max_prev_day_return_pct: Optional[float] = None  # optional prior-day return % cap (None = allow prev-day limit-up stocks)
    max_disparity_5d_pct: Optional[float] = None  # optional 5-day SMA disparity % cap (e.g. 20.0 = block >+20% overextended)
    max_bb_upper_excess_pct: Optional[float] = None  # optional Bollinger upper-band excess % cap (e.g. 10.0)
    entry_filter_enabled: bool = False  # if True, verify 1m intraday anti-fakeout checks (above open/VWAP/MA5, no high rejection) before buying
    entry_max_pullback_from_high_pct: float = 2.5  # max allowed % drop from intraday high at entry time
    entry_min_pullback_from_high_pct: float = 0.0  # min required % pullback from intraday high (e.g. 0.5 avoids buying exact top tick)
    entry_max_recent_spike_pct: float = 0.0  # reject if last 2m spiked >= this % (e.g. 1.5 blocks chasing big green candle; <=0 disables)
    entry_max_vwap_stretch_pct: float = 0.0  # reject if price is > this % above intraday VWAP (e.g. 2.0 forces entry near VWAP; <=0 disables)
    entry_max_zero_vol_ratio: float = 0.0  # reject if fraction of recent 1m bars with 0 volume >= this ratio (e.g. 0.5; <=0 disables)
    entry_gap_exhaustion_min_gap_pct: float = 0.0  # reject gap-exhausted stocks if open gap >= this % AND intraday gain <= max_intraday_pct (<=0 disables)
    entry_gap_exhaustion_max_intraday_pct: float = 2.0  # max intraday % gain from open considered exhausted when gap >= min_gap_pct
    entry_stale_high_window_minutes: int = 0  # reject if day_high was not formed/retested within the last N 1m bars (e.g. 30; <=0 disables)
    # --- Early-Breakout, Top-Down Sector-First, Continuous Intraday & Hybrid AI Advisor ---
    sector_first_enabled: bool = False  # if True, screen today's leading sectors/themes first (top-down) before picking stocks
    sector_strict_only: bool = False  # False (Option 1): prioritize leading sectors w/ bonus & AI context; True (Option 2): strict leading-sector only
    sector_top_k: int = 5  # number of top leading sectors/themes to scan
    sector_max_rank: int = 0  # max rank inside a leading sector (e.g. 8 excludes #9+ laggards; <=0 disables)
    sector_max_20d_return_pct: float = 0.0  # exclude overheated sectors whose 20d avg cumulative return >= this % (e.g. 60.0; <=0 disables)
    sector_min_change_pct: float = 1.5  # minimum sector average return % to qualify as leading
    sector_min_leader_change_pct: float = 0.0  # minimum sector leader return % required (e.g. 10.0; <=0 disables)
    sector_min_rise_ratio: float = 0.55  # minimum fraction of rising stocks in sector (0.55 = 55%)
    sector_bonus: float = 0.25  # score bonus for stocks inside a leading sector (plus follower bonus when leader is strong)
    early_breakout_mode: bool = False  # if True, prefer early breakouts (+2.5%~+8.5% w/ volume) over overheated top movers
    early_breakout_min_pct: float = 2.5
    early_breakout_max_pct: float = 8.5
    continuous_trading_enabled: bool = False  # if True, continuously monitor & trade during intraday window when cash is free
    continuous_start_time: str = "09:20"
    continuous_end_time: str = "14:40"
    continuous_scan_interval_seconds: int = 60
    max_daily_trades: int = 3  # max entry rounds per day in continuous mode (<=0 disables limit)
    reentry_cooldown_seconds: int = 300  # minimum cooldown after exit before next entry (5 min)
    daily_loss_limit_pct: float = 0.07  # halt new entries for the day once realized loss <= -7% (<=0 disables)
    dynamic_tp_enabled: bool = False  # if True, activate AI + trailing-stop profit management from +3% instead of rigid TP
    dynamic_tp_activate_pct: float = 0.03  # +3.0% activates dynamic profit exit & trailing stop
    trailing_stop_pct: float = 0.015  # -1.5% pullback from peak triggers immediate trailing profit exit
    time_stop_minutes: int = 0  # optional stagnation time-stop in minutes (e.g. 75; <=0 disables)
    time_stop_min_peak_pct: float = 0.015  # disable time-stop if peak gain reached >= +1.5%
    time_stop_max_return_pct: float = 0.010  # trigger time-stop only if current return <= +1.0%
    ai_advisor_enabled: bool = False  # if True, consult AIAdvisor on 1m bars for entry/pullback/exit decisions
    ai_intervention_mode: str = "full"  # entry_only (lightweight: entry gate only) | entry_and_sl | full
    ai_advisor_backend: str = "agy"  # agy | openai | anthropic | ollama
    ai_advisor_model: str = "Gemini Carbon (Low)"
    ai_advisor_timeout_seconds: int = 25
    ai_min_confidence: float = 0.60
    ai_eval_cooldown_seconds: int = 45
    ai_entry_fallback_buy: bool = False  # False (fail-closed): skip BUY if AI call fails/times out
    ai_entry_max_slippage_pct: float = 0.0  # skip BUY if live price jumped >= this % above AI-evaluated price (<=0 disables)
    ai_exit_override_enabled: bool = False  # if True, let AI judge HOLD/SELL even above +5% / trailing and at/below -5% SL
    emergency_stop_loss_pct: float = 0.0  # optional hard disaster stop-loss ceiling when ai_exit_override_enabled=True (<=0 disables)
    ai_advisor_agy_bin: str = ""
    monitor_interval_seconds: int = 5
    unfilled_cancel_seconds: int = 60  # auto-cancel unfilled BUY limit orders after N seconds (<=0 disables)
    daytrade_liquidate_all: bool = False  # False = only liquidate symbols bought today
    scan_store_path: str = ""  # optional JSON path to persist daily 08:00/09:00 scans

    # --- Korea Investment & Securities (한국투자증권 KIS) ---
    kis_app_key: str = ""
    kis_app_secret: str = ""
    kis_account_no: str = ""
    kis_account_prdt_cd: str = "01"
    kis_is_mock: bool = True
    kis_token_cache_path: str = ".kis_token_cache.json"

    # --- Telegram Notifier / Manual Command Bot ---
    telegram_bot_token: str = ""
    telegram_chat_id: str = ""
    telegram_allowed_chat_ids: List[str] = field(default_factory=list)

    # --- Toss Invest (Korean market) ---
    toss_client_id: str = ""
    toss_client_secret: str = ""
    toss_base_url: str = ""
    toss_market: str = "KR"

    # --- Kiwoom (Korean market) ---
    kiwoom_account_id: str = ""
    kiwoom_account_pw: str = ""
    kiwoom_trade_id: str = ""
    kiwoom_trade_pw: str = ""
    kiwoom_server_ip: str = ""
    kiwoom_server_port: int = 20003

    # --- IBKR (US market) ---
    ib_host: str = "127.0.0.1"
    ib_port: int = 7497  # 7497 = paper, 7496 = live
    ib_client_id: int = 1

    @classmethod
    def from_env(cls, dotenv_path: str | None = None) -> "Config":
        _load_dotenv_file(dotenv_path)
        symbols_raw = os.getenv("SYMBOLS", "")
        symbols = [s.strip() for s in symbols_raw.split(",") if s.strip()]

        scan_times_raw = os.getenv("SCAN_TIMES", "08:35,09:07")
        scan_times = [t.strip() for t in scan_times_raw.split(",") if t.strip()]
        if not scan_times:
            scan_times = ["08:35", "09:07"]

        interval = os.getenv("INTERVAL", "1d")
        if interval in {"intraday", "minute", "60m", "60", "1h"}:
            interval = "60m"

        return cls(
            broker=os.getenv("BROKER", "paper").strip().lower(),
            symbols=symbols,
            interval=interval,
            lookback=_env_int("LOOKBACK", 60),
            bars_limit=_env_int("BARS_LIMIT", 60),
            max_order_value=(
                float(v)
                if (v := os.getenv("MAX_ORDER_VALUE", "").strip()) and float(v) > 0
                else None
            ),
            cash_fee_buffer_pct=max(0.0, min(0.05, _env_float("CASH_FEE_BUFFER_PCT", 0.002))),
            initial_cash=_env_float("INITIAL_CASH", 10_000_000.0),
            max_position_pct=_env_float("MAX_POSITION_PCT", 0.25),
            max_positions=_env_int("MAX_POSITIONS", 5),
            take_profit_pct=_env_float("TAKE_PROFIT_PCT", 0.05),
            stop_loss_pct=_env_float("STOP_LOSS_PCT", 0.03),
            hard_stop_loss_pct=_env_float("HARD_STOP_LOSS_PCT", 0.05),
            stop_loss_analysis_enabled=_env_bool("STOP_LOSS_ANALYSIS_ENABLED", True),
            stop_loss_min_signals=max(1, _env_int("STOP_LOSS_MIN_SIGNALS", 2)),
            stop_loss_require_volume=_env_bool("STOP_LOSS_REQUIRE_VOLUME", True),
            order_type=(
                v
                if (v := os.getenv("ORDER_TYPE", "limit").strip().lower()) in {"limit", "market"}
                else "limit"
            ),
            slippage_pct=max(0.0, _env_float("SLIPPAGE_PCT", 0.008)),
            buy_limit_offset_pct=(
                float(v)
                if (v := os.getenv("BUY_LIMIT_OFFSET_PCT", "").strip())
                else None
            ),
            dry_run=_env_bool("DRY_RUN", True),
            timezone=os.getenv("TIMEZONE", "Asia/Seoul").strip() or "Asia/Seoul",
            scan_times=scan_times,
            morning_exit_time=os.getenv("MORNING_EXIT_TIME", "").strip(),
            afternoon_prescan_time=os.getenv("AFTERNOON_PRESCAN_TIME", "").strip(),
            afternoon_buy_time=os.getenv("AFTERNOON_BUY_TIME", "").strip(),
            afternoon_buy_end_time=os.getenv("AFTERNOON_BUY_END_TIME", "").strip(),
            afternoon_max_buy_count=_env_int("AFTERNOON_MAX_BUY_COUNT", 0),
            afternoon_max_order_value=(
                float(v)
                if (v := os.getenv("AFTERNOON_MAX_ORDER_VALUE", "").strip()) and float(v) > 0
                else None
            ),
            liquidation_time=os.getenv("LIQUIDATION_TIME", "15:15").strip() or "15:15",
            nxt_aftermarket_enabled=_env_bool("NXT_AFTERMARKET_ENABLED", False),
            nxt_liquidation_time=os.getenv("NXT_LIQUIDATION_TIME", "19:50").strip() or "19:50",
            summary_time=os.getenv("SUMMARY_TIME", "15:35").strip() or "15:35",
            evening_prep_time=os.getenv("EVENING_PREP_TIME", "").strip(),
            daily_cache_path=_expand_path(os.getenv("DAILY_CACHE_PATH", "")),
            evening_universe_size=max(20, _env_int("EVENING_UNIVERSE_SIZE", 250)),
            evening_watchlist_size=max(5, _env_int("EVENING_WATCHLIST_SIZE", 50)),
            watchlist_bonus=max(0.0, min(0.5, _env_float("WATCHLIST_BONUS", 0.15))),
            top_n=_env_int("TOP_N", 10),
            max_buy_count=_env_int("MAX_BUY_COUNT", 3),
            min_volume=_env_int("MIN_VOLUME", 100_000),
            min_trading_value=max(0.0, _env_float("MIN_TRADING_VALUE", 0.0)),
            min_return_pct=_env_float("MIN_RETURN_PCT", 2.0),
            max_return_pct=_env_float("MAX_RETURN_PCT", 15.0),
            min_price=_env_float("MIN_PRICE", 1_000.0),
            max_price=(
                float(v)
                if (v := os.getenv("MAX_PRICE", "").strip()) and float(v) > 0
                else None
            ),
            split_buy_enabled=_env_bool("SPLIT_BUY_ENABLED", False),
            split_first_ratio=max(0.1, min(0.9, _env_float("SPLIT_FIRST_RATIO", 0.50))),
            split_addon_delay_seconds=max(0, _env_int("SPLIT_ADDON_DELAY_SECONDS", 60)),
            exclude_etf_spac=_env_bool("EXCLUDE_ETF_SPAC", True),
            require_both_scans=_env_bool("REQUIRE_BOTH_SCANS", False),
            enable_technical_analysis=_env_bool("ENABLE_TECHNICAL_ANALYSIS", True),
            require_technical_signal=_env_bool("REQUIRE_TECHNICAL_SIGNAL", False),
            technical_weight=_env_float("TECHNICAL_WEIGHT", 0.40),
            tech_pool_size=_env_int("TECH_POOL_SIZE", 25),
            max_rsi=(
                float(v)
                if (v := os.getenv("MAX_RSI", "").strip()) and float(v) > 0
                else None
            ),
            max_prev_day_return_pct=(
                float(v)
                if (v := os.getenv("MAX_PREV_DAY_RETURN_PCT", "").strip()) and float(v) > 0
                else None
            ),
            max_disparity_5d_pct=(
                float(v)
                if (v := os.getenv("MAX_DISPARITY_5D_PCT", "").strip()) and float(v) > 0
                else None
            ),
            max_bb_upper_excess_pct=(
                float(v)
                if (v := os.getenv("MAX_BB_UPPER_EXCESS_PCT", "").strip()) and float(v) > 0
                else None
            ),
            entry_filter_enabled=_env_bool("ENTRY_FILTER_ENABLED", False),
            entry_max_pullback_from_high_pct=max(
                0.5, _env_float("ENTRY_MAX_PULLBACK_FROM_HIGH_PCT", 2.5)
            ),
            entry_min_pullback_from_high_pct=max(
                0.0, _env_float("ENTRY_MIN_PULLBACK_FROM_HIGH_PCT", 0.0)
            ),
            entry_max_recent_spike_pct=max(
                0.0, _env_float("ENTRY_MAX_RECENT_SPIKE_PCT", 0.0)
            ),
            entry_max_vwap_stretch_pct=max(
                0.0, _env_float("ENTRY_MAX_VWAP_STRETCH_PCT", 0.0)
            ),
            entry_max_zero_vol_ratio=max(
                0.0, min(1.0, _env_float("ENTRY_MAX_ZERO_VOL_RATIO", 0.0))
            ),
            entry_gap_exhaustion_min_gap_pct=max(
                0.0, _env_float("ENTRY_GAP_EXHAUSTION_MIN_GAP_PCT", 0.0)
            ),
            entry_gap_exhaustion_max_intraday_pct=max(
                0.0, _env_float("ENTRY_GAP_EXHAUSTION_MAX_INTRADAY_PCT", 2.0)
            ),
            entry_stale_high_window_minutes=max(
                0, _env_int("ENTRY_STALE_HIGH_WINDOW_MINUTES", 0)
            ),
            sector_first_enabled=_env_bool("SECTOR_FIRST_ENABLED", False),
            sector_strict_only=_env_bool("SECTOR_STRICT_ONLY", False),
            sector_top_k=max(1, _env_int("SECTOR_TOP_K", 5)),
            sector_max_rank=max(0, _env_int("SECTOR_MAX_RANK", 0)),
            sector_max_20d_return_pct=max(
                0.0, _env_float("SECTOR_MAX_20D_RETURN_PCT", 0.0)
            ),
            sector_min_change_pct=max(0.0, _env_float("SECTOR_MIN_CHANGE_PCT", 1.5)),
            sector_min_leader_change_pct=max(
                0.0, _env_float("SECTOR_MIN_LEADER_CHANGE_PCT", 0.0)
            ),
            sector_min_rise_ratio=max(0.0, min(1.0, _env_float("SECTOR_MIN_RISE_RATIO", 0.55))),
            sector_bonus=max(0.0, min(0.6, _env_float("SECTOR_BONUS", 0.25))),
            early_breakout_mode=_env_bool("EARLY_BREAKOUT_MODE", False),
            early_breakout_min_pct=max(0.5, _env_float("EARLY_BREAKOUT_MIN_PCT", 2.5)),
            early_breakout_max_pct=max(2.0, _env_float("EARLY_BREAKOUT_MAX_PCT", 8.5)),
            continuous_trading_enabled=_env_bool("CONTINUOUS_TRADING_ENABLED", False),
            continuous_start_time=os.getenv("CONTINUOUS_START_TIME", "09:20").strip() or "09:20",
            continuous_end_time=os.getenv("CONTINUOUS_END_TIME", "14:40").strip() or "14:40",
            continuous_scan_interval_seconds=max(
                10, _env_int("CONTINUOUS_SCAN_INTERVAL_SECONDS", 60)
            ),
            max_daily_trades=_env_int("MAX_DAILY_TRADES", 3),
            reentry_cooldown_seconds=max(0, _env_int("REENTRY_COOLDOWN_SECONDS", 300)),
            daily_loss_limit_pct=max(0.0, _env_float("DAILY_LOSS_LIMIT_PCT", 0.07)),
            dynamic_tp_enabled=_env_bool("DYNAMIC_TP_ENABLED", False),
            dynamic_tp_activate_pct=max(0.005, _env_float("DYNAMIC_TP_ACTIVATE_PCT", 0.03)),
            trailing_stop_pct=max(0.003, _env_float("TRAILING_STOP_PCT", 0.015)),
            time_stop_minutes=max(0, _env_int("TIME_STOP_MINUTES", 0)),
            time_stop_min_peak_pct=max(0.0, _env_float("TIME_STOP_MIN_PEAK_PCT", 0.015)),
            time_stop_max_return_pct=_env_float("TIME_STOP_MAX_RETURN_PCT", 0.010),
            ai_advisor_enabled=_env_bool("AI_ADVISOR_ENABLED", False),
            ai_intervention_mode=(
                os.getenv("AI_INTERVENTION_MODE", "full").strip().lower() or "full"
            ),
            ai_advisor_backend=os.getenv("AI_ADVISOR_BACKEND", "agy").strip().lower() or "agy",
            ai_advisor_model=(
                os.getenv("AI_ADVISOR_MODEL", "Gemini Carbon (Low)").strip()
                or "Gemini Carbon (Low)"
            ),
            ai_advisor_timeout_seconds=max(5, _env_int("AI_ADVISOR_TIMEOUT_SECONDS", 25)),
            ai_min_confidence=max(0.0, min(1.0, _env_float("AI_MIN_CONFIDENCE", 0.60))),
            ai_eval_cooldown_seconds=max(5, _env_int("AI_EVAL_COOLDOWN_SECONDS", 45)),
            ai_entry_fallback_buy=_env_bool("AI_ENTRY_FALLBACK_BUY", False),
            ai_entry_max_slippage_pct=max(
                0.0, _env_float("AI_ENTRY_MAX_SLIPPAGE_PCT", 0.0)
            ),
            ai_exit_override_enabled=_env_bool("AI_EXIT_OVERRIDE_ENABLED", False),
            emergency_stop_loss_pct=max(0.0, _env_float("EMERGENCY_STOP_LOSS_PCT", 0.0)),
            ai_advisor_agy_bin=_expand_path(os.getenv("AI_ADVISOR_AGY_BIN", "")),
            monitor_interval_seconds=_env_int("MONITOR_INTERVAL_SECONDS", 5),
            unfilled_cancel_seconds=_env_int("UNFILLED_CANCEL_SECONDS", 60),
            daytrade_liquidate_all=_env_bool("DAYTRADE_LIQUIDATE_ALL", False),
            scan_store_path=_expand_path(os.getenv("SCAN_STORE_PATH", "")),
            kis_app_key=os.getenv("KIS_APP_KEY", "").strip(),
            kis_app_secret=os.getenv("KIS_APP_SECRET", "").strip(),
            kis_account_no=os.getenv("KIS_ACCOUNT_NO", "").strip(),
            kis_account_prdt_cd=os.getenv("KIS_ACCOUNT_PRDT_CD", "01").strip() or "01",
            kis_is_mock=_env_bool("KIS_IS_MOCK", True),
            kis_token_cache_path=_expand_path(
                os.getenv("KIS_TOKEN_CACHE_PATH", ".kis_token_cache.json")
            ),
            telegram_bot_token=os.getenv("TELEGRAM_BOT_TOKEN", "").strip(),
            telegram_chat_id=os.getenv("TELEGRAM_CHAT_ID", "").strip(),
            telegram_allowed_chat_ids=[
                c.strip()
                for c in os.getenv("TELEGRAM_ALLOWED_CHAT_IDS", os.getenv("TELEGRAM_CHAT_ID", "")).split(",")
                if c.strip()
            ],
            toss_client_id=os.getenv("TOSSEST_CLIENT_ID", "").strip(),
            toss_client_secret=os.getenv("TOSSEST_CLIENT_SECRET", "").strip(),
            toss_base_url=os.getenv("TOSSEST_BASE_URL", "").strip(),
            toss_market=os.getenv("TOSSEST_MARKET", "KR").strip().upper() or "KR",
            kiwoom_account_id=os.getenv("KIWOOM_ACCOUNT_ID", ""),
            kiwoom_account_pw=os.getenv("KIWOOM_ACCOUNT_PW", ""),
            kiwoom_trade_id=os.getenv("KIWOOM_TRADE_ID", ""),
            kiwoom_trade_pw=os.getenv("KIWOOM_TRADE_PW", ""),
            kiwoom_server_ip=os.getenv("KIWOOM_SERVER_IP", ""),
            kiwoom_server_port=_env_int("KIWOOM_SERVER_PORT", 20003),
            ib_host=os.getenv("IB_HOST", "127.0.0.1"),
            ib_port=_env_int("IB_PORT", 7497),
            ib_client_id=_env_int("IB_CLIENT_ID", 1),
        )
