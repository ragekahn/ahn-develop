"""Toss Invest (토스증권) official OpenAPI v1 market-data provider.

Endpoints used (``https://openapi.tossinvest.com``):
  * ``GET /api/v1/prices?symbols={symbol}``                     -> current price
  * ``GET /api/v1/candles?symbol={symbol}&interval=...&count=`` -> OHLCV candles
"""
from __future__ import annotations

import urllib.parse
from datetime import datetime, timezone
from typing import Any, List, Optional

from ..logger import get_logger
from ..models import Bar
from ..tossinvest_client import TossInvestClient
from .base import DataProvider

_INTERVAL_MAP = {
    "1d": "1d", "1D": "1d", "d": "1d", "day": "1d", "daily": "1d",
    "1w": "1w", "1W": "1w", "w": "1w", "week": "1w", "weekly": "1w",
    "1M": "1M", "1mo": "1M", "mo": "1M", "month": "1M", "monthly": "1M",
    "1h": "60m", "1H": "60m", "60m": "60m",
    "1m": "1m", "5m": "5m", "10m": "10m", "15m": "15m", "30m": "30m",
}


def _parse_ts(value: Any) -> datetime:
    if value is None:
        return datetime.now(timezone.utc)
    if isinstance(value, (int, float)):
        ts = float(value)
        if ts > 1e12:
            ts /= 1000.0
        return datetime.fromtimestamp(ts, tz=timezone.utc)
    text = str(value).strip()
    if text.isdigit() and len(text) >= 12:
        return datetime.fromtimestamp(int(text) / 1000.0, tz=timezone.utc)
    if text[-1:] in ("Z", "z"):
        text = text[:-1] + "+00:00"
    dt = datetime.fromisoformat(text)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


class TossInvestDataProvider(DataProvider):
    """Market data access through the official TossInvest OpenAPI v1."""

    def __init__(self, client_id: str = "", client_secret: str = "") -> None:
        self.log = get_logger()
        self._client = TossInvestClient(
            client_id=client_id, client_secret=client_secret
        )

    def get_price(self, symbol: str) -> Optional[float]:
        sym = symbol.strip()
        q = urllib.parse.urlencode({"symbols": sym})
        try:
            resp = self._client.get(f"/api/v1/prices?{q}", account=False)
        except Exception as exc:  # pragma: no cover - network
            self.log.warning("TossInvest price for %s failed: %s", sym, exc)
            return None
        rows = TossInvestClient._as_list(resp)
        for row in rows:
            for key in ("lastPrice", "currentPrice", "price", "closePrice"):
                if row.get(key) not in (None, ""):
                    try:
                        return float(str(row[key]).replace(",", ""))
                    except (TypeError, ValueError):
                        continue
        return None

    def get_bars(
        self, symbol: str, interval: str = "1d", limit: int = 100
    ) -> List[Bar]:
        sym = symbol.strip()
        api_interval = _INTERVAL_MAP.get((interval or "1d").strip())
        if not api_interval:
            self.log.warning("Unsupported interval %r for %s", interval, sym)
            return []

        params = {"symbol": sym, "interval": api_interval}
        if limit and limit > 0:
            params["count"] = str(int(limit))
        path = f"/api/v1/candles?{urllib.parse.urlencode(params)}"

        try:
            resp = self._client.get(path, account=False)
        except Exception as exc:  # pragma: no cover - network
            self.log.warning("TossInvest candles for %s failed: %s", sym, exc)
            return []

        rows = TossInvestClient._as_list(resp)
        bars: List[Bar] = []
        for row in rows:
            try:
                o = float(row.get("openPrice", row.get("open", 0)))
                h = float(row.get("highPrice", row.get("high", 0)))
                lo = float(row.get("lowPrice", row.get("low", 0)))
                c = float(row.get("closePrice", row.get("close", 0)))
                v = float(row.get("volume", 0) or 0)
            except (TypeError, ValueError):
                continue
            bars.append(Bar(sym, _parse_ts(row.get("timestamp")), o, h, lo, c, v))

        bars.sort(key=lambda b: b.timestamp)
        if limit and limit > 0 and len(bars) > limit:
            bars = bars[-int(limit):]
        return bars
