"""Surging stock screener: high-volume + rising-return TOP 10 & 08:00->09:00 comparison.

Designed primarily for KRX (KOSPI / KOSDAQ) morning scans at 08:00 and 09:00 KST,
with a pluggable :class:`MarketScreener` interface and a deterministic
:class:`UniverseBarScreener` for offline / watchlist / unit-test usage.
"""
from __future__ import annotations

import json
import math
import os
import re
import urllib.request
from abc import ABC, abstractmethod
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, time as dtime, timezone
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence
from zoneinfo import ZoneInfo

from .data.base import DataProvider, is_korean_symbol
from .http_utils import default_user_agent, urlopen as _urlopen
from .logger import get_logger
from .models import Bar, ScanSnapshot, ScreenedStock
from .technical import analyze_bars

_log = get_logger()
_KST = ZoneInfo("Asia/Seoul")

_USER_AGENT = default_user_agent()

# Common Korean ETF / ETN / SPAC / REIT / preferred-stock markers to optionally filter out.
_ETF_SPAC_PREFIXES = (
    "KODEX", "TIGER", "KBSTAR", "ACE", "SOL", "HANARO", "ARIRANG",
    "KOSEF", "RISE", "PLUS", "TIMEFOLIO", "WOORI", "TREX", "SMART",
    "FOCUS", "HK ", "BNK ", "1Q ", "KIWOOM",
)
_ETF_SPAC_KEYWORDS = ("ETN", "스팩", "SPAC", "리츠", "REIT", "인버스", "레버리지")
_PREFERRED_RE = re.compile(r"(우|우B|우C|\d우B?)$")


def _parse_number(value: Any, default: float = 0.0) -> float:
    if value is None or value == "":
        return default
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip().replace(",", "").replace("%", "").replace("+", "")
    try:
        return float(text)
    except ValueError:
        return default


def is_etf_or_spac(name: str, symbol: str = "") -> bool:
    """Heuristic filter for Korean ETFs, ETNs, SPACs, REITs, and preferred shares."""
    upper = (name or "").strip().upper()
    if not upper:
        return False
    if any(upper.startswith(p) for p in _ETF_SPAC_PREFIXES):
        return True
    if any(k in upper for k in _ETF_SPAC_KEYWORDS):
        return True
    # Korean preferred stocks usually end with '5', '7', '9', 'K', 'L' in 6-digit code
    # or end with '우' / '우B' in stock name.
    if _PREFERRED_RE.search(name.strip()):
        return True
    if symbol and len(symbol) == 6 and symbol.isdigit() and symbol[-1] in {"5", "7", "9"}:
        return True
    return False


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


def score_candidates(
    candidates: Sequence[ScreenedStock],
    return_weight: float = 0.55,
    volume_weight: float = 0.45,
    early_breakout_mode: bool = False,
    early_min_pct: float = 2.5,
    early_max_pct: float = 8.5,
) -> List[ScreenedStock]:
    """Compute a normalized composite surge score (return + volume/liquidity).

    When ``early_breakout_mode=True``, prefers early-stage breakouts inside
    ``[early_min_pct, early_max_pct]`` (e.g. +2.5% ~ +8.5%) with strong volume
    instead of chasing already-overheated +12~15% spikes.
    Mutates ``score`` on each item (or copies) and returns them sorted best-first.
    """
    items = list(candidates)
    if not items:
        return []

    returns = [max(0.0, s.change_pct) for s in items]
    log_vols = [math.log10(max(s.volume, 1) + 1.0) for s in items]
    log_vals = [
        math.log10(max(s.trading_value or (s.price * s.volume), 1.0) + 1.0)
        for s in items
    ]

    min_r, max_r = min(returns), max(returns)
    min_v, max_v = min(log_vols), max(log_vols)
    min_tv, max_tv = min(log_vals), max(log_vals)

    def _norm(val: float, lo: float, hi: float) -> float:
        if hi <= lo:
            return 1.0 if val > 0 else 0.0
        return (val - lo) / (hi - lo)

    lo_sweet = max(0.5, float(early_min_pct))
    hi_sweet = max(lo_sweet + 0.5, float(early_max_pct))
    mid_sweet = (lo_sweet + hi_sweet) / 2.0

    def _early_return_score(r: float) -> float:
        if r <= 0:
            return 0.0
        if r < lo_sweet:
            return max(0.0, min(0.85, (r / lo_sweet) * 0.85))
        if r <= hi_sweet:
            # Peak 1.0 near middle of sweet spot, >=0.90 across entire early-breakout band
            half = max(0.5, (hi_sweet - lo_sweet) / 2.0)
            dist = abs(r - mid_sweet) / half
            return max(0.90, 1.0 - 0.10 * dist)
        # Smooth penalty for chasing overextended +10%~+15% movers
        return max(0.10, 0.90 - ((r - hi_sweet) / 8.0) * 0.80)

    eff_r_w = 0.45 if early_breakout_mode else return_weight
    eff_v_w = 0.55 if early_breakout_mode else volume_weight

    for s, r, lv, ltv in zip(items, returns, log_vols, log_vals):
        r_norm = _early_return_score(r) if early_breakout_mode else _norm(r, min_r, max_r)
        v_norm = 0.6 * _norm(lv, min_v, max_v) + 0.4 * _norm(ltv, min_tv, max_tv)
        s.score = round(eff_r_w * r_norm + eff_v_w * v_norm, 6)

    items.sort(key=lambda s: (s.score, s.volume, s.change_pct) if early_breakout_mode else (s.score, s.change_pct, s.volume), reverse=True)
    return items


class MarketScreener(ABC):
    """Abstract interface for screening TOP-N surging stocks."""

    @abstractmethod
    def scan(
        self,
        top_n: int = 10,
        label: str = "manual",
        min_volume: Optional[int] = None,
        min_return_pct: Optional[float] = None,
    ) -> ScanSnapshot:
        """Scan the market and return a :class:`ScanSnapshot` of TOP *top_n* stocks."""


class NaverMarketScreener(MarketScreener):
    """KRX (KOSPI + KOSDAQ) high-volume + rising-return screener via Naver Finance API.

    Queries both the rising-rate ranking (``/api/stocks/up/{market}``) and the
    high-volume ranking (``/api/stocks/quantTop/{market}``) across KOSPI and
    KOSDAQ, merges & deduplicates candidates, filters by minimum return and
    volume, and ranks by a composite surge score.
    """

    ENDPOINTS = (
        ("KOSPI", "https://m.stock.naver.com/api/stocks/up/KOSPI?page=1&pageSize={size}"),
        ("KOSDAQ", "https://m.stock.naver.com/api/stocks/up/KOSDAQ?page=1&pageSize={size}"),
        ("KOSPI", "https://m.stock.naver.com/api/stocks/quantTop/KOSPI?page=1&pageSize={size}"),
        ("KOSDAQ", "https://m.stock.naver.com/api/stocks/quantTop/KOSDAQ?page=1&pageSize={size}"),
    )

    def __init__(
        self,
        min_volume: int = 100_000,
        min_return_pct: float = 2.0,
        max_return_pct: Optional[float] = None,
        min_price: float = 1_000.0,
        max_price: Optional[float] = None,
        exclude_etf_spac: bool = True,
        page_size: int = 60,
        data_provider: Optional[DataProvider] = None,
        daily_cache: Optional[Any] = None,
        watchlist_bonus: float = 0.15,
        enable_technical_analysis: bool = True,
        require_technical_signal: bool = False,
        technical_weight: float = 0.40,
        tech_pool_size: int = 25,
        max_rsi: Optional[float] = None,
        max_prev_day_return_pct: Optional[float] = None,
        max_disparity_5d_pct: Optional[float] = None,
        max_bb_upper_excess_pct: Optional[float] = None,
        early_breakout_mode: bool = False,
        early_breakout_min_pct: float = 2.5,
        early_breakout_max_pct: float = 8.5,
        http_get_json: Optional[Callable[[str], Any]] = None,
        now_fn: Optional[Callable[[], datetime]] = None,
    ) -> None:
        self.min_volume = int(min_volume)
        self.min_return_pct = float(min_return_pct)
        self.max_return_pct = (
            float(max_return_pct) if (max_return_pct is not None and float(max_return_pct) > 0) else None
        )
        self.min_price = float(min_price)
        self.max_price = (
            float(max_price) if (max_price is not None and float(max_price) > 0) else None
        )
        self.exclude_etf_spac = bool(exclude_etf_spac)
        self.page_size = int(page_size)
        self.data_provider = data_provider
        self.daily_cache = daily_cache
        self.watchlist_bonus = max(0.0, float(watchlist_bonus))
        self.enable_technical_analysis = bool(enable_technical_analysis)
        self.require_technical_signal = bool(require_technical_signal)
        self.technical_weight = max(0.0, min(1.0, float(technical_weight)))
        self.tech_pool_size = max(1, int(tech_pool_size))
        self.max_rsi = float(max_rsi) if (max_rsi is not None and float(max_rsi) > 0) else None
        self.max_prev_day_return_pct = (
            float(max_prev_day_return_pct)
            if (max_prev_day_return_pct is not None and float(max_prev_day_return_pct) > 0)
            else None
        )
        self.max_disparity_5d_pct = (
            float(max_disparity_5d_pct)
            if (max_disparity_5d_pct is not None and float(max_disparity_5d_pct) > 0)
            else None
        )
        self.max_bb_upper_excess_pct = (
            float(max_bb_upper_excess_pct)
            if (max_bb_upper_excess_pct is not None and float(max_bb_upper_excess_pct) > 0)
            else None
        )
        self.early_breakout_mode = bool(early_breakout_mode)
        self.early_breakout_min_pct = float(early_breakout_min_pct)
        self.early_breakout_max_pct = float(early_breakout_max_pct)
        self._http_get_json = http_get_json or _default_http_get_json
        self._now_fn = now_fn or (lambda: datetime.now(_KST))

    def scan(
        self,
        top_n: int = 10,
        label: str = "manual",
        min_volume: Optional[int] = None,
        min_return_pct: Optional[float] = None,
    ) -> ScanSnapshot:
        vol_floor = self.min_volume if min_volume is None else int(min_volume)
        ret_floor = self.min_return_pct if min_return_pct is None else float(min_return_pct)
        now = self._now_fn()

        merged: Dict[str, ScreenedStock] = {}
        errors: List[str] = []

        for market, template in self.ENDPOINTS:
            url = template.format(size=self.page_size)
            try:
                payload = self._http_get_json(url)
            except Exception as exc:
                _log.warning("Naver screener fetch failed (%s): %s", url, exc)
                errors.append(str(exc))
                continue

            rows = self._extract_rows(payload)
            for row in rows:
                stock = self._parse_row(row, market=market, now=now, label=label)
                if stock is None:
                    continue
                if self.exclude_etf_spac and is_etf_or_spac(stock.name, stock.symbol):
                    continue
                if stock.price < self.min_price:
                    continue
                if self.max_price is not None and stock.price > self.max_price:
                    continue
                existing = merged.get(stock.symbol)
                if existing is None or stock.volume > existing.volume:
                    merged[stock.symbol] = stock

        if not merged and errors:
            raise RuntimeError(
                f"Failed to fetch Naver market ranking ({len(errors)} endpoints failed): {errors[0]}"
            )

        # Primary filter: rising return (bounded by optional max_return_pct cap) + high volume
        def _within_return_cap(s: ScreenedStock) -> bool:
            return self.max_return_pct is None or s.change_pct <= self.max_return_pct

        strict = [
            s
            for s in merged.values()
            if s.change_pct >= ret_floor and _within_return_cap(s) and s.volume >= vol_floor
        ]

        # At pre-market (before regular open), intraday volume may
        # still be building up. If strict filtering yields fewer than top_n,
        # gracefully supplement with positive-return candidates having >0 volume.
        if len(strict) < top_n:
            strict_symbols = {s.symbol for s in strict}
            relaxed = [
                s
                for s in merged.values()
                if s.symbol not in strict_symbols
                and s.change_pct > 0
                and _within_return_cap(s)
                and s.volume > 0
            ]
            strict_ranked = score_candidates(
                strict,
                early_breakout_mode=self.early_breakout_mode,
                early_min_pct=self.early_breakout_min_pct,
                early_max_pct=self.early_breakout_max_pct,
            )
            relaxed_ranked = score_candidates(
                relaxed,
                early_breakout_mode=self.early_breakout_mode,
                early_min_pct=self.early_breakout_min_pct,
                early_max_pct=self.early_breakout_max_pct,
            )
            combined = strict_ranked + relaxed_ranked
        else:
            combined = score_candidates(
                strict,
                early_breakout_mode=self.early_breakout_mode,
                early_min_pct=self.early_breakout_min_pct,
                early_max_pct=self.early_breakout_max_pct,
            )

        if self.enable_technical_analysis and (self.data_provider is not None or self.daily_cache is not None) and combined:
            pool_limit = max(int(top_n), self.tech_pool_size)
            combined = enrich_with_technical_analysis(
                combined[:pool_limit],
                data_provider=self.data_provider,
                daily_cache=self.daily_cache,
                watchlist_bonus=self.watchlist_bonus,
                today_date=now.astimezone(_KST).date(),
                technical_weight=self.technical_weight,
                require_technical_signal=self.require_technical_signal,
                max_rsi=self.max_rsi,
                max_prev_day_return_pct=self.max_prev_day_return_pct,
                max_disparity_5d_pct=self.max_disparity_5d_pct,
                max_bb_upper_excess_pct=self.max_bb_upper_excess_pct,
            )

        return ScanSnapshot(
            label=label,
            scanned_at=now,
            stocks=combined[: max(1, int(top_n))],
            source="naver+chart" if (self.enable_technical_analysis and (self.data_provider is not None or self.daily_cache is not None)) else "naver",
        )

    @staticmethod
    def _extract_rows(payload: Any) -> List[Dict[str, Any]]:
        if isinstance(payload, list):
            return [r for r in payload if isinstance(r, dict)]
        if isinstance(payload, dict):
            for key in ("stocks", "datas", "items", "list", "result", "data"):
                val = payload.get(key)
                if isinstance(val, list):
                    return [r for r in val if isinstance(r, dict)]
        return []

    @staticmethod
    def _parse_row(
        row: Dict[str, Any], market: str, now: datetime, label: str
    ) -> Optional[ScreenedStock]:
        symbol = str(
            row.get("itemCode")
            or row.get("reutersCode")
            or row.get("symbolCode")
            or row.get("code")
            or ""
        ).strip()
        if not symbol or not is_korean_symbol(symbol):
            return None

        name = str(
            row.get("stockName")
            or row.get("itemName")
            or row.get("name")
            or symbol
        ).strip()
        price = _parse_number(
            row.get("closePrice")
            or row.get("nowPrice")
            or row.get("currentPrice")
            or row.get("tradePrice")
        )
        if price <= 0:
            return None

        change_pct = _parse_number(
            row.get("fluctuationsRatio")
            or row.get("changeRate")
            or row.get("rate")
        )
        # Respect Naver compareToPreviousPrice sign code if fluctuationsRatio lacks sign
        cmp_obj = row.get("compareToPreviousPrice")
        if isinstance(cmp_obj, dict):
            code = str(cmp_obj.get("code", ""))
            # Naver codes: 1=상한, 2=상승, 3=보합, 4=하한, 5=하락
            if code in {"4", "5"} and change_pct > 0:
                change_pct = -change_pct

        volume = int(
            _parse_number(
                row.get("accumulatedTradingVolume")
                or row.get("quant")
                or row.get("volume")
            )
        )
        trading_value = _parse_number(
            row.get("accumulatedTradingValue")
            or row.get("tradingValue")
            or row.get("amount")
        )
        # Naver sometimes reports trading value in millions (백만원); if it looks
        # way smaller than price*volume, compute directly.
        est_value = price * volume
        if trading_value <= 0 or (est_value > 0 and trading_value < est_value * 0.01):
            trading_value = est_value

        prev_close = price / (1.0 + change_pct / 100.0) if (1.0 + change_pct / 100.0) > 0 else price

        return ScreenedStock(
            symbol=symbol,
            name=name,
            market=market,
            price=price,
            change_pct=change_pct,
            volume=volume,
            trading_value=trading_value,
            prev_close=round(prev_close, 2),
            scanned_at=now,
            scan_label=label,
        )


def detect_krx_session(now: Optional[datetime] = None) -> str:
    """Classify the current KST time into Korean equity trading sessions.

    Returns one of:
      * ``"PRE_MARKET_NXT"`` (08:00~08:29 KST — Nextrade pre-market)
      * ``"PRE_MARKET_NXT_AND_AUCTION"`` (08:30~08:59 KST — NXT + KRX pre-open auction)
      * ``"REGULAR_KRX"`` (09:00~15:29 KST — KRX regular session)
      * ``"AFTER_MARKET_NXT"`` (15:30~19:59 KST — Nextrade after-market)
      * ``"CLOSED"`` (weekends / overnight)
    """
    dt = now.astimezone(_KST) if now is not None else datetime.now(_KST)
    if dt.weekday() >= 5:
        return "CLOSED"
    t = dt.time()
    if dtime(8, 0) <= t < dtime(8, 30):
        return "PRE_MARKET_NXT"
    if dtime(8, 30) <= t < dtime(9, 0):
        return "PRE_MARKET_NXT_AND_AUCTION"
    if dtime(9, 0) <= t < dtime(15, 30):
        return "REGULAR_KRX"
    if dtime(15, 30) <= t < dtime(20, 0):
        return "AFTER_MARKET_NXT"
    return "CLOSED"


class KISMarketScreener(MarketScreener):
    """Session-aware real-time screener backed by KIS OpenAPI ranking TRs.

    Automatically switches data sources by KST session so 08:00 pre-market scans
    fetch live Nextrade (``NX``) / expected-match prices rather than yesterday's
    KRX close, and 09:00~15:30 scans fetch live KRX (``J``) rankings.
    Falls back cleanly to :class:`NaverMarketScreener` if KIS calls fail.
    """

    def __init__(
        self,
        kis_broker: Any,
        fallback: Optional[MarketScreener] = None,
        min_volume: int = 100_000,
        min_return_pct: float = 2.0,
        max_return_pct: Optional[float] = None,
        min_price: float = 1_000.0,
        max_price: Optional[float] = None,
        exclude_etf_spac: bool = True,
        data_provider: Optional[DataProvider] = None,
        daily_cache: Optional[Any] = None,
        watchlist_bonus: float = 0.15,
        enable_technical_analysis: bool = True,
        require_technical_signal: bool = False,
        technical_weight: float = 0.40,
        tech_pool_size: int = 25,
        max_rsi: Optional[float] = None,
        max_prev_day_return_pct: Optional[float] = None,
        max_disparity_5d_pct: Optional[float] = None,
        max_bb_upper_excess_pct: Optional[float] = None,
        early_breakout_mode: bool = False,
        early_breakout_min_pct: float = 2.5,
        early_breakout_max_pct: float = 8.5,
        now_fn: Optional[Callable[[], datetime]] = None,
    ) -> None:
        self._kis = kis_broker
        self._fallback = fallback
        self.min_volume = int(min_volume)
        self.min_return_pct = float(min_return_pct)
        self.max_return_pct = (
            float(max_return_pct) if (max_return_pct is not None and float(max_return_pct) > 0) else None
        )
        self.min_price = float(min_price)
        self.max_price = (
            float(max_price) if (max_price is not None and float(max_price) > 0) else None
        )
        self.exclude_etf_spac = bool(exclude_etf_spac)
        self.data_provider = data_provider
        self.daily_cache = daily_cache
        self.watchlist_bonus = max(0.0, float(watchlist_bonus))
        self.enable_technical_analysis = bool(enable_technical_analysis)
        self.require_technical_signal = bool(require_technical_signal)
        self.technical_weight = max(0.0, min(1.0, float(technical_weight)))
        self.tech_pool_size = max(1, int(tech_pool_size))
        self.max_rsi = float(max_rsi) if (max_rsi is not None and float(max_rsi) > 0) else None
        self.max_prev_day_return_pct = (
            float(max_prev_day_return_pct)
            if (max_prev_day_return_pct is not None and float(max_prev_day_return_pct) > 0)
            else None
        )
        self.max_disparity_5d_pct = (
            float(max_disparity_5d_pct)
            if (max_disparity_5d_pct is not None and float(max_disparity_5d_pct) > 0)
            else None
        )
        self.max_bb_upper_excess_pct = (
            float(max_bb_upper_excess_pct)
            if (max_bb_upper_excess_pct is not None and float(max_bb_upper_excess_pct) > 0)
            else None
        )
        self.early_breakout_mode = bool(early_breakout_mode)
        self.early_breakout_min_pct = float(early_breakout_min_pct)
        self.early_breakout_max_pct = float(early_breakout_max_pct)
        self._now_fn = now_fn or (lambda: datetime.now(_KST))

    def scan(
        self,
        top_n: int = 10,
        label: str = "manual",
        min_volume: Optional[int] = None,
        min_return_pct: Optional[float] = None,
    ) -> ScanSnapshot:
        vol_floor = self.min_volume if min_volume is None else int(min_volume)
        ret_floor = self.min_return_pct if min_return_pct is None else float(min_return_pct)
        now = self._now_fn()
        session = detect_krx_session(now)
        is_open_fn = getattr(self._kis, "is_market_open_day", None)
        if session != "CLOSED" and callable(is_open_fn):
            try:
                if is_open_fn(now.strftime("%Y%m%d")) is False:
                    session = "CLOSED"
            except Exception:
                pass

        merged: Dict[str, ScreenedStock] = {}

        def _ingest(rows: Sequence[Dict[str, Any]], market_tag: str) -> None:
            for row in rows:
                stock = self._parse_kis_row(row, market=market_tag, now=now, label=label)
                if stock is None:
                    continue
                if self.exclude_etf_spac and is_etf_or_spac(stock.name, stock.symbol):
                    continue
                if stock.price < self.min_price:
                    continue
                if self.max_price is not None and stock.price > self.max_price:
                    continue
                existing = merged.get(stock.symbol)
                if existing is None or stock.volume > existing.volume or (
                    existing.volume == 0 and stock.change_pct > existing.change_pct
                ):
                    merged[stock.symbol] = stock

        def _safe_fetch(fn_name: str, *args: Any) -> List[Dict[str, Any]]:
            fn = getattr(self._kis, fn_name, None)
            if not callable(fn):
                return []
            try:
                rows = fn(*args)
                return list(rows) if isinstance(rows, list) else []
            except Exception as exc:
                _log.warning("KIS screener %s%s failed: %s", fn_name, args, exc)
                return []

        if session == "PRE_MARKET_NXT":
            _ingest(_safe_fetch("get_fluctuation_rank", "NX"), "NXT")
            _ingest(_safe_fetch("get_volume_rank", "NX"), "NXT")
        elif session == "PRE_MARKET_NXT_AND_AUCTION":
            _ingest(_safe_fetch("get_fluctuation_rank", "NX"), "NXT")
            _ingest(_safe_fetch("get_volume_rank", "NX"), "NXT")
            _ingest(_safe_fetch("get_expected_match_rank"), "KRX_EXP")
        elif session == "AFTER_MARKET_NXT":
            _ingest(_safe_fetch("get_fluctuation_rank", "NX"), "NXT")
            _ingest(_safe_fetch("get_volume_rank", "NX"), "NXT")
        else:
            # REGULAR_KRX (09:00~15:29) or CLOSED
            _ingest(_safe_fetch("get_fluctuation_rank", "J"), "KRX")
            _ingest(_safe_fetch("get_volume_rank", "J"), "KRX")

        if not merged:
            if self._fallback is not None:
                _log.info("KIS screener returned 0 candidates (%s); falling back to Naver", session)
                return self._fallback.scan(
                    top_n=top_n,
                    label=label,
                    min_volume=min_volume,
                    min_return_pct=min_return_pct,
                )
            return ScanSnapshot(
                label=label,
                scanned_at=now,
                stocks=[],
                source=f"kis:{session}",
            )

        # In pre/after-market sessions, volume is naturally lighter than full-day KRX volume
        eff_vol_floor = (
            min(vol_floor, 1_000)
            if session in ("PRE_MARKET_NXT", "PRE_MARKET_NXT_AND_AUCTION", "AFTER_MARKET_NXT")
            else vol_floor
        )
        def _within_return_cap(s: ScreenedStock) -> bool:
            return self.max_return_pct is None or s.change_pct <= self.max_return_pct

        strict = [
            s
            for s in merged.values()
            if s.change_pct >= ret_floor and _within_return_cap(s) and s.volume >= eff_vol_floor
        ]
        if len(strict) < top_n:
            strict_syms = {s.symbol for s in strict}
            relaxed = [
                s
                for s in merged.values()
                if s.symbol not in strict_syms and s.change_pct > 0 and _within_return_cap(s)
            ]
            combined = score_candidates(
                strict,
                early_breakout_mode=self.early_breakout_mode,
                early_min_pct=self.early_breakout_min_pct,
                early_max_pct=self.early_breakout_max_pct,
            ) + score_candidates(
                relaxed,
                early_breakout_mode=self.early_breakout_mode,
                early_min_pct=self.early_breakout_min_pct,
                early_max_pct=self.early_breakout_max_pct,
            )
        else:
            combined = score_candidates(
                strict,
                early_breakout_mode=self.early_breakout_mode,
                early_min_pct=self.early_breakout_min_pct,
                early_max_pct=self.early_breakout_max_pct,
            )

        if self.enable_technical_analysis and (self.data_provider is not None or self.daily_cache is not None) and combined:
            pool_limit = max(int(top_n), self.tech_pool_size)
            combined = enrich_with_technical_analysis(
                combined[:pool_limit],
                data_provider=self.data_provider,
                daily_cache=self.daily_cache,
                watchlist_bonus=self.watchlist_bonus,
                today_date=now.astimezone(_KST).date(),
                technical_weight=self.technical_weight,
                require_technical_signal=self.require_technical_signal,
                max_rsi=self.max_rsi,
                max_prev_day_return_pct=self.max_prev_day_return_pct,
                max_disparity_5d_pct=self.max_disparity_5d_pct,
                max_bb_upper_excess_pct=self.max_bb_upper_excess_pct,
            )

        src = f"kis:{session}+chart" if (self.enable_technical_analysis and (self.data_provider is not None or self.daily_cache is not None)) else f"kis:{session}"
        return ScanSnapshot(
            label=label,
            scanned_at=now,
            stocks=combined[: max(1, int(top_n))],
            source=src,
        )

    @staticmethod
    def _parse_kis_row(
        row: Dict[str, Any], market: str, now: datetime, label: str
    ) -> Optional[ScreenedStock]:
        symbol = str(
            row.get("stck_shrn_iscd")
            or row.get("mksc_shrn_iscd")
            or row.get("pdno")
            or ""
        ).strip()
        if not symbol or not is_korean_symbol(symbol):
            return None

        name = str(row.get("hts_kor_isnm") or row.get("prdt_name") or symbol).strip()
        price = _parse_number(row.get("stck_prpr") or row.get("antc_cnpr"))
        if price <= 0:
            return None

        change_pct = _parse_number(row.get("prdy_ctrt") or row.get("antc_cntg_prdy_ctrt"))
        sign = str(row.get("prdy_vrss_sign") or "").strip()
        if sign in ("4", "5") and change_pct > 0:
            change_pct = -change_pct

        volume = int(
            _parse_number(
                row.get("acml_vol")
                or row.get("antc_vol")
                or row.get("cntg_vol")
            )
        )
        trading_value = _parse_number(row.get("acml_tr_pbmn"))
        if trading_value <= 0:
            trading_value = price * volume

        prev_close = _parse_number(row.get("stck_sdpr"))
        if prev_close <= 0:
            prev_close = (
                price / (1.0 + change_pct / 100.0)
                if (1.0 + change_pct / 100.0) > 0
                else price
            )

        return ScreenedStock(
            symbol=symbol,
            name=name,
            market=market,
            price=price,
            change_pct=change_pct,
            volume=volume,
            trading_value=trading_value,
            prev_close=round(prev_close, 2),
            scanned_at=now,
            scan_label=label,
        )


class UniverseBarScreener(MarketScreener):
    """Screens a fixed universe of symbols using any :class:`DataProvider`."""

    def __init__(
        self,
        symbols: Sequence[str],
        data_provider: DataProvider,
        symbol_names: Optional[Dict[str, str]] = None,
        min_volume: int = 1,
        min_return_pct: float = 0.0,
        interval: str = "1d",
        now_fn: Optional[Callable[[], datetime]] = None,
    ) -> None:
        self.symbols = [s.strip() for s in symbols if s.strip()]
        self.data_provider = data_provider
        self.symbol_names = symbol_names or {}
        self.min_volume = int(min_volume)
        self.min_return_pct = float(min_return_pct)
        self.interval = interval
        self._now_fn = now_fn or (lambda: datetime.now(_KST))

    def scan(
        self,
        top_n: int = 10,
        label: str = "manual",
        min_volume: Optional[int] = None,
        min_return_pct: Optional[float] = None,
    ) -> ScanSnapshot:
        vol_floor = self.min_volume if min_volume is None else int(min_volume)
        ret_floor = self.min_return_pct if min_return_pct is None else float(min_return_pct)
        now = self._now_fn()

        candidates: List[ScreenedStock] = []
        for sym in self.symbols:
            try:
                bars = self.data_provider.get_bars(sym, self.interval, 5)
            except Exception as exc:
                _log.warning("UniverseBarScreener data error for %s: %s", sym, exc)
                continue
            if not bars:
                continue
            latest = bars[-1]
            prev_close = bars[-2].close if len(bars) >= 2 else latest.open
            if prev_close <= 0:
                continue
            change_pct = ((latest.close - prev_close) / prev_close) * 100.0
            volume = int(latest.volume)
            if change_pct < ret_floor or volume < vol_floor:
                continue
            candidates.append(
                ScreenedStock(
                    symbol=sym,
                    name=self.symbol_names.get(sym, sym),
                    market="KR" if is_korean_symbol(sym) else "US",
                    price=latest.close,
                    change_pct=change_pct,
                    volume=volume,
                    trading_value=latest.close * volume,
                    prev_close=prev_close,
                    scanned_at=now,
                    scan_label=label,
                )
            )

        ranked = score_candidates(candidates)
        return ScanSnapshot(
            label=label,
            scanned_at=now,
            stocks=ranked[: max(1, int(top_n))],
            source="universe",
        )


def compare_scans(
    scan_first: Optional[ScanSnapshot],
    scan_second: Optional[ScanSnapshot],
    max_picks: Optional[int] = 3,
    require_both_scans: bool = False,
    min_momentum_delta: float = 0.0,
) -> List[ScreenedStock]:
    """Compare 08:00 (1st) and 09:00 (2nd) TOP-10 scans to pick surging momentum leaders.

    Ranking priority:
      1. Stocks appearing in BOTH 08:00 and 09:00 scans whose return is rising
         (``change_pct(09:00) - change_pct(08:00) >= min_momentum_delta``) and
         trading volume is strong/accelerating.
      2. Stocks appearing in BOTH scans (even if delta slightly below threshold).
      3. (Unless ``require_both_scans=True``) Top remaining 09:00 surging stocks
         by composite score.
    """
    if scan_second is None and scan_first is None:
        return []
    if scan_second is None:
        picks = list(scan_first.stocks) if scan_first else []
        return picks[:max_picks] if max_picks is not None else picks

    first_by_sym: Dict[str, ScreenedStock] = (
        {s.symbol: s for s in scan_first.stocks} if scan_first else {}
    )

    accelerating: List[ScreenedStock] = []
    dual_other: List[ScreenedStock] = []
    second_only: List[ScreenedStock] = []

    for s2 in scan_second.stocks:
        enriched = ScreenedStock(
            symbol=s2.symbol,
            name=s2.name,
            market=s2.market,
            price=s2.price,
            change_pct=s2.change_pct,
            volume=s2.volume,
            trading_value=s2.trading_value,
            prev_close=s2.prev_close,
            score=s2.score,
            scanned_at=s2.scanned_at,
            scan_label=s2.scan_label,
            tech_score=s2.tech_score,
            tech_signals=list(s2.tech_signals),
            technical=dict(s2.technical) if isinstance(s2.technical, dict) else None,
        )
        s1 = first_by_sym.get(s2.symbol)
        if s1 is not None:
            delta = s2.change_pct - s1.change_pct
            vol_ratio = (s2.volume / s1.volume) if s1.volume > 0 else float(s2.volume > 0)
            enriched.momentum_delta_pct = delta
            enriched.volume_growth_ratio = vol_ratio
            enriched.matched_both_scans = True
            # Boost composite score for confirmed accelerating momentum
            accel_bonus = max(0.0, min(delta / 10.0, 0.5)) + max(0.0, min((vol_ratio - 1.0) * 0.1, 0.3))
            enriched.score = round(s2.score + 0.5 + accel_bonus, 6)
            if delta >= min_momentum_delta:
                accelerating.append(enriched)
            else:
                dual_other.append(enriched)
        else:
            second_only.append(enriched)

    accelerating.sort(
        key=lambda s: (s.score, s.momentum_delta_pct or 0.0, s.volume), reverse=True
    )
    dual_other.sort(key=lambda s: (s.score, s.change_pct, s.volume), reverse=True)
    second_only.sort(key=lambda s: (s.score, s.change_pct, s.volume), reverse=True)

    ordered = accelerating + dual_other
    if not require_both_scans:
        ordered = ordered + second_only

    return ordered[:max_picks] if max_picks is not None else ordered


class ScanHistoryStore:
    """In-memory + optional JSON-file storage for daily 08:00 / 09:00 scan snapshots."""

    def __init__(self, store_path: str = "") -> None:
        raw_path = (store_path or "").strip()
        self._store_path = os.path.expanduser(raw_path) if raw_path else ""
        # key: (date_str YYYY-MM-DD, label) -> ScanSnapshot
        self._snapshots: Dict[tuple[str, str], ScanSnapshot] = {}
        if self._store_path and os.path.exists(self._store_path):
            self._load()

    def save(self, snapshot: ScanSnapshot, date_str: Optional[str] = None) -> None:
        day = date_str or snapshot.scanned_at.strftime("%Y-%m-%d")
        self._snapshots[(day, snapshot.label)] = snapshot
        if self._store_path:
            self._persist()

    def get(self, label: str, date_str: str) -> Optional[ScanSnapshot]:
        return self._snapshots.get((date_str, label))

    def get_for_date(self, date_str: str) -> Dict[str, ScanSnapshot]:
        return {
            lbl: snap
            for (d, lbl), snap in self._snapshots.items()
            if d == date_str
        }

    def latest(self) -> Optional[ScanSnapshot]:
        if not self._snapshots:
            return None
        return max(self._snapshots.values(), key=lambda s: s.scanned_at)

    def symbol_names(self) -> Dict[str, str]:
        names: Dict[str, str] = {}
        for snap in self._snapshots.values():
            for st in snap.stocks:
                if st.name:
                    names[st.symbol] = st.name
        return names

    def _persist(self) -> None:
        try:
            parent = os.path.dirname(self._store_path)
            if parent:
                os.makedirs(parent, exist_ok=True)
            payload = {
                f"{day}|{label}": snap.to_dict()
                for (day, label), snap in self._snapshots.items()
            }
            with open(self._store_path, "w", encoding="utf-8") as f:
                json.dump(payload, f, ensure_ascii=False, indent=2)
        except Exception as exc:
            _log.warning("Failed to persist scan history to %s: %s", self._store_path, exc)

    def _load(self) -> None:
        try:
            with open(self._store_path, "r", encoding="utf-8") as f:
                raw = json.load(f)
            if not isinstance(raw, dict):
                return
            for key, item in raw.items():
                if "|" not in key or not isinstance(item, dict):
                    continue
                day, label = key.split("|", 1)
                scanned_at = datetime.fromisoformat(item["scanned_at"])
                stocks = [
                    ScreenedStock(
                        symbol=s["symbol"],
                        name=s["name"],
                        market=s["market"],
                        price=float(s["price"]),
                        change_pct=float(s["change_pct"]),
                        volume=int(s["volume"]),
                        trading_value=float(s.get("trading_value", 0.0)),
                        prev_close=float(s.get("prev_close", 0.0)),
                        score=float(s.get("score", 0.0)),
                        scanned_at=datetime.fromisoformat(s["scanned_at"]),
                        scan_label=s.get("scan_label", label),
                        momentum_delta_pct=s.get("momentum_delta_pct"),
                        volume_growth_ratio=s.get("volume_growth_ratio"),
                        matched_both_scans=bool(s.get("matched_both_scans", False)),
                        tech_score=float(s.get("tech_score", 0.0)),
                        tech_signals=list(s.get("tech_signals", []) or []),
                        technical=s.get("technical"),
                    )
                    for s in item.get("stocks", [])
                ]
                self._snapshots[(day, label)] = ScanSnapshot(
                    label=label,
                    scanned_at=scanned_at,
                    stocks=stocks,
                    source=item.get("source", "naver"),
                )
        except Exception as exc:
            _log.warning("Failed to load scan history from %s: %s", self._store_path, exc)


def enrich_with_technical_analysis(
    candidates: Sequence[ScreenedStock],
    data_provider: Optional[DataProvider] = None,
    technical_weight: float = 0.40,
    require_technical_signal: bool = False,
    bars_limit: int = 80,
    max_workers: int = 6,
    daily_cache: Optional[Any] = None,
    watchlist_bonus: float = 0.15,
    sector_bonus: float = 0.0,
    today_date: Optional[date] = None,
    max_rsi: Optional[float] = None,
    max_prev_day_return_pct: Optional[float] = None,
    max_disparity_5d_pct: Optional[float] = None,
    max_bb_upper_excess_pct: Optional[float] = None,
) -> List[ScreenedStock]:
    """Enrich *candidates* with daily chart analysis (정배열, 신고가, 거래량 급증, RSI, MACD).

    Checks *daily_cache* (evening pre-cached 80d bars) first for sub-millisecond
    evaluation without live HTTP calls; falls back to *data_provider* on cache
    miss. Stocks in the evening pre-screened watchlist receive *watchlist_bonus*,
    and stocks belonging to a leading sector receive *sector_bonus* while
    preserving any ``sector_*`` metadata attached to ``stock.technical``.
    When *max_rsi*, *max_disparity_5d_pct*, *max_bb_upper_excess_pct*, or
    *max_prev_day_return_pct* is set, overbought stocks are hard-excluded before ranking.
    """
    items = list(candidates)
    if not items:
        return []

    w_tech = max(0.0, min(1.0, float(technical_weight)))
    w_base = 1.0 - w_tech
    bonus = max(0.0, float(watchlist_bonus))
    sec_bonus = max(0.0, float(sector_bonus))
    ref_today = today_date or datetime.now(_KST).date()
    rsi_cap = float(max_rsi) if (max_rsi is not None and float(max_rsi) > 0) else None
    prev_ret_cap = (
        float(max_prev_day_return_pct)
        if (max_prev_day_return_pct is not None and float(max_prev_day_return_pct) > 0)
        else None
    )
    disp5_cap = (
        float(max_disparity_5d_pct)
        if (max_disparity_5d_pct is not None and float(max_disparity_5d_pct) > 0)
        else None
    )
    bb_excess_cap = (
        float(max_bb_upper_excess_pct)
        if (max_bb_upper_excess_pct is not None and float(max_bb_upper_excess_pct) > 0)
        else None
    )

    def _apply_sector_bonus(stock: ScreenedStock, sector_meta: Dict[str, Any], base_score: float) -> float:
        if not sector_meta or not sector_meta.get("sector_name"):
            return base_score
        sec_name = str(sector_meta["sector_name"])
        sec_chg = float(sector_meta.get("sector_change_pct") or 0.0)
        sec_rank = int(sector_meta.get("sector_rank") or 0)
        leader_chg = float(sector_meta.get("sector_leader_change_pct") or 0.0)
        badge = f"🔥{sec_name}({sec_chg:+.1f}%)"
        if badge not in stock.tech_signals:
            stock.tech_signals.insert(0, badge)
        if sec_bonus > 0:
            base_score += sec_bonus
            # Extra boost for early-breakout 2nd~5th followers behind a strong leader
            if leader_chg >= 7.0 and 2 <= sec_rank <= 5 and 1.5 <= stock.change_pct <= 6.0:
                base_score += 0.08
                if "⚡주도섹터후속" not in stock.tech_signals:
                    stock.tech_signals.insert(1, "⚡주도섹터후속")
        return base_score

    def _evaluate(stock: ScreenedStock) -> tuple[ScreenedStock, bool, bool]:
        prev_sector_meta = (
            {k: v for k, v in stock.technical.items() if str(k).startswith("sector_")}
            if isinstance(stock.technical, dict)
            else {}
        )
        bars: Optional[List[Bar]] = None
        used_cache = False
        if daily_cache is not None and callable(getattr(daily_cache, "get_bars", None)):
            try:
                cached = daily_cache.get_bars(stock.symbol)
                if cached:
                    bars = list(cached)
                    used_cache = True
            except Exception as exc:
                _log.debug("Daily cache lookup failed for %s: %s", stock.symbol, exc)

        if not bars and data_provider is not None:
            try:
                bars = data_provider.get_bars(stock.symbol, "1d", bars_limit)
            except Exception as exc:
                _log.debug("Technical bars fetch failed for %s: %s", stock.symbol, exc)
                stock.score = round(_apply_sector_bonus(stock, prev_sector_meta, stock.score), 6)
                return stock, False, False
        if not bars:
            stock.score = round(_apply_sector_bonus(stock, prev_sector_meta, stock.score), 6)
            return stock, False, False

        # If cached bars end on a prior date (yesterday evening), append a live
        # intraday candle for today so today's breakout does not overwrite yesterday's close.
        if used_cache and bars[-1].timestamp.date() < ref_today and stock.price > 0:
            bars = list(bars) + [
                Bar(
                    symbol=stock.symbol,
                    timestamp=datetime(
                        ref_today.year, ref_today.month, ref_today.day, tzinfo=timezone.utc
                    ),
                    open=float(stock.price),
                    high=float(stock.price),
                    low=float(stock.price),
                    close=float(stock.price),
                    volume=float(stock.volume),
                )
            ]

        # Compute yesterday's completed daily return % to guard against chasing back-to-back surges
        prev_day_ret: Optional[float] = None
        if bars[-1].timestamp.date() == ref_today:
            if len(bars) >= 3 and float(bars[-3].close) > 0:
                prev_day_ret = (
                    (float(bars[-2].close) - float(bars[-3].close)) / float(bars[-3].close) * 100.0
                )
        elif len(bars) >= 2 and float(bars[-2].close) > 0:
            prev_day_ret = (
                (float(bars[-1].close) - float(bars[-2].close)) / float(bars[-2].close) * 100.0
            )

        report = analyze_bars(
            bars,
            current_price=stock.price,
            current_volume=stock.volume,
        )
        stock.tech_score = report.score
        stock.tech_signals = list(report.signals)
        merged_tech = report.to_dict()
        if prev_sector_meta:
            merged_tech.update(prev_sector_meta)
        stock.technical = merged_tech
        cur_p = float(stock.price) if stock.price > 0 else float(bars[-1].close)
        disp5_pct: Optional[float] = (
            ((cur_p - report.sma5) / report.sma5 * 100.0)
            if (report.sma5 is not None and report.sma5 > 0 and cur_p > 0)
            else None
        )
        bb_excess_pct: Optional[float] = (
            ((cur_p - report.bb_upper) / report.bb_upper * 100.0)
            if (report.bb_upper is not None and report.bb_upper > 0 and cur_p > 0)
            else None
        )
        if isinstance(stock.technical, dict):
            if prev_day_ret is not None:
                stock.technical["prev_day_return_pct"] = round(prev_day_ret, 2)
            if disp5_pct is not None:
                stock.technical["disparity_5d_pct"] = round(disp5_pct, 2)
            if bb_excess_pct is not None:
                stock.technical["bb_upper_excess_pct"] = round(bb_excess_pct, 2)

        # Hard-exclude overbought stocks (high RSI, extreme 5d disparity, or extreme BB upper excess)
        overheated = False
        if rsi_cap is not None and report.rsi_14 is not None and report.rsi_14 >= rsi_cap:
            overheated = True
            _log.info(
                "Excluded overbought stock %s (%s): RSI=%.1f >= %.1f",
                stock.symbol, stock.name, report.rsi_14, rsi_cap,
            )
        elif disp5_cap is not None and disp5_pct is not None and disp5_pct >= disp5_cap:
            overheated = True
            _log.info(
                "Excluded overbought stock %s (%s): 5d disparity=%+.1f%% >= %.1f%%",
                stock.symbol, stock.name, disp5_pct, disp5_cap,
            )
        elif bb_excess_cap is not None and bb_excess_pct is not None and bb_excess_pct >= bb_excess_cap:
            overheated = True
            _log.info(
                "Excluded overbought stock %s (%s): BB upper excess=%+.1f%% >= %.1f%%",
                stock.symbol, stock.name, bb_excess_pct, bb_excess_cap,
            )
        elif prev_ret_cap is not None and prev_day_ret is not None and prev_day_ret >= prev_ret_cap:
            overheated = True
            _log.info(
                "Excluded prior-day surge stock %s (%s): prev_day=%+.2f%% >= %.1f%%",
                stock.symbol, stock.name, prev_day_ret, prev_ret_cap,
            )
        if overheated:
            return stock, False, True

        blended = w_base * stock.score + w_tech * report.score

        in_watchlist = bool(
            daily_cache is not None
            and callable(getattr(daily_cache, "is_watchlist", None))
            and daily_cache.is_watchlist(stock.symbol)
        )
        if in_watchlist and bonus > 0:
            blended += bonus
            stock.tech_signals.insert(0, "★사전후보")
            if isinstance(stock.technical, dict):
                stock.technical["in_evening_watchlist"] = True

        blended = _apply_sector_bonus(stock, prev_sector_meta, blended)

        stock.score = round(blended, 6)
        return stock, (report.passes_strict or in_watchlist), False

    workers = max(1, min(int(max_workers), len(items)))
    if workers == 1:
        evaluated = [_evaluate(s) for s in items]
    else:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            evaluated = list(pool.map(_evaluate, items))

    if require_technical_signal:
        kept = [s for s, ok, overheated in evaluated if ok and not overheated]
    else:
        kept = [s for s, _, overheated in evaluated if not overheated]

    kept.sort(key=lambda s: (s.score, s.tech_score, s.change_pct, s.volume), reverse=True)
    return kept


def format_screener_table(
    stocks: Iterable[ScreenedStock],
    title: str = "급등주 TOP 10 (거래량 + 수익률 + 차트 분석)",
) -> str:
    """Format screened stocks into a readable Korean CLI table."""
    items = list(stocks)
    lines = [
        "=" * 112,
        f"  {title}",
        "-" * 112,
    ]
    if not items:
        lines.append("  조건을 충족하는 급등 종목이 없습니다.")
    else:
        lines.append(
            f"  {'순위':>4} {'종목코드':<8} {'종목명':<13} {'시장':<7} "
            f"{'현재가':>10} {'수익률':>8} {'거래량':>12} {'점수':>6} {'차트 신호':<28}"
        )
        lines.append("  " + "-" * 108)
        for idx, s in enumerate(items, start=1):
            tags: List[str] = []
            if s.matched_both_scans and s.momentum_delta_pct is not None:
                tags.append(f"8→9 {s.momentum_delta_pct:+.1f}%p")
            if s.tech_signals:
                tags.extend(s.tech_signals[:3])
            sig_text = ", ".join(tags) if tags else "-"
            lines.append(
                f"  {idx:>4d} {s.symbol:<8} {s.name[:11]:<13} {s.market:<7} "
                f"{s.price:>10,.0f} {s.change_pct:>+7.2f}% "
                f"{s.volume:>12,d} {s.score:>6.3f} {sig_text:<28}"
            )
    lines.append("=" * 112)
    return "\n".join(lines)
