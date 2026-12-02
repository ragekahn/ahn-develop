"""Holdings / portfolio inquiry service.

Fetches account balances and held positions from any :class:`Broker`, enriches
positions with real-time prices (via :class:`DataProvider` when the broker does
not supply live quotes), and computes cost basis, market value, unrealized PnL,
return %, and portfolio weights.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Dict, List, Optional
from zoneinfo import ZoneInfo

from .broker.base import Broker
from .data.base import DataProvider
from .logger import get_logger
from .models import AccountState, Position

_log = get_logger()
_KST = ZoneInfo("Asia/Seoul")


@dataclass
class HoldingDetail:
    """Enriched view of a single held stock position."""

    symbol: str
    name: str
    quantity: int
    avg_price: float
    current_price: float
    cost_basis: float
    market_value: float
    unrealized_pnl: float
    return_pct: float
    weight_pct: float
    market: str = "KR"
    currency: str = "KRW"
    category: str = "long_term"  # "daytrade" | "long_term"

    def to_dict(self) -> dict:
        return {
            "symbol": self.symbol,
            "name": self.name,
            "quantity": self.quantity,
            "avg_price": round(self.avg_price, 2),
            "current_price": round(self.current_price, 2),
            "cost_basis": round(self.cost_basis, 2),
            "market_value": round(self.market_value, 2),
            "unrealized_pnl": round(self.unrealized_pnl, 2),
            "return_pct": round(self.return_pct, 2),
            "weight_pct": round(self.weight_pct, 2),
            "market": self.market,
            "currency": self.currency,
            "category": self.category,
        }


@dataclass
class PortfolioSummary:
    """Full account + holdings snapshot."""

    cash: float
    total_cost: float
    total_market_value: float
    equity: float
    total_unrealized_pnl: float
    total_return_pct: float
    currency: str = "KRW"
    usd_cost: float = 0.0
    usd_market_value: float = 0.0
    usd_unrealized_pnl: float = 0.0
    holdings: List[HoldingDetail] = field(default_factory=list)
    fetched_at: datetime = field(default_factory=lambda: datetime.now(_KST))

    def to_dict(self) -> dict:
        return {
            "cash": round(self.cash, 2),
            "total_cost": round(self.total_cost, 2),
            "total_market_value": round(self.total_market_value, 2),
            "equity": round(self.equity, 2),
            "total_unrealized_pnl": round(self.total_unrealized_pnl, 2),
            "total_return_pct": round(self.total_return_pct, 2),
            "currency": self.currency,
            "usd_cost": round(self.usd_cost, 2),
            "usd_market_value": round(self.usd_market_value, 2),
            "usd_unrealized_pnl": round(self.usd_unrealized_pnl, 2),
            "holdings_count": len(self.holdings),
            "fetched_at": self.fetched_at.isoformat(),
            "holdings": [h.to_dict() for h in self.holdings],
            # Backward-compatible alias used by the original dashboard UI
            "positions": [h.to_dict() for h in self.holdings],
        }


def _resolve_live_price(
    pos: Position, data_provider: Optional[DataProvider]
) -> float:
    """Return the best available current price for *pos*."""
    if pos.current_price is not None and pos.current_price > 0:
        return float(pos.current_price)
    if data_provider is not None:
        get_price = getattr(data_provider, "get_price", None)
        if callable(get_price):
            try:
                p = get_price(pos.symbol)
                if p is not None and float(p) > 0:
                    return float(p)
            except Exception as exc:
                _log.debug("get_price failed for %s: %s", pos.symbol, exc)
        try:
            bars = data_provider.get_bars(pos.symbol, "1d", 1)
            if bars and bars[-1].close > 0:
                return float(bars[-1].close)
        except Exception as exc:
            _log.debug("get_bars fallback failed for %s: %s", pos.symbol, exc)
    return float(pos.avg_price)


def fetch_portfolio_summary(
    broker: Broker,
    data_provider: Optional[DataProvider] = None,
    symbol_names: Optional[Dict[str, str]] = None,
    daytrade_symbols: Optional[set[str]] = None,
    tz_name: str = "Asia/Seoul",
) -> PortfolioSummary:
    """Query *broker* for account cash + positions and enrich with live PnL."""
    account: AccountState = broker.get_account()
    raw_positions: Dict[str, Position] = broker.get_positions()
    names = symbol_names or {}
    dt_syms = {s.upper() for s in (daytrade_symbols or set())}

    account_currency = (account.currency or "KRW").upper()
    enriched: List[HoldingDetail] = []
    total_cost = 0.0
    total_market_value = 0.0
    usd_cost = 0.0
    usd_mv = 0.0

    for symbol, pos in raw_positions.items():
        if pos.quantity <= 0:
            continue
        cur_price = _resolve_live_price(pos, data_provider)
        cost = pos.quantity * pos.avg_price
        mv = pos.quantity * cur_price
        pnl = mv - cost
        ret_pct = ((cur_price - pos.avg_price) / pos.avg_price * 100.0) if pos.avg_price > 0 else 0.0
        name = pos.name or names.get(symbol, "")
        pos_cur = (getattr(pos, "currency", "") or ("KRW" if pos.market == "KR" else "USD")).upper()

        if pos_cur == account_currency:
            total_cost += cost
            total_market_value += mv
        elif pos_cur == "USD":
            usd_cost += cost
            usd_mv += mv
        else:
            total_cost += cost
            total_market_value += mv

        enriched.append(
            HoldingDetail(
                symbol=symbol,
                name=name,
                quantity=pos.quantity,
                avg_price=pos.avg_price,
                current_price=cur_price,
                cost_basis=cost,
                market_value=mv,
                unrealized_pnl=pnl,
                return_pct=ret_pct,
                weight_pct=0.0,
                market=pos.market,
                currency=pos_cur,
                category="daytrade" if symbol.upper() in dt_syms else "long_term",
            )
        )

    equity = account.cash + total_market_value if (total_market_value > 0 or not enriched) else account.equity
    if equity <= 0:
        equity = max(account.equity, account.cash + total_market_value)

    for h in enriched:
        if h.currency == account_currency and equity > 0:
            h.weight_pct = (h.market_value / equity) * 100.0
        elif h.currency == "USD" and usd_mv > 0:
            h.weight_pct = (h.market_value / usd_mv) * 100.0

    enriched.sort(key=lambda h: (h.currency != account_currency, -h.market_value))
    total_pnl = total_market_value - total_cost
    total_ret_pct = (total_pnl / total_cost * 100.0) if total_cost > 0 else 0.0
    usd_pnl = usd_mv - usd_cost

    try:
        tz = ZoneInfo(tz_name)
    except Exception:
        tz = _KST

    return PortfolioSummary(
        cash=account.cash,
        total_cost=total_cost,
        total_market_value=total_market_value,
        equity=equity,
        total_unrealized_pnl=total_pnl,
        total_return_pct=total_ret_pct,
        currency=account_currency,
        usd_cost=usd_cost,
        usd_market_value=usd_mv,
        usd_unrealized_pnl=usd_pnl,
        holdings=enriched,
        fetched_at=datetime.now(tz),
    )


def format_portfolio_table(summary: PortfolioSummary) -> str:
    """Format a :class:`PortfolioSummary` as a readable CLI report."""
    cur = summary.currency
    fmt_amt = (lambda v: f"{v:,.0f} {cur}") if cur == "KRW" else (lambda v: f"{v:,.2f} {cur}")
    sign = "+" if summary.total_unrealized_pnl >= 0 else ""

    lines = [
        "=" * 84,
        f"  보유종목 현황 ({summary.fetched_at.strftime('%Y-%m-%d %H:%M:%S %Z')})",
        "-" * 84,
        f"  예수금(현금)   : {fmt_amt(summary.cash)}",
        f"  국내 매입금액  : {fmt_amt(summary.total_cost)}",
        f"  국내 평가금액  : {fmt_amt(summary.total_market_value)}",
        f"  국내 자산합계  : {fmt_amt(summary.equity)}",
        f"  국내 평가손익  : {sign}{fmt_amt(summary.total_unrealized_pnl)} "
        f"({sign}{summary.total_return_pct:.2f}%)",
    ]
    if summary.usd_cost > 0 or summary.usd_market_value > 0:
        u_ret = (summary.usd_unrealized_pnl / summary.usd_cost * 100.0) if summary.usd_cost > 0 else 0.0
        u_sign = "+" if summary.usd_unrealized_pnl >= 0 else ""
        lines.append(
            f"  해외(USD) 평가 : ${summary.usd_market_value:,.2f} "
            f"(매입 ${summary.usd_cost:,.2f} | 손익 {u_sign}${summary.usd_unrealized_pnl:,.2f}, {u_sign}{u_ret:.2f}%)"
        )
    lines.append("-" * 84)
    if not summary.holdings:
        lines.append("  보유 중인 종목이 없습니다.")
    else:
        lines.append(
            f"  {'구분':<4} {'종목코드':<8} {'종목명':<14} {'통화':<4} {'수량':>6} {'평단가':>10} "
            f"{'현재가':>10} {'평가손익':>12} {'수익률':>8}"
        )
        lines.append("  " + "-" * 84)
        for h in summary.holdings:
            label = (h.name or "-")[:12]
            cat = "당일" if h.category == "daytrade" else "장기"
            if h.currency == "KRW":
                avg_s = f"{h.avg_price:>10,.0f}"
                cur_s = f"{h.current_price:>10,.0f}"
                pnl_s = f"{h.unrealized_pnl:>+12,.0f}"
            else:
                avg_s = f"{h.avg_price:>10,.2f}"
                cur_s = f"{h.current_price:>10,.2f}"
                pnl_s = f"{h.unrealized_pnl:>+12,.2f}"
            lines.append(
                f"  {cat:<4} {h.symbol:<8} {label:<14} {h.currency:<4} {h.quantity:>6,d} "
                f"{avg_s} {cur_s} {pnl_s} {h.return_pct:>+7.2f}%"
            )
    lines.append("=" * 84)
    return "\n".join(lines)
