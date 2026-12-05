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
    max_order_value: Optional[float] = None  # optional notional cap per order

    initial_cash: float = 10_000_000.0  # default 10M KRW for KRX paper trading
    max_position_pct: float = 0.25  # per-symbol exposure as % of equity
    max_positions: int = 5
    take_profit_pct: float = 0.05  # +5% triggers intraday take-profit sell
    stop_loss_pct: float = 0.03  # -3% triggers intraday stop-loss sell
    order_type: str = "limit"  # "limit" (KRX marketable limit w/ slippage guard) | "market"
    slippage_pct: float = 0.008  # +/- 0.8% marketable limit buffer to prevent bad fills & KIS upper-limit margin rejections

    dry_run: bool = True  # when True, signals are logged but no orders placed

    # --- Surge Screener & Day-Trading Schedule (KST) ---
    timezone: str = "Asia/Seoul"
    scan_times: List[str] = field(default_factory=lambda: ["08:35", "09:07"])
    liquidation_time: str = "15:15"  # liquidate day-traded positions before 15:20 close
    summary_time: str = "15:35"  # post-market daily investment summary notification (KST)
    top_n: int = 10
    max_buy_count: int = 3  # max surging stocks to auto-buy after 2nd morning scan
    min_volume: int = 100_000  # minimum daily volume filter
    min_return_pct: float = 2.0  # minimum intraday return % filter
    max_return_pct: float = 15.0  # upper intraday return % cap to avoid chasing near limit-up (<=0 disables)
    min_price: float = 1_000.0  # exclude sub-1,000 KRW penny stocks
    exclude_etf_spac: bool = True
    require_both_scans: bool = False  # if True, only buy stocks present in BOTH scans
    enable_technical_analysis: bool = True  # analyze daily chart (정배열/신고가/거래량급증/RSI/MACD)
    require_technical_signal: bool = False  # if True, strict filter requiring 정배열/골든크로스/신고가
    technical_weight: float = 0.40  # weight of chart technical score in final ranking (0.0~1.0)
    tech_pool_size: int = 25  # top N volume/return candidates to run daily chart analysis on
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
                if (v := os.getenv("MAX_ORDER_VALUE", "").strip())
                else None
            ),
            initial_cash=_env_float("INITIAL_CASH", 10_000_000.0),
            max_position_pct=_env_float("MAX_POSITION_PCT", 0.25),
            max_positions=_env_int("MAX_POSITIONS", 5),
            take_profit_pct=_env_float("TAKE_PROFIT_PCT", 0.05),
            stop_loss_pct=_env_float("STOP_LOSS_PCT", 0.03),
            order_type=(
                v
                if (v := os.getenv("ORDER_TYPE", "limit").strip().lower()) in {"limit", "market"}
                else "limit"
            ),
            slippage_pct=max(0.0, _env_float("SLIPPAGE_PCT", 0.008)),
            dry_run=_env_bool("DRY_RUN", True),
            timezone=os.getenv("TIMEZONE", "Asia/Seoul").strip() or "Asia/Seoul",
            scan_times=scan_times,
            liquidation_time=os.getenv("LIQUIDATION_TIME", "15:15").strip() or "15:15",
            summary_time=os.getenv("SUMMARY_TIME", "15:35").strip() or "15:35",
            top_n=_env_int("TOP_N", 10),
            max_buy_count=_env_int("MAX_BUY_COUNT", 3),
            min_volume=_env_int("MIN_VOLUME", 100_000),
            min_return_pct=_env_float("MIN_RETURN_PCT", 2.0),
            max_return_pct=_env_float("MAX_RETURN_PCT", 15.0),
            min_price=_env_float("MIN_PRICE", 1_000.0),
            exclude_etf_spac=_env_bool("EXCLUDE_ETF_SPAC", True),
            require_both_scans=_env_bool("REQUIRE_BOTH_SCANS", False),
            enable_technical_analysis=_env_bool("ENABLE_TECHNICAL_ANALYSIS", True),
            require_technical_signal=_env_bool("REQUIRE_TECHNICAL_SIGNAL", False),
            technical_weight=_env_float("TECHNICAL_WEIGHT", 0.40),
            tech_pool_size=_env_int("TECH_POOL_SIZE", 25),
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
