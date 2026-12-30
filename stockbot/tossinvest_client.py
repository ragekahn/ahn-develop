"""Shared HTTP client for the official Toss Securities (토스증권) OpenAPI v1.

Official Base URL: ``https://openapi.tossinvest.com``
Official Spec    : ``https://openapi.tossinvest.com/openapi-docs/latest/openapi.json``

Authentication & Headers:
  * ``POST /oauth2/token`` (``application/x-www-form-urlencoded``,
    ``grant_type=client_credentials``) -> ``access_token``
  * ``Authorization: Bearer {access_token}`` on all API calls
  * ``X-Tossinvest-Account: {accountSeq}`` on account/asset/order calls
"""
from __future__ import annotations

import gzip
import hashlib
import json
import os
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Dict, List, Optional

try:
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX
    fcntl = None  # type: ignore[assignment]

from .http_utils import default_user_agent, urlopen as _urlopen
from .logger import get_logger
from .state_utils import atomic_write_json

_USER_AGENT = default_user_agent("stockbot")


class TossInvestAPIError(RuntimeError):
    """Raised when the TossInvest API returns a non-2xx response."""


class TossInvestClient:
    """Thin, auth-aware client for the official TossInvest OpenAPI v1."""

    DEFAULT_BASE_URL = "https://openapi.tossinvest.com"

    def __init__(
        self,
        client_id: str = "",
        client_secret: str = "",
        base_url: Optional[str] = None,
        market: str = "KR",
        account_seq: Optional[int] = None,
        timeout: float = 20.0,
        token_cache_path: Optional[str] = None,
    ) -> None:
        self.log = get_logger()
        self._client_id = client_id or os.getenv("TOSSEST_CLIENT_ID", "").strip()
        self._client_secret = client_secret or os.getenv("TOSSEST_CLIENT_SECRET", "").strip()
        env_base = os.getenv("TOSSEST_BASE_URL", "").strip()
        self._base_url = (base_url or env_base or self.DEFAULT_BASE_URL).rstrip("/")
        self._market = (market or os.getenv("TOSSEST_MARKET", "KR") or "KR").upper()
        self._timeout = timeout
        if token_cache_path is None:
            raw_cache = os.getenv("TOSSEST_TOKEN_CACHE_PATH", ".toss_token_cache.json").strip()
        else:
            raw_cache = token_cache_path.strip()
        self._token_cache_path = os.path.expanduser(raw_cache) if raw_cache else ""
        self._lock = threading.RLock()

        if account_seq is None:
            env_seq = os.getenv("TOSSEST_ACCOUNT_SEQ", "").strip()
            if env_seq.isdigit():
                account_seq = int(env_seq)
        self._explicit_account_seq = account_seq

        # token state (Toss allows ONLY 1 active token per client_id; re-issuance invalidates prior token)
        self._access_token: Optional[str] = None
        self._token_expires_at: float = 0.0
        self._cache_mtime: float = 0.0

        # account state
        self._account_seq: Optional[int] = account_seq
        self._account_no: Optional[str] = None
        self._account_type: Optional[str] = None
        self._sync_disk_token()

    # -- public introspection -------------------------------------------
    @property
    def market(self) -> str:
        return self._market

    @property
    def account_seq(self) -> int:
        if self._account_seq is None:
            raise TossInvestAPIError("accountSeq is not resolved yet")
        return self._account_seq

    @property
    def account_no(self) -> Optional[str]:
        return self._account_no

    # -- auth (file-locked single-token cache across processes) ---------
    def _cache_key(self) -> str:
        raw = f"{self._base_url}:{self._client_id}"
        digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:12]
        return f"toss:{digest}"

    def _read_disk_token(self) -> tuple[Optional[str], float, float]:
        if not self._token_cache_path or not self._client_id or not os.path.exists(self._token_cache_path):
            return None, 0.0, 0.0
        try:
            mtime = os.path.getmtime(self._token_cache_path)
            with open(self._token_cache_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            entry = data.get(self._cache_key()) if isinstance(data, dict) else None
            if isinstance(entry, dict):
                tok = str(entry.get("access_token") or "")
                exp = float(entry.get("expires_at") or 0.0)
                if tok and time.time() < exp:
                    return tok, exp, mtime
        except Exception:
            pass
        return None, 0.0, 0.0

    def _sync_disk_token(self) -> None:
        if not self._token_cache_path or not self._client_id or not os.path.exists(self._token_cache_path):
            return
        try:
            mtime = os.path.getmtime(self._token_cache_path)
        except OSError:
            return
        if self._access_token and mtime <= self._cache_mtime:
            return
        tok, exp, mtime_read = self._read_disk_token()
        if tok:
            self._access_token = tok
            self._token_expires_at = exp
            self._cache_mtime = mtime_read

    def _save_disk_token(self) -> None:
        if not self._token_cache_path or not self._access_token or not self._client_id:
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
            self._cache_mtime = os.path.getmtime(self._token_cache_path)
        except Exception as exc:
            self.log.debug("Could not persist TossInvest token cache: %s", exc)

    def _fetch_token(self, rejected_token: Optional[str] = None) -> None:
        with self._lock:
            if not self._client_id or not self._client_secret:
                raise TossInvestAPIError(
                    "TOSSEST_CLIENT_ID and TOSSEST_CLIENT_SECRET are required"
                )
            lock_fp = None
            try:
                if fcntl is not None and self._token_cache_path:
                    lock_path = f"{os.path.abspath(self._token_cache_path)}.lock"
                    os.makedirs(os.path.dirname(lock_path) or ".", exist_ok=True)
                    lock_fp = open(lock_path, "a+", encoding="utf-8")
                    fcntl.flock(lock_fp.fileno(), fcntl.LOCK_EX)

                # Re-check shared disk token under lock so sibling bot tokens are never invalidated
                disk_tok, disk_exp, disk_mtime = self._read_disk_token()
                if disk_tok and disk_tok != rejected_token:
                    self._access_token = disk_tok
                    self._token_expires_at = disk_exp
                    self._cache_mtime = disk_mtime
                    return

                url = f"{self._base_url}/oauth2/token"
                form_data = urllib.parse.urlencode(
                    {
                        "grant_type": "client_credentials",
                        "client_id": self._client_id,
                        "client_secret": self._client_secret,
                    }
                ).encode("utf-8")
                data = self._raw_bytes(
                    "POST",
                    url,
                    payload=form_data,
                    content_type="application/x-www-form-urlencoded",
                )
                if not isinstance(data, dict) or "access_token" not in data:
                    raise TossInvestAPIError(f"unexpected /oauth2/token response: {data!r}")
                self._access_token = str(data["access_token"])
                try:
                    expires_in = float(data.get("expires_in", 3600))
                except (TypeError, ValueError):
                    expires_in = 3600.0
                self._token_expires_at = time.time() + max(expires_in - 60, 10)
                self._save_disk_token()
                self.log.debug("TossInvest access token acquired (expires_in=%.0fs)", expires_in)
            finally:
                if lock_fp is not None:
                    try:
                        if fcntl is not None:
                            fcntl.flock(lock_fp.fileno(), fcntl.LOCK_UN)
                    finally:
                        lock_fp.close()

    def ensure_token(self) -> None:
        with self._lock:
            self._sync_disk_token()
            if self._access_token and time.time() < self._token_expires_at:
                return
            self._fetch_token()

    # -- account resolution --------------------------------------------
    def ensure_account(self) -> None:
        if self._account_seq is not None:
            return
        self.ensure_token()
        data = self._request("GET", "/api/v1/accounts", account=False)
        accounts = self._as_list(data)
        if not accounts:
            raise TossInvestAPIError("TossInvest /api/v1/accounts returned no accounts")
        chosen = next(
            (a for a in accounts if str(a.get("accountType", "")).upper() == "BROKERAGE"),
            accounts[0],
        )
        self._account_seq = int(chosen["accountSeq"])
        self._account_no = chosen.get("accountNo") or chosen.get("account_no")
        self._account_type = chosen.get("accountType")
        self.log.info(
            "Resolved TossInvest account seq=%s no=%s type=%s",
            self._account_seq,
            self._account_no,
            self._account_type,
        )

    # -- high level request --------------------------------------------
    def get(self, path: str, market: Optional[str] = None, account: bool = True) -> Any:
        return self._request("GET", path, market=market, account=account)

    def post(
        self,
        path: str,
        body: Optional[Dict[str, Any]] = None,
        market: Optional[str] = None,
        account: bool = True,
    ) -> Any:
        return self._request("POST", path, body=body, market=market, account=account)

    def delete(self, path: str, market: Optional[str] = None, account: bool = True) -> Any:
        return self._request("DELETE", path, market=market, account=account)

    def _request(
        self,
        method: str,
        path: str,
        body: Optional[Dict[str, Any]] = None,
        market: Optional[str] = None,
        account: bool = True,
    ) -> Any:
        url = f"{self._base_url}{path}"
        self.ensure_token()
        headers = self._headers(market=market, account=account)
        try:
            return self._raw(method, url, body=body, headers=headers)
        except TossInvestAPIError as exc:
            if "HTTP 401" in str(exc) and self._access_token is not None:
                bad_tok = self._access_token
                self.log.warning("TossInvest 401, syncing/re-acquiring token and retrying")
                self._fetch_token(rejected_token=bad_tok)
                headers = self._headers(market=market, account=account)
                return self._raw(method, url, body=body, headers=headers)
            raise

    def _headers(self, market: Optional[str] = None, account: bool = True) -> Dict[str, str]:
        self.ensure_token()
        headers = {"Authorization": f"Bearer {self._access_token}"}
        if account:
            self.ensure_account()
            headers["X-Tossinvest-Account"] = str(self._account_seq)
        return headers

    # -- response helpers ----------------------------------------------
    @staticmethod
    def _unwrap(data: Any) -> Any:
        if isinstance(data, dict) and ("result" in data or "data" in data):
            inner = data.get("result") if "result" in data else data.get("data")
            if inner is not None:
                return inner
        return data

    @classmethod
    def _as_list(cls, data: Any) -> List[Dict[str, Any]]:
        data = cls._unwrap(data)
        if isinstance(data, list):
            return [x for x in data if isinstance(x, dict)]
        if isinstance(data, dict):
            for key in ("items", "orders", "rankings", "candles", "list", "rows"):
                val = data.get(key)
                if isinstance(val, list):
                    return [x for x in val if isinstance(x, dict)]
            return [data]
        return []

    # -- low level transport -------------------------------------------
    def _raw(
        self,
        method: str,
        url: str,
        body: Optional[Dict[str, Any]] = None,
        headers: Optional[Dict[str, str]] = None,
    ) -> Any:
        payload = json.dumps(body).encode("utf-8") if body is not None else None
        return self._raw_bytes(
            method,
            url,
            payload=payload,
            content_type="application/json",
            headers=headers,
        )

    def _raw_bytes(
        self,
        method: str,
        url: str,
        payload: Optional[bytes] = None,
        content_type: str = "application/json",
        headers: Optional[Dict[str, str]] = None,
    ) -> Any:
        hdrs = {
            "Accept": "application/json",
            "User-Agent": _USER_AGENT,
        }
        if payload is not None:
            hdrs["Content-Type"] = content_type
        if headers:
            hdrs.update(headers)
        req = urllib.request.Request(url, data=payload, headers=hdrs, method=method)
        try:
            with _urlopen(req, timeout=self._timeout) as resp:
                raw_bytes = resp.read()
                if resp.headers.get("Content-Encoding", "").lower() == "gzip" or raw_bytes[:2] == b"\x1f\x8b":
                    raw_bytes = gzip.decompress(raw_bytes)
                raw = raw_bytes.decode("utf-8", errors="replace")
        except urllib.error.HTTPError as exc:  # pragma: no cover - network
            raw_err = exc.read() if exc.fp else b""
            if raw_err[:2] == b"\x1f\x8b" or (exc.headers and exc.headers.get("Content-Encoding", "").lower() == "gzip"):
                try:
                    raw_err = gzip.decompress(raw_err)
                except Exception:
                    pass
            detail = raw_err.decode("utf-8", "replace")
            raise TossInvestAPIError(
                f"{method} {url} -> HTTP {exc.code}: {detail}".strip()
            ) from None
        except urllib.error.URLError as exc:  # pragma: no cover - network
            raise TossInvestAPIError(f"{method} {url} -> {exc.reason}") from None
        if not raw:
            return None
        try:
            return json.loads(raw)
        except json.JSONDecodeError:
            return raw


def _to_float(value: Any, default: float = 0.0) -> float:
    try:
        if value is None or value == "":
            return default
        return float(str(value).replace(",", ""))
    except (TypeError, ValueError):
        return default


def _to_int(value: Any, default: int = 0) -> int:
    try:
        if value is None or value == "":
            return default
        return int(float(str(value).replace(",", "")))
    except (TypeError, ValueError):
        return default
