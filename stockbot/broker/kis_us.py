"""US Overseas Stock Broker (KIS OpenAPI + Dry-Run Paper Broker) for SOXL/SOXS.

Completely isolated from the domestic Korean KISBroker:
  * Reads ``US_KIS_*`` environment variables and uses its own token cache
    (``.kis_us_token_cache.json``) so it never interferes with the KR account.
  * Automatically detects the active US trading session in America/New_York
    timezone (DST-aware):
      - ``US_DAYTIME``  : 20:00 ~ 04:00 ET (KST 10:00~18:00 winter / 09:00~17:00 summer)
                          -> KIS Daytime Order API (``TTTS6036U`` / ``TTTS6037U``, EXCD ``BAA``)
      - ``PRE_MARKET``  : 04:00 ~ 09:30 ET
                          -> KIS Overseas Order API (``TTTT1002U`` / ``TTTT1006U``, EXCD ``AMS``)
      - ``REGULAR``     : 09:30 ~ 16:00 ET
                          -> KIS Overseas Order API (``TTTT1002U`` / ``TTTT1006U``, EXCD ``AMS``)
      - ``AFTER_MARKET``: 16:00 ~ 19:00 ET (KIS after-market window)
                          -> KIS Overseas Order API (``TTTT1002U`` / ``TTTT1006U``, EXCD ``AMS``)
      - ``CLOSED``      : Weekends & inter-session gap (19:00~20:00 ET)
  * Includes ``USPaperBroker`` for full dry-run simulation using live Yahoo
    Finance extended-hours quotes (``includePrePost=true``) with persisted state.
"""
from __future__ import annotations

import hashlib
import http.client
import json
import os
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, time as dtime
from enum import Enum
from typing import Any, Callable, Dict, List, Optional
from zoneinfo import ZoneInfo

from ..http_utils import urlopen as _urlopen
from ..logger import get_logger
from ..models import AccountState, Order, OrderStatus, OrderType, Position, Side
from ..state_utils import atomic_write_json
from .base import Broker
from .kis import KISAPIError, _split_account_no, _to_float, _to_int

_ET = ZoneInfo("America/New_York")
_KST = ZoneInfo("Asia/Seoul")
_USER_AGENT = "Mozilla/5.0 (compatible; stockbot-us/1.0)"

# Per-symbol KIS exchange codes: (order_excd, regular_quote_excd, daytime_quote_excd)
SYMBOL_EXCHANGE_MAP: Dict[str, tuple[str, str, str]] = {
    # NASDAQ (NASD / NAS / BAQ)
    "QQQM": ("NASD", "NAS", "BAQ"),
    "QQQ": ("NASD", "NAS", "BAQ"),
    "TQQQ": ("NASD", "NAS", "BAQ"),
    "SQQQ": ("NASD", "NAS", "BAQ"),
    "IBIT": ("NASD", "NAS", "BAQ"),
    "SOXX": ("NASD", "NAS", "BAQ"),
    "SMH": ("NASD", "NAS", "BAQ"),
    "CIBR": ("NASD", "NAS", "BAQ"),
    "IBB": ("NASD", "NAS", "BAQ"),
    "NVDA": ("NASD", "NAS", "BAQ"),
    "AAPL": ("NASD", "NAS", "BAQ"),
    "MSFT": ("NASD", "NAS", "BAQ"),
    "TSLA": ("NASD", "NAS", "BAQ"),
    # AMEX / NYSE Arca (AMEX / AMS / BAA)
    "PSQ": ("AMEX", "AMS", "BAA"),
    "SH": ("AMEX", "AMS", "BAA"),
    "SPY": ("AMEX", "AMS", "BAA"),
    "SCHG": ("AMEX", "AMS", "BAA"),
    "SOXL": ("AMEX", "AMS", "BAA"),
    "SOXS": ("AMEX", "AMS", "BAA"),
    "QLD": ("AMEX", "AMS", "BAA"),
    "IWM": ("AMEX", "AMS", "BAA"),
    "RWM": ("AMEX", "AMS", "BAA"),
    "BITO": ("AMEX", "AMS", "BAA"),
    "BITI": ("AMEX", "AMS", "BAA"),
    "GLD": ("AMEX", "AMS", "BAA"),
    "GLDM": ("AMEX", "AMS", "BAA"),
    "IAU": ("AMEX", "AMS", "BAA"),
    "SLV": ("AMEX", "AMS", "BAA"),
    "GDX": ("AMEX", "AMS", "BAA"),
    "COPX": ("AMEX", "AMS", "BAA"),
    "URA": ("AMEX", "AMS", "BAA"),
    "XLE": ("AMEX", "AMS", "BAA"),
    "XBI": ("AMEX", "AMS", "BAA"),
    "IGV": ("AMEX", "AMS", "BAA"),
    "XLC": ("AMEX", "AMS", "BAA"),
    "XLI": ("AMEX", "AMS", "BAA"),
    "XLF": ("AMEX", "AMS", "BAA"),
    "XLU": ("AMEX", "AMS", "BAA"),
    "XLV": ("AMEX", "AMS", "BAA"),
    "PAVE": ("AMEX", "AMS", "BAA"),
    "ITA": ("AMEX", "AMS", "BAA"),
    "HACK": ("AMEX", "AMS", "BAA"),
    "BIL": ("AMEX", "AMS", "BAA"),
    # NYSE (NYSE / NYS / BAY)
    "SGOV": ("NYSE", "NYS", "BAY"),
    "SHV": ("NYSE", "NYS", "BAY"),
}


class USMarketSession(str, Enum):
    US_DAYTIME = "US_DAYTIME"
    PRE_MARKET = "PRE_MARKET"
    REGULAR = "REGULAR"
    AFTER_MARKET = "AFTER_MARKET"
    CLOSED = "CLOSED"


@dataclass
class USQuote:
    symbol: str
    price: float
    bid: float = 0.0
    ask: float = 0.0
    prev_close: float = 0.0
    change_pct: float = 0.0
    volume: float = 0.0
    session: USMarketSession = USMarketSession.CLOSED
    source: str = ""
    fetched_at: str = ""

    @property
    def has_orderbook(self) -> bool:
        return self.bid > 0 and self.ask > 0 and self.ask >= self.bid

    @property
    def spread_pct(self) -> float:
        if self.has_orderbook:
            mid = (self.bid + self.ask) / 2.0
            return ((self.ask - self.bid) / mid) * 100.0 if mid > 0 else 0.0
        return 0.0


def detect_us_session(now: Optional[datetime] = None) -> USMarketSession:
    """Detect current US trading session (DST-aware via America/New_York).

    Schedule in ET (Mon-Fri):
      - 04:00 <= t < 09:30 : PRE_MARKET
      - 09:30 <= t < 16:00 : REGULAR
      - 16:00 <= t < 19:00 : AFTER_MARKET (KIS supported after-market)
      - 19:00 <= t < 20:00 : CLOSED (brief transition before daytime market)
      - 20:00 <= t < 24:00 (Sun-Thu ET == Mon-Fri KST 10:00~14:00) : US_DAYTIME
      - 00:00 <= t < 04:00 (Mon-Fri ET == Mon-Fri KST 14:00~18:00) : US_DAYTIME
      - Friday >= 19:00 ET through Sunday < 20:00 ET : CLOSED (weekend)
    """
    if now is None:
        now_et = datetime.now(_ET)
    elif now.tzinfo is None:
        now_et = now.replace(tzinfo=_ET)
    else:
        now_et = now.astimezone(_ET)

    wd = now_et.weekday()  # 0=Mon .. 5=Sat, 6=Sun
    t = now_et.time()

    # Saturday is always closed
    if wd == 5:
        return USMarketSession.CLOSED
    # Sunday is closed until 20:00 ET (Monday morning KST daytime open)
    if wd == 6:
        return USMarketSession.US_DAYTIME if t >= dtime(20, 0) else USMarketSession.CLOSED

    # Monday - Friday ET
    if dtime(0, 0) <= t < dtime(4, 0):
        return USMarketSession.US_DAYTIME
    if dtime(4, 0) <= t < dtime(9, 30):
        return USMarketSession.PRE_MARKET
    if dtime(9, 30) <= t < dtime(16, 0):
        return USMarketSession.REGULAR
    if dtime(16, 0) <= t < dtime(19, 0):
        return USMarketSession.AFTER_MARKET
    if dtime(19, 0) <= t < dtime(20, 0):
        return USMarketSession.CLOSED
    # 20:00 ~ 24:00 ET: Mon-Thu opens next KST day's daytime market; Fri >= 20:00 is weekend
    if wd == 4:
        return USMarketSession.CLOSED
    return USMarketSession.US_DAYTIME


def fetch_yahoo_us_quote(
    symbol: str,
    timeout: float = 10.0,
    now: Optional[datetime] = None,
) -> USQuote:
    """Fetch latest US quote (including pre/post market) via Yahoo v8 chart API."""
    url = (
        f"https://query1.finance.yahoo.com/v8/finance/chart/{urllib.parse.quote(symbol)}"
        "?range=5d&interval=5m&includePrePost=true"
    )
    req = urllib.request.Request(url, headers={"User-Agent": _USER_AGENT})
    with _urlopen(req, timeout=timeout) as resp:
        payload = json.loads(resp.read().decode("utf-8"))

    res = (payload.get("chart") or {}).get("result") or []
    if not res:
        raise RuntimeError(f"Yahoo quote empty for {symbol}")
    item = res[0]
    meta = item.get("meta") or {}
    closes = ((item.get("indicators") or {}).get("quote") or [{}])[0].get("close") or []
    latest_bar_close = 0.0
    for c in reversed(closes):
        if c is not None and c > 0:
            latest_bar_close = float(c)
            break

    reg_price = _to_float(meta.get("regularMarketPrice"), 0.0)
    prev_close = _to_float(meta.get("chartPreviousClose") or meta.get("previousClose"), 0.0)
    session = detect_us_session(now)
    # Use latest pre/post bar close during extended sessions if available
    price = latest_bar_close if (session != USMarketSession.REGULAR and latest_bar_close > 0) else (reg_price or latest_bar_close)
    if price <= 0:
        raise RuntimeError(f"Invalid Yahoo price for {symbol}")

    chg_pct = ((price - prev_close) / prev_close * 100.0) if prev_close > 0 else 0.0
    return USQuote(
        symbol=symbol.upper(),
        price=round(price, 4),
        bid=0.0,
        ask=0.0,
        prev_close=round(prev_close, 4),
        change_pct=round(chg_pct, 2),
        volume=_to_float(meta.get("regularMarketVolume"), 0.0),
        session=session,
        source="yahoo:prepost",
        fetched_at=datetime.now(_KST).isoformat(),
    )


def fetch_yahoo_daily_closes(symbol: str, range_str: str = "3mo", timeout: float = 12.0) -> List[float]:
    """Fetch daily close series for regime indicators (e.g., SOXX 20MA & RSI14)."""
    url = (
        f"https://query1.finance.yahoo.com/v8/finance/chart/{urllib.parse.quote(symbol)}"
        f"?range={range_str}&interval=1d"
    )
    req = urllib.request.Request(url, headers={"User-Agent": _USER_AGENT})
    with _urlopen(req, timeout=timeout) as resp:
        payload = json.loads(resp.read().decode("utf-8"))
    res = (payload.get("chart") or {}).get("result") or []
    if not res:
        raise RuntimeError(f"Yahoo daily bars empty for {symbol}")
    closes = ((res[0].get("indicators") or {}).get("quote") or [{}])[0].get("close") or []
    return [float(c) for c in closes if c is not None and c > 0]


class KISUSBroker(Broker):
    """KIS OpenAPI Overseas US Stock Broker (AMEX / NYSE Arca: SOXL, SOXS).

    Automatically routes orders and quotes between:
      * Daytime market (``US_DAYTIME``):
          - Order: ``/uapi/overseas-stock/v1/trading/daytime-order``
                   (``TTTS6036U`` buy / ``TTTS6037U`` sell, ``OVRS_EXCG_CD=AMEX``, limit ``00``)
          - Cancel: ``/uapi/overseas-stock/v1/trading/daytime-order-rvsecncl`` (``TTTS6038U``)
          - Quote: ``/uapi/overseas-price/v1/quotations/price`` (``HHDFS00000300``, ``EXCD=BAA``)
      * Pre / Regular / After market:
          - Order: ``/uapi/overseas-stock/v1/trading/order``
                   (``TTTT1002U``/``VTTT1002U`` buy, ``TTTT1006U``/``VTTT1006U`` sell, ``OVRS_EXCG_CD=AMEX``)
          - Cancel: ``/uapi/overseas-stock/v1/trading/order-rvsecncl`` (``TTTT1004U``/``VTTT1004U``)
          - Quote: ``/uapi/overseas-price/v1/quotations/price`` (``HHDFS00000300``, ``EXCD=AMS``)
    """

    LIVE_BASE_URL = "https://openapi.koreainvestment.com:9443"
    MOCK_BASE_URL = "https://openapivts.koreainvestment.com:29443"

    def __init__(
        self,
        app_key: str = "",
        app_secret: str = "",
        account_no: str = "",
        account_prdt_cd: str = "01",
        is_mock: bool = True,
        exchange_code: str = "AMEX",
        quote_excd_regular: str = "AMS",
        quote_excd_daytime: str = "BAA",
        token_cache_path: str = ".kis_us_token_cache.json",
        timeout: float = 15.0,
        http_request_fn: Optional[Callable[..., Any]] = None,
        now_fn: Optional[Callable[[], datetime]] = None,
    ) -> None:
        self.log = get_logger()
        self._app_key = (app_key or os.getenv("US_KIS_APP_KEY", "")).strip()
        self._app_secret = (app_secret or os.getenv("US_KIS_APP_SECRET", "")).strip()
        raw_acct = (account_no or os.getenv("US_KIS_ACCOUNT_NO", "")).strip()
        raw_prdt = (account_prdt_cd or os.getenv("US_KIS_ACCOUNT_PRDT_CD", "01")).strip() or "01"
        self._cano, self._prdt_cd = _split_account_no(raw_acct, raw_prdt)

        self._is_mock = bool(is_mock)
        self._base_url = self.MOCK_BASE_URL if self._is_mock else self.LIVE_BASE_URL
        self._exchange_code = exchange_code.upper()
        self._quote_excd_regular = quote_excd_regular.upper()
        self._quote_excd_daytime = quote_excd_daytime.upper()
        self._token_cache_path = os.path.expanduser(token_cache_path) if token_cache_path else ""
        self._timeout = float(timeout)
        self._http_request_fn = http_request_fn or self._default_http_request
        self._now_fn = now_fn or (lambda: datetime.now(_ET))
        self._lock = threading.RLock()
        self._last_req_ts = 0.0
        self._min_interval = 1.05 if self._is_mock else 0.10
        self._access_token: Optional[str] = None
        self._token_expires_at: float = 0.0
        self._order_meta: Dict[str, Dict[str, Any]] = {}
        self._bp_symbol: str = (os.getenv("US_BULL_SYMBOL") or os.getenv("US_BEAR_SYMBOL") or "BITI").strip().upper()
        self._balance_cache_ttl: float = 3.0
        self._last_balance_ts: float = 0.0
        self._last_account: Optional[AccountState] = None
        self._last_positions: Dict[str, Position] = {}
        self._load_cached_token()

    def _cache_key(self) -> str:
        digest = hashlib.sha256(self._app_key.encode("utf-8")).hexdigest()[:12]
        return f"us:{'mock' if self._is_mock else 'live'}:{digest}"

    def _load_cached_token(self) -> None:
        if not self._token_cache_path or not self._app_key or not os.path.exists(self._token_cache_path):
            return
        try:
            with open(self._token_cache_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            entry = data.get(self._cache_key()) if isinstance(data, dict) else None
            if isinstance(entry, dict) and float(entry.get("expires_at", 0.0)) > time.time() + 120:
                self._access_token = str(entry["access_token"])
                self._token_expires_at = float(entry["expires_at"])
        except Exception:
            pass

    def _save_cached_token(self) -> None:
        if not self._token_cache_path or not self._access_token:
            return
        try:
            data = {}
            if os.path.exists(self._token_cache_path):
                with open(self._token_cache_path, "r", encoding="utf-8") as f:
                    loaded = json.load(f)
                    if isinstance(loaded, dict):
                        data = loaded
            data[self._cache_key()] = {
                "access_token": self._access_token,
                "expires_at": self._token_expires_at,
            }
            atomic_write_json(self._token_cache_path, data, chmod_mode=0o600)
        except Exception:
            pass

    def _default_http_request(
        self, method: str, url: str, headers: Dict[str, str], body: Optional[bytes] = None
    ) -> tuple[int, str]:
        req = urllib.request.Request(url, data=body, headers=headers, method=method)
        try:
            with _urlopen(req, timeout=self._timeout) as resp:
                return resp.status, resp.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as exc:
            err_body = exc.read().decode("utf-8", errors="replace") if exc.fp else ""
            return exc.code, err_body
        except (urllib.error.URLError, TimeoutError, http.client.HTTPException, OSError) as exc:
            raise KISAPIError(f"US KIS network error: {exc}") from exc

    def _ensure_token(self, force_refresh: bool = False) -> str:
        with self._lock:
            if not force_refresh and self._access_token and time.time() < self._token_expires_at - 120:
                return self._access_token
            if not self._app_key or not self._app_secret:
                raise KISAPIError("US_KIS_APP_KEY / US_KIS_APP_SECRET are not configured")
            url = f"{self._base_url}/oauth2/tokenP"
            body = json.dumps({
                "grant_type": "client_credentials",
                "appkey": self._app_key,
                "appsecret": self._app_secret,
            }).encode("utf-8")
            status, text = self._http_request_fn(
                "POST", url, {"Content-Type": "application/json; charset=utf-8"}, body
            )
            if status != 200:
                raise KISAPIError(f"US KIS token HTTP {status}: {text[:200]}")
            try:
                data = json.loads(text)
            except Exception as exc:
                raise KISAPIError(f"US KIS token invalid JSON: {text[:200]}") from exc
            token = data.get("access_token")
            if not token:
                raise KISAPIError(f"US KIS token missing: {text[:200]}")
            expires_in = _to_int(data.get("expires_in"), 86400)
            self._access_token = str(token)
            self._token_expires_at = time.time() + expires_in
            self._save_cached_token()
            return self._access_token

    def _request(
        self,
        method: str,
        path: str,
        tr_id: str,
        params: Optional[Dict[str, str]] = None,
        body: Optional[Dict[str, Any]] = None,
        idempotent: bool = True,
    ) -> Dict[str, Any]:
        max_attempts = 3 if idempotent else 2
        token_refreshed = False
        for attempt in range(max_attempts):
            with self._lock:
                elapsed = time.time() - self._last_req_ts
                if elapsed < self._min_interval:
                    time.sleep(self._min_interval - elapsed)
                token = self._ensure_token(force_refresh=False)
                url = f"{self._base_url}{path}"
                if params:
                    url = f"{url}?{urllib.parse.urlencode(params)}"
                headers = {
                    "Content-Type": "application/json; charset=utf-8",
                    "authorization": f"Bearer {token}",
                    "appkey": self._app_key,
                    "appsecret": self._app_secret,
                    "tr_id": tr_id,
                    "custtype": "P",
                }
                raw_body = json.dumps(body).encode("utf-8") if body is not None else None
                try:
                    status, text = self._http_request_fn(method, url, headers, raw_body)
                except KISAPIError:
                    self._last_req_ts = time.time()
                    if idempotent and attempt < max_attempts - 1:
                        time.sleep(0.5 * (attempt + 1))
                        continue
                    raise
                self._last_req_ts = time.time()

            try:
                data = json.loads(text) if text else {}
            except Exception as exc:
                if idempotent and status >= 500 and attempt < max_attempts - 1:
                    time.sleep(0.5 * (attempt + 1))
                    continue
                raise KISAPIError(f"US KIS {tr_id} HTTP {status} invalid JSON: {text[:200]}") from exc

            msg_cd = str(data.get("msg_cd") or "")
            if (status == 401 or msg_cd == "EGW00123") and not token_refreshed:
                with self._lock:
                    self._access_token = None
                    self._token_expires_at = 0.0
                    self._ensure_token(force_refresh=True)
                token_refreshed = True
                continue

            if msg_cd in ("EGW00201", "EGW00215") and attempt < max_attempts - 1:
                time.sleep(0.6 * (attempt + 1))
                continue

            if status >= 500 and idempotent and attempt < max_attempts - 1:
                time.sleep(0.5 * (attempt + 1))
                continue

            if status != 200:
                raise KISAPIError(f"US KIS {tr_id} HTTP {status}: {text[:200]}")
            if str(data.get("rt_cd", "0")) != "0":
                raise KISAPIError(f"US KIS {tr_id} error ({msg_cd}): {data.get('msg1')}")
            return data
        raise KISAPIError(f"US KIS {tr_id} failed after {max_attempts} attempts")

    def _resolve_exchange(self, symbol: str) -> tuple[str, str, str]:
        return SYMBOL_EXCHANGE_MAP.get(
            symbol.upper(),
            (self._exchange_code, self._quote_excd_regular, self._quote_excd_daytime),
        )

    def get_quote(self, symbol: str) -> USQuote:
        sym = symbol.upper()
        session = detect_us_session(self._now_fn())
        _, reg_excd, day_excd = self._resolve_exchange(sym)
        excd = day_excd if session == USMarketSession.US_DAYTIME else reg_excd
        try:
            data = self._request(
                "GET",
                "/uapi/overseas-price/v1/quotations/price",
                tr_id="HHDFS00000300",
                params={"AUTH": "", "EXCD": excd, "SYMB": sym},
            )
            out = data.get("output") or {}
            price = _to_float(out.get("last"), 0.0)
            prev_close = _to_float(out.get("base"), 0.0)
            chg_pct = _to_float(out.get("rate"), 0.0)
            vol = _to_float(out.get("tvol"), 0.0)
            bid = 0.0
            ask = 0.0
            # Fetch live 1-level orderbook (pbid1/pask1) so daytime/extended orders hit real market-maker quotes
            try:
                ob = self._request(
                    "GET",
                    "/uapi/overseas-price/v1/quotations/inquire-asking-price",
                    tr_id="HHDFS76200100",
                    params={"AUTH": "", "EXCD": excd, "SYMB": sym},
                )
                o2 = ob.get("output2") or {}
                bid = _to_float(o2.get("pbid1"), 0.0)
                ask = _to_float(o2.get("pask1"), 0.0)
            except Exception as ob_exc:
                self.log.debug("US KIS orderbook fetch failed for %s (%s): %s", sym, excd, ob_exc)
            # During daytime/extended hours, stale `last` can lag far behind live bid/ask; prefer live mid when available
            if bid > 0 and ask > 0 and ask >= bid and session != USMarketSession.REGULAR:
                price = (bid + ask) / 2.0
            if price > 0:
                return USQuote(
                    symbol=sym,
                    price=round(price, 4),
                    bid=round(bid, 4),
                    ask=round(ask, 4),
                    prev_close=round(prev_close, 4),
                    change_pct=round(chg_pct, 2),
                    volume=vol,
                    session=session,
                    source=f"kis_us:{excd}",
                    fetched_at=datetime.now(_KST).isoformat(),
                )
        except Exception as exc:
            self.log.warning("US KIS quote fallback to Yahoo for %s (%s): %s", sym, excd, exc)
        return fetch_yahoo_us_quote(sym, now=self._now_fn())

    def _invalidate_balance_cache(self) -> None:
        self._last_balance_ts = 0.0

    def get_account(self, force_refresh: bool = False) -> AccountState:
        now_ts = time.time()
        if (
            not force_refresh
            and self._last_account is not None
            and (now_ts - self._last_balance_ts) < self._balance_cache_ttl
        ):
            return self._last_account

        tr_id = "VTTS3012R" if self._is_mock else "TTTS3012R"
        # KIS TTTS3012R uses OVRS_EXCG_CD="NASD" to return all US holdings (NASD/NYSE/AMEX)
        data = self._request(
            "GET",
            "/uapi/overseas-stock/v1/trading/inquire-balance",
            tr_id=tr_id,
            params={
                "CANO": self._cano,
                "ACNT_PRDT_CD": self._prdt_cd,
                "OVRS_EXCG_CD": "NASD",
                "TR_CRCY_CD": "USD",
                "CTX_AREA_FK200": "",
                "CTX_AREA_NK200": "",
            },
        )
        out1 = data.get("output1") or []
        out2 = data.get("output2") or {}
        if isinstance(out2, list):
            out2 = out2[0] if out2 else {}
        positions, mkt_val = self._parse_positions_with_value(out1)
        cash = _to_float(out2.get("frcr_dncl_amt_2") or out2.get("ord_psbl_frcr_amt"), 0.0)

        # Query TTTS3007R (buying power) for exact orderable USD (accounts for unsettled proceeds & open-order locks)
        bp_tr = "VTTS3007R" if self._is_mock else "TTTS3007R"
        bp_sym = next(iter(positions.keys()), self._bp_symbol or "BITI")
        bp_excd, _, _ = self._resolve_exchange(bp_sym)
        try:
            bp = self._request(
                "GET",
                "/uapi/overseas-stock/v1/trading/inquire-psamount",
                tr_id=bp_tr,
                params={
                    "CANO": self._cano,
                    "ACNT_PRDT_CD": self._prdt_cd,
                    "OVRS_EXCG_CD": bp_excd,
                    "OVRS_ORD_UNPR": "10",
                    "ITEM_CD": bp_sym,
                },
            )
            bp_out = bp.get("output") or {}
            raw_psbl = bp_out.get("ovrs_ord_psbl_amt")
            raw_frcr = bp_out.get("ord_psbl_frcr_amt")
            if raw_psbl is not None and str(raw_psbl).strip() != "":
                cash = _to_float(raw_psbl, cash)
            elif raw_frcr is not None and str(raw_frcr).strip() != "":
                cash = _to_float(raw_frcr, cash)
        except Exception as exc:
            self.log.debug("US KIS inquire-psamount fallback (%s): %s", bp_sym, exc)

        self._last_positions = positions
        self._last_account = AccountState(cash=round(cash, 2), equity=round(cash + mkt_val, 2), currency="USD")
        self._last_balance_ts = time.time()
        return self._last_account

    def _parse_positions_with_value(self, rows: List[Dict[str, Any]]) -> tuple[Dict[str, Position], float]:
        positions: Dict[str, Position] = {}
        mkt_val = 0.0
        for row in rows:
            sym = str(row.get("ovrs_pdno") or "").strip().upper()
            qty = _to_float(row.get("ovrs_cblc_qty"), 0.0)
            if not sym or qty <= 0:
                continue
            avg_px = _to_float(row.get("pchs_avg_pric"), 0.0)
            positions[sym] = Position(symbol=sym, quantity=qty, avg_price=avg_px)
            evlu_amt = _to_float(row.get("ovrs_stck_evlu_amt"), 0.0)
            now_px = _to_float(row.get("now_pric2"), 0.0)
            if evlu_amt > 0:
                mkt_val += evlu_amt
            elif now_px > 0:
                mkt_val += qty * now_px
            else:
                mkt_val += qty * avg_px
        return positions, mkt_val

    def _parse_positions(self, rows: List[Dict[str, Any]]) -> Dict[str, Position]:
        positions, _ = self._parse_positions_with_value(rows)
        return positions

    def get_positions(self, force_refresh: bool = False) -> Dict[str, Position]:
        self.get_account(force_refresh=force_refresh)
        return dict(getattr(self, "_last_positions", {}))

    def get_open_orders(self, symbol: Optional[str] = None) -> List[Dict[str, Any]]:
        """Query unfilled US overseas orders via KIS inquire-nccs (TTTS3018R / VTTS3018R)."""
        tr_id = "VTTS3018R" if self._is_mock else "TTTS3018R"
        excd = self._resolve_exchange(symbol)[0] if symbol else "NASD"
        data = self._request(
            "GET",
            "/uapi/overseas-stock/v1/trading/inquire-nccs",
            tr_id=tr_id,
            params={
                "CANO": self._cano,
                "ACNT_PRDT_CD": self._prdt_cd,
                "OVRS_EXCG_CD": excd,
                "SORT_SQN": "DS",
                "CTX_AREA_FK200": "",
                "CTX_AREA_NK200": "",
            },
        )
        rows = data.get("output") or []
        if isinstance(rows, dict):
            rows = [rows]
        results: List[Dict[str, Any]] = []
        target_sym = symbol.upper() if symbol else None
        for row in rows:
            sym = str(row.get("pdno") or row.get("PDNO") or "").strip().upper()
            nccs_qty = _to_float(row.get("nccs_qty") or row.get("NCCS_QTY"), 0.0)
            if not sym or nccs_qty <= 0:
                continue
            if target_sym and sym != target_sym:
                continue
            results.append({
                "order_id": str(row.get("odno") or row.get("ODNO") or "").strip(),
                "symbol": sym,
                "side": "sell" if str(row.get("sll_buy_dvsn_cd") or "") == "01" else "buy",
                "order_qty": _to_float(row.get("ft_ord_qty"), nccs_qty),
                "filled_qty": _to_float(row.get("ft_ccld_qty"), 0.0),
                "remaining_qty": nccs_qty,
                "price": _to_float(row.get("ft_ord_unpr3"), 0.0),
                "exchange": str(row.get("ovrs_excg_cd") or excd).strip().upper(),
            })
        return results

    def place_order(self, order: Order) -> Order:
        session = detect_us_session(self._now_fn())
        if session == USMarketSession.CLOSED:
            order.status = OrderStatus.REJECTED
            order.error = "US market is closed"
            return order

        sym = order.symbol.upper()
        qty_int = int(order.quantity)
        if qty_int <= 0:
            order.status = OrderStatus.REJECTED
            order.error = "Quantity must be >= 1 share for KIS US orders"
            return order

        limit_px = order.limit_price
        if limit_px is None or limit_px <= 0:
            q = self.get_quote(sym)
            # Slight marketable offset for limit order fill in extended/daytime hours
            slip = 1.003 if order.side == Side.BUY else 0.997
            limit_px = round(q.price * slip, 2)
        else:
            limit_px = round(float(limit_px), 2)

        order_excd, _, _ = self._resolve_exchange(sym)
        is_daytime = session == USMarketSession.US_DAYTIME
        if is_daytime:
            if self._is_mock:
                order.status = OrderStatus.REJECTED
                order.error = "KIS mock server does not support US daytime orders"
                return order
            path = "/uapi/overseas-stock/v1/trading/daytime-order"
            tr_id = "TTTS6036U" if order.side == Side.BUY else "TTTS6037U"
            body = {
                "CANO": self._cano,
                "ACNT_PRDT_CD": self._prdt_cd,
                "OVRS_EXCG_CD": order_excd,
                "PDNO": sym,
                "ORD_QTY": str(qty_int),
                "OVRS_ORD_UNPR": f"{limit_px:.2f}",
                "CTAC_TLNO": "",
                "MGCO_APTM_ODNO": "",
                "ORD_SVR_DVSN_CD": "0",
                "ORD_DVSN": "00",  # Daytime supports limit (00) only
            }
        else:
            path = "/uapi/overseas-stock/v1/trading/order"
            if self._is_mock:
                tr_id = "VTTT1002U" if order.side == Side.BUY else "VTTT1006U"
            else:
                tr_id = "TTTT1002U" if order.side == Side.BUY else "TTTT1006U"
            body = {
                "CANO": self._cano,
                "ACNT_PRDT_CD": self._prdt_cd,
                "OVRS_EXCG_CD": order_excd,
                "PDNO": sym,
                "ORD_QTY": str(qty_int),
                "OVRS_ORD_UNPR": f"{limit_px:.2f}",
                "ORD_SVR_DVSN_CD": "0",
                "ORD_DVSN": "00",  # Limit order works across pre / regular / after
            }

        try:
            data = self._request("POST", path, tr_id=tr_id, body=body, idempotent=False)
            self._invalidate_balance_cache()
            out = data.get("output") or {}
            odno = str(out.get("ODNO") or out.get("odno") or "").strip()
            if not odno:
                order.status = OrderStatus.REJECTED
                order.error = f"US KIS {tr_id} returned empty ODNO: {str(data)[:200]}"
                return order
            order.order_id = odno
            order.limit_price = limit_px
            order.filled_price = limit_px
            order.status = OrderStatus.PENDING
            self._order_meta[odno] = {
                "symbol": sym,
                "qty": qty_int,
                "is_daytime": is_daytime,
                "exchange": order_excd,
            }
            if len(self._order_meta) > 500:
                for old_k in list(self._order_meta.keys())[:-250]:
                    self._order_meta.pop(old_k, None)
        except Exception as exc:
            order.status = OrderStatus.REJECTED
            order.error = str(exc)
        return order

    def cancel_order(
        self,
        order_id: str,
        symbol: Optional[str] = None,
        qty: Optional[int] = None,
        is_daytime: Optional[bool] = None,
        exchange_code: Optional[str] = None,
    ) -> None:
        meta = self._order_meta.get(order_id) or {}
        sym = str(symbol or meta.get("symbol") or "").strip().upper()
        if not sym:
            raise KISAPIError(f"Cannot cancel US order {order_id}: symbol metadata unavailable")
        cancel_qty = int(qty if qty is not None else (meta.get("qty") or 1))
        if cancel_qty <= 0:
            cancel_qty = 1
        use_daytime = bool(meta.get("is_daytime", False)) if is_daytime is None else bool(is_daytime)
        order_excd = str(exchange_code or meta.get("exchange") or self._resolve_exchange(sym)[0]).upper()
        if use_daytime:
            path = "/uapi/overseas-stock/v1/trading/daytime-order-rvsecncl"
            tr_id = "TTTS6038U"
        else:
            path = "/uapi/overseas-stock/v1/trading/order-rvsecncl"
            tr_id = "VTTT1004U" if self._is_mock else "TTTT1004U"
        self._request(
            "POST",
            path,
            tr_id=tr_id,
            body={
                "CANO": self._cano,
                "ACNT_PRDT_CD": self._prdt_cd,
                "OVRS_EXCG_CD": order_excd,
                "PDNO": sym,
                "ORGN_ODNO": order_id,
                "RVSE_CNCL_DVSN_CD": "02",  # 02 = Cancel
                "ORD_QTY": str(cancel_qty),
                "OVRS_ORD_UNPR": "0",
                "ORD_SVR_DVSN_CD": "0",
            },
            idempotent=False,
        )
        self._invalidate_balance_cache()


class USPaperBroker(Broker):
    """Dry-run / paper-trading USD broker with live Yahoo extended-hours quotes."""

    def __init__(
        self,
        initial_cash_usd: float = 10000.0,
        fee_rate: float = 0.0007,
        state_path: str = "data/us_soxl_paper_state.json",
        quote_fn: Optional[Callable[[str], USQuote]] = None,
        now_fn: Optional[Callable[[], datetime]] = None,
    ) -> None:
        self._initial_cash = float(initial_cash_usd)
        self._cash = float(initial_cash_usd)
        self._fee_rate = float(fee_rate)
        self._state_path = state_path
        self._quote_fn = quote_fn
        self._now_fn = now_fn or (lambda: datetime.now(_ET))
        self._positions: Dict[str, Position] = {}
        self._seq = 0
        self._lock = threading.RLock()
        self._load_state()

    def _load_state(self) -> None:
        if not self._state_path or not os.path.exists(self._state_path):
            return
        try:
            with open(self._state_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            self._cash = float(data.get("cash", self._initial_cash))
            self._seq = int(data.get("seq", 0))
            self._positions = {}
            for sym, p in (data.get("positions") or {}).items():
                qty = float(p.get("quantity", 0.0))
                if qty > 0:
                    self._positions[sym.upper()] = Position(
                        symbol=sym.upper(),
                        quantity=qty,
                        avg_price=float(p.get("avg_price", 0.0)),
                    )
        except Exception:
            pass

    def _save_state(self) -> None:
        if not self._state_path:
            return
        os.makedirs(os.path.dirname(self._state_path) or ".", exist_ok=True)
        payload = {
            "cash": round(self._cash, 4),
            "seq": self._seq,
            "positions": {
                sym: {"quantity": p.quantity, "avg_price": round(p.avg_price, 4)}
                for sym, p in self._positions.items()
            },
            "updated_at": datetime.now(_KST).isoformat(),
        }
        atomic_write_json(self._state_path, payload)

    def reset(self, cash_usd: Optional[float] = None) -> None:
        with self._lock:
            self._cash = float(cash_usd if cash_usd is not None else self._initial_cash)
            self._positions = {}
            self._seq = 0
            self._save_state()

    def get_quote(self, symbol: str) -> USQuote:
        if self._quote_fn is not None:
            return self._quote_fn(symbol.upper())
        return fetch_yahoo_us_quote(symbol.upper(), now=self._now_fn())

    def get_account(self) -> AccountState:
        with self._lock:
            mkt_val = 0.0
            for sym, pos in self._positions.items():
                try:
                    px = self.get_quote(sym).price
                except Exception:
                    px = pos.avg_price
                mkt_val += pos.quantity * px
            return AccountState(
                cash=round(self._cash, 2),
                equity=round(self._cash + mkt_val, 2),
                currency="USD",
            )

    def get_positions(self) -> Dict[str, Position]:
        with self._lock:
            return dict(self._positions)

    def place_order(self, order: Order) -> Order:
        with self._lock:
            sym = order.symbol.upper()
            qty = int(order.quantity)
            if qty <= 0:
                order.status = OrderStatus.REJECTED
                order.error = "Quantity must be >= 1"
                return order

            px = float(order.limit_price) if (order.limit_price and order.limit_price > 0) else self.get_quote(sym).price
            if px <= 0:
                order.status = OrderStatus.REJECTED
                order.error = "Invalid fill price"
                return order

            if order.side == Side.BUY:
                cost = qty * px * (1.0 + self._fee_rate)
                if cost > self._cash + 1e-6:
                    # Auto-scale down if slightly over cash due to fee
                    qty = int(self._cash / (px * (1.0 + self._fee_rate)))
                    if qty <= 0:
                        order.status = OrderStatus.REJECTED
                        order.error = f"Insufficient USD cash (${self._cash:.2f} < ${cost:.2f})"
                        return order
                    order.quantity = qty
                    cost = qty * px * (1.0 + self._fee_rate)
                self._cash -= cost
                existing = self._positions.get(sym)
                if existing and existing.quantity > 0:
                    total_qty = existing.quantity + qty
                    new_avg = (existing.quantity * existing.avg_price + qty * px) / total_qty
                    self._positions[sym] = Position(symbol=sym, quantity=total_qty, avg_price=round(new_avg, 4))
                else:
                    self._positions[sym] = Position(symbol=sym, quantity=qty, avg_price=round(px, 4))
            else:
                existing = self._positions.get(sym)
                if not existing or existing.quantity < qty:
                    order.status = OrderStatus.REJECTED
                    order.error = f"Insufficient position in {sym}"
                    return order
                proceeds = qty * px * (1.0 - self._fee_rate)
                self._cash += proceeds
                rem = existing.quantity - qty
                if rem <= 1e-9:
                    self._positions.pop(sym, None)
                else:
                    self._positions[sym] = Position(symbol=sym, quantity=rem, avg_price=existing.avg_price)

            self._seq += 1
            order.order_id = f"USPAPER-{self._seq:06d}"
            order.filled_price = round(px, 4)
            order.status = OrderStatus.FILLED
            self._save_state()
            return order

    def cancel_order(self, order_id: str) -> None:
        return None
