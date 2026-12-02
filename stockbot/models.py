"""Core domain models for the trading bot."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import Optional


class Side(str, Enum):
    BUY = "buy"
    SELL = "sell"


class OrderType(str, Enum):
    MARKET = "market"
    LIMIT = "limit"


class OrderStatus(str, Enum):
    PENDING = "pending"
    FILLED = "filled"
    CANCELLED = "cancelled"
    REJECTED = "rejected"


@dataclass
class Bar:
    """A single OHLCV price bar."""

    symbol: str
    timestamp: datetime
    open: float
    high: float
    low: float
    close: float
    volume: float

    @property
    def price(self) -> float:
        """Most recent price (close of the bar)."""
        return self.close


@dataclass
class Signal:
    """A trading decision produced by a strategy."""

    symbol: str
    side: Side
    strength: float = 1.0  # 0.0 ~ 1.0
    reason: str = ""


@dataclass
class Position:
    """A currently held position in a single symbol."""

    symbol: str
    quantity: int
    avg_price: float = 0.0
    name: str = ""
    current_price: Optional[float] = None
    market: str = "KR"
    currency: str = "KRW"

    @property
    def effective_price(self) -> float:
        """Current market price if available, otherwise avg_price."""
        if self.current_price is not None and self.current_price > 0:
            return self.current_price
        return self.avg_price

    @property
    def cost_basis(self) -> float:
        return self.quantity * self.avg_price

    @property
    def market_value(self) -> float:
        return self.quantity * self.effective_price

    @property
    def unrealized_pnl(self) -> float:
        return (self.effective_price - self.avg_price) * self.quantity

    @property
    def return_pct(self) -> float:
        if self.avg_price <= 0:
            return 0.0
        return ((self.effective_price - self.avg_price) / self.avg_price) * 100.0


@dataclass
class ScreenedStock:
    """A surging stock candidate discovered by the market screener."""

    symbol: str
    name: str
    market: str  # KOSPI | KOSDAQ | KR | US
    price: float
    change_pct: float  # intraday return % (e.g. 7.45 for +7.45%)
    volume: int
    trading_value: float = 0.0
    prev_close: float = 0.0
    score: float = 0.0
    scanned_at: datetime = field(
        default_factory=lambda: datetime.now(timezone.utc)
    )
    scan_label: str = ""  # e.g. "08:00", "09:00", "manual"
    momentum_delta_pct: Optional[float] = None  # change_pct(09:00) - change_pct(08:00)
    volume_growth_ratio: Optional[float] = None  # volume(09:00) / volume(08:00)
    matched_both_scans: bool = False
    tech_score: float = 0.0  # 0.0 ~ 1.0 chart technical score
    tech_signals: list[str] = field(default_factory=list)
    technical: Optional[dict] = None

    def to_dict(self) -> dict:
        return {
            "symbol": self.symbol,
            "name": self.name,
            "market": self.market,
            "price": self.price,
            "change_pct": round(self.change_pct, 2),
            "volume": int(self.volume),
            "trading_value": round(self.trading_value, 2),
            "prev_close": self.prev_close,
            "score": round(self.score, 4),
            "scanned_at": self.scanned_at.isoformat(),
            "scan_label": self.scan_label,
            "momentum_delta_pct": (
                round(self.momentum_delta_pct, 2)
                if self.momentum_delta_pct is not None
                else None
            ),
            "volume_growth_ratio": (
                round(self.volume_growth_ratio, 2)
                if self.volume_growth_ratio is not None
                else None
            ),
            "matched_both_scans": self.matched_both_scans,
            "tech_score": round(self.tech_score, 4),
            "tech_signals": list(self.tech_signals),
            "technical": self.technical,
        }


@dataclass
class ScanSnapshot:
    """Result of a single TOP-N market scan (e.g. 08:00 or 09:00)."""

    label: str
    scanned_at: datetime
    stocks: list[ScreenedStock] = field(default_factory=list)
    source: str = "naver"

    def to_dict(self) -> dict:
        return {
            "label": self.label,
            "scanned_at": self.scanned_at.isoformat(),
            "source": self.source,
            "count": len(self.stocks),
            "stocks": [s.to_dict() for s in self.stocks],
        }


@dataclass
class DayTradeRecord:
    """Audit record of an intraday trading action."""

    timestamp: datetime
    symbol: str
    side: Side
    quantity: int
    price: float
    status: OrderStatus
    reason: str = ""
    name: str = ""
    order_id: Optional[str] = None
    pnl: Optional[float] = None
    return_pct: Optional[float] = None

    def to_dict(self) -> dict:
        return {
            "timestamp": self.timestamp.isoformat(),
            "symbol": self.symbol,
            "name": self.name,
            "side": self.side.value,
            "quantity": self.quantity,
            "price": self.price,
            "status": self.status.value,
            "reason": self.reason,
            "order_id": self.order_id,
            "pnl": round(self.pnl, 2) if self.pnl is not None else None,
            "return_pct": (
                round(self.return_pct, 2) if self.return_pct is not None else None
            ),
        }


@dataclass
class AccountState:
    """Broker account summary."""

    cash: float
    equity: float
    currency: str = "USD"


@dataclass
class Order:
    """An order to be (or already) placed with a broker."""

    symbol: str
    side: Side
    quantity: int
    order_type: OrderType = OrderType.MARKET
    limit_price: Optional[float] = None
    order_id: Optional[str] = None
    status: OrderStatus = OrderStatus.PENDING
    filled_price: Optional[float] = None
    error: Optional[str] = None
    timestamp: datetime = field(
        default_factory=lambda: datetime.now(timezone.utc)
    )
