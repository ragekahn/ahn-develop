"""Korea Investment & Securities (한국투자증권 KIS) OpenAPI Broker.

Supports both live (``https://openapi.koreainvestment.com:9443``) and official
mock/paper (``https://openapivts.koreainvestment.com:29443``) servers using
only Python's standard library (works identically on macOS, Linux, Windows).

Key production safeguards built in:
  * **24h local file token caching** so restarts never hit KIS's strict
    re-issuance cooldown (6h / 1-per-minute).
  * **Thread-safe TPS throttling** (~1.05s interval on mock / ~0.08s on live)
    plus automatic exponential backoff on ``EGW00201`` / HTTP 429 errors.
  * **Official domestic stock TR IDs**:
      - Balance / Holdings : ``TTTC8434R`` (live) / ``VTTC8434R`` (mock)
      - Buying Power       : ``TTTC8908R`` (live) / ``VTTC8908R`` (mock)
      - Cash Buy           : ``TTTC0012U`` (live) / ``VTTC0012U`` (mock)
      - Cash Sell          : ``TTTC0011U`` (live) / ``VTTC0011U`` (mock)
      - Cancel Order       : ``TTTC0013U`` (live) / ``VTTC0013U`` (mock)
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
from datetime import datetime
from typing import Any, Callable, Dict, List, Optional
from zoneinfo import ZoneInfo

try:
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX
    fcntl = None  # type: ignore[assignment]

from ..http_utils import urlopen as _urlopen
from ..logger import get_logger
from ..models import (
    AccountState,
    Bar,
    Order,
    OrderStatus,
    OrderType,
    Position,
    Side,
)
from ..state_utils import atomic_write_json
from .base import Broker

_USER_AGENT = "stockbot-kis/1.0"
_KST = ZoneInfo("Asia/Seoul")


class KISAPIError(RuntimeError):
    """Raised when the KIS OpenAPI returns a transport or protocol error."""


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


def _split_account_no(account_no: str, default_prdt: str = "01") -> tuple[str, str]:
    """Accept ``12345678-01`` or ``1234567801`` or ``12345678`` -> ``(cano, prdt)``."""
    raw = (account_no or "").strip()
    if "-" in raw:
        left, right = raw.split("-", 1)
        return left.strip(), (right.strip() or default_prdt)
    digits = "".join(ch for ch in raw if ch.isdigit())
    if len(digits) >= 10:
        return digits[:8], digits[8:10]
    return digits, default_prdt


class KISBroker(Broker):
    """Korea Investment & Securities (한국투자증권) REST API broker."""

    LIVE_BASE_URL = "https://openapi.koreainvestment.com:9443"
    MOCK_BASE_URL = "https://openapivts.koreainvestment.com:29443"

    def __init__(
        self,
        app_key: str = "",
        app_secret: str = "",
        account_no: str = "",
        account_prdt_cd: str = "01",
        is_mock: bool = True,
        token_cache_path: str = ".kis_token_cache.json",
        timeout: float = 15.0,
        max_retries: int = 3,
        http_request_fn: Optional[Callable[..., Any]] = None,
        sleep_fn: Optional[Callable[[float], None]] = None,
    ) -> None:
        self.log = get_logger()
        self._app_key = (app_key or os.getenv("KIS_APP_KEY", "")).strip()
        self._app_secret = (app_secret or os.getenv("KIS_APP_SECRET", "")).strip()
        raw_acct = (account_no or os.getenv("KIS_ACCOUNT_NO", "")).strip()
        raw_prdt = (account_prdt_cd or os.getenv("KIS_ACCOUNT_PRDT_CD", "01")).strip() or "01"
        self._cano, self._prdt_cd = _split_account_no(raw_acct, raw_prdt)

        self._is_mock = bool(is_mock)
        self._base_url = self.MOCK_BASE_URL if self._is_mock else self.LIVE_BASE_URL
        raw_cache_path = (token_cache_path or "").strip()
        self._token_cache_path = os.path.expanduser(raw_cache_path) if raw_cache_path else ""
        self._timeout = float(timeout)
        self._max_retries = max(1, int(max_retries))
        self._http_request_fn = http_request_fn or self._default_http_request
        self._sleep_fn = sleep_fn or time.sleep

        # KIS TPS limits: mock = 1 req/s, live = ~18-20 req/s
        self._min_interval = 1.05 if self._is_mock else 0.08
        self._lock = threading.RLock()
        self._balance_fetch_lock = threading.Lock()
        self._last_request_ts = 0.0
        self._balance_cache: Optional[Dict[str, Any]] = None
        self._balance_cache_ts: float = 0.0
        self._balance_cache_ttl: float = 15.0
        self._balance_min_interval: float = 1.35
        self._last_balance_fetch_ts: float = 0.0
        self._open_day_cache: Dict[str, bool] = {}
        self._nxt_tradable_cache: Dict[tuple[str, str], bool] = {}
        self._order_orgno: Dict[str, str] = {}

        self._access_token: Optional[str] = None
        self._token_expires_at: float = 0.0
        self._load_cached_token()

    @property
    def is_mock(self) -> bool:
        return self._is_mock

    @property
    def base_url(self) -> str:
        return self._base_url

    # -- Token management (with local file cache) ------------------------
    def _cache_key(self) -> str:
        digest = hashlib.sha256(self._app_key.encode("utf-8")).hexdigest()[:12]
        env_tag = "mock" if self._is_mock else "live"
        return f"{env_tag}:{digest}"

    def _read_disk_token(self) -> tuple[Optional[str], float]:
        if not self._token_cache_path or not self._app_key or not os.path.exists(self._token_cache_path):
            return None, 0.0
        try:
            with open(self._token_cache_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            entry = data.get(self._cache_key()) if isinstance(data, dict) else None
            if isinstance(entry, dict):
                token = str(entry.get("access_token") or "")
                exp = float(entry.get("expires_at") or 0.0)
                if token and time.time() < exp - 300:
                    return token, exp
        except Exception as exc:
            self.log.debug("Could not load KIS token cache: %s", exc)
        return None, 0.0

    def _load_cached_token(self) -> None:
        token, exp = self._read_disk_token()
        if token:
            self._access_token = token
            self._token_expires_at = exp
            self.log.debug("Loaded cached KIS access token (%s)", self._cache_key())

    def _save_cached_token(self) -> None:
        if not self._token_cache_path or not self._access_token:
            return
        try:
            existing: Dict[str, Any] = {}
            if os.path.exists(self._token_cache_path):
                try:
                    with open(self._token_cache_path, "r", encoding="utf-8") as f:
                        loaded = json.load(f)
                    if isinstance(loaded, dict):
                        existing = loaded
                except Exception:
                    existing = {}
            existing[self._cache_key()] = {
                "access_token": self._access_token,
                "expires_at": self._token_expires_at,
                "updated_at": time.time(),
            }
            atomic_write_json(self._token_cache_path, existing, chmod_mode=0o600)
        except Exception as exc:
            self.log.warning("Could not persist KIS token cache: %s", exc)

    def _ensure_credentials(self) -> None:
        if not (self._app_key and self._app_secret and self._cano):
            raise KISAPIError(
                "KISBroker requires KIS_APP_KEY, KIS_APP_SECRET, and KIS_ACCOUNT_NO "
                "(8-digit or 10-digit account number) in .env"
            )

    def ensure_token(self, force_refresh: bool = False) -> str:
        with self._lock:
            self._ensure_credentials()
            if (
                not force_refresh
                and self._access_token
                and time.time() < self._token_expires_at - 300
            ):
                return self._access_token

            rejected_token = self._access_token if force_refresh else None
            lock_fp = None
            try:
                if fcntl is not None and self._token_cache_path:
                    lock_path = f"{os.path.abspath(os.path.expanduser(self._token_cache_path))}.lock"
                    os.makedirs(os.path.dirname(lock_path) or ".", exist_ok=True)
                    lock_fp = open(lock_path, "a+", encoding="utf-8")
                    fcntl.flock(lock_fp.fileno(), fcntl.LOCK_EX)

                # Re-check disk cache under cross-process lock: another process may have just refreshed it
                disk_tok, disk_exp = self._read_disk_token()
                if disk_tok and disk_tok != rejected_token:
                    self._access_token = disk_tok
                    self._token_expires_at = disk_exp
                    return self._access_token

                url = f"{self._base_url}/oauth2/tokenP"
                body = {
                    "grant_type": "client_credentials",
                    "appkey": self._app_key,
                    "appsecret": self._app_secret,
                }
                self._throttle()
                resp = self._http_request_fn(
                    "POST",
                    url,
                    headers={"Content-Type": "application/json; charset=UTF-8", "User-Agent": _USER_AGENT},
                    body=body,
                    timeout=self._timeout,
                )
                if not isinstance(resp, dict) or not resp.get("access_token"):
                    raise KISAPIError(f"Unexpected KIS /oauth2/tokenP response: {resp!r}")

                self._access_token = str(resp["access_token"])
                expires_in = _to_float(resp.get("expires_in"), 86400.0)
                self._token_expires_at = time.time() + max(expires_in, 600.0)
                self._save_cached_token()
                self.log.info(
                    "Acquired KIS access token (%s, expires_in=%.0fs)",
                    "MOCK" if self._is_mock else "LIVE",
                    expires_in,
                )
                return self._access_token
            finally:
                if lock_fp is not None:
                    try:
                        if fcntl is not None:
                            fcntl.flock(lock_fp.fileno(), fcntl.LOCK_UN)
                    finally:
                        lock_fp.close()

    # -- Rate-limited HTTP helper ----------------------------------------
    def _throttle(self) -> None:
        now = time.monotonic()
        elapsed = now - self._last_request_ts
        if elapsed < self._min_interval:
            self._sleep_fn(self._min_interval - elapsed)
        self._last_request_ts = time.monotonic()

    def _tr(self, live_id: str, mock_id: str) -> str:
        return mock_id if self._is_mock else live_id

    def _api_call(
        self,
        method: str,
        path: str,
        tr_id: str,
        params: Optional[Dict[str, str]] = None,
        body: Optional[Dict[str, Any]] = None,
        idempotent: bool = True,
    ) -> Dict[str, Any]:
        with self._lock:
            token = self.ensure_token()
            url = f"{self._base_url}{path}"
            if params:
                url = f"{url}?{urllib.parse.urlencode(params)}"

            last_exc: Optional[Exception] = None
            attempts = self._max_retries if idempotent else min(self._max_retries, 2)
            for attempt in range(attempts):
                headers = {
                    "Content-Type": "application/json; charset=UTF-8",
                    "authorization": f"Bearer {token}",
                    "appkey": self._app_key,
                    "appsecret": self._app_secret,
                    "tr_id": tr_id,
                    "custtype": "P",
                    "User-Agent": _USER_AGENT,
                }
                self._throttle()
                try:
                    data = self._http_request_fn(
                        method, url, headers=headers, body=body, timeout=self._timeout
                    )
                except KISAPIError as exc:
                    msg = str(exc)
                    last_exc = exc
                    # Token expired -> refresh once and retry (pre-execution auth rejection)
                    if ("HTTP 401" in msg or "EGW00123" in msg) and attempt == 0:
                        self.log.warning("KIS token expired, refreshing and retrying")
                        token = self.ensure_token(force_refresh=True)
                        continue
                    # TPS / ledger rate limit -> exponential backoff retry (pre-execution rejection)
                    if "EGW00201" in msg or "EGW00215" in msg or "HTTP 429" in msg:
                        if "EGW00215" in msg:
                            wait = 1.25 * (attempt + 1)
                        else:
                            wait = (0.5 * (2**attempt)) if not self._is_mock else (1.2 * (attempt + 1))
                        self.log.warning("KIS rate limit (%s), retrying in %.1fs", tr_id, wait)
                        self._sleep_fn(wait)
                        continue
                    raise

                if isinstance(data, dict):
                    msg_cd = str(data.get("msg_cd") or "")
                    if msg_cd in ("EGW00201", "EGW00215"):
                        if msg_cd == "EGW00215":
                            wait = 1.25 * (attempt + 1)
                        else:
                            wait = (0.5 * (2**attempt)) if not self._is_mock else (1.2 * (attempt + 1))
                        self.log.warning("KIS %s rate limit on %s, retrying in %.1fs", msg_cd, tr_id, wait)
                        self._sleep_fn(wait)
                        last_exc = KISAPIError(f"KIS {tr_id} rate limit: {data.get('msg1')}")
                        continue
                    if msg_cd == "EGW00123" and attempt == 0:
                        token = self.ensure_token(force_refresh=True)
                        continue
                    return data
                return {}

            raise last_exc or KISAPIError(f"KIS request failed after retries: {tr_id}")

    @staticmethod
    def _default_http_request(
        method: str,
        url: str,
        headers: Dict[str, str],
        body: Optional[Dict[str, Any]] = None,
        timeout: float = 15.0,
    ) -> Any:
        payload = json.dumps(body).encode("utf-8") if body is not None else None
        req = urllib.request.Request(url, data=payload, headers=headers, method=method)
        try:
            with _urlopen(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as exc:  # pragma: no cover - network
            detail = exc.read().decode("utf-8", "replace") if exc.fp else ""
            raise KISAPIError(f"{method} {url} -> HTTP {exc.code}: {detail}".strip()) from None
        except (urllib.error.URLError, TimeoutError, http.client.HTTPException, OSError) as exc:  # pragma: no cover - network
            raise KISAPIError(f"{method} {url} -> {exc}") from None
        if not raw:
            return {}
        try:
            return json.loads(raw)
        except Exception as exc:
            raise KISAPIError(f"{method} {url} -> invalid JSON: {raw[:200]}") from exc

    # -- Real-time quote helper (FHKST01010100) --------------------------
    def get_quote(self, symbol: str, market_code: str = "auto") -> Dict[str, Any]:
        """Fetch real-time spot quote and daily limits via KIS ``inquire-price``.

        ``market_code="auto"`` queries ``UN`` (KRX + NXT unified 08:00~20:00)
        first on live servers and falls back to ``J`` (KRX) if unavailable.
        """
        code = (symbol or "").strip()
        if not (len(code) == 6 and code.isdigit()):
            return {}

        if market_code == "auto":
            codes_to_try = ("J",) if self._is_mock else ("UN", "J")
        else:
            codes_to_try = (market_code.upper(),)

        out: Optional[Dict[str, Any]] = None
        used_mkt = codes_to_try[0]
        for mkt in codes_to_try:
            try:
                data = self._api_call(
                    "GET",
                    "/uapi/domestic-stock/v1/quotations/inquire-price",
                    tr_id="FHKST01010100",
                    params={
                        "FID_COND_MRKT_DIV_CODE": mkt,
                        "FID_INPUT_ISCD": code,
                    },
                )
            except Exception as exc:
                self.log.debug("KIS inquire-price(%s) failed for %s: %s", mkt, code, exc)
                continue
            cand = data.get("output") if isinstance(data, dict) else None
            if isinstance(cand, dict) and _to_float(cand.get("stck_prpr")) > 0:
                out = cand
                used_mkt = mkt
                break

        if not out:
            return {}

        price = _to_float(out.get("stck_prpr"))
        quote: Dict[str, Any] = {
            "symbol": code,
            "price": price,
            "change": _to_float(out.get("prdy_vrss")),
            "change_pct": _to_float(out.get("prdy_ctrt")),
            "volume": _to_int(out.get("acml_vol")),
            "trading_value": _to_float(out.get("acml_tr_pbmn")),
            "prev_close": _to_float(out.get("stck_sdpr")),
            "open": _to_float(out.get("stck_oprc")),
            "high": _to_float(out.get("stck_hgpr")),
            "low": _to_float(out.get("stck_lwpr")),
            "market": str(out.get("rprs_mrkt_kor_name") or "").strip(),
            "market_code": used_mkt,
            "source": f"kis:{used_mkt}",
        }
        mx = _to_float(out.get("stck_mxpr"))
        ll = _to_float(out.get("stck_llam"))
        if mx > 0:
            quote["upper_limit"] = mx
        if ll > 0:
            quote["lower_limit"] = ll
        return quote

    def get_price(self, symbol: str) -> Optional[float]:
        """Return real-time KRX/NXT current price from KIS (or ``None``)."""
        q = self.get_quote(symbol)
        p = q.get("price")
        return float(p) if p and p > 0 else None

    def is_nxt_tradable(self, symbol: str) -> bool:
        """Return True if *symbol* is tradable on NXT (Nextrade 08:00~20:00)."""
        code = (symbol or "").strip()
        if self._is_mock or not (len(code) == 6 and code.isdigit()):
            return False
        today = datetime.now(_KST).strftime("%Y%m%d")
        cache_key = (today, code)
        with self._lock:
            cached = self._nxt_tradable_cache.get(cache_key)
        if cached is not None:
            return cached
        q = self.get_quote(code, market_code="NX")
        tradable = bool(q and _to_float(q.get("price")) > 0)
        with self._lock:
            self._nxt_tradable_cache[cache_key] = tradable
        return tradable

    def get_intraday_bars(
        self,
        symbol: str,
        limit: int = 30,
        as_of_hhmmss: Optional[str] = None,
    ) -> List[Bar]:
        """Fetch intraday 1-minute OHLCV bars via KIS ``FHKST03010200`` (chronological)."""
        code = (symbol or "").strip()
        if not (len(code) == 6 and code.isdigit()):
            return []

        now_kst = datetime.now(_KST)
        hhmmss = (as_of_hhmmss or now_kst.strftime("%H%M%S")).strip()
        if len(hhmmss) != 6 or not hhmmss.isdigit():
            hhmmss = now_kst.strftime("%H%M%S")

        try:
            data = self._api_call(
                "GET",
                "/uapi/domestic-stock/v1/quotations/inquire-time-itemchartprice",
                tr_id="FHKST03010200",
                params={
                    "FID_ETC_CLS_CODE": "",
                    "FID_COND_MRKT_DIV_CODE": "J",
                    "FID_INPUT_ISCD": code,
                    "FID_INPUT_HOUR_1": hhmmss,
                    "FID_PW_DATA_INCU_YN": "N",
                },
            )
        except Exception as exc:
            self.log.debug("KIS inquire-time-itemchartprice failed for %s: %s", code, exc)
            return []

        rows = data.get("output2") if isinstance(data, dict) else None
        if not isinstance(rows, list) or not rows:
            return []

        parsed: List[Bar] = []
        today_ymd = now_kst.strftime("%Y%m%d")
        for row in rows:
            if not isinstance(row, dict):
                continue
            close_p = _to_float(row.get("stck_prpr"))
            if close_p <= 0:
                continue
            open_p = _to_float(row.get("stck_oprc"), close_p) or close_p
            high_p = _to_float(row.get("stck_hgpr"), max(open_p, close_p)) or max(open_p, close_p)
            low_p = _to_float(row.get("stck_lwpr"), min(open_p, close_p)) or min(open_p, close_p)
            vol = max(0.0, _to_float(row.get("cntg_vol")))

            ymd = str(row.get("stck_bsop_date") or today_ymd).strip()
            hms = str(row.get("stck_cntg_hour") or "").strip().zfill(6)
            if len(ymd) != 8 or len(hms) != 6:
                continue
            try:
                ts = datetime.strptime(f"{ymd}{hms}", "%Y%m%d%H%M%S").replace(tzinfo=_KST)
            except ValueError:
                continue
            parsed.append(
                Bar(
                    symbol=code,
                    timestamp=ts,
                    open=open_p,
                    high=max(high_p, open_p, close_p),
                    low=min(low_p, open_p, close_p),
                    close=close_p,
                    volume=vol,
                )
            )

        parsed.sort(key=lambda b: b.timestamp)
        return parsed[-max(1, int(limit)) :] if parsed else []

    # -- Real-time ranking APIs (KRX J & NXT NX) -------------------------
    def get_fluctuation_rank(self, market_code: str = "J") -> list[Dict[str, Any]]:
        """Fetch real-time top rising stocks (``FHPST01700000``).

        Supports ``J`` (KRX regular 09:00~15:30) and ``NX`` (NXT pre/after-market 08:00~20:00).
        """
        if self._is_mock:
            return []
        data = self._api_call(
            "GET",
            "/uapi/domestic-stock/v1/ranking/fluctuation",
            tr_id="FHPST01700000",
            params={
                "fid_rsfl_rate2": "",
                "fid_cond_mrkt_div_code": market_code.upper(),
                "fid_cond_scr_div_code": "20170",
                "fid_input_iscd": "0000",
                "fid_rank_sort_cls_code": "0",
                "fid_input_cnt_1": "0",
                "fid_prc_cls_code": "0",
                "fid_input_price_1": "",
                "fid_input_price_2": "",
                "fid_vol_cnt": "",
                "fid_trgt_cls_code": "0",
                "fid_trgt_exls_cls_code": "0",
                "fid_div_cls_code": "0",
                "fid_rsfl_rate1": "",
            },
        )
        rows = data.get("output") if isinstance(data, dict) else []
        return [r for r in rows if isinstance(r, dict)] if isinstance(rows, list) else []

    def get_volume_rank(self, market_code: str = "J") -> list[Dict[str, Any]]:
        """Fetch real-time top volume stocks (``FHPST01710000``).

        Supports ``J`` (KRX regular) and ``NX`` (NXT pre/after-market).
        """
        if self._is_mock:
            return []
        data = self._api_call(
            "GET",
            "/uapi/domestic-stock/v1/quotations/volume-rank",
            tr_id="FHPST01710000",
            params={
                "FID_COND_MRKT_DIV_CODE": market_code.upper(),
                "FID_COND_SCR_DIV_CODE": "20171",
                "FID_INPUT_ISCD": "0000",
                "FID_DIV_CLS_CODE": "0",
                "FID_BLNG_CLS_CODE": "0",
                "FID_TRGT_CLS_CODE": "111111111",
                "FID_TRGT_EXLS_CLS_CODE": "0000000000",
                "FID_INPUT_PRICE_1": "",
                "FID_INPUT_PRICE_2": "",
                "FID_VOL_CNT": "",
                "FID_INPUT_DATE_1": "",
            },
        )
        rows = data.get("output") if isinstance(data, dict) else []
        return [r for r in rows if isinstance(r, dict)] if isinstance(rows, list) else []

    def get_expected_match_rank(self) -> list[Dict[str, Any]]:
        """Fetch KRX pre/post-market expected-match rising stocks (``FHPST01820000``)."""
        if self._is_mock:
            return []
        data = self._api_call(
            "GET",
            "/uapi/domestic-stock/v1/ranking/exp-trans-updown",
            tr_id="FHPST01820000",
            params={
                "fid_rank_sort_cls_code": "0",
                "fid_cond_mrkt_div_code": "J",
                "fid_cond_scr_div_code": "20182",
                "fid_input_iscd": "0000",
                "fid_div_cls_code": "0",
                "fid_aply_rang_prc_1": "",
                "fid_vol_cnt": "",
                "fid_pbmn": "",
                "fid_blng_cls_code": "0",
                "fid_mkop_cls_code": "0",
            },
        )
        rows = data.get("output") if isinstance(data, dict) else []
        return [r for r in rows if isinstance(r, dict)] if isinstance(rows, list) else []

    # -- Domestic market holiday calendar (CTCA0903R) --------------------
    def is_market_open_day(self, date_str: str) -> Optional[bool]:
        """Return whether *date_str* (``YYYY-MM-DD`` or ``YYYYMMDD``) is a KRX open trading day.

        Uses KIS ``CTCA0903R`` (``chk-holiday``), which returns ~24 days per call;
        all returned dates are cached in memory so at most ~1 call per 3 weeks is needed.
        Returns ``None`` on mock servers or if the API call fails.
        """
        ymd = "".join(ch for ch in str(date_str or "") if ch.isdigit())[:8]
        if len(ymd) != 8:
            return None
        with self._lock:
            if ymd in self._open_day_cache:
                return self._open_day_cache[ymd]
        if self._is_mock:
            return None
        try:
            data = self._api_call(
                "GET",
                "/uapi/domestic-stock/v1/quotations/chk-holiday",
                tr_id="CTCA0903R",
                params={"BASS_DT": ymd, "CTX_AREA_NK": "", "CTX_AREA_FK": ""},
            )
        except Exception as exc:
            self.log.debug("KIS chk-holiday(%s) failed: %s", ymd, exc)
            return None
        rows = data.get("output") if isinstance(data, dict) else []
        if not isinstance(rows, list) or not rows:
            return None
        with self._lock:
            for row in rows:
                if not isinstance(row, dict):
                    continue
                dt_key = str(row.get("bass_dt") or "").strip()
                opnd = str(row.get("opnd_yn") or "").strip().upper()
                if len(dt_key) == 8 and opnd in ("Y", "N"):
                    self._open_day_cache[dt_key] = opnd == "Y"
            return self._open_day_cache.get(ymd)

    # -- Balance helper --------------------------------------------------
    def invalidate_balance_cache(self) -> None:
        with self._lock:
            self._balance_cache = None
            self._balance_cache_ts = 0.0

    def _inquire_balance(self, force_refresh: bool = False) -> Dict[str, Any]:
        with self._balance_fetch_lock:
            with self._lock:
                now = time.monotonic()
                if (
                    not force_refresh
                    and self._balance_cache is not None
                    and (now - self._balance_cache_ts) < self._balance_cache_ttl
                ):
                    return self._balance_cache

            # KIS TTTC8434R enforces a strict per-account TPS ceiling (~1 req/s).
            # Serialize and space real balance fetches to prevent EGW00215 bursts.
            wait_sec = self._balance_min_interval - (time.monotonic() - self._last_balance_fetch_ts)
            if wait_sec > 0 and self._last_balance_fetch_ts > 0:
                self._sleep_fn(wait_sec)

            params = {
                "CANO": self._cano,
                "ACNT_PRDT_CD": self._prdt_cd,
                "AFHR_FLPR_YN": "N",
                "OFL_YN": "",
                "INQR_DVSN": "02",
                "UNPR_DVSN": "01",
                "FUND_STTL_ICLD_YN": "N",
                "FNCG_AMT_AUTO_RDPT_YN": "N",
                "PRCS_DVSN": "00",
                "CTX_AREA_FK100": "",
                "CTX_AREA_NK100": "",
            }
            res = self._api_call(
                "GET",
                "/uapi/domestic-stock/v1/trading/inquire-balance",
                tr_id=self._tr("TTTC8434R", "VTTC8434R"),
                params=params,
            )
            self._last_balance_fetch_ts = time.monotonic()
            if not isinstance(res, dict) or (res.get("rt_cd") is not None and str(res.get("rt_cd")) != "0"):
                raise KISAPIError(
                    f"KIS inquire-balance error ({res.get('msg_cd') if isinstance(res, dict) else ''}): "
                    f"{res.get('msg1') if isinstance(res, dict) else res!r}"
                )
            with self._lock:
                self._balance_cache = res
                self._balance_cache_ts = time.monotonic()
            return res

    # -- Broker API ------------------------------------------------------
    def get_account(self) -> AccountState:
        """Return KRW cash & total equity via KIS ``inquire-balance``."""
        data = self._inquire_balance()
        out2 = data.get("output2") or []
        summary = out2[0] if isinstance(out2, list) and out2 else (out2 if isinstance(out2, dict) else {})
        # dnca_tot_amt = 예수금 총액 (T+2 결제 전이라 당일 매수 후에도 줄지 않음)
        # prvs_rcdl_excc_amt = 가수도정산금액 (D+2 실질 주문가능에 가까움)
        # 당일 전액 매수 시 prvs_rcdl_excc_amt가 "0" 또는 음수가 될 수 있으므로,
        # 필드가 존재하면 절대 dnca_tot_amt로 폴백하지 않는다.
        raw_prvs = summary.get("prvs_rcdl_excc_amt")
        if raw_prvs not in (None, ""):
            cash = max(0.0, _to_float(raw_prvs))
        else:
            cash = max(0.0, _to_float(summary.get("dnca_tot_amt")))
        equity = _to_float(summary.get("tot_evlu_amt"))
        if equity <= 0:
            evlu_sum = _to_float(summary.get("scts_evlu_amt"))
            equity = cash + evlu_sum
        return AccountState(cash=cash, equity=equity, currency="KRW")

    def get_buyable_info(
        self,
        symbol: str,
        price: Optional[float] = None,
        order_type: OrderType = OrderType.LIMIT,
    ) -> Optional[Dict[str, Any]]:
        """Query KIS authoritative no-margin buying power via ``TTTC8908R`` / ``VTTC8908R``.

        Unlike ``inquire-balance`` (``prvs_rcdl_excc_amt``), KIS ``inquire-psbl-order``
        returns the exact orderable cash (``ord_psbl_cash``), no-margin buyable amount
        (``nrcvb_buy_amt``), and exact maximum shares (``nrcvb_buy_qty``) after
        deducting KIS fee/margin reserves, unsettled D+1/D+2 differences, locked cash
        from open BUY orders, and upper-limit margin checks for MARKET orders.
        """
        is_limit = order_type is OrderType.LIMIT
        ord_unpr = (
            str(int(round(float(price))))
            if (is_limit and price is not None and float(price) > 0)
            else "0"
        )
        data = self._api_call(
            "GET",
            "/uapi/domestic-stock/v1/trading/inquire-psbl-order",
            tr_id=self._tr("TTTC8908R", "VTTC8908R"),
            params={
                "CANO": self._cano,
                "ACNT_PRDT_CD": self._prdt_cd,
                "PDNO": symbol.strip(),
                "ORD_UNPR": ord_unpr,
                "ORD_DVSN": "00" if is_limit else "01",
                "CMA_EVLU_AMT_ICLD_YN": "N",
                "OVRS_ICLD_YN": "N",
            },
        )
        if not isinstance(data, dict) or str(data.get("rt_cd", "")) != "0":
            return None
        out = data.get("output")
        if not isinstance(out, dict) or not out:
            return None

        ord_psbl_cash = max(0.0, _to_float(out.get("ord_psbl_cash")))
        raw_nrcvb_amt = out.get("nrcvb_buy_amt")
        buyable_cash = (
            max(0.0, _to_float(raw_nrcvb_amt))
            if raw_nrcvb_amt not in (None, "")
            else ord_psbl_cash
        )
        raw_nrcvb_qty = out.get("nrcvb_buy_qty")
        raw_max_qty = out.get("max_buy_qty")
        buyable_qty: Optional[int]
        if raw_nrcvb_qty not in (None, ""):
            buyable_qty = max(0, _to_int(raw_nrcvb_qty))
        elif raw_max_qty not in (None, ""):
            buyable_qty = max(0, _to_int(raw_max_qty))
        else:
            buyable_qty = None

        return {
            "ord_psbl_cash": ord_psbl_cash,
            "nrcvb_buy_amt": buyable_cash,
            "nrcvb_buy_qty": buyable_qty,
            "max_buy_amt": max(0.0, _to_float(out.get("max_buy_amt"))),
            "max_buy_qty": max(0, _to_int(raw_max_qty)),
            "calc_price": max(0.0, _to_float(out.get("psbl_qty_calc_unpr"))),
        }

    def get_positions(self) -> Dict[str, Position]:
        """Return currently held domestic KRX positions keyed by 6-digit symbol."""
        data = self._inquire_balance()
        rows = data.get("output1") or []
        positions: Dict[str, Position] = {}
        for row in rows:
            if not isinstance(row, dict):
                continue
            symbol = str(row.get("pdno") or "").strip()
            qty = _to_int(row.get("hldg_qty"))
            if not symbol or qty <= 0:
                continue
            avg_price = _to_float(row.get("pchs_avg_pric"))
            cur_price = _to_float(row.get("prpr"))
            name = str(row.get("prdt_name") or "").strip()
            positions[symbol] = Position(
                symbol=symbol,
                quantity=qty,
                avg_price=avg_price,
                name=name,
                current_price=cur_price if cur_price > 0 else None,
                market="KR",
                currency="KRW",
            )
        return positions

    def place_order(self, order: Order) -> Order:
        """Submit domestic cash BUY/SELL order via KIS ``order-cash``."""
        if order.side is Side.BUY:
            tr_id = self._tr("TTTC0012U", "VTTC0012U")
        else:
            tr_id = self._tr("TTTC0011U", "VTTC0011U")

        excg_id = str(getattr(order, "_exchange_id", "") or "").strip().upper()
        if not excg_id and not self._is_mock:
            now_kst = datetime.now(_KST)
            if (15, 40) <= (now_kst.hour, now_kst.minute) < (20, 0):
                excg_id = "NXT"

        is_limit = order.order_type is OrderType.LIMIT
        eff_limit_price = order.limit_price
        if excg_id == "NXT" and not is_limit:
            # NXT does not support market orders (ORD_DVSN=01); convert to marketable limit.
            spot_ref = getattr(order, "_reference_price", None)
            if spot_ref is None or float(spot_ref) <= 0:
                q_nx = self.get_quote(order.symbol.strip(), market_code="NX")
                spot_ref = _to_float(q_nx.get("price"))
            if spot_ref and float(spot_ref) > 0:
                from ..krx_tick import compute_marketable_limit_price

                eff_limit_price = compute_marketable_limit_price(
                    symbol=order.symbol.strip(),
                    ref_price=float(spot_ref),
                    side=order.side,
                    slippage_pct=0.015,
                )
                is_limit = True

        if is_limit and (eff_limit_price is None or eff_limit_price <= 0):
            order.status = OrderStatus.REJECTED
            order.error = "LIMIT order requires limit_price"
            return order

        body = {
            "CANO": self._cano,
            "ACNT_PRDT_CD": self._prdt_cd,
            "PDNO": order.symbol.strip(),
            "ORD_DVSN": "00" if is_limit else "01",  # 00=지정가, 01=시장가
            "ORD_QTY": str(int(order.quantity)),
            "ORD_UNPR": str(int(round(float(eff_limit_price)))) if is_limit else "0",
        }
        if excg_id in ("KRX", "NXT", "SOR"):
            body["EXCG_ID_DVSN_CD"] = excg_id
        data = self._api_call(
            "POST",
            "/uapi/domestic-stock/v1/trading/order-cash",
            tr_id=tr_id,
            body=body,
            idempotent=False,
        )
        self.invalidate_balance_cache()
        rt_cd = str(data.get("rt_cd", ""))
        out = data.get("output") if isinstance(data.get("output"), dict) else {}
        order.order_id = str(out.get("ODNO") or order.order_id or "")
        orgno = str(out.get("KRX_FWDG_ORD_ORGNO") or "").strip()
        if order.order_id and orgno:
            with self._lock:
                self._order_orgno[order.order_id] = orgno
                if len(self._order_orgno) > 500:
                    for old_k in list(self._order_orgno.keys())[:-250]:
                        self._order_orgno.pop(old_k, None)

        if rt_cd == "0":
            order.status = OrderStatus.PENDING
            spot_ref = getattr(order, "_reference_price", None)
            if (
                order.side is Side.SELL
                and order.limit_price is not None
                and spot_ref is not None
                and float(spot_ref) > float(order.limit_price)
            ):
                # Marketable-limit SELL (e.g. -0.8% floor) fills near current bid,
                # not at the worst-case slippage floor.
                ref_price = float(spot_ref)
            else:
                ref_price = order.limit_price or spot_ref
            if ref_price:
                order.filled_price = float(ref_price)
        else:
            order.status = OrderStatus.REJECTED
            order.error = str(data.get("msg1") or data.get("msg_cd") or "KIS order rejected")
        return order

    def get_order_fill_price(
        self, order_id: str, trade_date: Optional[str] = None
    ) -> Optional[float]:
        """Query actual average execution price for *order_id* via KIS ``TTTC0081R``."""
        oid = (order_id or "").strip()
        if not oid:
            return None
        ymd = (trade_date or datetime.now(_KST).strftime("%Y%m%d")).strip()
        data = self._api_call(
            "GET",
            "/uapi/domestic-stock/v1/trading/inquire-daily-ccld",
            tr_id=self._tr("TTTC0081R", "VTTC0081R"),
            params={
                "CANO": self._cano,
                "ACNT_PRDT_CD": self._prdt_cd,
                "INQR_STRT_DT": ymd,
                "INQR_END_DT": ymd,
                "SLL_BUY_DVSN_CD": "00",
                "INQR_DVSN": "00",
                "PDNO": "",
                "CCLD_DVSN": "01",  # 01 = 체결만 조회
                "ORD_GNO_BRNO": "",
                "ODNO": oid,
                "INQR_DVSN_3": "00",
                "INQR_DVSN_1": "",
                "CTX_AREA_FK100": "",
                "CTX_AREA_NK100": "",
            },
        )
        if not isinstance(data, dict) or str(data.get("rt_cd", "")) != "0":
            return None
        rows = data.get("output1")
        if not isinstance(rows, list):
            return None
        for row in rows:
            if not isinstance(row, dict):
                continue
            row_oid = str(row.get("odno") or "").strip()
            if row_oid and row_oid != oid:
                continue
            ccld_qty = _to_int(row.get("tot_ccld_qty"))
            avg_px = _to_float(row.get("avg_prvs"))
            if ccld_qty > 0 and avg_px > 0:
                return avg_px
        return None

    def get_open_orders(self) -> list[Dict[str, Any]]:
        """Query unfilled/amendable domestic orders via KIS ``TTTC8036R``."""
        if self._is_mock:
            return []
        data = self._api_call(
            "GET",
            "/uapi/domestic-stock/v1/trading/inquire-psbl-rvsecncl",
            tr_id="TTTC8036R",
            params={
                "CANO": self._cano,
                "ACNT_PRDT_CD": self._prdt_cd,
                "CTX_AREA_FK100": "",
                "CTX_AREA_NK100": "",
                "INQR_DVSN_1": "0",
                "INQR_DVSN_2": "0",
            },
        )
        rows = data.get("output") if isinstance(data, dict) else []
        if not isinstance(rows, list):
            return []
        result: list[Dict[str, Any]] = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            oid = str(row.get("odno") or "").strip()
            orgno = str(row.get("ord_gno_brno") or "").strip()
            qty = _to_int(row.get("psbl_qty"))
            if not oid or qty <= 0:
                continue
            if orgno:
                with self._lock:
                    self._order_orgno[oid] = orgno
            sll_buy = str(row.get("sll_buy_dvsn_cd") or "").strip()
            result.append(
                {
                    "order_id": oid,
                    "orgno": orgno,
                    "symbol": str(row.get("pdno") or "").strip(),
                    "name": str(row.get("prdt_name") or "").strip(),
                    "side": "buy" if sll_buy == "02" else ("sell" if sll_buy == "01" else ""),
                    "open_qty": qty,
                    "order_price": _to_float(row.get("ord_unpr")),
                }
            )
        return result

    def cancel_order(self, order_id: str, orgno: str = "") -> None:
        """Cancel a pending order via KIS ``order-rvsecncl``."""
        oid = (order_id or "").strip()
        if not oid:
            raise ValueError("order_id is required to cancel an order")
        with self._lock:
            resolved_orgno = (orgno or self._order_orgno.get(oid, "")).strip()
        body = {
            "CANO": self._cano,
            "ACNT_PRDT_CD": self._prdt_cd,
            "KRX_FWDG_ORD_ORGNO": resolved_orgno,
            "ORGN_ODNO": oid,
            "ORD_DVSN": "00",
            "RVSE_CNCL_DVSN_CD": "02",  # 02 = 취소
            "ORD_QTY": "0",
            "ORD_UNPR": "0",
            "QTY_ALL_ORD_YN": "Y",
        }
        self._api_call(
            "POST",
            "/uapi/domestic-stock/v1/trading/order-rvsecncl",
            tr_id=self._tr("TTTC0013U", "VTTC0013U"),
            body=body,
            idempotent=False,
        )
        self.invalidate_balance_cache()
        return None
