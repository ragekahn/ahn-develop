"""Evening daily-bar pre-cache & pre-screened technical watchlist (Hybrid Mode B).

After market close (e.g. 18:00 KST), fetches 80-day daily OHLCV bars for the
top active KOSPI/KOSDAQ universe, evaluates daily chart setups (정배열/전환,
골든크로스, 20·60일 신고가 근접, 거래량/MACD/RSI), and persists both:
  1. Compact 80-day daily bars per symbol -> instant (<1ms) intraday technical
     re-evaluation without live Naver HTTP calls during 09:07 / 13:00 scans.
  2. Top pre-screened technical watchlist -> prioritized with a score bonus
     when those stocks break out intraday.
"""
from __future__ import annotations

import json
import os
import threading
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional, Sequence
from zoneinfo import ZoneInfo

from .data.base import DataProvider
from .http_utils import default_user_agent, urlopen as _urlopen
from .logger import get_logger
from .models import Bar
from .technical import analyze_bars

_log = get_logger()
_KST = ZoneInfo("Asia/Seoul")
_USER_AGENT = default_user_agent()

# Naver Finance public mobile stock ranking endpoints (KOSPI + KOSDAQ)
_UNIVERSE_URLS = (
    ("KOSPI", "https://m.stock.naver.com/api/stocks/quantTop/KOSPI?page={page}&pageSize={size}"),
    ("KOSDAQ", "https://m.stock.naver.com/api/stocks/quantTop/KOSDAQ?page={page}&pageSize={size}"),
    ("KOSPI", "https://m.stock.naver.com/api/stocks/up/KOSPI?page={page}&pageSize={size}"),
    ("KOSDAQ", "https://m.stock.naver.com/api/stocks/up/KOSDAQ?page={page}&pageSize={size}"),
    ("KOSPI", "https://m.stock.naver.com/api/stocks/marketValue/KOSPI?page={page}&pageSize={size}"),
    ("KOSDAQ", "https://m.stock.naver.com/api/stocks/marketValue/KOSDAQ?page={page}&pageSize={size}"),
)


def _default_http_get_json(url: str, timeout: float = 12.0) -> Any:
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": _USER_AGENT,
            "Accept": "application/json, text/plain, */*",
            "Referer": "https://m.stock.naver.com/",
        },
    )
    with _urlopen(req, timeout=timeout) as resp:
        raw = resp.read().decode("utf-8", errors="replace")
    return json.loads(raw)


def _parse_num(val: Any) -> float:
    if val is None:
        return 0.0
    if isinstance(val, (int, float)):
        return float(val)
    cleaned = str(val).replace(",", "").replace("%", "").replace("+", "").strip()
    try:
        return float(cleaned)
    except ValueError:
        return 0.0


def _encode_bars(bars: Sequence[Bar]) -> List[List[Any]]:
    return [
        [
            b.timestamp.strftime("%Y%m%d"),
            round(float(b.open), 2),
            round(float(b.high), 2),
            round(float(b.low), 2),
            round(float(b.close), 2),
            round(float(b.volume), 2),
        ]
        for b in bars
    ]


def _decode_bars(symbol: str, rows: Sequence[Sequence[Any]]) -> List[Bar]:
    out: List[Bar] = []
    for row in rows:
        if not isinstance(row, (list, tuple)) or len(row) < 6:
            continue
        ymd = str(row[0]).strip()
        if len(ymd) != 8:
            continue
        try:
            ts = datetime.strptime(ymd, "%Y%m%d").replace(tzinfo=timezone.utc)
            out.append(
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
        except (TypeError, ValueError):
            continue
    return out


class DailyBarCache:
    """Thread-safe local JSON cache of evening daily bars & technical watchlist."""

    def __init__(
        self,
        path: str = "",
        now_fn: Optional[Callable[[], datetime]] = None,
    ) -> None:
        self.path = path.strip()
        self._now_fn = now_fn or (lambda: datetime.now(_KST))
        self._lock = threading.RLock()
        self._prepared_date: str = ""
        self._prepared_at: str = ""
        self._bars: Dict[str, List[List[Any]]] = {}
        self._watchlist: Dict[str, Dict[str, Any]] = {}
        if self.path and os.path.exists(self.path):
            self._load()

    def _load(self) -> None:
        try:
            with open(self.path, "r", encoding="utf-8") as fh:
                raw = json.load(fh)
            if not isinstance(raw, dict):
                return
            self._prepared_date = str(raw.get("prepared_date") or "")
            self._prepared_at = str(raw.get("prepared_at") or "")
            bars_raw = raw.get("bars")
            if isinstance(bars_raw, dict):
                self._bars = {
                    str(k).strip().upper(): v
                    for k, v in bars_raw.items()
                    if isinstance(v, list)
                }
            wl_raw = raw.get("watchlist")
            if isinstance(wl_raw, dict):
                self._watchlist = {
                    str(k).strip().upper(): v
                    for k, v in wl_raw.items()
                    if isinstance(v, dict)
                }
        except Exception as exc:
            _log.warning("Could not load daily bar cache %s: %s", self.path, exc)

    def _persist(self) -> None:
        if not self.path:
            return
        payload = {
            "prepared_date": self._prepared_date,
            "prepared_at": self._prepared_at,
            "cached_count": len(self._bars),
            "watchlist_count": len(self._watchlist),
            "bars": self._bars,
            "watchlist": self._watchlist,
        }
        tmp_path = f"{self.path}.tmp"
        try:
            parent = os.path.dirname(self.path)
            if parent:
                os.makedirs(parent, exist_ok=True)
            with open(tmp_path, "w", encoding="utf-8") as fh:
                json.dump(payload, fh, ensure_ascii=False)
            os.replace(tmp_path, self.path)
        except Exception as exc:
            _log.warning("Could not persist daily bar cache %s: %s", self.path, exc)

    def _is_fresh(self, max_age_days: int = 5) -> bool:
        if not self._prepared_date:
            return False
        try:
            prep_dt = datetime.strptime(self._prepared_date, "%Y-%m-%d").date()
            today = self._now_fn().astimezone(_KST).date()
            return 0 <= (today - prep_dt).days <= max(1, int(max_age_days))
        except Exception:
            return False

    @property
    def prepared_date(self) -> str:
        with self._lock:
            return self._prepared_date

    def update(
        self,
        bars_by_symbol: Dict[str, Sequence[Bar]],
        watchlist: Sequence[Dict[str, Any]],
        prepared_at: Optional[datetime] = None,
    ) -> Dict[str, Any]:
        """Replace cache contents atomically and persist to disk."""
        now = (prepared_at or self._now_fn()).astimezone(_KST)
        encoded = {
            sym.strip().upper(): _encode_bars(bars)
            for sym, bars in bars_by_symbol.items()
            if bars
        }
        wl_map = {
            str(item["symbol"]).strip().upper(): dict(item)
            for item in watchlist
            if isinstance(item, dict) and item.get("symbol")
        }
        with self._lock:
            self._prepared_date = now.strftime("%Y-%m-%d")
            self._prepared_at = now.isoformat()
            self._bars = encoded
            self._watchlist = wl_map
            self._persist()
            return self.summary_dict()

    def get_bars(self, symbol: str, max_age_days: int = 5) -> Optional[List[Bar]]:
        """Return cached daily bars for *symbol* if fresh, else ``None``."""
        code = (symbol or "").strip().upper()
        with self._lock:
            if not self._is_fresh(max_age_days=max_age_days):
                return None
            rows = self._bars.get(code)
            if not rows:
                return None
            bars = _decode_bars(code, rows)
            return bars if bars else None

    def is_watchlist(self, symbol: str, max_age_days: int = 5) -> bool:
        code = (symbol or "").strip().upper()
        with self._lock:
            return self._is_fresh(max_age_days=max_age_days) and code in self._watchlist

    def get_watchlist_entry(
        self, symbol: str, max_age_days: int = 5
    ) -> Optional[Dict[str, Any]]:
        code = (symbol or "").strip().upper()
        with self._lock:
            if not self._is_fresh(max_age_days=max_age_days):
                return None
            entry = self._watchlist.get(code)
            return dict(entry) if entry else None

    def top_watchlist(self, limit: int = 20) -> List[Dict[str, Any]]:
        with self._lock:
            items = list(self._watchlist.values())
        items.sort(
            key=lambda x: (
                bool(x.get("passes_strict")),
                float(x.get("tech_score") or 0.0),
                float(x.get("volume_ratio_20d") or 0.0),
            ),
            reverse=True,
        )
        return items[: max(1, int(limit))]

    def summary_dict(self) -> Dict[str, Any]:
        with self._lock:
            top = self.top_watchlist(limit=10)
            return {
                "prepared_date": self._prepared_date or None,
                "prepared_at": self._prepared_at or None,
                "is_fresh": self._is_fresh(),
                "cached_count": len(self._bars),
                "watchlist_count": len(self._watchlist),
                "top_watchlist": top,
            }


def collect_krx_evening_universe(
    universe_size: int = 250,
    min_price: float = 1_000.0,
    max_price: Optional[float] = None,
    exclude_etf_spac: bool = True,
    kis_broker: Optional[Any] = None,
    http_get_json: Optional[Callable[[str], Any]] = None,
) -> List[Dict[str, Any]]:
    """Collect active KOSPI/KOSDAQ stocks eligible for evening pre-caching."""
    from .screener import is_etf_or_spac

    fetcher = http_get_json or _default_http_get_json
    by_sym: Dict[str, Dict[str, Any]] = {}

    def _add(symbol: str, name: str, market: str, price: float, volume: int) -> None:
        code = (symbol or "").strip()
        if not (len(code) == 6 and code.isdigit()):
            return
        if price < min_price:
            return
        if max_price is not None and max_price > 0 and price > max_price:
            return
        if exclude_etf_spac and is_etf_or_spac(name, code):
            return
        prev = by_sym.get(code)
        if prev is None or volume > prev.get("volume", 0):
            by_sym[code] = {
                "symbol": code,
                "name": name or (prev["name"] if prev else code),
                "market": market or (prev["market"] if prev else "KRX"),
                "price": price,
                "volume": volume,
            }

    # 1) Optional KIS live volume rank (fast, authoritative)
    if kis_broker is not None and callable(getattr(kis_broker, "get_volume_rank", None)):
        if not getattr(kis_broker, "is_mock", False):
            try:
                for row in kis_broker.get_volume_rank("J") or []:
                    if not isinstance(row, dict):
                        continue
                    _add(
                        symbol=str(row.get("mksc_shrn_iscd") or row.get("stck_shrn_iscd") or ""),
                        name=str(row.get("hts_kor_isnm") or ""),
                        market="KRX",
                        price=_parse_num(row.get("stck_prpr")),
                        volume=int(_parse_num(row.get("acml_vol"))),
                    )
            except Exception as exc:
                _log.debug("Evening prep KIS volume rank skipped: %s", exc)

    # 2) Broad KOSPI/KOSDAQ active universe from Naver Finance (evening batch, no rush)
    page_size = 60
    for page in (1, 2):
        for market, template in _UNIVERSE_URLS:
            if len(by_sym) >= universe_size * 2:
                break
            url = template.format(page=page, size=page_size)
            try:
                payload = fetcher(url)
            except Exception as exc:
                _log.debug("Evening universe fetch failed (%s): %s", url, exc)
                continue
            rows = payload.get("stocks", []) if isinstance(payload, dict) else []
            if not isinstance(rows, list):
                continue
            for r in rows:
                if not isinstance(r, dict):
                    continue
                _add(
                    symbol=str(r.get("itemCode") or r.get("symbolCode") or ""),
                    name=str(r.get("stockName") or ""),
                    market=market,
                    price=_parse_num(r.get("closePrice") or r.get("currentPrice")),
                    volume=int(_parse_num(r.get("accumulatedTradingVolume") or r.get("quant"))),
                )

    ordered = sorted(by_sym.values(), key=lambda x: x["volume"], reverse=True)
    return ordered[: max(1, int(universe_size))]


def build_evening_cache(
    cache: DailyBarCache,
    data_provider: DataProvider,
    kis_broker: Optional[Any] = None,
    universe: Optional[Sequence[Dict[str, Any]]] = None,
    universe_size: int = 250,
    watchlist_size: int = 50,
    bars_limit: int = 80,
    min_price: float = 1_000.0,
    max_price: Optional[float] = None,
    max_rsi: Optional[float] = None,
    max_prev_day_return_pct: Optional[float] = None,
    max_disparity_5d_pct: Optional[float] = None,
    max_bb_upper_excess_pct: Optional[float] = None,
    exclude_etf_spac: bool = True,
    max_workers: int = 8,
    http_get_json: Optional[Callable[[str], Any]] = None,
    now_fn: Optional[Callable[[], datetime]] = None,
) -> Dict[str, Any]:
    """Fetch daily bars for the evening universe, rank technical watchlist, and save cache."""
    started = time.monotonic()
    items = (
        list(universe)
        if universe is not None
        else collect_krx_evening_universe(
            universe_size=universe_size,
            min_price=min_price,
            max_price=max_price,
            exclude_etf_spac=exclude_etf_spac,
            kis_broker=kis_broker,
            http_get_json=http_get_json,
        )
    )
    if not items:
        return {
            "prepared_date": None,
            "cached_count": 0,
            "watchlist_count": 0,
            "elapsed_seconds": round(time.monotonic() - started, 2),
            "top_watchlist": [],
        }

    def _fetch_and_analyze(meta: Dict[str, Any]) -> Optional[tuple[str, List[Bar], Dict[str, Any]]]:
        sym = str(meta["symbol"]).strip().upper()
        try:
            bars = data_provider.get_bars(sym, "1d", bars_limit)
        except Exception as exc:
            _log.debug("Evening daily bar fetch failed for %s: %s", sym, exc)
            return None
        if not bars or len(bars) < 5:
            return None
        report = analyze_bars(bars)
        last_close = float(bars[-1].close)
        if last_close < min_price:
            return None
        if max_price is not None and max_price > 0 and last_close > max_price:
            return None
        last_day_ret: Optional[float] = None
        if len(bars) >= 2 and float(bars[-2].close) > 0:
            last_day_ret = (last_close - float(bars[-2].close)) / float(bars[-2].close) * 100.0
        disp5_pct: Optional[float] = (
            ((last_close - report.sma5) / report.sma5 * 100.0)
            if (report.sma5 is not None and report.sma5 > 0)
            else None
        )
        bb_excess_pct: Optional[float] = (
            ((last_close - report.bb_upper) / report.bb_upper * 100.0)
            if (report.bb_upper is not None and report.bb_upper > 0)
            else None
        )
        overheated = bool(
            (max_rsi is not None and max_rsi > 0 and report.rsi_14 is not None and report.rsi_14 >= max_rsi)
            or (
                max_disparity_5d_pct is not None
                and max_disparity_5d_pct > 0
                and disp5_pct is not None
                and disp5_pct >= max_disparity_5d_pct
            )
            or (
                max_bb_upper_excess_pct is not None
                and max_bb_upper_excess_pct > 0
                and bb_excess_pct is not None
                and bb_excess_pct >= max_bb_upper_excess_pct
            )
            or (
                max_prev_day_return_pct is not None
                and max_prev_day_return_pct > 0
                and last_day_ret is not None
                and last_day_ret >= max_prev_day_return_pct
            )
        )
        wl_entry = {
            "symbol": sym,
            "name": str(meta.get("name") or sym),
            "market": str(meta.get("market") or "KRX"),
            "close": round(last_close, 2),
            "tech_score": round(report.score, 4),
            "passes_strict": report.passes_strict,
            "overheated": overheated,
            "last_day_return_pct": round(last_day_ret, 2) if last_day_ret is not None else None,
            "signals": list(report.signals),
            "rsi_14": round(report.rsi_14, 1) if report.rsi_14 is not None else None,
            "volume_ratio_20d": (
                round(report.volume_ratio_20d, 2)
                if report.volume_ratio_20d is not None
                else None
            ),
            "high_proximity_pct": (
                round(report.high_proximity_pct, 2)
                if report.high_proximity_pct is not None
                else None
            ),
        }
        return sym, bars, wl_entry

    workers = max(1, min(int(max_workers), len(items)))
    if workers == 1:
        results = [_fetch_and_analyze(m) for m in items]
    else:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            results = list(pool.map(_fetch_and_analyze, items))

    bars_by_sym: Dict[str, List[Bar]] = {}
    candidates: List[Dict[str, Any]] = []
    for res in results:
        if res is None:
            continue
        sym, bars, entry = res
        bars_by_sym[sym] = bars
        if entry["tech_score"] > 0 and not entry.get("overheated", False):
            candidates.append(entry)

    candidates.sort(
        key=lambda x: (
            bool(x["passes_strict"]),
            float(x["tech_score"]),
            float(x.get("high_proximity_pct") or 0.0),
            float(x.get("volume_ratio_20d") or 0.0),
        ),
        reverse=True,
    )
    selected_wl = candidates[: max(1, int(watchlist_size))]
    now_dt = now_fn() if now_fn is not None else None
    summary = cache.update(bars_by_sym, selected_wl, prepared_at=now_dt)
    summary["elapsed_seconds"] = round(time.monotonic() - started, 2)
    return summary
