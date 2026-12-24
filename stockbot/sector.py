"""Top-down KRX leading sector/theme scanner (Naver Finance mobile JSON API).

Fast two-step intraday sector-first screening (~0.35s total, 60s TTL cache):
  1. Fetch real-time top rising KRX industries (업종) and themes (테마) via
     ``m.stock.naver.com/api/stocks/{industry,theme}``.
  2. Filter to genuine leading sectors (avg return >= ``min_change_pct``,
     broad participation ``rise_ratio >= min_rise_ratio``, >= 3 constituents).
  3. Fetch constituent stocks of ONLY those leading sectors in parallel,
     recording each sector's #1 leader (대장주) and ranking early-breakout
     followers (2등주·3등주 초입) with full sector context for quantitative
     and AI entry decisions.
"""
from __future__ import annotations

import json
import threading
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple
from zoneinfo import ZoneInfo

from .http_utils import default_user_agent, urlopen as _urlopen
from .logger import get_logger
from .models import ScreenedStock

_log = get_logger()
_KST = ZoneInfo("Asia/Seoul")
_USER_AGENT = default_user_agent()

INDUSTRY_LIST_URL = "https://m.stock.naver.com/api/stocks/industry?page=1&pageSize={size}"
THEME_LIST_URL = "https://m.stock.naver.com/api/stocks/theme?page=1&pageSize={size}"
INDUSTRY_MEMBERS_URL = "https://m.stock.naver.com/api/stocks/industry/{group_id}?page=1&pageSize={size}"
THEME_MEMBERS_URL = "https://m.stock.naver.com/api/stocks/theme/{group_id}?page=1&pageSize={size}"


def _default_http_get_json(url: str, timeout: float = 8.0) -> Any:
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


def _parse_float(val: Any, default: float = 0.0) -> float:
    if val is None:
        return default
    if isinstance(val, (int, float)):
        return float(val)
    cleaned = str(val).replace(",", "").replace("%", "").replace("+", "").strip()
    try:
        return float(cleaned)
    except ValueError:
        return default


def _parse_int(val: Any, default: int = 0) -> int:
    return int(_parse_float(val, float(default)))


@dataclass
class SectorGroup:
    """Real-time snapshot of a leading KRX industry or theme."""

    kind: str  # "industry" | "theme"
    group_id: int
    name: str
    change_pct: float
    total_count: int
    rise_count: int
    fall_count: int = 0
    steady_count: int = 0
    leader_symbol: str = ""
    leader_name: str = ""
    leader_change_pct: float = 0.0
    score: float = 0.0
    order: int = 0  # 1-based leading sector rank (#1 strongest -> #K)

    @property
    def rise_ratio(self) -> float:
        return (self.rise_count / self.total_count) if self.total_count > 0 else 0.0

    def to_dict(self) -> Dict[str, Any]:
        return {
            "order": self.order,
            "kind": self.kind,
            "group_id": self.group_id,
            "name": self.name,
            "change_pct": round(self.change_pct, 2),
            "total_count": self.total_count,
            "rise_count": self.rise_count,
            "rise_ratio": round(self.rise_ratio * 100.0, 1),
            "leader_symbol": self.leader_symbol,
            "leader_name": self.leader_name,
            "leader_change_pct": round(self.leader_change_pct, 2),
            "score": round(self.score, 3),
        }


class SectorLeaderScanner:
    """Identifies today's leading KRX sectors/themes and extracts their active stocks."""

    def __init__(
        self,
        top_k: int = 5,
        min_change_pct: float = 1.5,
        min_leader_change_pct: float = 0.0,
        min_rise_ratio: float = 0.55,
        min_group_size: int = 3,
        members_per_group: int = 25,
        cache_ttl_seconds: float = 60.0,
        exclude_etf_spac: bool = True,
        min_price: float = 1_000.0,
        max_price: Optional[float] = None,
        http_get_json: Optional[Callable[[str], Any]] = None,
        now_fn: Optional[Callable[[], datetime]] = None,
    ) -> None:
        self.top_k = max(1, int(top_k))
        self.min_change_pct = float(min_change_pct)
        self.min_leader_change_pct = max(0.0, float(min_leader_change_pct or 0.0))
        self.min_rise_ratio = max(0.0, min(1.0, float(min_rise_ratio)))
        self.min_group_size = max(1, int(min_group_size))
        self.members_per_group = max(5, int(members_per_group))
        self.cache_ttl_seconds = max(5.0, float(cache_ttl_seconds))
        self.exclude_etf_spac = bool(exclude_etf_spac)
        self.min_price = float(min_price)
        self.max_price = (
            float(max_price) if (max_price is not None and float(max_price) > 0) else None
        )
        self._http_get_json = http_get_json or _default_http_get_json
        self._now_fn = now_fn or (lambda: datetime.now(_KST))

        self._lock = threading.RLock()
        self._cache_ts: Optional[datetime] = None
        self._cached_result: Tuple[List[SectorGroup], List[ScreenedStock]] = ([], [])

    def _parse_group_list(self, payload: Any, kind: str) -> List[SectorGroup]:
        rows = payload.get("groups", []) if isinstance(payload, dict) else []
        if not isinstance(rows, list):
            return []
        groups: List[SectorGroup] = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            gid = _parse_int(row.get("no"))
            name = str(row.get("name") or "").strip()
            total = _parse_int(row.get("totalCount"))
            rise = _parse_int(row.get("riseCount"))
            fall = _parse_int(row.get("fallCount"))
            steady = _parse_int(row.get("steadyCount"))
            chg = _parse_float(row.get("changeRate"))
            if gid <= 0 or not name or total < self.min_group_size:
                continue
            rise_ratio = (rise / total) if total > 0 else 0.0
            if chg < self.min_change_pct or rise_ratio < self.min_rise_ratio:
                continue
            # Slight preference for broader industries & higher breadth * change
            breadth_bonus = 1.0 + min(0.25, total / 100.0) if kind == "industry" else 1.0
            score = chg * (0.4 + rise_ratio) * breadth_bonus
            groups.append(
                SectorGroup(
                    kind=kind,
                    group_id=gid,
                    name=name,
                    change_pct=chg,
                    total_count=total,
                    rise_count=rise,
                    fall_count=fall,
                    steady_count=steady,
                    score=score,
                )
            )
        return groups

    def _fetch_group_members(
        self, group: SectorGroup, now: datetime, label: str
    ) -> Tuple[SectorGroup, List[ScreenedStock]]:
        from .screener import is_etf_or_spac

        template = INDUSTRY_MEMBERS_URL if group.kind == "industry" else THEME_MEMBERS_URL
        url = template.format(group_id=group.group_id, size=self.members_per_group)
        try:
            payload = self._http_get_json(url)
        except Exception as exc:
            _log.debug("Sector member fetch failed (%s:%s): %s", group.kind, group.name, exc)
            return group, []

        rows = payload.get("stocks", []) if isinstance(payload, dict) else []
        if not isinstance(rows, list):
            return group, []

        members: List[ScreenedStock] = []
        for idx, row in enumerate(rows, start=1):
            if not isinstance(row, dict):
                continue
            symbol = str(row.get("itemCode") or row.get("symbolCode") or "").strip()
            name = str(row.get("stockName") or "").strip()
            if not (len(symbol) == 6 and symbol.isdigit()) or not name:
                continue
            if self.exclude_etf_spac and is_etf_or_spac(name, symbol):
                continue
            stop_type = row.get("tradeStopType")
            if isinstance(stop_type, dict) and str(stop_type.get("code") or "1") != "1":
                continue

            chg = _parse_float(row.get("fluctuationsRatio"))
            cmp_info = row.get("compareToPreviousPrice")
            if isinstance(cmp_info, dict):
                code_str = str(cmp_info.get("code") or "")
                if code_str in ("4", "5") and chg > 0:
                    chg = -chg
                elif code_str == "3":
                    chg = 0.0

            # Record true highest-gaining stock as the sector's leader (대장주)
            # BEFORE applying min_price / max_price member affordability filters.
            if chg > 0 and chg > group.leader_change_pct:
                group.leader_symbol = symbol
                group.leader_name = name
                group.leader_change_pct = chg

            price = _parse_float(row.get("closePriceRaw") or row.get("closePrice"))
            if price < self.min_price:
                continue
            if self.max_price is not None and price > self.max_price:
                continue

            vol = _parse_int(row.get("accumulatedTradingVolumeRaw") or row.get("accumulatedTradingVolume"))
            tval = _parse_float(row.get("accumulatedTradingValueRaw") or row.get("accumulatedTradingValue"))
            exch = row.get("stockExchangeType")
            market = str(exch.get("name") or "KRX") if isinstance(exch, dict) else "KRX"

            if chg <= 0 or vol <= 0:
                continue

            stock = ScreenedStock(
                symbol=symbol,
                name=name,
                market=market,
                price=price,
                change_pct=chg,
                volume=vol,
                trading_value=tval,
                scanned_at=now,
                scan_label=label,
                technical={
                    "sector_order": group.order,
                    "sector_name": group.name,
                    "sector_kind": group.kind,
                    "sector_change_pct": round(group.change_pct, 2),
                    "sector_rise_ratio": round(group.rise_ratio * 100.0, 1),
                    "sector_rise_count": group.rise_count,
                    "sector_total_count": group.total_count,
                    "sector_leader_symbol": group.leader_symbol,
                    "sector_leader_name": group.leader_name,
                    "sector_leader_change_pct": round(group.leader_change_pct, 2),
                    "sector_rank": idx,
                },
            )
            members.append(stock)

        # Backfill leader metadata onto every member once known
        for m in members:
            if isinstance(m.technical, dict):
                m.technical["sector_leader_symbol"] = group.leader_symbol
                m.technical["sector_leader_name"] = group.leader_name
                m.technical["sector_leader_change_pct"] = round(group.leader_change_pct, 2)
        return group, members

    def scan(
        self, label: str = "sector", force_refresh: bool = False
    ) -> Tuple[List[SectorGroup], List[ScreenedStock]]:
        """Return ``(leading_sectors, deduplicated_sector_stocks)`` with 60s caching."""
        now = self._now_fn()
        with self._lock:
            if (
                not force_refresh
                and self._cache_ts is not None
                and (now - self._cache_ts).total_seconds() < self.cache_ttl_seconds
            ):
                return (list(self._cached_result[0]), list(self._cached_result[1]))

        # 1) Fetch top rising industries and themes in parallel
        list_specs = [
            ("industry", INDUSTRY_LIST_URL.format(size=12)),
            ("theme", THEME_LIST_URL.format(size=12)),
        ]

        def _fetch_list(item: Tuple[str, str]) -> List[SectorGroup]:
            kind, url = item
            try:
                payload = self._http_get_json(url)
                return self._parse_group_list(payload, kind=kind)
            except Exception as exc:
                _log.debug("Sector list fetch failed (%s): %s", kind, exc)
                return []

        with ThreadPoolExecutor(max_workers=2) as pool:
            list_results = list(pool.map(_fetch_list, list_specs))

        all_groups = [g for sub in list_results for g in sub]
        if not all_groups:
            # Do NOT cache empty upstream failures for 60s so next call can recover immediately
            return ([], [])

        # Pick balanced mix of top industries + top themes up to top_k
        all_groups.sort(key=lambda g: (g.score, g.change_pct, g.rise_ratio), reverse=True)
        fetch_cap = (self.top_k + 3) if self.min_leader_change_pct > 0 else self.top_k
        selected_groups: List[SectorGroup] = []
        seen_names: set[str] = set()
        for g in all_groups:
            if g.name in seen_names:
                continue
            seen_names.add(g.name)
            g.order = len(selected_groups) + 1
            selected_groups.append(g)
            if len(selected_groups) >= fetch_cap:
                break

        # 2) Fetch constituent stocks for ONLY the selected leading sectors in parallel
        workers = max(1, min(len(selected_groups), 5))
        with ThreadPoolExecutor(max_workers=workers) as pool:
            member_results = list(
                pool.map(lambda g: self._fetch_group_members(g, now, label), selected_groups)
            )

        leading_sectors: List[SectorGroup] = []
        merged_stocks: Dict[str, ScreenedStock] = {}
        sector_strength_by_sym: Dict[str, float] = {}

        for grp, members in member_results:
            if (
                self.min_leader_change_pct > 0
                and grp.leader_change_pct < self.min_leader_change_pct
            ):
                _log.info(
                    "Excluded weak-leader sector '%s' (leader %s %+.2f%% < +%.1f%%)",
                    grp.name,
                    grp.leader_name or grp.leader_symbol or "-",
                    grp.leader_change_pct,
                    self.min_leader_change_pct,
                )
                continue
            if len(leading_sectors) >= self.top_k:
                break
            grp.order = len(leading_sectors) + 1
            for m in members:
                if isinstance(m.technical, dict):
                    m.technical["sector_order"] = grp.order
            leading_sectors.append(grp)
            for s in members:
                prev = merged_stocks.get(s.symbol)
                if prev is None or grp.score > sector_strength_by_sym.get(s.symbol, -1.0):
                    merged_stocks[s.symbol] = s
                    sector_strength_by_sym[s.symbol] = grp.score

        stocks_out = list(merged_stocks.values())
        with self._lock:
            self._cache_ts = now
            self._cached_result = (leading_sectors, stocks_out)
        return (list(leading_sectors), list(stocks_out))
