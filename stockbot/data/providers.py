"""Market data providers.

* Korean (KOSPI/KOSDAQ) - Naver Finance public API (no key required).
* US                    - ``yfinance`` (optional dependency).
* ``MultiMarketDataProvider`` routes each symbol to the right source.

All providers degrade gracefully: if a network call fails they raise a
clear error, and the engine logs & skips that symbol.
"""
from __future__ import annotations

import ast
import json
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from typing import List, Optional
from zoneinfo import ZoneInfo

from ..http_utils import default_user_agent, urlopen as _urlopen
from ..logger import get_logger
from ..models import Bar
from .base import DataProvider, is_korean_symbol

_USER_AGENT = default_user_agent()
_KST = ZoneInfo("Asia/Seoul")


def _http_get_json(url: str, timeout: float = 15.0) -> object:
    req = urllib.request.Request(url, headers={"User-Agent": _USER_AGENT})
    with _urlopen(req, timeout=timeout) as resp:
        body = resp.read()
    return json.loads(body.decode("utf-8"))


class NaverDataProvider(DataProvider):
    """Korean market data via Naver Finance (``api.stock.naver.com`` / ``m.stock.naver.com``)."""

    BASE_URL = "https://api.finance.naver.com/siseJson.naver"
    CHART_URL = "https://api.stock.naver.com/chart/domestic/item/{symbol}/day"
    MINUTE_CHART_URL = "https://api.stock.naver.com/chart/domestic/item/{symbol}/minute"
    BASIC_URL = "https://m.stock.naver.com/api/stock/{symbol}/basic"

    def __init__(self) -> None:
        self.log = get_logger()

    def get_quote(self, symbol: str) -> dict:
        """Fetch Naver spot quote, preferring live NXT pre/after-market price when open."""
        url = self.BASIC_URL.format(symbol=urllib.parse.quote(symbol.strip()))
        try:
            data = _http_get_json(url, timeout=10.0)
        except Exception as exc:  # pragma: no cover - network
            self.log.debug("Naver spot quote failed for %s: %s", symbol, exc)
            return {}
        if not isinstance(data, dict):
            return {}

        # Prefer NXT pre/after-market real-time price whenever over-market session is OPEN
        over = data.get("overMarketPriceInfo")
        if isinstance(over, dict) and str(over.get("overMarketStatus") or "").upper() == "OPEN":
            over_price = over.get("overPrice")
            if over_price not in (None, ""):
                try:
                    p = float(str(over_price).replace(",", ""))
                    if p > 0:
                        ratio_raw = str(over.get("fluctuationsRatio") or "0").replace(",", "")
                        return {
                            "symbol": symbol.strip(),
                            "name": str(data.get("stockName") or "").strip(),
                            "price": p,
                            "change_pct": float(ratio_raw) if ratio_raw else 0.0,
                            "session": str(over.get("tradingSessionType") or "OVER_MARKET"),
                            "source": "naver:over_market",
                        }
                except (TypeError, ValueError):
                    pass

        for key in ("closePrice", "currentPrice", "nowPrice"):
            raw = data.get(key)
            if raw not in (None, ""):
                try:
                    p = float(str(raw).replace(",", ""))
                    if p > 0:
                        ratio_raw = str(data.get("fluctuationsRatio") or "0").replace(",", "")
                        return {
                            "symbol": symbol.strip(),
                            "name": str(data.get("stockName") or "").strip(),
                            "price": p,
                            "change_pct": float(ratio_raw) if ratio_raw else 0.0,
                            "session": str(data.get("marketStatus") or "REGULAR"),
                            "source": "naver:basic",
                        }
                except (TypeError, ValueError):
                    continue
        return {}

    def get_price(self, symbol: str) -> Optional[float]:
        """Fetch the latest real-time/intraday spot price for a KRX symbol."""
        quote = self.get_quote(symbol)
        if quote.get("price"):
            return float(quote["price"])
        try:
            bars = self.get_bars(symbol, "1d", 1)
            return bars[-1].close if bars else None
        except Exception:
            return None

    def get_intraday_bars(self, symbol: str, limit: int = 30) -> List[Bar]:
        """Fetch today's 1-minute OHLCV bars from Naver Finance (chronological)."""
        now_kst = datetime.now(_KST)
        day_str = now_kst.strftime("%Y%m%d")
        params = {
            "startDateTime": f"{day_str}0900",
            "endDateTime": f"{day_str}1535",
        }
        url = (
            self.MINUTE_CHART_URL.format(symbol=urllib.parse.quote(symbol.strip()))
            + "?"
            + urllib.parse.urlencode(params)
        )
        try:
            data = _http_get_json(url, timeout=10.0)
        except Exception as exc:  # pragma: no cover - network
            self.log.debug("Naver minute chart failed for %s: %s", symbol, exc)
            return []
        if not isinstance(data, list) or not data:
            return []

        bars: List[Bar] = []
        prev_cum_vol: Optional[float] = None
        for row in data:
            if not isinstance(row, dict):
                continue
            dt_str = str(row.get("localDateTime") or "").strip()
            if len(dt_str) < 12:
                continue
            fmt = "%Y%m%d%H%M%S" if len(dt_str) >= 14 else "%Y%m%d%H%M"
            try:
                ts = datetime.strptime(dt_str[: 14 if len(dt_str) >= 14 else 12], fmt).replace(
                    tzinfo=_KST
                )
                close_p = float(row.get("currentPrice") or row.get("closePrice") or 0)
            except (TypeError, ValueError):
                continue
            if close_p <= 0:
                continue
            open_p = float(row.get("openPrice") or close_p)
            high_p = float(row.get("highPrice") or max(open_p, close_p))
            low_p = float(row.get("lowPrice") or min(open_p, close_p))

            bar_vol_raw = row.get("tradingVolume")
            if bar_vol_raw not in (None, ""):
                vol = max(0.0, float(bar_vol_raw))
            else:
                cum_vol = float(row.get("accumulatedTradingVolume") or 0)
                if prev_cum_vol is None:
                    vol = max(0.0, cum_vol)
                else:
                    vol = max(0.0, cum_vol - prev_cum_vol)
                prev_cum_vol = cum_vol

            bars.append(
                Bar(
                    symbol=symbol,
                    timestamp=ts,
                    open=open_p,
                    high=max(high_p, open_p, close_p),
                    low=min(low_p, open_p, close_p),
                    close=close_p,
                    volume=vol,
                )
            )
        bars.sort(key=lambda b: b.timestamp)
        return bars[-max(1, int(limit)) :] if bars else []

    def get_bars(
        self, symbol: str, interval: str = "1d", limit: int = 60
    ) -> List[Bar]:
        if interval in {"1m", "minute", "intraday"}:
            return self.get_intraday_bars(symbol, limit=limit)
        if interval not in {"1d", "day"}:
            self.log.warning(
                "NaverDataProvider only supports daily/1m bars, "
                "ignoring interval=%s", interval
            )

        # Primary: modern UTF-8 JSON endpoint (api.stock.naver.com)
        end_dt = datetime.now(timezone.utc) + timedelta(days=1)
        start_dt = end_dt - timedelta(days=max(limit * 2, 30))
        chart_params = {
            "startDateTime": start_dt.strftime("%Y%m%d0000"),
            "endDateTime": end_dt.strftime("%Y%m%d2359"),
        }
        chart_url = (
            self.CHART_URL.format(symbol=urllib.parse.quote(symbol.strip()))
            + "?"
            + urllib.parse.urlencode(chart_params)
        )
        try:
            data = _http_get_json(chart_url)
            if isinstance(data, list) and data:
                bars: List[Bar] = []
                for row in data[-limit:]:
                    if not isinstance(row, dict):
                        continue
                    date_str = str(row.get("localDate") or "").strip()
                    if len(date_str) != 8:
                        continue
                    ts = datetime.strptime(date_str, "%Y%m%d").replace(tzinfo=timezone.utc)
                    bars.append(
                        Bar(
                            symbol=symbol,
                            timestamp=ts,
                            open=float(row["openPrice"]),
                            high=float(row["highPrice"]),
                            low=float(row["lowPrice"]),
                            close=float(row["closePrice"]),
                            volume=float(row.get("accumulatedTradingVolume", 0) or 0),
                        )
                    )
                if bars:
                    return bars
        except Exception as exc:
            self.log.debug("Naver JSON chart failed for %s, trying legacy endpoint: %s", symbol, exc)

        # Fallback: legacy siseJson.naver (CP949 JS-literal array-of-arrays)
        params = {
            "symbol": symbol,
            "requestType": "1",
            "startTime": start_dt.strftime("%Y%m%d"),
            "endTime": end_dt.strftime("%Y%m%d"),
            "timeframe": "day",
        }
        url = f"{self.BASE_URL}?{urllib.parse.urlencode(params)}"
        req = urllib.request.Request(url, headers={"User-Agent": _USER_AGENT})
        with _urlopen(req, timeout=15.0) as resp:
            raw = resp.read().decode("cp949", errors="replace").strip()
        rows = ast.literal_eval(raw)
        bars = []
        for row in rows[1:][-limit:]:
            if not isinstance(row, (list, tuple)) or len(row) < 6:
                continue
            ts = datetime.strptime(str(row[0]).strip(), "%Y%m%d").replace(tzinfo=timezone.utc)
            bars.append(
                Bar(
                    symbol=symbol,
                    timestamp=ts,
                    open=float(row[1]),
                    high=float(row[2]),
                    low=float(row[3]),
                    close=float(row[4]),
                    volume=float(row[5]),
                )
            )
        return bars


class YFinanceDataProvider(DataProvider):
    """US market data via ``yfinance`` (optional dependency)."""

    def __init__(self) -> None:
        try:
            import yfinance  # noqa: F401
        except ImportError as exc:  # pragma: no cover - depends on env
            raise RuntimeError(
                "YFinanceDataProvider requires the 'yfinance' package. "
                "Install it with: pip install yfinance"
            ) from exc
        self.log = get_logger()

    def get_bars(
        self, symbol: str, interval: str = "1d", limit: int = 60
    ) -> List[Bar]:
        import yfinance as yf

        period_map = {"1d": f"{limit + 5}d", "60m": f"{limit}d"}
        interval_map = {"1d": "1d", "60m": "60m"}
        period = period_map.get(interval, "60d")
        bar_interval = interval_map.get(interval, "1d")

        df = yf.Ticker(symbol).history(period=period, interval=bar_interval)
        if df is None or df.empty:
            return []
        bars: List[Bar] = []
        for ts, row in df.tail(limit).iterrows():
            bars.append(
                Bar(
                    symbol=symbol,
                    timestamp=ts.to_pydatetime().replace(tzinfo=timezone.utc),
                    open=float(row["Open"]),
                    high=float(row["High"]),
                    low=float(row["Low"]),
                    close=float(row["Close"]),
                    volume=float(row["Volume"]),
                )
            )
        return bars


class MultiMarketDataProvider(DataProvider):
    """Routes each symbol to Naver (Korean) or yfinance (US)."""

    def __init__(self) -> None:
        self.log = get_logger()
        self._kr: Optional[NaverDataProvider] = None
        self._us: Optional[YFinanceDataProvider] = None

    def _kr_provider(self) -> NaverDataProvider:
        if self._kr is None:
            self._kr = NaverDataProvider()
        return self._kr

    def _us_provider(self) -> YFinanceDataProvider:
        if self._us is None:
            self._us = YFinanceDataProvider()
        return self._us

    def get_quote(self, symbol: str) -> dict:
        if is_korean_symbol(symbol):
            return self._kr_provider().get_quote(symbol)
        p = self.get_price(symbol)
        return {"symbol": symbol.strip(), "price": p, "source": "yfinance"} if p else {}

    def get_price(self, symbol: str) -> Optional[float]:
        if is_korean_symbol(symbol):
            return self._kr_provider().get_price(symbol)
        try:
            bars = self._us_provider().get_bars(symbol, "1d", 1)
            return bars[-1].close if bars else None
        except Exception:
            return None

    def get_bars(
        self, symbol: str, interval: str = "1d", limit: int = 60
    ) -> List[Bar]:
        provider = self._kr_provider() if is_korean_symbol(symbol) else self._us_provider()
        return provider.get_bars(symbol, interval, limit)
