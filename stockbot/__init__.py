"""stockbot - a modular, multi-market trading bot framework."""
from .config import Config
from .daytrader import DayTrader
from .engine import EngineReport, TradingEngine
from .models import (
    AccountState,
    Bar,
    DayTradeRecord,
    Order,
    Position,
    ScanSnapshot,
    ScreenedStock,
    Signal,
)
from .portfolio import HoldingDetail, PortfolioSummary, fetch_portfolio_summary
from .screener import (
    MarketScreener,
    NaverMarketScreener,
    ScanHistoryStore,
    UniverseBarScreener,
    compare_scans,
    enrich_with_technical_analysis,
)
from .technical import TechnicalReport, analyze_bars
from .telegram_bot import TelegramCommandBot, TelegramNotifier

__version__ = "0.4.0"

__all__ = [
    "Config",
    "DayTrader",
    "TradingEngine",
    "EngineReport",
    "Bar",
    "Order",
    "Position",
    "Signal",
    "AccountState",
    "ScreenedStock",
    "ScanSnapshot",
    "DayTradeRecord",
    "HoldingDetail",
    "PortfolioSummary",
    "fetch_portfolio_summary",
    "MarketScreener",
    "NaverMarketScreener",
    "UniverseBarScreener",
    "ScanHistoryStore",
    "compare_scans",
    "enrich_with_technical_analysis",
    "TechnicalReport",
    "analyze_bars",
    "TelegramNotifier",
    "TelegramCommandBot",
    "__version__",
]
