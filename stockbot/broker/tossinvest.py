"""TossInvestBroker -- Official Toss Securities (토스증권) OpenAPI v1 Broker.

Endpoints used (``https://openapi.tossinvest.com``):
  * ``GET  /api/v1/accounts``               -> resolve ``accountSeq``
  * ``GET  /api/v1/buying-power?currency=`` -> cash buying power
  * ``GET  /api/v1/holdings``               -> held KR/US stock positions & market value
  * ``POST /api/v1/orders``                 -> place BUY/SELL order
  * ``POST /api/v1/orders/{orderId}/cancel``-> cancel pending order
"""
from __future__ import annotations

import os
from typing import Any, Dict, List, Optional

from ..data.tossinvest import TossInvestClient
from ..models import (
    AccountState,
    Order,
    OrderStatus,
    OrderType,
    Position,
    Side,
)
from .base import Broker

_TOSS_STATUS = {
    "PENDING": OrderStatus.PENDING,
    "PARTIALLY_FILLED": OrderStatus.PENDING,
    "FILLED": OrderStatus.FILLED,
    "CANCELED": OrderStatus.CANCELLED,
    "CANCELLED": OrderStatus.CANCELLED,
    "REJECTED": OrderStatus.REJECTED,
    "FAILED": OrderStatus.REJECTED,
}


def _unwrap_result(data: Any) -> Any:
    if isinstance(data, dict) and "result" in data and data["result"] is not None:
        return data["result"]
    if isinstance(data, dict) and "data" in data and data["data"] is not None:
        return data["data"]
    return data


def _as_rows(data: Any) -> List[Dict[str, Any]]:
    inner = _unwrap_result(data)
    if isinstance(inner, list):
        return [row for row in inner if isinstance(row, dict)]
    if isinstance(inner, dict):
        for key in ("items", "holdings", "orders", "list", "rows", "data"):
            value = inner.get(key)
            if isinstance(value, list):
                return [row for row in value if isinstance(row, dict)]
        if inner.get("symbol") or inner.get("ticker"):
            return [inner]
    return []


def _to_float(value: Any, default: float = 0.0) -> float:
    try:
        if value in (None, ""):
            return default
        return float(str(value).replace(",", ""))
    except (TypeError, ValueError):
        return default


def _to_int(value: Any, default: int = 0) -> int:
    try:
        if value in (None, ""):
            return default
        return int(float(str(value).replace(",", "")))
    except (TypeError, ValueError):
        return default


class TossInvestBroker(Broker):
    """Toss Securities OpenAPI v1 broker backed by :class:`TossInvestClient`."""

    def __init__(
        self,
        client_id: Optional[str] = None,
        client_secret: Optional[str] = None,
        api_key: Optional[str] = None,
        account_no: Optional[str] = None,
        base_url: Optional[str] = None,
        market: Optional[str] = None,
    ) -> None:
        client_id = client_id or os.environ.get("TOSSEST_CLIENT_ID", "")
        client_secret = client_secret or os.environ.get("TOSSEST_CLIENT_SECRET", "")
        base_url = base_url or os.environ.get("TOSSEST_BASE_URL") or None
        market = (market or os.environ.get("TOSSEST_MARKET") or "KR").upper()
        self._client = TossInvestClient(
            client_id=client_id,
            client_secret=client_secret,
            base_url=base_url,
            market=market,
        )

    # -- Broker API ------------------------------------------------------
    def get_account(self) -> AccountState:
        """Return KRW (or USD) buying power and total equity."""
        currency = "KRW" if self._client.market == "KR" else "USD"
        bp_raw = self._client.get(f"/api/v1/buying-power?currency={currency}", account=True)
        bp = _unwrap_result(bp_raw)
        cash = _to_float(
            bp.get("cashBuyingPower") if isinstance(bp, dict) else 0.0
        )

        holdings_mv = 0.0
        try:
            h_raw = self._client.get("/api/v1/holdings", account=True)
            h_inner = _unwrap_result(h_raw)
            if isinstance(h_inner, dict):
                mv_obj = h_inner.get("marketValue")
                if isinstance(mv_obj, dict):
                    amt_obj = mv_obj.get("amount")
                    if isinstance(amt_obj, dict):
                        holdings_mv = _to_float(amt_obj.get(currency.lower()))
        except Exception:
            holdings_mv = 0.0

        return AccountState(cash=cash, equity=cash + holdings_mv, currency=currency)

    def get_positions(self) -> Dict[str, Position]:
        """Return currently held stock positions keyed by symbol."""
        data = self._client.get("/api/v1/holdings", account=True)
        positions: Dict[str, Position] = {}
        for row in _as_rows(data):
            symbol = str(
                row.get("symbol")
                or row.get("ticker")
                or row.get("tickerCd")
                or ""
            ).strip()
            if not symbol:
                continue
            quantity = _to_int(
                row.get("quantity")
                or row.get("qty")
                or row.get("holdQty")
            )
            if quantity <= 0:
                continue
            avg_price = _to_float(
                row.get("averagePurchasePrice")
                or row.get("avgAcqPrc")
                or row.get("avgPrice"),
                _to_float(row.get("lastPrice") or row.get("prc")),
            )
            cur_raw = (
                row.get("lastPrice")
                or row.get("curPrc")
                or row.get("nowPrc")
                or row.get("currentPrice")
                or row.get("prc")
            )
            current_price = _to_float(cur_raw) if cur_raw not in (None, "") else None
            name = str(
                row.get("name")
                or row.get("tickerNm")
                or row.get("itemNm")
                or ""
            ).strip()
            market = str(row.get("marketCountry") or self._client.market or "KR").upper()
            currency = str(
                row.get("currency") or ("KRW" if market == "KR" else "USD")
            ).upper()
            positions[symbol] = Position(
                symbol=symbol,
                quantity=quantity,
                avg_price=avg_price,
                name=name,
                current_price=current_price if (current_price and current_price > 0) else None,
                market=market,
                currency=currency,
            )
        return positions

    def place_order(self, order: Order) -> Order:
        """Submit *order* to TossInvest OpenAPI v1 ``POST /api/v1/orders``."""
        order_type_str = "LIMIT" if order.order_type is OrderType.LIMIT else "MARKET"
        payload: Dict[str, Any] = {
            "symbol": order.symbol,
            "side": "BUY" if order.side is Side.BUY else "SELL",
            "orderType": order_type_str,
            "timeInForce": "DAY",
            "quantity": str(int(order.quantity)),
        }
        if order_type_str == "LIMIT":
            if order.limit_price is None or order.limit_price <= 0:
                order.status = OrderStatus.REJECTED
                order.error = "LIMIT order requires limit_price"
                return order
            # KRW prices must be integers; USD up to 2 decimals
            is_kr = order.symbol.isdigit() and len(order.symbol) == 6
            payload["price"] = (
                str(int(round(float(order.limit_price))))
                if is_kr
                else f"{float(order.limit_price):.2f}"
            )

        raw = self._client.post("/api/v1/orders", body=payload, account=True)
        result = _unwrap_result(raw)
        result = result if isinstance(result, dict) else {}

        order.order_id = str(
            result.get("orderId")
            or result.get("orderSeq")
            or order.order_id
            or ""
        )
        status_str = str(result.get("status") or "PENDING").upper()
        order.status = _TOSS_STATUS.get(status_str, OrderStatus.PENDING)
        if result.get("price") is not None:
            order.filled_price = _to_float(result.get("price"))
        elif getattr(order, "_reference_price", None):
            order.filled_price = float(getattr(order, "_reference_price"))
        if order.status in (OrderStatus.REJECTED, OrderStatus.CANCELLED):
            order.error = str(
                result.get("message") or result.get("error") or "order not accepted"
            )
        return order

    def cancel_order(self, order_id: str) -> None:
        """Cancel a pending order via ``POST /api/v1/orders/{orderId}/cancel``."""
        oid = (order_id or "").strip()
        if not oid:
            raise ValueError("order_id is required to cancel an order")
        self._client.post(f"/api/v1/orders/{oid}/cancel", body={}, account=True)
        return None
