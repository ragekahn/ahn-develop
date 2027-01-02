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
import uuid
from datetime import datetime, time as dtime
from typing import Any, Dict, List, Optional
from zoneinfo import ZoneInfo

from ..models import (
    AccountState,
    Order,
    OrderStatus,
    OrderType,
    Position,
    Side,
)
from ..tossinvest_client import TossInvestClient
from .base import Broker

_ET = ZoneInfo("America/New_York")

_TOSS_STATUS = {
    "PENDING": OrderStatus.PENDING,
    "PENDING_CANCEL": OrderStatus.PENDING,
    "PENDING_REPLACE": OrderStatus.PENDING,
    "PARTIAL_FILLED": OrderStatus.PENDING,
    "PARTIALLY_FILLED": OrderStatus.PENDING,
    "FILLED": OrderStatus.FILLED,
    "CANCELED": OrderStatus.CANCELLED,
    "CANCELLED": OrderStatus.CANCELLED,
    "REPLACED": OrderStatus.CANCELLED,
    "REJECTED": OrderStatus.REJECTED,
    "CANCEL_REJECTED": OrderStatus.REJECTED,
    "REPLACE_REJECTED": OrderStatus.REJECTED,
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

    allow_yahoo_extended_quotes: bool = True
    is_toss_broker: bool = True

    def __init__(
        self,
        client_id: Optional[str] = None,
        client_secret: Optional[str] = None,
        api_key: Optional[str] = None,
        account_no: Optional[str] = None,
        base_url: Optional[str] = None,
        market: Optional[str] = None,
        quote_fn: Optional[Any] = None,
        token_cache_path: Optional[str] = None,
    ) -> None:
        client_id = client_id or os.environ.get("TOSSEST_CLIENT_ID", "")
        client_secret = client_secret or os.environ.get("TOSSEST_CLIENT_SECRET", "")
        base_url = base_url or os.environ.get("TOSSEST_BASE_URL") or None
        market = (market or os.environ.get("TOSSEST_MARKET") or "KR").upper()
        self._quote_fn = quote_fn
        self._client = TossInvestClient(
            client_id=client_id,
            client_secret=client_secret,
            base_url=base_url,
            market=market,
            token_cache_path=token_cache_path,
        )

    @staticmethod
    def is_toss_daytime_transition_gap(now: Optional[datetime] = None) -> bool:
        """Toss US Day Market closes 10m before Pre-Market (03:50~04:00 ET / 17:50~18:00 KST winter)."""
        now_et = (
            datetime.now(_ET)
            if now is None
            else (now.replace(tzinfo=_ET) if now.tzinfo is None else now.astimezone(_ET))
        )
        if now_et.weekday() >= 5:
            return False
        return dtime(3, 50) <= now_et.time() < dtime(4, 0)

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
        h_raw = self._client.get("/api/v1/holdings", account=True)
        h_inner = _unwrap_result(h_raw)
        if isinstance(h_inner, dict):
            mv_obj = h_inner.get("marketValue")
            if isinstance(mv_obj, dict):
                amt_obj = mv_obj.get("amount")
                if isinstance(amt_obj, dict):
                    holdings_mv = _to_float(amt_obj.get(currency.lower()))

        return AccountState(cash=cash, equity=cash + holdings_mv, currency=currency)

    def get_positions(self) -> Dict[str, Position]:
        """Return currently held stock positions keyed by symbol (filtered by broker market)."""
        data = self._client.get("/api/v1/holdings", account=True)
        positions: Dict[str, Position] = {}
        target_market = (self._client.market or "").upper()
        for row in _as_rows(data):
            symbol = str(
                row.get("symbol")
                or row.get("ticker")
                or row.get("tickerCd")
                or ""
            ).strip()
            if not symbol:
                continue
            inferred_mkt = "KR" if (symbol.isdigit() and len(symbol) == 6) else (target_market or "KR")
            market = str(row.get("marketCountry") or inferred_mkt).upper()
            if target_market in ("KR", "US") and market != target_market:
                continue
            qty_f = _to_float(
                row.get("quantity")
                or row.get("qty")
                or row.get("holdQty")
            )
            if qty_f <= 0:
                continue
            quantity: Any = int(qty_f) if abs(qty_f - round(qty_f)) < 1e-9 else round(qty_f, 6)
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
        qty_int = int(order.quantity)
        if qty_int <= 0:
            order.status = OrderStatus.REJECTED
            order.error = "Quantity must be >= 1 whole share"
            return order
        order_type_str = "LIMIT" if order.order_type is OrderType.LIMIT else "MARKET"
        client_oid = getattr(order, "client_order_id", None) or f"sb-{uuid.uuid4().hex[:24]}"
        payload: Dict[str, Any] = {
            "clientOrderId": str(client_oid)[:36],
            "symbol": order.symbol,
            "side": "BUY" if order.side is Side.BUY else "SELL",
            "orderType": order_type_str,
            "timeInForce": "DAY",
            "quantity": str(qty_int),
        }
        if order_type_str == "LIMIT":
            if order.limit_price is None or order.limit_price <= 0:
                order.status = OrderStatus.REJECTED
                order.error = "LIMIT order requires limit_price"
                return order
            # KRW prices must be integers; USD: 4 decimals under $1, 2 decimals at >= $1
            is_kr = (self._client.market == "KR") or (order.symbol.isdigit() and len(order.symbol) == 6)
            lim_f = float(order.limit_price)
            if is_kr:
                payload["price"] = str(int(round(lim_f)))
            elif lim_f < 1.0:
                payload["price"] = f"{lim_f:.4f}"
            else:
                payload["price"] = f"{lim_f:.2f}"

        try:
            raw = self._client.post("/api/v1/orders", body=payload, account=True)
        except Exception as exc:
            order.status = OrderStatus.REJECTED
            order.error = str(exc)
            return order
        result = _unwrap_result(raw)
        result = result if isinstance(result, dict) else {}

        order.order_id = str(
            result.get("orderId")
            or result.get("orderSeq")
            or order.order_id
            or ""
        )
        if not order.order_id:
            order.status = OrderStatus.REJECTED
            order.error = f"Toss order response missing orderId: {str(raw)[:200]}"
            return order
        status_str = str(result.get("status") or "PENDING").upper()
        order.status = _TOSS_STATUS.get(status_str, OrderStatus.PENDING)
        if result.get("price") is not None:
            order.filled_price = _to_float(result.get("price"))
        elif order.limit_price is not None and order.limit_price > 0:
            order.filled_price = float(order.limit_price)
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

    def get_order_fill_price(self, order_id: str) -> Optional[float]:
        """Query actual average execution price via ``GET /api/v1/orders/{orderId}``."""
        oid = (order_id or "").strip()
        if not oid:
            return None
        try:
            raw = self._client.get(f"/api/v1/orders/{oid}", account=True)
            res = _unwrap_result(raw)
            if isinstance(res, dict):
                exec_obj = res.get("execution") if isinstance(res.get("execution"), dict) else {}
                filled_qty = _to_float(exec_obj.get("filledQuantity"), 0.0)
                avg_px = _to_float(exec_obj.get("averageFilledPrice"), 0.0)
                if filled_qty > 0 and avg_px > 0:
                    return avg_px
        except Exception:
            return None
        return None

    def get_open_orders(self, symbol: Optional[str] = None) -> List[Dict[str, Any]]:
        """Return currently open (unfilled) orders via ``GET /api/v1/orders?status=OPEN``."""
        raw = self._client.get("/api/v1/orders?status=OPEN", account=True)
        target = symbol.strip().upper() if symbol else None
        out: List[Dict[str, Any]] = []
        for row in _as_rows(raw):
            sym = str(
                row.get("symbol") or row.get("ticker") or row.get("tickerCd") or ""
            ).strip().upper()
            if target and sym != target:
                continue
            oid = str(row.get("orderId") or row.get("orderSeq") or row.get("id") or "").strip()
            ord_qty = _to_float(row.get("quantity") or row.get("orderQuantity") or row.get("orderQty"))
            exec_obj = row.get("execution") if isinstance(row.get("execution"), dict) else {}
            exec_filled = exec_obj.get("filledQuantity")
            filled_qty = _to_float(
                exec_filled
                if exec_filled not in (None, "")
                else (row.get("filledQuantity") or row.get("executedQuantity") or 0.0)
            )
            rem_raw = row.get("remainingQuantity") or row.get("unfilledQuantity")
            rem_qty = _to_float(rem_raw) if rem_raw not in (None, "") else max(0.0, ord_qty - filled_qty)
            if ord_qty > 0 and rem_qty <= 1e-9:
                continue
            out.append(
                {
                    "order_id": oid,
                    "symbol": sym,
                    "side": str(row.get("side") or "").upper(),
                    "order_qty": ord_qty,
                    "filled_qty": filled_qty,
                    "remaining_qty": rem_qty if rem_qty > 0 else ord_qty,
                    "price": _to_float(row.get("price") or row.get("limitPrice")),
                    "status": str(row.get("status") or "OPEN").upper(),
                }
            )
        return out

    def get_toss_quote(self, symbol: str) -> Any:
        """Fetch live US price & bid/ask orderbook from Toss OpenAPI ``/api/v1/prices`` + ``/api/v1/orderbook``."""
        import urllib.parse
        from datetime import datetime
        from zoneinfo import ZoneInfo

        from .kis_us import USQuote, detect_us_session

        sym = symbol.strip().upper()
        q = urllib.parse.urlencode({"symbols": sym})
        resp = self._client.get(f"/api/v1/prices?{q}", account=False)
        px = 0.0
        for row in _as_rows(resp):
            for key in ("lastPrice", "currentPrice", "price", "closePrice"):
                cand = _to_float(row.get(key))
                if cand > 0:
                    px = cand
                    break
            if px > 0:
                break

        bid = 0.0
        ask = 0.0
        try:
            ob_q = urllib.parse.urlencode({"symbol": sym})
            ob_raw = self._client.get(f"/api/v1/orderbook?{ob_q}", account=False)
            ob = _unwrap_result(ob_raw)
            if isinstance(ob, dict):
                bids_raw = ob.get("bids") if isinstance(ob.get("bids"), list) else []
                asks_raw = ob.get("asks") if isinstance(ob.get("asks"), list) else []
                bid_vals = [
                    _to_float(item.get("price"))
                    for item in bids_raw
                    if isinstance(item, dict) and _to_float(item.get("price")) > 0
                ]
                ask_vals = [
                    _to_float(item.get("price"))
                    for item in asks_raw
                    if isinstance(item, dict) and _to_float(item.get("price")) > 0
                ]
                if bid_vals:
                    bid = max(bid_vals)
                if ask_vals:
                    ask = min(ask_vals)
        except Exception:
            pass

        now_kst = datetime.now(ZoneInfo("Asia/Seoul"))
        session = detect_us_session(now_kst)
        if bid > 0 and ask >= bid and (px <= 0 or session != session.REGULAR):
            px = (bid + ask) / 2.0
        if px <= 0:
            raise RuntimeError(f"Toss price empty for {sym}")
        return USQuote(
            symbol=sym,
            price=round(px, 4),
            bid=round(bid, 4),
            ask=round(ask, 4),
            session=session,
            source="toss:orderbook" if (bid > 0 and ask >= bid) else "toss:prices",
            fetched_at=now_kst.isoformat(),
        )

    def get_quote(self, symbol: str) -> Any:
        """Fetch live US quote: primary quote_fn (e.g. KIS bid/ask) -> Toss API -> Yahoo."""
        from .kis_us import fetch_yahoo_us_quote

        sym = symbol.strip().upper()
        if self._quote_fn is not None:
            try:
                q = self._quote_fn(sym)
                if q and getattr(q, "price", 0) > 0:
                    return q
            except Exception:
                pass
        try:
            return self.get_toss_quote(sym)
        except Exception:
            pass
        return fetch_yahoo_us_quote(sym)
