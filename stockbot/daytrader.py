"""Intraday surge day-trading engine & KST scheduler.

Orchestrates the full KRX day-trading lifecycle:
  1. 08:00 KST — 1st TOP 10 scan (high volume + rising return)
  2. 09:00 KST — 2nd TOP 10 scan -> compare 08:00 vs 09:00 momentum -> auto-buy
  3. 09:00~15:14 KST — intraday monitoring for take-profit (+5%) & 2-tier stop-loss (-3% analyzed soft / -5% hard)
  4. 15:15 KST — end-of-day liquidation of day-traded positions before close
"""
from __future__ import annotations

import json
import os
import threading
import time
from datetime import datetime, time as dtime, timedelta
from typing import Any, Callable, Dict, List, Optional, Sequence, Set, Tuple
from zoneinfo import ZoneInfo

from .ai_advisor import AIAdvisor, AIDecision
from .broker.base import Broker
from .config import Config
from .data.base import DataProvider
from .krx_tick import compute_buy_limit_price, compute_marketable_limit_price
from .logger import get_logger
from .models import (
    AccountState,
    Bar,
    DayTradeRecord,
    Order,
    OrderStatus,
    OrderType,
    Position,
    ScanSnapshot,
    ScreenedStock,
    Side,
)
from .portfolio import PortfolioSummary, _resolve_live_price, fetch_portfolio_summary
from .precache import DailyBarCache, build_evening_cache
from .risk import RiskManager
from .screener import (
    KISMarketScreener,
    MarketScreener,
    NaverMarketScreener,
    ScanHistoryStore,
    compare_scans,
    detect_krx_session,
    enrich_with_technical_analysis,
    score_candidates,
)
from .sector import SectorGroup, SectorLeaderScanner
from .technical import (
    AddOnBuyAnalysis,
    EntryQualityAnalysis,
    ProfitExitAnalysis,
    StopLossAnalysis,
    analyze_intraday_addon_buy,
    analyze_intraday_entry_quality,
    analyze_intraday_profit_exit,
    analyze_intraday_stop_loss,
)
from .telegram_bot import TelegramNotifier

_log = get_logger()


def _parse_hhmm(value: str, default: Tuple[int, int]) -> dtime:
    raw = (value or "").strip()
    try:
        parts = raw.split(":")
        return dtime(hour=int(parts[0]), minute=int(parts[1]))
    except Exception:
        return dtime(hour=default[0], minute=default[1])


def _next_weekday_str(base_date_str: str) -> str:
    """Return the next Monday-Friday ``YYYY-MM-DD`` date after *base_date_str*."""
    dt = datetime.strptime(base_date_str, "%Y-%m-%d").date() + timedelta(days=1)
    while dt.weekday() >= 5:
        dt += timedelta(days=1)
    return dt.isoformat()


class DayTrader:
    """Coordinates morning TOP-10 scans, momentum buys, TP/SL monitoring, and EOD exit."""

    def __init__(
        self,
        config: Config,
        broker: Broker,
        data_provider: DataProvider,
        screener: Optional[MarketScreener] = None,
        risk: Optional[RiskManager] = None,
        store: Optional[ScanHistoryStore] = None,
        daily_cache: Optional[DailyBarCache] = None,
        notifier: Optional[TelegramNotifier] = None,
        ai_advisor: Optional[AIAdvisor] = None,
        sector_scanner: Optional[SectorLeaderScanner] = None,
        now_fn: Optional[Callable[[], datetime]] = None,
    ) -> None:
        self.config = config
        self.broker = broker
        self.data_provider = data_provider
        self.risk = risk or RiskManager(config)
        self.store = store or ScanHistoryStore(config.scan_store_path)
        self.notifier = notifier or TelegramNotifier(
            bot_token=config.telegram_bot_token,
            chat_id=config.telegram_chat_id,
        )

        try:
            self.tz = ZoneInfo(config.timezone)
        except Exception:
            self.tz = ZoneInfo("Asia/Seoul")

        self._now_fn = now_fn or (lambda: datetime.now(self.tz))
        self.ai_advisor = ai_advisor or AIAdvisor(
            enabled=bool(getattr(config, "ai_advisor_enabled", False)),
            backend=str(getattr(config, "ai_advisor_backend", "agy") or "agy"),
            model=str(getattr(config, "ai_advisor_model", "Gemini Carbon (Low)") or "Gemini Carbon (Low)"),
            timeout_seconds=int(getattr(config, "ai_advisor_timeout_seconds", 25) or 25),
            min_confidence=float(getattr(config, "ai_min_confidence", 0.60) or 0.60),
            agy_bin=str(getattr(config, "ai_advisor_agy_bin", "") or ""),
            now_fn=self._now_fn,
        )
        cache_path = getattr(config, "daily_cache_path", "") or ""
        if daily_cache is not None:
            self.daily_cache: Optional[DailyBarCache] = daily_cache
        elif cache_path:
            self.daily_cache = DailyBarCache(cache_path, now_fn=self._now_fn)
        else:
            self.daily_cache = None

        if screener is not None:
            self.screener = screener
        else:
            naver_screener = NaverMarketScreener(
                min_volume=config.min_volume,
                min_return_pct=config.min_return_pct,
                max_return_pct=getattr(config, "max_return_pct", None),
                min_price=config.min_price,
                max_price=getattr(config, "max_price", None),
                exclude_etf_spac=config.exclude_etf_spac,
                data_provider=data_provider,
                daily_cache=self.daily_cache,
                watchlist_bonus=float(getattr(config, "watchlist_bonus", 0.15)),
                enable_technical_analysis=config.enable_technical_analysis,
                require_technical_signal=config.require_technical_signal,
                technical_weight=config.technical_weight,
                tech_pool_size=config.tech_pool_size,
                max_rsi=getattr(config, "max_rsi", None),
                max_prev_day_return_pct=getattr(config, "max_prev_day_return_pct", None),
                max_disparity_5d_pct=getattr(config, "max_disparity_5d_pct", None),
                max_bb_upper_excess_pct=getattr(config, "max_bb_upper_excess_pct", None),
                early_breakout_mode=bool(getattr(config, "early_breakout_mode", False)),
                early_breakout_min_pct=float(getattr(config, "early_breakout_min_pct", 2.5)),
                early_breakout_max_pct=float(getattr(config, "early_breakout_max_pct", 8.5)),
                now_fn=self._now_fn,
            )
            if callable(getattr(broker, "get_fluctuation_rank", None)) and not getattr(
                broker, "is_mock", False
            ):
                self.screener = KISMarketScreener(
                    kis_broker=broker,
                    fallback=naver_screener,
                    min_volume=config.min_volume,
                    min_return_pct=config.min_return_pct,
                    max_return_pct=getattr(config, "max_return_pct", None),
                    min_price=config.min_price,
                    max_price=getattr(config, "max_price", None),
                    exclude_etf_spac=config.exclude_etf_spac,
                    data_provider=data_provider,
                    daily_cache=self.daily_cache,
                    watchlist_bonus=float(getattr(config, "watchlist_bonus", 0.15)),
                    enable_technical_analysis=config.enable_technical_analysis,
                    require_technical_signal=config.require_technical_signal,
                    technical_weight=config.technical_weight,
                    tech_pool_size=config.tech_pool_size,
                    max_rsi=getattr(config, "max_rsi", None),
                    max_prev_day_return_pct=getattr(config, "max_prev_day_return_pct", None),
                    max_disparity_5d_pct=getattr(config, "max_disparity_5d_pct", None),
                    max_bb_upper_excess_pct=getattr(config, "max_bb_upper_excess_pct", None),
                    early_breakout_mode=bool(getattr(config, "early_breakout_mode", False)),
                    early_breakout_min_pct=float(getattr(config, "early_breakout_min_pct", 2.5)),
                    early_breakout_max_pct=float(getattr(config, "early_breakout_max_pct", 8.5)),
                    now_fn=self._now_fn,
                )
            else:
                self.screener = naver_screener

        if sector_scanner is not None:
            self.sector_scanner: Optional[SectorLeaderScanner] = sector_scanner
        elif bool(getattr(config, "sector_first_enabled", False)):
            self.sector_scanner = SectorLeaderScanner(
                top_k=int(getattr(config, "sector_top_k", 5) or 5),
                min_change_pct=float(getattr(config, "sector_min_change_pct", 1.5)),
                min_leader_change_pct=float(
                    getattr(config, "sector_min_leader_change_pct", 0.0) or 0.0
                ),
                min_rise_ratio=float(getattr(config, "sector_min_rise_ratio", 0.55)),
                exclude_etf_spac=config.exclude_etf_spac,
                min_price=config.min_price,
                max_price=getattr(config, "max_price", None),
                now_fn=self._now_fn,
            )
        else:
            self.sector_scanner = None

        self._lock = threading.RLock()
        self._last_leading_sectors: List[Dict[str, Any]] = []
        self._last_overheated_sector_symbols: Set[str] = set()
        self.day_symbols: Dict[str, str] = {}  # symbols bought today: code -> name
        self.long_term_symbols: Set[str] = set()  # pre-existing holdings excluded from day-trading
        self._no_stoploss_symbols: Set[str] = set()  # symbols held intentionally without SL/TIME_STOP/EOD auto-sell
        self._carryover_plans: Dict[str, Dict[str, str]] = {}  # code -> {name, from_date, active_date}
        self._carryover_active_symbols: Set[str] = set()  # prior-day carryovers actively managed today
        self._active_date: str = self.today_str()
        self.trade_log: List[DayTradeRecord] = []
        self._completed_scans: Set[Tuple[str, str]] = set()
        self._empty_scan_retries: Dict[Tuple[str, str], int] = {}
        self._empty_scan_last_ts: Dict[Tuple[str, str], datetime] = {}
        self._trading_day_cache: Dict[str, bool] = {}
        self._pending_buy_orders: Dict[str, Dict[str, Any]] = {}
        self._intraday_bars_cache: Dict[str, Tuple[datetime, List[Bar]]] = {}
        self._soft_sl_holds: Dict[str, Dict[str, Any]] = {}
        self._soft_sl_notified_at: Dict[str, datetime] = {}
        self._morning_symbols: Set[str] = set()
        self._morning_closed_dates: Set[str] = set()
        self._split_addon_plans: Dict[str, Dict[str, Any]] = {}
        self._afternoon_last_scan_at: Dict[str, datetime] = {}
        self._buy_executed_dates: Set[str] = set()
        self._afternoon_buy_executed_dates: Set[str] = set()
        self._evening_prep_dates: Set[str] = set()
        self._stopped_out_by_date: Dict[str, Set[str]] = {}
        self._liquidated_dates: Set[str] = set()
        self._nxt_liquidated_dates: Set[str] = set()
        self._summary_sent_dates: Set[str] = set()
        self._scan_notified_dates: Set[str] = set()
        self._position_peak_prices: Dict[str, float] = {}
        self._position_entry_times: Dict[str, datetime] = {}
        self._ai_recent_decisions: List[Dict[str, Any]] = []
        self._ai_last_eval_at: Dict[Tuple[str, str], datetime] = {}
        self._ai_hold_state: Dict[Tuple[str, str], Tuple[datetime, float, str]] = {}
        self._recent_filter_quotes: Dict[str, Tuple[float, Dict[str, float]]] = {}
        self._ai_entry_cooldown_until: Dict[str, datetime] = {}
        self._continuous_last_scan_at: Optional[datetime] = None
        self._daily_entry_count_by_date: Dict[str, int] = {}
        self._daily_realized_pnl_by_date: Dict[str, float] = {}
        self._daily_base_capital_by_date: Dict[str, float] = {}
        self._daily_loss_halted_dates: Set[str] = set()
        self._last_exit_at: Optional[datetime] = None
        self._last_tick_at: Optional[datetime] = None
        self._last_event: str = "대기 중"
        self._long_term_synced: bool = False

        # Background scheduler state
        self._stop_event = threading.Event()
        self._scheduler_thread: Optional[threading.Thread] = None

        # Restore today's completed scan/buy markers from persisted store so a mid-day
        # restart does not duplicate an already-executed morning or afternoon buy.
        self._hydrate_today_state_from_store()

    # -- time helpers ----------------------------------------------------
    def now(self) -> datetime:
        dt = self._now_fn()
        if dt.tzinfo is None:
            return dt.replace(tzinfo=self.tz)
        return dt.astimezone(self.tz)

    def today_str(self) -> str:
        return self.now().strftime("%Y-%m-%d")

    def is_trading_day(self, dt: Optional[datetime] = None) -> bool:
        """Return True if *dt* (default now KST) is a KRX trading day (excludes weekends & KIS holidays)."""
        target = dt.astimezone(self.tz) if dt is not None else self.now()
        if target.weekday() >= 5:
            return False
        day_key = target.strftime("%Y-%m-%d")
        if day_key in self._trading_day_cache:
            return self._trading_day_cache[day_key]
        check_fn = getattr(self.broker, "is_market_open_day", None)
        if callable(check_fn):
            try:
                res = check_fn(target.strftime("%Y%m%d"))
                if isinstance(res, bool):
                    self._trading_day_cache[day_key] = res
                    return res
            except Exception as exc:
                _log.debug("is_market_open_day check failed for %s: %s", day_key, exc)
        return True

    @property
    def first_scan_label(self) -> str:
        return self.config.scan_times[0] if self.config.scan_times else "08:35"

    @property
    def second_scan_label(self) -> str:
        if len(self.config.scan_times) >= 2:
            return self.config.scan_times[1]
        return "09:07"

    @property
    def morning_exit_label(self) -> str:
        return (getattr(self.config, "morning_exit_time", "") or "").strip()

    @property
    def afternoon_prescan_label(self) -> str:
        return (getattr(self.config, "afternoon_prescan_time", "") or "").strip()

    @property
    def afternoon_buy_label(self) -> str:
        return (getattr(self.config, "afternoon_buy_time", "") or "").strip()

    @property
    def afternoon_buy_end_label(self) -> str:
        return (getattr(self.config, "afternoon_buy_end_time", "") or "").strip()

    @property
    def evening_prep_label(self) -> str:
        return (getattr(self.config, "evening_prep_time", "") or "").strip()

    def _daystate_path(self) -> str:
        base = (getattr(self.config, "scan_store_path", "") or "").strip()
        if not base:
            return ""
        parent = os.path.dirname(base)
        return os.path.join(parent, ".stockbot_daystate.json") if parent else ".stockbot_daystate.json"

    def _persist_daystate(self) -> None:
        path = self._daystate_path()
        if not path:
            return
        try:
            day = self.today_str()
            payload = {
                "date": day,
                "day_symbols": dict(self.day_symbols),
                "position_entry_times": {
                    sym: ts.isoformat() for sym, ts in self._position_entry_times.items()
                },
                "position_peak_prices": {
                    sym: float(p) for sym, p in self._position_peak_prices.items()
                },
                "split_addon_plans": {
                    sym: {
                        "symbol": str(p.get("symbol") or sym),
                        "name": str(p.get("name") or sym),
                        "session": str(p.get("session") or ""),
                        "entry_price": float(p.get("entry_price") or 0.0),
                        "first_qty": int(p.get("first_qty") or 0),
                        "remaining_budget": float(p.get("remaining_budget") or 0.0),
                        "use_full_cash": bool(p.get("use_full_cash", False)),
                        "created_at": (
                            p["created_at"].isoformat()
                            if isinstance(p.get("created_at"), datetime)
                            else str(p.get("created_at") or "")
                        ),
                        "deadline_hhmm": str(p.get("deadline_hhmm") or "15:15"),
                        "addon_retries": int(p.get("addon_retries") or 0),
                    }
                    for sym, p in self._split_addon_plans.items()
                },
                "daily_entry_count": int(self._daily_entry_count_by_date.get(day, 0)),
                "daily_realized_pnl": float(self._daily_realized_pnl_by_date.get(day, 0.0)),
                "daily_base_capital": float(self._daily_base_capital_by_date.get(day, 0.0)),
                "stopped_out": sorted(self._stopped_out_by_date.get(day, set())),
                "no_stoploss_symbols": sorted(self._no_stoploss_symbols),
                "carryover_plans": dict(self._carryover_plans),
                "carryover_active_symbols": sorted(self._carryover_active_symbols),
                "daily_loss_halted": day in self._daily_loss_halted_dates,
                "scan_notified": day in self._scan_notified_dates,
            }
            from .state_utils import atomic_write_json

            atomic_write_json(path, payload)
        except Exception as exc:
            _log.debug("Could not persist daystate to %s: %s", path, exc)

    def _restore_daystate(self) -> None:
        path = self._daystate_path()
        if not path or not os.path.isfile(path):
            return
        try:
            with open(path, "r", encoding="utf-8") as f:
                raw = json.load(f)
            if not isinstance(raw, dict):
                return
            day = self.today_str()
            raw_date = str(raw.get("date") or "")
            raw_plans = raw.get("carryover_plans") or {}
            if isinstance(raw_plans, dict):
                for sym, p in raw_plans.items():
                    code = str(sym).strip().upper()
                    if not code or not isinstance(p, dict):
                        continue
                    self._carryover_plans[code] = {
                        "name": str(p.get("name") or code),
                        "from_date": str(p.get("from_date") or raw_date),
                        "active_date": str(p.get("active_date") or day),
                    }
            if raw_date != day:
                if raw_date and raw_date < day and self._carryover_plans:
                    activated = self._activate_due_carryovers(day)
                    if activated:
                        _log.info(
                            "Activated carryover symbols from %s for %s: %s",
                            raw_date,
                            day,
                            activated,
                        )
                        self._active_date = day
                        self._persist_daystate()
                return
            for sym, name in (raw.get("day_symbols") or {}).items():
                code = str(sym).strip().upper()
                if code:
                    self.day_symbols[code] = str(name or code)
            for sym, iso in (raw.get("position_entry_times") or {}).items():
                code = str(sym).strip().upper()
                if code and iso:
                    try:
                        dt = datetime.fromisoformat(str(iso))
                        self._position_entry_times[code] = (
                            dt.replace(tzinfo=self.tz) if dt.tzinfo is None else dt.astimezone(self.tz)
                        )
                    except Exception:
                        pass
            for sym, peak in (raw.get("position_peak_prices") or {}).items():
                code = str(sym).strip().upper()
                try:
                    val = float(peak)
                    if code and val > 0:
                        self._position_peak_prices[code] = val
                except (TypeError, ValueError):
                    pass
            for sym, p in (raw.get("split_addon_plans") or {}).items():
                code = str(sym).strip().upper()
                if not code or not isinstance(p, dict):
                    continue
                created_dt: Optional[datetime] = None
                raw_created = p.get("created_at")
                if raw_created:
                    try:
                        dt = datetime.fromisoformat(str(raw_created))
                        created_dt = (
                            dt.replace(tzinfo=self.tz) if dt.tzinfo is None else dt.astimezone(self.tz)
                        )
                    except Exception:
                        created_dt = None
                self._split_addon_plans[code] = {
                    "symbol": code,
                    "name": str(p.get("name") or self.day_symbols.get(code) or code),
                    "session": str(p.get("session") or ""),
                    "entry_price": float(p.get("entry_price") or 0.0),
                    "first_qty": int(p.get("first_qty") or 0),
                    "remaining_budget": float(p.get("remaining_budget") or 0.0),
                    "use_full_cash": bool(p.get("use_full_cash", False)),
                    "created_at": created_dt or self.now(),
                    "deadline_hhmm": str(p.get("deadline_hhmm") or "15:15"),
                    "addon_retries": int(p.get("addon_retries") or 0),
                }
            cnt = int(raw.get("daily_entry_count") or 0)
            if cnt > 0:
                self._daily_entry_count_by_date[day] = cnt
            pnl = float(raw.get("daily_realized_pnl") or 0.0)
            if pnl != 0.0:
                self._daily_realized_pnl_by_date[day] = pnl
            base_cap = float(raw.get("daily_base_capital") or 0.0)
            if base_cap > 0:
                self._daily_base_capital_by_date[day] = base_cap
            stopped = {str(s).strip().upper() for s in (raw.get("stopped_out") or []) if str(s).strip()}
            if stopped:
                self._stopped_out_by_date[day] = stopped
            no_sl = {
                str(s).strip().upper()
                for s in (raw.get("no_stoploss_symbols") or [])
                if str(s).strip()
            }
            if no_sl:
                self._no_stoploss_symbols = no_sl
            active_co = {
                str(s).strip().upper()
                for s in (raw.get("carryover_active_symbols") or [])
                if str(s).strip()
            }
            if active_co:
                self._carryover_active_symbols = active_co
            self._activate_due_carryovers(day)
            if bool(raw.get("daily_loss_halted", False)):
                self._daily_loss_halted_dates.add(day)
            if bool(raw.get("scan_notified", False)):
                self._scan_notified_dates.add(day)
            _log.info(
                "Restored today's daystate (%s): day_symbols=%s, no_sl=%s, trades=%d, pnl=%.0f",
                day, list(self.day_symbols.keys()), sorted(self._no_stoploss_symbols), cnt, pnl,
            )
        except Exception as exc:
            _log.debug("Could not restore daystate from %s: %s", path, exc)

    def _hydrate_today_state_from_store(self) -> None:
        """Mark already-persisted scans for today as completed to avoid duplicate buys after restart."""
        self._restore_daystate()
        try:
            day = self.today_str()
            day_scans = self.store.get_for_date(day) if hasattr(self.store, "get_for_date") else {}
            if self.store.get(self.first_scan_label, day) is not None:
                self._completed_scans.add((day, self.first_scan_label))

            # If ANY regular morning scan (09:00 ~ morning_exit) already ran today
            # (e.g. 09:07 before SCAN_TIMES was updated to 09:20), do NOT duplicate morning buy!
            morning_cutoff = (
                _parse_hhmm(self.morning_exit_label, (10, 30))
                if self.morning_exit_label
                else dtime(11, 30)
            )
            has_morning_scan = self.store.get(self.second_scan_label, day) is not None
            if not has_morning_scan and day_scans:
                for lbl in day_scans:
                    if ":" in lbl:
                        parsed = _parse_hhmm(lbl, (0, 0))
                        if dtime(9, 0) <= parsed < morning_cutoff:
                            has_morning_scan = True
                            break
            if has_morning_scan:
                self._completed_scans.add((day, self.second_scan_label))
                self._buy_executed_dates.add(day)

            if self.afternoon_prescan_label and self.store.get(self.afternoon_prescan_label, day) is not None:
                self._completed_scans.add((day, self.afternoon_prescan_label))
            if self.afternoon_buy_label and self.store.get(self.afternoon_buy_label, day) is not None:
                self._completed_scans.add((day, self.afternoon_buy_label))
                self._afternoon_buy_executed_dates.add(day)
            if self.daily_cache is not None and self.daily_cache.prepared_date == day:
                self._evening_prep_dates.add(day)
        except Exception as exc:
            _log.debug("Could not hydrate today's scan state from store: %s", exc)

    # -- 1. Holdings inquiry & long-term classification ------------------
    def sync_long_term_holdings(self, positions: Optional[Dict[str, Position]] = None) -> Set[str]:
        """Classify any pre-existing broker holdings (not bought today) as long-term.

        Long-term holdings are strictly excluded from day-trading position limits,
        auto-buys, intraday TP/SL monitoring, and 15:15 liquidation.
        """
        with self._lock:
            pos_map = positions if positions is not None else self._safe_positions()
            for sym, pos in pos_map.items():
                code = sym.strip().upper()
                if pos.quantity > 0 and code not in self.day_symbols:
                    self.long_term_symbols.add(code)
            self._long_term_synced = True
            return set(self.long_term_symbols)

    def _daytrade_positions(self, positions: Dict[str, Position]) -> Dict[str, Position]:
        """Return only active day-trading positions (excluding long-term holdings)."""
        return {
            sym: pos
            for sym, pos in positions.items()
            if sym.strip().upper() in self.day_symbols
            and sym.strip().upper() not in self.long_term_symbols
            and pos.quantity > 0
        }

    def get_holdings(self) -> PortfolioSummary:
        """Return live enriched holdings and account summary."""
        self.sync_long_term_holdings()
        names = dict(self.store.symbol_names())
        names.update(self.day_symbols)
        return fetch_portfolio_summary(
            broker=self.broker,
            data_provider=self.data_provider,
            symbol_names=names,
            daytrade_symbols=set(self.day_symbols.keys()),
            tz_name=self.config.timezone,
        )

    def get_realtime_quote(self, symbol: str) -> Dict[str, Any]:
        """Fetch the freshest real-time quote (KIS UN/J first, then Naver over-market/basic)."""
        sym = symbol.strip().upper()
        now = self.now()
        session = detect_krx_session(now)
        if session != "CLOSED" and not self.is_trading_day(now):
            session = "HOLIDAY_CLOSED"

        get_quote = getattr(self.broker, "get_quote", None)
        if callable(get_quote):
            try:
                q = get_quote(sym)
                if isinstance(q, dict) and q.get("price") and float(q["price"]) > 0:
                    result = dict(q)
                    result["symbol"] = sym
                    result["session"] = session
                    result["fetched_at"] = now.isoformat()
                    return result
            except Exception as exc:
                _log.debug("Broker get_quote failed for %s: %s", sym, exc)

        dp_quote = getattr(self.data_provider, "get_quote", None)
        if callable(dp_quote):
            try:
                q = dp_quote(sym)
                if isinstance(q, dict) and q.get("price") and float(q["price"]) > 0:
                    result = dict(q)
                    result["symbol"] = sym
                    result.setdefault("session", session)
                    result["fetched_at"] = now.isoformat()
                    return result
            except Exception as exc:
                _log.debug("DataProvider get_quote failed for %s: %s", sym, exc)

        price = self._lookup_price(sym)
        if price is not None and price > 0:
            return {
                "symbol": sym,
                "price": float(price),
                "session": session,
                "source": "fallback",
                "fetched_at": now.isoformat(),
            }
        return {
            "symbol": sym,
            "price": None,
            "session": session,
            "source": "unavailable",
            "fetched_at": now.isoformat(),
        }

    # -- 2. TOP 10 Surge Screener & Top-Down Sector-First Scan -----------
    def _filter_overheated_sectors(
        self,
        sectors: List[SectorGroup],
        raw_stocks: List[ScreenedStock],
    ) -> Tuple[List[SectorGroup], List[ScreenedStock], Set[str]]:
        """Exclude sectors whose 20-day average cumulative return >= ``sector_max_20d_return_pct``."""
        max_20d = float(getattr(self.config, "sector_max_20d_return_pct", 0.0) or 0.0)
        if max_20d <= 0 or self.daily_cache is None or not sectors or not raw_stocks:
            return (sectors, raw_stocks, set())

        by_sec: Dict[str, List[ScreenedStock]] = {}
        for st in raw_stocks:
            sname = str((st.technical or {}).get("sector_name") or "").strip()
            if sname:
                by_sec.setdefault(sname, []).append(st)

        overheated_names: Set[str] = set()
        overheated_syms: Set[str] = set()
        for grp in sectors:
            members = by_sec.get(grp.name, [])
            rets_20d: List[float] = []
            for m in members:
                bars = self.daily_cache.get_bars(m.symbol)
                if not bars or len(bars) < 20:
                    continue
                if float(m.price or 0.0) > 0:
                    ref_close = float(bars[-20].close)
                    cur_px = float(m.price)
                elif len(bars) >= 21:
                    ref_close = float(bars[-21].close)
                    cur_px = float(bars[-1].close)
                else:
                    continue
                if ref_close > 0 and cur_px > 0:
                    rets_20d.append(((cur_px / ref_close) - 1.0) * 100.0)
            if not rets_20d:
                continue
            avg_20d = sum(rets_20d) / len(rets_20d)
            if avg_20d >= max_20d:
                overheated_names.add(grp.name)
                for m in members:
                    overheated_syms.add(m.symbol.strip().upper())
                _log.info(
                    "Excluded overheated sector '%s' (20d avg=%+.1f%% >= %.1f%%, matched=%d)",
                    grp.name,
                    avg_20d,
                    max_20d,
                    len(rets_20d),
                )

        if not overheated_names:
            return (sectors, raw_stocks, set())

        kept_sectors = [g for g in sectors if g.name not in overheated_names]
        kept_stocks = [
            st
            for st in raw_stocks
            if str((st.technical or {}).get("sector_name") or "").strip() not in overheated_names
            and st.symbol.strip().upper() not in overheated_syms
        ]
        return (kept_sectors, kept_stocks, overheated_syms)

    def _scan_sector_first_snapshot(
        self,
        *,
        label: str,
        top_n: int,
        min_volume: Optional[int] = None,
        min_return_pct: Optional[float] = None,
    ) -> Tuple[List[SectorGroup], ScanSnapshot]:
        """Run a top-down leading-sector scan and rank constituent early-breakout stocks."""
        assert self.sector_scanner is not None
        now = self.now()
        sectors, raw_stocks = self.sector_scanner.scan(label=label)
        sectors, raw_stocks, overheated_syms = self._filter_overheated_sectors(sectors, raw_stocks)
        self._last_overheated_sector_symbols = overheated_syms
        self._last_leading_sectors = [g.to_dict() for g in sectors]

        if not sectors or not raw_stocks:
            return (
                sectors,
                ScanSnapshot(label=label, scanned_at=now, stocks=[], source="sector"),
            )

        vol_floor = self.config.min_volume if min_volume is None else int(min_volume)
        early_mode = bool(getattr(self.config, "early_breakout_mode", False))
        early_min = float(getattr(self.config, "early_breakout_min_pct", 2.5))
        early_max = float(getattr(self.config, "early_breakout_max_pct", 8.5))
        ret_floor = (
            min(self.config.min_return_pct, early_min)
            if (min_return_pct is None and early_mode)
            else (self.config.min_return_pct if min_return_pct is None else float(min_return_pct))
        )
        raw_max_ret = getattr(self.config, "max_return_pct", None)
        max_ret = float(raw_max_ret) if (raw_max_ret is not None and float(raw_max_ret) > 0) else None
        min_tval = max(0.0, float(getattr(self.config, "min_trading_value", 0.0) or 0.0))
        max_sec_rank = max(0, int(getattr(self.config, "sector_max_rank", 0) or 0))

        def _within_cap(s: ScreenedStock) -> bool:
            return max_ret is None or s.change_pct <= max_ret

        def _passes_sector_liquidity(s: ScreenedStock) -> bool:
            if min_tval > 0:
                est_tval = float(s.trading_value) if float(s.trading_value or 0.0) > 0 else float(s.price) * float(s.volume)
                if est_tval < min_tval:
                    return False
            if max_sec_rank > 0 and isinstance(s.technical, dict):
                sr = int(s.technical.get("sector_rank") or 0)
                if sr > max_sec_rank:
                    return False
            return True

        strict = [
            s
            for s in raw_stocks
            if s.change_pct >= ret_floor
            and _within_cap(s)
            and s.volume >= vol_floor
            and _passes_sector_liquidity(s)
        ]

        if not strict:
            return (
                sectors,
                ScanSnapshot(label=label, scanned_at=now, stocks=[], source="sector"),
            )

        combined = score_candidates(
            strict,
            early_breakout_mode=early_mode,
            early_min_pct=early_min,
            early_max_pct=early_max,
        )

        use_tech = (
            self.config.enable_technical_analysis
            and (self.data_provider is not None or self.daily_cache is not None)
            and bool(combined)
        )
        sec_bonus = float(getattr(self.config, "sector_bonus", 0.25) or 0.0)
        if use_tech:
            pool_limit = max(int(top_n), int(self.config.tech_pool_size))
            combined = enrich_with_technical_analysis(
                combined[:pool_limit],
                data_provider=self.data_provider,
                daily_cache=self.daily_cache,
                watchlist_bonus=float(getattr(self.config, "watchlist_bonus", 0.15)),
                sector_bonus=sec_bonus,
                today_date=now.date(),
                technical_weight=self.config.technical_weight,
                require_technical_signal=self.config.require_technical_signal,
                max_rsi=getattr(self.config, "max_rsi", None),
                max_prev_day_return_pct=getattr(self.config, "max_prev_day_return_pct", None),
                max_disparity_5d_pct=getattr(self.config, "max_disparity_5d_pct", None),
                max_bb_upper_excess_pct=getattr(self.config, "max_bb_upper_excess_pct", None),
            )
        elif sec_bonus > 0:
            for s in combined:
                meta = s.technical if isinstance(s.technical, dict) else {}
                if meta.get("sector_name"):
                    sec_name = str(meta["sector_name"])
                    sec_chg = float(meta.get("sector_change_pct") or 0.0)
                    badge = f"🔥{sec_name}({sec_chg:+.1f}%)"
                    if badge not in s.tech_signals:
                        s.tech_signals.insert(0, badge)
                    s.score = round(s.score + sec_bonus, 6)

        # Sequential leading-sector cascade ordering:
        # Sector #1 (best stocks) -> Sector #2 (best stocks) -> ... -> Sector #K,
        # capped per sector so #1 cannot starve #2..#K when #1 has no clean pullback.
        combined.sort(
            key=lambda s: (
                int(s.technical.get("sector_order", 999)) if isinstance(s.technical, dict) else 999,
                -float(s.score),
                -float(s.tech_score),
                -float(s.change_pct),
                -int(s.volume),
            )
        )
        cascaded: List[ScreenedStock] = []
        per_sector_counts: Dict[int, int] = {}
        max_per_sector = 3
        for s in combined:
            sec_ord = int(s.technical.get("sector_order", 999)) if isinstance(s.technical, dict) else 999
            cnt = per_sector_counts.get(sec_ord, 0)
            if cnt >= max_per_sector:
                continue
            per_sector_counts[sec_ord] = cnt + 1
            cascaded.append(s)

        src = "sector+chart" if use_tech else "sector"
        return (
            sectors,
            ScanSnapshot(
                label=label,
                scanned_at=now,
                stocks=cascaded[: max(1, int(top_n))],
                source=src,
            ),
        )

    def run_scan(
        self,
        label: str = "manual",
        min_volume: Optional[int] = None,
        min_return_pct: Optional[float] = None,
        scheduled: bool = False,
        top_n: Optional[int] = None,
        notify: Optional[bool] = None,
    ) -> ScanSnapshot:
        """Execute a TOP-N market scan (sector-first when enabled) and store the snapshot."""
        with self._lock:
            target_top_n = (
                int(top_n) if (top_n is not None and int(top_n) > 0) else self.config.top_n
            )
            now = self.now()
            is_pre_market = dtime(8, 0) <= now.time() < dtime(9, 0)
            use_sector_first = (
                bool(getattr(self.config, "sector_first_enabled", False))
                and self.sector_scanner is not None
                and not is_pre_market
            )

            if use_sector_first:
                sectors, sec_snap = self._scan_sector_first_snapshot(
                    label=label,
                    top_n=target_top_n,
                    min_volume=min_volume,
                    min_return_pct=min_return_pct,
                )
                if bool(getattr(self.config, "sector_strict_only", False)):
                    snap = sec_snap
                    if not sectors:
                        _log.info(
                            "Top-down sector scan (%s): no leading sectors met criteria -> 0 candidates",
                            label,
                        )
                else:
                    base_snap = self.screener.scan(
                        top_n=target_top_n,
                        label=label,
                        min_volume=min_volume,
                        min_return_pct=min_return_pct,
                    )
                    merged: Dict[str, ScreenedStock] = {s.symbol: s for s in sec_snap.stocks}
                    lead_names = ", ".join(g.name for g in sectors[:5])
                    for s in base_snap.stocks:
                        if s.symbol.strip().upper() in self._last_overheated_sector_symbols:
                            continue
                        if s.symbol not in merged:
                            if not isinstance(s.technical, dict):
                                s.technical = {}
                            s.technical["sector_checked"] = True
                            if lead_names:
                                s.technical["leading_sectors_today"] = lead_names
                            merged[s.symbol] = s
                    ordered = sorted(
                        merged.values(),
                        key=lambda s: (
                            int(s.technical.get("sector_order", 999))
                            if (isinstance(s.technical, dict) and s.technical.get("sector_name"))
                            else 999,
                            -float(s.score),
                            -float(s.tech_score),
                            -float(s.change_pct),
                            -int(s.volume),
                        ),
                    )
                    snap = ScanSnapshot(
                        label=label,
                        scanned_at=now,
                        stocks=ordered[: max(1, target_top_n)],
                        source=f"sector+{base_snap.source}",
                    )
            else:
                snap = self.screener.scan(
                    top_n=target_top_n,
                    label=label,
                    min_volume=min_volume,
                    min_return_pct=min_return_pct,
                )
            day = self.today_str()
            key = (day, label)

            # Right at 09:00:00 market open, exchange rankings can momentarily
            # reset to 0 rows. Retry up to 5 times before finalizing an empty scan.
            if scheduled and not snap.stocks:
                retries = self._empty_scan_retries.get(key, 0) + 1
                self._empty_scan_retries[key] = retries
                self._empty_scan_last_ts[key] = self.now()
                if retries <= 5:
                    self._last_event = f"{label} 스캔 0종목 — 장 개시 직후 재시도 대기 ({retries}/5)"
                    _log.info(
                        "Scheduled %s scan (%s) returned 0 stocks; will retry (%d/5)",
                        label, snap.source, retries,
                    )
                    return snap

            self.store.save(snap, date_str=day)
            self._completed_scans.add(key)
            self._empty_scan_retries.pop(key, None)
            self._empty_scan_last_ts.pop(key, None)
            self._last_event = f"{label} TOP {len(snap.stocks)} 스캔 완료 ({snap.source})"
            _log.info(
                "Completed %s scan (%s): %d stocks found",
                label, snap.source, len(snap.stocks),
            )
            if self.notifier and self.notifier.enabled:
                if notify is False:
                    should_notify = False
                elif notify is True or label == "manual":
                    should_notify = True
                else:
                    # Send automatic surge-list Telegram alert ONLY ONCE per day
                    # at regular trading start (never spam every 60s during intraday).
                    should_notify = (
                        not is_pre_market
                        and day not in self._scan_notified_dates
                        and bool(snap.stocks)
                    )
                if should_notify:
                    self.notifier.notify_scan(snap)
                    if label != "manual":
                        self._scan_notified_dates.add(day)
                        self._persist_daystate()
            return snap

    def get_today_scans(self) -> Dict[str, Optional[ScanSnapshot]]:
        day = self.today_str()
        first_lbl = self.first_scan_label
        second_lbl = self.second_scan_label
        prescan_lbl = self.afternoon_prescan_label
        afternoon_lbl = self.afternoon_buy_label
        return {
            "first": self.store.get(first_lbl, day),
            "second": self.store.get(second_lbl, day),
            "afternoon_prescan": self.store.get(prescan_lbl, day) if prescan_lbl else None,
            "afternoon": self.store.get(afternoon_lbl, day) if afternoon_lbl else None,
            "manual": self.store.get("manual", day),
            "latest": self.store.latest(),
        }

    def get_momentum_candidates(
        self, max_picks: Optional[int] = None
    ) -> List[ScreenedStock]:
        """Return ranked buy candidates comparing 08:00 vs 09:00 scans."""
        day = self.today_str()
        scan_first = self.store.get(self.first_scan_label, day)
        scan_second = self.store.get(self.second_scan_label, day)
        if scan_second is None:
            scan_second = self.store.get("manual", day)
        return compare_scans(
            scan_first=scan_first,
            scan_second=scan_second,
            max_picks=max_picks,
            require_both_scans=self.config.require_both_scans,
        )

    def get_afternoon_candidates(
        self, max_picks: Optional[int] = None
    ) -> List[ScreenedStock]:
        """Return ranked afternoon buy candidates comparing 12:30 prescan -> 13:00 scan.

        Falls back to comparing against the morning 2nd scan when no midday
        prescan snapshot exists.
        """
        day = self.today_str()
        afternoon_lbl = self.afternoon_buy_label or "13:00"
        prescan_lbl = self.afternoon_prescan_label
        scan_base = self.store.get(prescan_lbl, day) if prescan_lbl else None
        if scan_base is None:
            scan_base = self.store.get(self.second_scan_label, day)
        scan_afternoon = self.store.get(afternoon_lbl, day)
        if scan_afternoon is None:
            scan_afternoon = self.store.get("manual", day)
        if scan_afternoon is None:
            return []
        return compare_scans(
            scan_first=scan_base,
            scan_second=scan_afternoon,
            max_picks=max_picks,
            require_both_scans=False,
        )

    # -- 3. Order Execution (Buy / Sell) ---------------------------------
    def buy_symbol(
        self,
        symbol: str,
        price: Optional[float] = None,
        name: str = "",
        quantity: Optional[int] = None,
        reason: str = "SURGE_BUY",
        slots: int = 1,
        max_order_value: Optional[float] = None,
        prefetched_quote: Optional[Dict[str, float]] = None,
    ) -> DayTradeRecord:
        """Size, risk-check, and submit a BUY order for *symbol*."""
        with self._lock:
            sym = symbol.strip().upper()
            account = self._safe_account()
            positions = self._safe_positions()
            self.sync_long_term_holdings(positions)

            if sym in self.long_term_symbols:
                rec = DayTradeRecord(
                    timestamp=self.now(),
                    symbol=sym,
                    name=name or (positions[sym].name if sym in positions else ""),
                    side=Side.BUY,
                    quantity=0,
                    price=price or 0.0,
                    status=OrderStatus.REJECTED,
                    reason=f"{reason}: 기존 장기보유 종목 (당일매매 제외)",
                )
                self.trade_log.append(rec)
                return rec

            live_quote = (
                dict(prefetched_quote)
                if (isinstance(prefetched_quote, dict) and prefetched_quote.get("price"))
                else self._lookup_broker_quote(sym)
            )
            ref_price = live_quote.get("price") if live_quote.get("price") else price
            if ref_price is None or ref_price <= 0:
                ref_price = self._lookup_price(sym)
            if ref_price is None or ref_price <= 0:
                rec = DayTradeRecord(
                    timestamp=self.now(),
                    symbol=sym,
                    name=name,
                    side=Side.BUY,
                    quantity=0,
                    price=0.0,
                    status=OrderStatus.REJECTED,
                    reason=f"{reason}: 현재가 조회 실패",
                )
                self.trade_log.append(rec)
                return rec

            use_limit = (getattr(self.config, "order_type", "limit") or "limit").lower() == "limit"
            slippage_pct = max(0.0, float(getattr(self.config, "slippage_pct", 0.008)))
            buy_offset = getattr(self.config, "buy_limit_offset_pct", None)
            limit_price: Optional[float] = None
            sizing_price = float(ref_price)
            if use_limit:
                if buy_offset is not None:
                    limit_price = compute_buy_limit_price(
                        symbol=sym,
                        ref_price=ref_price,
                        offset_pct=float(buy_offset),
                        upper_limit=live_quote.get("upper_limit"),
                        lower_limit=live_quote.get("lower_limit"),
                    )
                else:
                    limit_price = compute_marketable_limit_price(
                        symbol=sym,
                        ref_price=ref_price,
                        side=Side.BUY,
                        slippage_pct=slippage_pct,
                        upper_limit=live_quote.get("upper_limit"),
                        lower_limit=live_quote.get("lower_limit"),
                    )
                sizing_price = limit_price

            order_type = OrderType.LIMIT if use_limit else OrderType.MARKET
            buyable = self._lookup_broker_buyable(
                sym, limit_price if use_limit else None, order_type
            )
            sizing_account = account
            broker_buyable_qty: Optional[int] = None
            broker_ord_psbl_cash: Optional[float] = None
            if isinstance(buyable, dict):
                raw_nrcvb_amt = buyable.get("nrcvb_buy_amt")
                raw_ord_cash = buyable.get("ord_psbl_cash")
                if raw_ord_cash is not None:
                    broker_ord_psbl_cash = max(0.0, float(raw_ord_cash))
                broker_cash: Optional[float] = None
                if raw_nrcvb_amt is not None:
                    broker_cash = max(0.0, float(raw_nrcvb_amt))
                elif broker_ord_psbl_cash is not None:
                    broker_cash = broker_ord_psbl_cash
                if broker_cash is not None:
                    sizing_account = AccountState(
                        cash=broker_cash,
                        equity=account.equity,
                        currency=account.currency,
                    )
                raw_qty = buyable.get("nrcvb_buy_qty")
                if raw_qty is not None:
                    broker_buyable_qty = max(0, int(raw_qty))

            effective_order_cap = (
                max_order_value
                if (max_order_value is not None and max_order_value > 0)
                else self.config.max_order_value
            )
            if quantity is not None and int(quantity) > 0:
                qty = int(quantity)
            else:
                qty = self.risk.calculate_buy_quantity(
                    sizing_price,
                    sizing_account,
                    slots=slots,
                    max_order_value=effective_order_cap,
                )
                if broker_buyable_qty is not None:
                    if qty > broker_buyable_qty:
                        _log.info(
                            "Capping %s BUY qty %d -> %d via broker buyable inquiry "
                            "(balance_cash=%.0f, nrcvb_amt=%.0f)",
                            sym, qty, broker_buyable_qty, account.cash, sizing_account.cash,
                        )
                        qty = broker_buyable_qty
                    elif (
                        qty == 0
                        and broker_buyable_qty >= 1
                        and slots == 1
                        and (effective_order_cap is None or effective_order_cap >= sizing_price)
                        and (
                            self.config.max_position_pct <= 0
                            or account.equity <= 0
                            or account.equity * self.config.max_position_pct >= sizing_price
                        )
                    ):
                        # Broker explicitly confirmed >=1 no-margin share is affordable
                        qty = 1
            if qty <= 0:
                rec = DayTradeRecord(
                    timestamp=self.now(),
                    symbol=sym,
                    name=name,
                    side=Side.BUY,
                    quantity=0,
                    price=sizing_price,
                    status=OrderStatus.REJECTED,
                    reason=f"{reason}: 주문 가능 수량 부족 (예수금/한도 확인)",
                )
                self.trade_log.append(rec)
                return rec

            order = Order(
                symbol=sym,
                side=Side.BUY,
                quantity=qty,
                order_type=order_type,
                limit_price=limit_price,
            )
            order._reference_price = sizing_price  # type: ignore[attr-defined]
            if effective_order_cap is not None and effective_order_cap > 0:
                order._max_order_value = effective_order_cap  # type: ignore[attr-defined]

            # Evaluate MAX_POSITIONS strictly against day-trading positions,
            # so existing long-term holdings do NOT block new day-trade entries.
            eval_account = sizing_account
            if (
                broker_buyable_qty is not None
                and order.quantity <= broker_buyable_qty
                and broker_ord_psbl_cash is not None
                and broker_ord_psbl_cash > sizing_account.cash
            ):
                eval_account = AccountState(
                    cash=broker_ord_psbl_cash,
                    equity=account.equity,
                    currency=account.currency,
                )
            day_positions = self._daytrade_positions(positions)
            decision = self.risk.evaluate(order, eval_account, day_positions)
            if not decision.approved:
                rec = DayTradeRecord(
                    timestamp=self.now(),
                    symbol=sym,
                    name=name,
                    side=Side.BUY,
                    quantity=qty,
                    price=ref_price,
                    status=OrderStatus.REJECTED,
                    reason=f"{reason}: 리스크 거절 ({decision.reason})",
                )
                self.trade_log.append(rec)
                return rec

            if self.config.dry_run:
                order_desc = (
                    f"지정가 {limit_price:,.0f}원 (현재가 {ref_price:,.0f}원)"
                    if limit_price is not None
                    else f"시장가 (현재가 {ref_price:,.0f}원)"
                )
                rec = DayTradeRecord(
                    timestamp=self.now(),
                    symbol=sym,
                    name=name,
                    side=Side.BUY,
                    quantity=order.quantity,
                    price=limit_price if limit_price is not None else ref_price,
                    status=OrderStatus.PENDING,
                    reason=f"[DRY_RUN] {reason} | {order_desc}",
                )
                self.trade_log.append(rec)
                self._last_event = f"[DRY_RUN] 매수 시뮬레이션: {name or sym} {order.quantity}주 ({order_desc})"
                _log.info(
                    "[DRY_RUN] Would BUY %dx %s (%s) @ %s (%s)",
                    order.quantity, sym, name, order_desc, reason,
                )
                return rec

            filled = self.broker.place_order(order)
            retry_attempts = 0
            while (
                filled.status is OrderStatus.REJECTED
                and quantity is None
                and order.quantity > 1
                and retry_attempts < 2
                and self._is_insufficient_cash_error(filled.error)
            ):
                retry_attempts += 1
                fresh_buyable = self._lookup_broker_buyable(
                    sym, limit_price if use_limit else None, order.order_type
                )
                fresh_qty: Optional[int] = None
                if isinstance(fresh_buyable, dict) and fresh_buyable.get("nrcvb_buy_qty") is not None:
                    fresh_qty = max(0, int(fresh_buyable["nrcvb_buy_qty"]))
                if fresh_qty is not None and fresh_qty < order.quantity:
                    next_qty = fresh_qty
                else:
                    next_qty = min(order.quantity - 1, max(1, int(order.quantity * 0.96)))
                if next_qty <= 0 or next_qty >= order.quantity:
                    break
                _log.warning(
                    "BUY %s rejected for insufficient cash (%s); retrying with reduced qty %d -> %d (%d/2)",
                    sym, filled.error, order.quantity, next_qty, retry_attempts,
                )
                order = Order(
                    symbol=sym,
                    side=Side.BUY,
                    quantity=next_qty,
                    order_type=order.order_type,
                    limit_price=limit_price,
                )
                order._reference_price = sizing_price  # type: ignore[attr-defined]
                if effective_order_cap is not None and effective_order_cap > 0:
                    order._max_order_value = effective_order_cap  # type: ignore[attr-defined]
                filled = self.broker.place_order(order)
            fill_price = filled.filled_price or ref_price
            if filled.status in (OrderStatus.FILLED, OrderStatus.PENDING):
                self.day_symbols[sym] = name or sym
                self._position_entry_times.setdefault(sym, self.now())
                set_name = getattr(self.broker, "set_symbol_name", None)
                if callable(set_name) and name:
                    set_name(sym, name)
                if (
                    filled.status is OrderStatus.PENDING
                    and order.order_type is OrderType.LIMIT
                    and filled.order_id
                ):
                    self._pending_buy_orders[filled.order_id] = {
                        "order_id": filled.order_id,
                        "symbol": sym,
                        "name": name or sym,
                        "quantity": order.quantity,
                        "limit_price": limit_price or fill_price,
                        "submitted_at": self.now(),
                    }
                self._persist_daystate()

            rec = DayTradeRecord(
                timestamp=self.now(),
                symbol=sym,
                name=name or sym,
                side=Side.BUY,
                quantity=order.quantity,
                price=fill_price,
                status=filled.status,
                order_id=filled.order_id,
                reason=filled.error or reason,
            )
            self.trade_log.append(rec)
            self._last_event = f"매수 주문 ({filled.status.value}): {name or sym} {order.quantity}주"
            return rec

    def sell_symbol(
        self,
        symbol: str,
        quantity: Optional[int] = None,
        price: Optional[float] = None,
        reason: str = "MANUAL_SELL",
        allow_long_term: bool = False,
        force_market: bool = False,
        exchange_id: str = "",
    ) -> DayTradeRecord:
        """Risk-check and submit a SELL order for a held *symbol*."""
        with self._lock:
            sym = symbol.strip().upper()
            account = self._safe_account()
            positions = self._safe_positions()
            self.sync_long_term_holdings(positions)

            if sym in self.long_term_symbols and not allow_long_term:
                lt_name = positions[sym].name if sym in positions else ""
                rec = DayTradeRecord(
                    timestamp=self.now(),
                    symbol=sym,
                    name=lt_name,
                    side=Side.SELL,
                    quantity=0,
                    price=price or 0.0,
                    status=OrderStatus.REJECTED,
                    reason=f"{reason}: 기존 장기보유 종목 (당일매매 제외)",
                )
                self.trade_log.append(rec)
                return rec
            pos = positions.get(sym)

            if pos is None or pos.quantity <= 0:
                rec = DayTradeRecord(
                    timestamp=self.now(),
                    symbol=sym,
                    name=self.day_symbols.get(sym, ""),
                    side=Side.SELL,
                    quantity=0,
                    price=0.0,
                    status=OrderStatus.REJECTED,
                    reason=f"{reason}: 보유 수량 없음",
                )
                self.trade_log.append(rec)
                return rec

            sell_qty = min(int(quantity), pos.quantity) if quantity else pos.quantity
            live_quote = self._lookup_broker_quote(sym)
            ref_price = (
                live_quote.get("price")
                if live_quote.get("price")
                else (price if (price and price > 0) else _resolve_live_price(pos, self.data_provider))
            )
            name = pos.name or self.day_symbols.get(sym, "")

            eff_excg = (exchange_id or "").strip().upper()
            if not eff_excg and self._is_nxt_aftermarket_now():
                eff_excg = "NXT"

            slippage_pct = max(0.0, float(getattr(self.config, "slippage_pct", 0.008)))
            if eff_excg == "NXT":
                # NXT after-market only supports LIMIT orders; use wider marketable-limit
                # slippage for urgent exits (SL / 19:50 liquidation).
                use_limit = True
                if force_market:
                    slippage_pct = max(slippage_pct, 0.015)
            else:
                use_limit = (
                    not force_market
                    and (getattr(self.config, "order_type", "limit") or "limit").lower() == "limit"
                )
            limit_price: Optional[float] = None
            if use_limit and ref_price > 0:
                limit_price = compute_marketable_limit_price(
                    symbol=sym,
                    ref_price=ref_price,
                    side=Side.SELL,
                    slippage_pct=slippage_pct,
                    upper_limit=live_quote.get("upper_limit"),
                    lower_limit=live_quote.get("lower_limit"),
                )

            order = Order(
                symbol=sym,
                side=Side.SELL,
                quantity=sell_qty,
                order_type=OrderType.LIMIT if (use_limit and limit_price is not None) else OrderType.MARKET,
                limit_price=limit_price,
            )
            order._reference_price = ref_price  # type: ignore[attr-defined]
            if eff_excg in ("KRX", "NXT", "SOR"):
                order._exchange_id = eff_excg  # type: ignore[attr-defined]

            # Evaluate SELL against full positions when allow_long_term=True,
            # otherwise strictly against day-trading positions.
            eval_positions = positions if allow_long_term else self._daytrade_positions(positions)
            decision = self.risk.evaluate(order, account, eval_positions)
            if not decision.approved:
                rec = DayTradeRecord(
                    timestamp=self.now(),
                    symbol=sym,
                    name=name,
                    side=Side.SELL,
                    quantity=sell_qty,
                    price=ref_price,
                    status=OrderStatus.REJECTED,
                    reason=f"{reason}: 리스크 거절 ({decision.reason})",
                )
                self.trade_log.append(rec)
                return rec

            pnl = (ref_price - pos.avg_price) * order.quantity if pos.avg_price > 0 else 0.0
            ret_pct = (
                ((ref_price - pos.avg_price) / pos.avg_price * 100.0)
                if pos.avg_price > 0
                else 0.0
            )

            if self.config.dry_run:
                rec = DayTradeRecord(
                    timestamp=self.now(),
                    symbol=sym,
                    name=name,
                    side=Side.SELL,
                    quantity=order.quantity,
                    price=ref_price,
                    status=OrderStatus.PENDING,
                    reason=f"[DRY_RUN] {reason}",
                    pnl=pnl,
                    return_pct=ret_pct,
                )
                self.trade_log.append(rec)
                self._last_event = f"[DRY_RUN] 매도 시뮬레이션: {name or sym} {order.quantity}주 ({reason})"
                return rec

            filled = self.broker.place_order(order)
            fill_price = filled.filled_price or ref_price
            if filled.status in (OrderStatus.FILLED, OrderStatus.PENDING) and filled.order_id:
                get_fill_px = getattr(self.broker, "get_order_fill_price", None)
                if callable(get_fill_px):
                    try:
                        actual_px = get_fill_px(
                            filled.order_id,
                            trade_date=self.now().strftime("%Y%m%d"),
                        )
                        if actual_px is not None and float(actual_px) > 0:
                            fill_price = float(actual_px)
                    except Exception as exc:
                        _log.debug("get_order_fill_price failed for %s: %s", filled.order_id, exc)
            realized_pnl = (fill_price - pos.avg_price) * order.quantity if pos.avg_price > 0 else 0.0
            realized_ret = (
                ((fill_price - pos.avg_price) / pos.avg_price * 100.0)
                if pos.avg_price > 0
                else 0.0
            )

            if filled.status == OrderStatus.FILLED and order.quantity >= pos.quantity:
                self.day_symbols.pop(sym, None)
                self._morning_symbols.discard(sym)
                self._split_addon_plans.pop(sym, None)
                self._clear_symbol_exit_state(sym)
                self._no_stoploss_symbols.discard(sym)
                self._carryover_active_symbols.discard(sym)
                self._carryover_plans.pop(sym, None)
                self._position_peak_prices.pop(sym, None)
                self._position_entry_times.pop(sym, None)
            elif filled.status == OrderStatus.PENDING and order.quantity >= pos.quantity:
                # For PENDING limit sells, only drop from day_symbols if broker confirms 0 shares remain;
                # otherwise keep in day_symbols so unfilled sells are NOT misclassified as long_term_symbols!
                rem_pos = self._safe_positions().get(sym)
                if rem_pos is None or rem_pos.quantity <= 0:
                    self.day_symbols.pop(sym, None)
                    self._morning_symbols.discard(sym)
                    self._split_addon_plans.pop(sym, None)
                    self._clear_symbol_exit_state(sym)
                    self._no_stoploss_symbols.discard(sym)
                    self._carryover_active_symbols.discard(sym)
                    self._carryover_plans.pop(sym, None)
                    self._position_peak_prices.pop(sym, None)
                    self._position_entry_times.pop(sym, None)

            if filled.status in (OrderStatus.FILLED, OrderStatus.PENDING) and not allow_long_term:
                day = self.today_str()
                self._last_exit_at = self.now()
                self._daily_realized_pnl_by_date[day] = (
                    self._daily_realized_pnl_by_date.get(day, 0.0) + realized_pnl
                )
                halted, cum_pnl, cum_pct = self._check_daily_loss_limit(day)
                if halted and self.notifier and self.notifier.enabled:
                    self.notifier.send(
                        f"🛑 [일일 손실 한도 도달 — 당일 신규 매매 중단]\n"
                        f"- 누적 실현손익: {cum_pnl:+,.0f}원 ({cum_pct:+.2f}%)\n"
                        f"- 오늘 추가 진입을 중단합니다."
                    )
                self._persist_daystate()

            rec = DayTradeRecord(
                timestamp=self.now(),
                symbol=sym,
                name=name,
                side=Side.SELL,
                quantity=order.quantity,
                price=fill_price,
                status=filled.status,
                order_id=filled.order_id,
                reason=filled.error or reason,
                pnl=realized_pnl,
                return_pct=realized_ret,
            )
            self.trade_log.append(rec)
            self._last_event = f"매도 주문 ({filled.status.value}): {name or sym} {order.quantity}주 ({reason})"
            return rec

    def _register_split_addon(
        self,
        symbol: str,
        name: str,
        rec: DayTradeRecord,
        total_cap: Optional[float],
        session: str,
        deadline_hhmm: str,
        use_full_cash: bool = False,
    ) -> None:
        """Register a pending 2nd-tranche 50% add-on plan after a 1st split buy."""
        if not bool(getattr(self.config, "split_buy_enabled", False)):
            return
        if rec.status not in (OrderStatus.FILLED, OrderStatus.PENDING) or rec.quantity <= 0 or rec.price <= 0:
            return
        spent = float(rec.price) * int(rec.quantity)
        if total_cap is not None and total_cap > 0:
            remaining = max(0.0, float(total_cap) - spent)
        else:
            ratio = max(0.1, min(0.9, float(getattr(self.config, "split_first_ratio", 0.50))))
            remaining = spent * ((1.0 - ratio) / ratio)
        if not use_full_cash and remaining < float(rec.price) * 0.9:
            return
        sym = symbol.strip().upper()
        self._split_addon_plans[sym] = {
            "symbol": sym,
            "name": name or sym,
            "session": session,
            "entry_price": float(rec.price),
            "first_qty": int(rec.quantity),
            "remaining_budget": round(remaining, 2),
            "use_full_cash": bool(use_full_cash),
            "created_at": self.now(),
            "deadline_hhmm": deadline_hhmm,
            "addon_retries": 0,
        }
        self._persist_daystate()

    def _candidate_est_sizing_price(self, symbol: str, price: float) -> float:
        """Estimate BUY order sizing price (respecting pullback buy offset or marketable limit)."""
        if price <= 0:
            return 0.0
        use_limit = (getattr(self.config, "order_type", "limit") or "limit").lower() == "limit"
        if not use_limit:
            return float(price)
        buy_offset = getattr(self.config, "buy_limit_offset_pct", None)
        if buy_offset is not None:
            return compute_buy_limit_price(
                symbol=symbol,
                ref_price=float(price),
                offset_pct=float(buy_offset),
            )
        slippage_pct = max(0.0, float(getattr(self.config, "slippage_pct", 0.008)))
        return compute_marketable_limit_price(
            symbol=symbol,
            ref_price=float(price),
            side=Side.BUY,
            slippage_pct=slippage_pct,
        )

    def _tranche_order_cap(
        self, total_cap: Optional[float], account: AccountState, slots: int
    ) -> Tuple[Optional[float], Optional[float]]:
        """Return ``(effective_total_cap, first_tranche_cap)`` respecting ``split_buy_enabled``."""
        eff_total = total_cap if (total_cap is not None and total_cap > 0) else self.config.max_order_value
        if eff_total is not None and eff_total <= 0:
            eff_total = None
        if not bool(getattr(self.config, "split_buy_enabled", False)):
            return (eff_total, eff_total)
        ratio = max(0.1, min(0.9, float(getattr(self.config, "split_first_ratio", 0.50))))
        if eff_total is None or eff_total <= 0:
            usable_cash = self.risk._usable_cash(account.cash)
            budget = usable_cash / max(1, int(slots))
            if self.config.max_position_pct > 0 and account.equity > 0:
                budget = min(budget, account.equity * self.config.max_position_pct)
            eff_total = max(0.0, budget)
        return (eff_total, round(eff_total * ratio, 2))

    def _passes_entry_filter(self, cand: ScreenedStock) -> Tuple[bool, str]:
        """Verify intraday 1m anti-fakeout quality right before buying *cand*."""
        if not bool(getattr(self.config, "entry_filter_enabled", False)):
            return (True, "")
        sym = cand.symbol.strip().upper()
        stale_high_win = int(getattr(self.config, "entry_stale_high_window_minutes", 0) or 0)
        bars = self._fetch_intraday_bars(sym, limit=max(30, stale_high_win))
        quote = self._lookup_broker_quote(sym)
        q_ts = time.monotonic()
        live_price = quote.get("price") if quote.get("price") else cand.price
        eff_prev = quote.get("prev_close") or (
            cand.prev_close if getattr(cand, "prev_close", 0.0) and cand.prev_close > 0 else None
        )
        max_pb = float(getattr(self.config, "entry_max_pullback_from_high_pct", 2.5) or 2.5)
        min_pb = float(getattr(self.config, "entry_min_pullback_from_high_pct", 0.0) or 0.0)
        max_spike = float(getattr(self.config, "entry_max_recent_spike_pct", 0.0) or 0.0)
        max_vwap_ext = float(getattr(self.config, "entry_max_vwap_stretch_pct", 0.0) or 0.0)
        max_zero_vol = float(getattr(self.config, "entry_max_zero_vol_ratio", 0.0) or 0.0)
        gap_exh_min_gap = float(getattr(self.config, "entry_gap_exhaustion_min_gap_pct", 0.0) or 0.0)
        gap_exh_max_intra = float(getattr(self.config, "entry_gap_exhaustion_max_intraday_pct", 2.0) or 2.0)
        check: EntryQualityAnalysis = analyze_intraday_entry_quality(
            bars=bars,
            current_price=float(live_price),
            day_open=quote.get("open"),
            day_high=quote.get("high"),
            prev_close=eff_prev,
            max_pullback_from_high_pct=max_pb,
            min_pullback_from_high_pct=min_pb,
            max_recent_spike_pct=max_spike,
            max_vwap_stretch_pct=max_vwap_ext,
            max_zero_vol_ratio=max_zero_vol,
            gap_exhaustion_min_gap_pct=gap_exh_min_gap,
            gap_exhaustion_max_intraday_pct=gap_exh_max_intra,
            stale_high_window_bars=stale_high_win,
        )
        if check.passed and quote:
            self._recent_filter_quotes[sym] = (q_ts, dict(quote))
        if not check.passed:
            _log.info(
                "Entry fakeout filter rejected %s (%s): %s",
                sym, cand.name, check.summary,
            )
        return (check.passed, check.summary)

    def _pop_fresh_filter_quote(self, symbol: str, max_age_sec: float = 2.0) -> Optional[Dict[str, float]]:
        entry = self._recent_filter_quotes.pop(symbol.strip().upper(), None)
        if entry is not None and (time.monotonic() - entry[0]) < max_age_sec:
            return entry[1]
        return None

    def execute_morning_buys(
        self, candidates: Optional[Sequence[ScreenedStock]] = None
    ) -> List[DayTradeRecord]:
        """Auto-buy the top momentum candidates after the 09:00 scan (supports 50/50 split entry)."""
        with self._lock:
            picks = (
                list(candidates)
                if candidates is not None
                else self.get_momentum_candidates(max_picks=max(self.config.top_n, self.config.max_buy_count * 3))
            )
            if not picks:
                self._last_event = "매수 후보 종목 없음"
                return []

            positions = self._safe_positions()
            self.sync_long_term_holdings(positions)
            account = self._safe_account()
            max_price = getattr(self.config, "max_price", None)
            max_slots = max(1, self.config.max_buy_count)
            session_order_cap = self.config.max_order_value
            _, est_first_cap = self._tranche_order_cap(session_order_cap, account, max_slots)

            eligible = [
                c
                for c in picks
                if c.symbol.strip().upper() not in self.long_term_symbols
                and (c.symbol not in positions or positions[c.symbol].quantity <= 0)
                and (max_price is None or max_price <= 0 or c.price <= max_price)
            ]
            affordable = [
                c
                for c in eligible
                if self.risk.calculate_buy_quantity(
                    self._candidate_est_sizing_price(c.symbol, c.price),
                    account,
                    slots=max_slots,
                    max_order_value=est_first_cap,
                )
                >= 1
            ]
            to_buy: List[ScreenedStock] = []
            rejected_notes: List[str] = []
            for cand in affordable:
                ok_entry, note = self._passes_entry_filter(cand)
                if ok_entry:
                    to_buy.append(cand)
                    if len(to_buy) >= max_slots:
                        break
                elif note:
                    rejected_notes.append(f"{cand.name or cand.symbol}: {note}")

            if not to_buy:
                if rejected_notes:
                    self._buy_executed_dates.add(self.today_str())
                    self._last_event = f"오전 뻥카 필터 전체 차단 ({rejected_notes[0]})"
                else:
                    self._last_event = "추천 종목 이미 보유 중 또는 예수금/주가 상한 초과"
                return []

            split_on = bool(getattr(self.config, "split_buy_enabled", False))
            first_pct = int(round(float(getattr(self.config, "split_first_ratio", 0.50)) * 100))
            deadline = self.morning_exit_label or self.config.liquidation_time
            use_full_cash = session_order_cap is None or session_order_cap <= 0

            records: List[DayTradeRecord] = []
            total_slots = max(1, len(to_buy))
            remaining_slots = total_slots
            batch_account = self._account_excluding_reserved_addons(account)
            for cand in to_buy:
                if split_on:
                    total_cap, first_cap = self._tranche_order_cap(
                        session_order_cap, batch_account, total_slots
                    )
                    call_slots = 1
                else:
                    total_cap, first_cap = self._tranche_order_cap(
                        session_order_cap, account, remaining_slots
                    )
                    call_slots = remaining_slots
                prefix = f"[1차 {first_pct}%] " if split_on else ""
                tag = (
                    f"{prefix}8시→9시 연속급등 (+{cand.change_pct:.2f}%, Δ{cand.momentum_delta_pct:+.2f}%p)"
                    if cand.matched_both_scans and cand.momentum_delta_pct is not None
                    else f"{prefix}9시 급등주 (+{cand.change_pct:.2f}%, 거래량 {cand.volume:,d})"
                )
                rec = self.buy_symbol(
                    symbol=cand.symbol,
                    price=cand.price,
                    name=cand.name,
                    reason=tag,
                    slots=call_slots,
                    max_order_value=first_cap,
                    prefetched_quote=self._pop_fresh_filter_quote(cand.symbol),
                )
                records.append(rec)
                if rec.status in (OrderStatus.FILLED, OrderStatus.PENDING) and rec.quantity > 0:
                    sym = cand.symbol.strip().upper()
                    self._morning_symbols.add(sym)
                    self._register_split_addon(
                        symbol=sym,
                        name=cand.name,
                        rec=rec,
                        total_cap=total_cap,
                        session="morning",
                        deadline_hhmm=deadline,
                        use_full_cash=use_full_cash,
                    )
                    if not split_on and remaining_slots > 1:
                        account = self._safe_account()
                remaining_slots = max(1, remaining_slots - 1)

            self._buy_executed_dates.add(self.today_str())
            if records and self.notifier and self.notifier.enabled:
                title = "아침 급등주 1차 분할매수(50%)" if split_on else "아침 급등주 자동매수"
                self.notifier.notify_trades(title, records)
            return records

    def _can_run_afternoon_buy(self) -> Tuple[bool, str]:
        """Verify afternoon entry preconditions: morning buys sold out AND cash available."""
        positions = self._safe_positions()
        self.sync_long_term_holdings(positions)
        open_morning = [
            sym
            for sym in self._morning_symbols
            if sym in positions and positions[sym].quantity > 0
        ]
        if open_morning:
            return (False, f"오전 매수 종목 미매도 ({','.join(open_morning)}) — 오후 매수 보류")
        account = self._safe_account()
        min_cash = max(1.0, float(getattr(self.config, "min_price", 1_000.0) or 1_000.0))
        if account.cash < min_cash:
            return (False, f"예수금 부족 ({account.cash:,.0f}원) — 오후 매수 생략")
        return (True, "OK")

    def execute_afternoon_buys(
        self,
        candidates: Optional[Sequence[ScreenedStock]] = None,
        mark_done_on_empty: bool = True,
    ) -> List[DayTradeRecord]:
        """Auto-buy top momentum candidates during the afternoon window (13:00~14:00 KST)."""
        with self._lock:
            day = self.today_str()
            label = self.afternoon_buy_label or "13:00"
            allowed, gate_reason = self._can_run_afternoon_buy()
            if not allowed:
                self._last_event = gate_reason
                return []

            cfg_count = int(getattr(self.config, "afternoon_max_buy_count", 0) or 0)
            max_count = cfg_count if cfg_count > 0 else max(1, self.config.max_buy_count)
            order_cap = (
                getattr(self.config, "afternoon_max_order_value", None)
                or self.config.max_order_value
            )

            picks = (
                list(candidates)
                if candidates is not None
                else self.get_afternoon_candidates(max_picks=max(self.config.top_n, max_count * 3))
            )
            if not picks:
                if mark_done_on_empty:
                    self._afternoon_buy_executed_dates.add(day)
                self._last_event = f"오후({label}) 매수 후보 종목 없음"
                return []

            positions = self._safe_positions()
            self.sync_long_term_holdings(positions)
            account = self._safe_account()
            stopped_today = self._stopped_out_by_date.get(day, set())
            max_price = getattr(self.config, "max_price", None)
            _, est_first_cap = self._tranche_order_cap(order_cap, account, max_count)

            eligible = [
                c
                for c in picks
                if c.symbol.strip().upper() not in self.long_term_symbols
                and c.symbol.strip().upper() not in stopped_today
                and (c.symbol not in positions or positions[c.symbol].quantity <= 0)
                and (max_price is None or max_price <= 0 or c.price <= max_price)
            ]
            affordable = [
                c
                for c in eligible
                if self.risk.calculate_buy_quantity(
                    self._candidate_est_sizing_price(c.symbol, c.price),
                    account,
                    slots=max_count,
                    max_order_value=est_first_cap,
                )
                >= 1
            ]
            to_buy: List[ScreenedStock] = []
            rejected_notes: List[str] = []
            for cand in affordable:
                ok_entry, note = self._passes_entry_filter(cand)
                if ok_entry:
                    to_buy.append(cand)
                    if len(to_buy) >= max_count:
                        break
                elif note:
                    rejected_notes.append(f"{cand.name or cand.symbol}: {note}")

            if not to_buy:
                if mark_done_on_empty:
                    self._afternoon_buy_executed_dates.add(day)
                if rejected_notes:
                    self._last_event = f"오후({label}) 뻥카 필터 차단 — 재스캔 대기 ({rejected_notes[0]})"
                else:
                    self._last_event = f"오후({label}) 신규 매수 대상 종목 없음 (보유/손절/예수금 제외)"
                return []

            split_on = bool(getattr(self.config, "split_buy_enabled", False))
            first_pct = int(round(float(getattr(self.config, "split_first_ratio", 0.50)) * 100))
            use_full_cash = order_cap is None or order_cap <= 0

            records: List[DayTradeRecord] = []
            total_slots = max(1, len(to_buy))
            remaining_slots = total_slots
            batch_account = self._account_excluding_reserved_addons(account)
            base_lbl = (
                self.afternoon_prescan_label
                if (self.afternoon_prescan_label and self.store.get(self.afternoon_prescan_label, day) is not None)
                else self.second_scan_label
            )
            for cand in to_buy:
                if split_on:
                    total_cap, first_cap = self._tranche_order_cap(
                        order_cap, batch_account, total_slots
                    )
                    call_slots = 1
                else:
                    total_cap, first_cap = self._tranche_order_cap(
                        order_cap, account, remaining_slots
                    )
                    call_slots = remaining_slots
                prefix = f"[1차 {first_pct}%] " if split_on else ""
                tag = (
                    f"{prefix}{base_lbl}→{label} 오후가속 (+{cand.change_pct:.2f}%, Δ{cand.momentum_delta_pct:+.2f}%p)"
                    if cand.matched_both_scans and cand.momentum_delta_pct is not None
                    else f"{prefix}오후({label}) 급등주 (+{cand.change_pct:.2f}%, 거래량 {cand.volume:,d})"
                )
                rec = self.buy_symbol(
                    symbol=cand.symbol,
                    price=cand.price,
                    name=cand.name,
                    reason=tag,
                    slots=call_slots,
                    max_order_value=first_cap,
                    prefetched_quote=self._pop_fresh_filter_quote(cand.symbol),
                )
                records.append(rec)
                if rec.status in (OrderStatus.FILLED, OrderStatus.PENDING) and rec.quantity > 0:
                    self._register_split_addon(
                        symbol=cand.symbol.strip().upper(),
                        name=cand.name,
                        rec=rec,
                        total_cap=total_cap,
                        session="afternoon",
                        deadline_hhmm="14:50",
                        use_full_cash=use_full_cash,
                    )
                    if not split_on and remaining_slots > 1:
                        account = self._safe_account()
                remaining_slots = max(1, remaining_slots - 1)

            self._afternoon_buy_executed_dates.add(day)
            if records and self.notifier and self.notifier.enabled:
                title = f"오후({label}) 급등주 1차 분할매수(50%)" if split_on else f"오후({label}) 급등주 자동매수"
                self.notifier.notify_trades(title, records)
            return records

    # -- Hybrid AI & Continuous Intraday Helpers -------------------------
    def _record_ai_decision(self, dec: AIDecision) -> None:
        self._ai_recent_decisions.append(dec.to_dict())
        if len(self._ai_recent_decisions) > 30:
            self._ai_recent_decisions = self._ai_recent_decisions[-30:]

    def _ai_can_eval(
        self, stage: str, symbol: str, cooldown_override: Optional[float] = None
    ) -> bool:
        key = (stage, symbol.strip().upper())
        last_ts = self._ai_last_eval_at.get(key)
        cooldown = (
            float(cooldown_override)
            if cooldown_override is not None
            else float(getattr(self.config, "ai_eval_cooldown_seconds", 45) or 45)
        )
        now = self.now()
        if last_ts is not None and (now - last_ts).total_seconds() < cooldown:
            return False
        self._ai_last_eval_at[key] = now
        return True

    def _ai_mode(self) -> str:
        mode = str(getattr(self.config, "ai_intervention_mode", "full") or "full").strip().lower()
        return mode if mode in ("entry_only", "entry_and_sl", "full") else "full"

    def _ai_for_pullback(self) -> bool:
        return bool(self.ai_advisor.enabled and self._ai_mode() == "full")

    def _ai_for_profit_exit(self) -> bool:
        return bool(self.ai_advisor.enabled and self._ai_mode() == "full")

    def _ai_for_soft_sl(self) -> bool:
        return bool(self.ai_advisor.enabled and self._ai_mode() in ("full", "entry_and_sl"))

    def _ai_should_eval_exit(
        self,
        stage: str,
        symbol: str,
        ret_ratio: float,
        *,
        force_now: bool = False,
        urgent_drop_pct: float = 0.015,
    ) -> bool:
        code = symbol.strip().upper()
        prev_hold = self._ai_hold_state.get((stage, code))
        if force_now or (prev_hold is not None and ret_ratio <= prev_hold[1] - urgent_drop_pct):
            self._ai_last_eval_at[(stage, code)] = self.now()
            return True
        return self._ai_can_eval(stage, code)

    def _clear_symbol_exit_state(self, code: str) -> None:
        self._soft_sl_holds.pop(code, None)
        self._soft_sl_notified_at.pop(code, None)
        self._ai_hold_state.pop(("profit_exit", code), None)
        self._ai_hold_state.pop(("soft_sl", code), None)

    def set_no_stoploss(self, symbol: str, enabled: bool = True) -> Dict[str, Any]:
        """Mark or unmark *symbol* to skip SL, TIME_STOP, and EOD liquidation while keeping TP active."""
        with self._lock:
            code = symbol.strip().upper()
            label = self.day_symbols.get(code, code)
            if enabled:
                self._no_stoploss_symbols.add(code)
                self._clear_symbol_exit_state(code)
                self._last_event = f"손절/자동청산 보류 설정: {label}({code})"
            else:
                self._no_stoploss_symbols.discard(code)
                self._last_event = f"손절/자동청산 보류 해제: {label}({code})"
            self._persist_daystate()
            return {
                "symbol": code,
                "enabled": bool(enabled),
                "no_stoploss_symbols": sorted(self._no_stoploss_symbols),
            }

    def schedule_next_day_carryover(
        self, symbol: str, active_date: Optional[str] = None
    ) -> Dict[str, Any]:
        """Protect *symbol* from today's SL/EOD liquidation and hand it to AI/TP/SL management on *active_date*."""
        with self._lock:
            code = symbol.strip().upper()
            today = self.today_str()
            target = (active_date or "").strip() or _next_weekday_str(today)
            label = self.day_symbols.get(code) or code
            self.day_symbols.setdefault(code, label)
            self.long_term_symbols.discard(code)
            self._no_stoploss_symbols.add(code)
            self._clear_symbol_exit_state(code)
            self._carryover_plans[code] = {
                "name": label,
                "from_date": today,
                "active_date": target,
            }
            self._last_event = f"익일({target}) 장중 정리 이월 예약: {label}({code}) (오늘 손절/청산 보류)"
            self._persist_daystate()
            return {
                "symbol": code,
                "name": label,
                "active_date": target,
                "no_stoploss_symbols": sorted(self._no_stoploss_symbols),
                "carryover_plans": dict(self._carryover_plans),
            }

    def _activate_due_carryovers(self, day: str) -> List[str]:
        """Promote any carryover plans whose ``active_date <= day`` into active management."""
        activated: List[str] = []
        for code, plan in list(self._carryover_plans.items()):
            if str(plan.get("active_date") or "") <= day:
                self.day_symbols[code] = str(
                    plan.get("name") or self.day_symbols.get(code) or code
                )
                self.long_term_symbols.discard(code)
                self._no_stoploss_symbols.discard(code)
                self._carryover_active_symbols.add(code)
                self._carryover_plans.pop(code, None)
                self._position_entry_times.pop(code, None)
                self._position_peak_prices.pop(code, None)
                self._clear_symbol_exit_state(code)
                activated.append(code)
        return activated

    def _rollover_day_if_needed(self, day: str) -> None:
        """Roll over overnight scheduler state cleanly when the KST date advances."""
        if day == self._active_date:
            return
        if day > self._active_date:
            planned_codes = set(self._carryover_plans.keys())
            future_carryover = {
                c
                for c, p in self._carryover_plans.items()
                if str(p.get("active_date") or "") > day
            }
            for c in list(self.day_symbols):
                if c not in planned_codes:
                    self.day_symbols.pop(c, None)
            self._no_stoploss_symbols &= future_carryover
            self._carryover_active_symbols.clear()
            activated = self._activate_due_carryovers(day)
            self._active_date = day
            self._persist_daystate()
            if activated:
                _log.info("Activated next-day carryover symbols for %s: %s", day, activated)
                self._last_event = f"이월 보유 종목 당일 관리 시작 ({', '.join(activated)})"
        else:
            self._active_date = day

    def _check_daily_loss_limit(self, day: Optional[str] = None) -> Tuple[bool, float, float]:
        """Return ``(newly_halted, cumulative_pnl, cumulative_pct)``."""
        d = day or self.today_str()
        cum_pnl = float(self._daily_realized_pnl_by_date.get(d, 0.0))
        base = float(self._daily_base_capital_by_date.get(d, 0.0))
        limit_pct = max(0.0, float(getattr(self.config, "daily_loss_limit_pct", 0.07) or 0.0))
        if base <= 0 or limit_pct <= 0:
            return (False, cum_pnl, 0.0)
        cum_pct = (cum_pnl / base) * 100.0
        if cum_pnl <= -(base * limit_pct):
            newly = d not in self._daily_loss_halted_dates
            self._daily_loss_halted_dates.add(d)
            return (newly, cum_pnl, cum_pct)
        return (False, cum_pnl, cum_pct)

    def _can_run_continuous_entry(self) -> Tuple[bool, str]:
        """Verify preconditions for a continuous intraday entry scan/buy."""
        day = self.today_str()
        now = self.now()
        if day in self._daily_loss_halted_dates:
            return (False, "일일 누적 손실 한도 도달 — 당일 신규 진입 중단")

        max_trades = int(getattr(self.config, "max_daily_trades", 3) or 0)
        used_trades = int(self._daily_entry_count_by_date.get(day, 0))
        if max_trades > 0 and used_trades >= max_trades:
            return (False, f"일일 최대 회전 횟수 도달 ({used_trades}/{max_trades}회)")

        cooldown_sec = max(0, int(getattr(self.config, "reentry_cooldown_seconds", 300) or 0))
        if self._last_exit_at is not None and cooldown_sec > 0:
            elapsed = (now - self._last_exit_at).total_seconds()
            if elapsed < cooldown_sec:
                remain = int(cooldown_sec - elapsed)
                return (False, f"재진입 쿨다운 대기 ({remain}초 남음)")

        positions = self._safe_positions()
        self.sync_long_term_holdings(positions)
        open_day = self._daytrade_positions(positions)
        pending_buy_syms = {
            str(info.get("symbol") or "").strip().upper()
            for info in self._pending_buy_orders.values()
            if info.get("symbol")
        }
        active_day_syms = {s.strip().upper() for s in open_day.keys()} | pending_buy_syms
        max_slots = max(1, int(self.config.max_buy_count))
        if len(active_day_syms) >= max_slots:
            return (False, f"당일매매 종목 보유/미체결 대기 중 ({','.join(sorted(active_day_syms))})")

        account = self._safe_account()
        min_cash = max(1.0, float(getattr(self.config, "min_price", 1_000.0) or 1_000.0))
        if self.risk._usable_cash(account.cash) < min_cash:
            return (False, f"예수금 부족 ({account.cash:,.0f}원)")
        return (True, "OK")

    def execute_continuous_entry(
        self, candidates: Optional[Sequence[ScreenedStock]] = None
    ) -> List[DayTradeRecord]:
        """Scan for early-breakout surge candidates and consult AIAdvisor on 1m bars."""
        with self._lock:
            day = self.today_str()
            now = self.now()
            allowed, gate_reason = self._can_run_continuous_entry()
            if not allowed:
                self._last_event = gate_reason
                return []

            self._continuous_last_scan_at = now
            if candidates is not None:
                picks = list(candidates)
            else:
                scan_top = max(int(self.config.top_n), 20)
                snap = self.run_scan(label="intraday", top_n=scan_top, scheduled=False)
                picks = list(snap.stocks)

            if not picks:
                self._last_event = "장중 상시 스캔: 조건 충족 후보 없음"
                return []

            positions = self._safe_positions()
            self.sync_long_term_holdings(positions)
            account = self._safe_account()
            stopped_today = self._stopped_out_by_date.get(day, set())
            max_price = getattr(self.config, "max_price", None)
            open_day = self._daytrade_positions(positions)
            pending_buy_syms = {
                str(info.get("symbol") or "").strip().upper()
                for info in self._pending_buy_orders.values()
                if info.get("symbol")
            }
            active_day_syms = {s.strip().upper() for s in open_day.keys()} | pending_buy_syms
            open_slots = max(0, int(self.config.max_buy_count) - len(active_day_syms))
            if open_slots <= 0:
                self._last_event = f"당일매매 슬롯 사용 중 ({','.join(sorted(active_day_syms))})"
                return []
            session_order_cap = self.config.max_order_value
            _, est_first_cap = self._tranche_order_cap(session_order_cap, account, open_slots)

            min_tval = max(0.0, float(getattr(self.config, "min_trading_value", 0.0) or 0.0))
            max_sec_rank = max(0, int(getattr(self.config, "sector_max_rank", 0) or 0))
            eligible: List[Tuple[int, ScreenedStock]] = []
            for rank_idx, c in enumerate(picks, start=1):
                code = c.symbol.strip().upper()
                if code in self.long_term_symbols or code in stopped_today or code in pending_buy_syms:
                    continue
                if c.symbol in positions and positions[c.symbol].quantity > 0:
                    continue
                if max_price is not None and max_price > 0 and c.price > max_price:
                    continue
                if min_tval > 0:
                    est_tval = float(c.trading_value) if float(c.trading_value or 0.0) > 0 else float(c.price) * float(c.volume)
                    if est_tval < min_tval:
                        continue
                if max_sec_rank > 0 and isinstance(c.technical, dict):
                    sr = int(c.technical.get("sector_rank") or 0)
                    if sr > max_sec_rank:
                        continue
                cd_until = self._ai_entry_cooldown_until.get(code)
                if cd_until is not None and now < cd_until:
                    continue
                if (
                    self.risk.calculate_buy_quantity(
                        self._candidate_est_sizing_price(c.symbol, c.price),
                        account,
                        slots=open_slots,
                        max_order_value=est_first_cap,
                    )
                    < 1
                ):
                    continue
                eligible.append((rank_idx, c))

            if not eligible:
                self._last_event = "장중 상시 감시: 진입 가능한 신규 후보 없음"
                return []

            split_on = bool(getattr(self.config, "split_buy_enabled", False))
            first_pct = int(round(float(getattr(self.config, "split_first_ratio", 0.50)) * 100))
            use_full_cash = session_order_cap is None or session_order_cap <= 0
            min_conf = float(getattr(self.config, "ai_min_confidence", 0.60) or 0.60)
            entry_filter_on = bool(getattr(self.config, "entry_filter_enabled", False))
            max_pb = float(getattr(self.config, "entry_max_pullback_from_high_pct", 2.5) or 2.5)
            min_pb = float(getattr(self.config, "entry_min_pullback_from_high_pct", 0.0) or 0.0)
            max_spike = float(getattr(self.config, "entry_max_recent_spike_pct", 0.0) or 0.0)
            max_vwap_ext = float(getattr(self.config, "entry_max_vwap_stretch_pct", 0.0) or 0.0)
            max_zero_vol = float(getattr(self.config, "entry_max_zero_vol_ratio", 0.0) or 0.0)
            gap_exh_min_gap = float(
                getattr(self.config, "entry_gap_exhaustion_min_gap_pct", 0.0) or 0.0
            )
            gap_exh_max_intra = float(
                getattr(self.config, "entry_gap_exhaustion_max_intraday_pct", 2.0) or 2.0
            )
            stale_high_win = int(
                getattr(self.config, "entry_stale_high_window_minutes", 0) or 0
            )
            max_ai_slip = float(
                getattr(self.config, "ai_entry_max_slippage_pct", 0.0) or 0.0
            )

            selected: List[Tuple[ScreenedStock, str, Optional[Dict[str, float]], float, float]] = []
            sector_cascade_on = bool(getattr(self.config, "sector_first_enabled", False))
            ai_checks = 0
            max_total_ai_checks = (
                3
                if self._ai_mode() == "entry_only"
                else (5 if sector_cascade_on else 3)
            )
            max_sector_ai_checks = 2
            sector_ai_checks: Dict[int, int] = {}
            for rank_idx, cand in eligible:
                if len(selected) >= open_slots:
                    break
                code = cand.symbol.strip().upper()
                sec_ord = (
                    int(cand.technical.get("sector_order", 999))
                    if (isinstance(cand.technical, dict) and cand.technical.get("sector_name"))
                    else 999
                )
                if sector_cascade_on and self.ai_advisor.enabled:
                    if sector_ai_checks.get(sec_ord, 0) >= max_sector_ai_checks:
                        # Already checked top candidates in this sector -> cascade to next sector
                        continue
                bars = self._fetch_intraday_bars(cand.symbol, limit=max(30, stale_high_win))
                live_q = self._lookup_broker_quote(cand.symbol)
                q_ts = time.monotonic()
                cur_p = float(live_q.get("price") or cand.price)
                eff_prev = live_q.get("prev_close") or (
                    cand.prev_close
                    if getattr(cand, "prev_close", 0.0) and cand.prev_close > 0
                    else None
                )
                eq = analyze_intraday_entry_quality(
                    bars,
                    current_price=cur_p,
                    day_open=live_q.get("open"),
                    day_high=live_q.get("high"),
                    prev_close=eff_prev,
                    max_pullback_from_high_pct=max_pb,
                    min_pullback_from_high_pct=min_pb,
                    max_recent_spike_pct=max_spike,
                    max_vwap_stretch_pct=max_vwap_ext,
                    max_zero_vol_ratio=max_zero_vol,
                    gap_exhaustion_min_gap_pct=gap_exh_min_gap,
                    gap_exhaustion_max_intraday_pct=gap_exh_max_intra,
                    stale_high_window_bars=stale_high_win,
                )
                if entry_filter_on and eq.data_available and not eq.passed:
                    _log.info("Continuous entry pre-filter skipped %s: %s", cand.symbol, eq.summary)
                    continue

                if self.ai_advisor.enabled:
                    if ai_checks >= max_total_ai_checks:
                        break
                    ai_checks += 1
                    sector_ai_checks[sec_ord] = sector_ai_checks.get(sec_ord, 0) + 1
                    dec = self.ai_advisor.evaluate_entry(
                        symbol=cand.symbol,
                        name=cand.name,
                        current_price=cur_p,
                        change_pct=cand.change_pct,
                        volume=cand.volume,
                        bars=bars,
                        entry_quality_summary=eq.summary,
                        tech_signals=cand.tech_signals,
                        daily_meta=cand.technical if isinstance(cand.technical, dict) else None,
                        rank_index=rank_idx,
                        day_open=live_q.get("open"),
                        day_high=live_q.get("high"),
                        day_low=live_q.get("low"),
                        prev_close=eff_prev,
                        max_return_pct=getattr(self.config, "max_return_pct", None),
                    )
                    self._record_ai_decision(dec)
                    if dec.used_ai:
                        if dec.action == "BUY" and dec.confidence >= min_conf:
                            selected.append((cand, f"AI진입({dec.confidence:.0%}): {dec.reason}", live_q, q_ts, cur_p))
                            continue
                        if dec.action == "WAIT":
                            self._ai_entry_cooldown_until[code] = now + timedelta(seconds=90)
                            self._last_event = f"AI 진입 대기: {cand.name}({code}) — {dec.reason}"
                            continue
                        # SKIP or low-confidence BUY
                        self._ai_entry_cooldown_until[code] = now + timedelta(seconds=300)
                        self._last_event = f"AI 진입 패스: {cand.name}({code}) — {dec.reason}"
                        continue
                    # FALLBACK (timeout/API error): fail-closed by default so we never
                    # buy on stale prices without AI approval.
                    if bool(getattr(self.config, "ai_entry_fallback_buy", False)):
                        selected.append((cand, f"정량 초입 돌파({eq.summary})", live_q, q_ts, cur_p))
                    else:
                        self._ai_entry_cooldown_until[code] = now + timedelta(seconds=90)
                        self._last_event = f"AI 응답 실패/타임아웃 보류: {cand.name}({code}) — 매수 생략"
                        _log.warning(
                            "Skipped entry for %s (%s): AI advisor failed/timed out (%s)",
                            code, cand.name, dec.reason,
                        )
                        continue
                else:
                    selected.append((cand, f"정량 초입 돌파({eq.summary})", live_q, q_ts, cur_p))

            if not selected:
                if sector_cascade_on and self._last_leading_sectors:
                    sec_chain = "→".join(
                        str(g.get("name") or "")
                        for g in self._last_leading_sectors[:5]
                        if g.get("name")
                    )
                    self._last_event = (
                        f"주도 섹터 순차 탐색 완료 ({sec_chain}): 적격 진입 종목 없음 → 매수 보류(관망)"
                    )
                return []

            if day not in self._daily_base_capital_by_date:
                base_cap = self.risk._usable_cash(account.cash)
                if base_cap > 0:
                    self._daily_base_capital_by_date[day] = base_cap

            records: List[DayTradeRecord] = []
            total_slots = max(1, len(selected))
            remaining_slots = total_slots
            batch_account = self._account_excluding_reserved_addons(account)
            for cand, rationale, live_q, q_ts, eval_price in selected:
                order_q = (
                    live_q
                    if (live_q and (time.monotonic() - q_ts) < 2.0)
                    else self._lookup_broker_quote(cand.symbol)
                )
                if max_ai_slip > 0 and eval_price > 0:
                    fresh_price = (
                        float(order_q.get("price") or 0.0)
                        if isinstance(order_q, dict)
                        else 0.0
                    )
                    if fresh_price <= 0:
                        fresh_price = float(self._lookup_price(cand.symbol) or 0.0)
                    if fresh_price > 0:
                        slip_pct = ((fresh_price - eval_price) / eval_price) * 100.0
                        if slip_pct >= max_ai_slip:
                            code = cand.symbol.strip().upper()
                            _log.info(
                                "Skipped post-AI chase for %s (%s): eval=%.0f -> live=%.0f (+%.2f%% >= +%.2f%%)",
                                code,
                                cand.name,
                                eval_price,
                                fresh_price,
                                slip_pct,
                                max_ai_slip,
                            )
                            self._ai_entry_cooldown_until[code] = now + timedelta(seconds=90)
                            self._last_event = (
                                f"AI 승인 후 급등 추격 취소: {cand.name}({code}) "
                                f"({eval_price:,.0f}→{fresh_price:,.0f}원, +{slip_pct:.2f}%)"
                            )
                            continue
                if split_on:
                    total_cap, first_cap = self._tranche_order_cap(
                        session_order_cap, batch_account, total_slots
                    )
                    call_slots = 1
                else:
                    total_cap, first_cap = self._tranche_order_cap(
                        session_order_cap, account, remaining_slots
                    )
                    call_slots = remaining_slots
                prefix = f"[1차 {first_pct}%] " if split_on else ""
                sec_name = (
                    str(cand.technical.get("sector_name") or "").strip()
                    if isinstance(cand.technical, dict)
                    else ""
                )
                sec_tag = f"[섹터:{sec_name}] " if sec_name else ""
                tag = f"{prefix}{sec_tag}장중 과열초입 (+{cand.change_pct:.2f}%) | {rationale}"
                prefetched_q = (
                    order_q
                    if (isinstance(order_q, dict) and order_q.get("price"))
                    else None
                )
                rec = self.buy_symbol(
                    symbol=cand.symbol,
                    price=cand.price,
                    name=cand.name,
                    reason=tag,
                    slots=call_slots,
                    max_order_value=first_cap,
                    prefetched_quote=prefetched_q,
                )
                records.append(rec)
                if rec.status in (OrderStatus.FILLED, OrderStatus.PENDING) and rec.quantity > 0:
                    sym = cand.symbol.strip().upper()
                    self._daily_entry_count_by_date[day] = (
                        self._daily_entry_count_by_date.get(day, 0) + 1
                    )
                    self._position_peak_prices[sym] = float(rec.price)
                    self._position_entry_times.setdefault(sym, self.now())
                    self._register_split_addon(
                        symbol=sym,
                        name=cand.name,
                        rec=rec,
                        total_cap=total_cap,
                        session="continuous",
                        deadline_hhmm="14:55",
                        use_full_cash=use_full_cash,
                    )
                    self._persist_daystate()
                    if not split_on and remaining_slots > 1:
                        account = self._safe_account()
                remaining_slots = max(1, remaining_slots - 1)

            if records and self.notifier and self.notifier.enabled:
                title = (
                    "🤖 AI 장중 과열초입 1차 분할매수(50%)"
                    if (self.ai_advisor.enabled and split_on)
                    else ("🤖 AI 장중 과열초입 매수" if self.ai_advisor.enabled else "장중 조건 포착 자동매수")
                )
                self.notifier.notify_trades(title, records)
            return records

    def monitor_split_addons(self) -> List[DayTradeRecord]:
        """Check active 1st-tranche positions for 2nd-tranche 50% add-on confirmation."""
        with self._lock:
            if not self._split_addon_plans:
                return []
            positions = self._safe_positions()
            self.sync_long_term_holdings(positions)
            now = self.now()
            t_now = now.time()
            min_delay = max(0, int(getattr(self.config, "split_addon_delay_seconds", 60) or 0))
            records: List[DayTradeRecord] = []

            for sym, plan in list(self._split_addon_plans.items()):
                pos = positions.get(sym)
                has_pending_buy = any(
                    str(info.get("symbol") or "").strip().upper() == sym
                    for info in self._pending_buy_orders.values()
                )
                created_at = plan.get("created_at")
                within_fill_grace = (
                    isinstance(created_at, datetime)
                    and (now - created_at).total_seconds() < 15.0
                )
                if sym not in self.day_symbols:
                    self._split_addon_plans.pop(sym, None)
                    continue
                if pos is None or pos.quantity <= 0:
                    # Retain 2nd-tranche plan while 1st-tranche pullback limit order is still waiting to fill
                    if has_pending_buy or within_fill_grace:
                        continue
                    self._split_addon_plans.pop(sym, None)
                    continue
                deadline = _parse_hhmm(str(plan.get("deadline_hhmm") or "15:15"), (15, 15))
                if t_now >= deadline:
                    self._split_addon_plans.pop(sym, None)
                    continue
                if isinstance(created_at, datetime) and (now - created_at).total_seconds() < min_delay:
                    continue
                retry_after = plan.get("retry_after")
                if isinstance(retry_after, datetime) and now < retry_after:
                    continue

                cur_price = _resolve_live_price(pos, self.data_provider)
                if cur_price <= 0:
                    continue
                use_full_cash_addon = bool(plan.get("use_full_cash")) and len(self._split_addon_plans) == 1
                est_price = self._candidate_est_sizing_price(sym, cur_price)
                if use_full_cash_addon:
                    acct_now = self._safe_account()
                    if self.risk._usable_cash(acct_now.cash) < est_price:
                        self._split_addon_plans.pop(sym, None)
                        self._persist_daystate()
                        continue
                    addon_cap: Optional[float] = None
                else:
                    rem_budget = float(plan.get("remaining_budget") or 0.0)
                    if rem_budget < est_price:
                        self._split_addon_plans.pop(sym, None)
                        self._persist_daystate()
                        continue
                    addon_cap = rem_budget

                bars = self._fetch_intraday_bars(sym, limit=30)
                entry_p = float(plan.get("entry_price") or pos.avg_price)
                addon: AddOnBuyAnalysis = analyze_intraday_addon_buy(
                    bars,
                    current_price=cur_price,
                    entry_price=entry_p,
                )
                ret_ratio = ((cur_price - entry_p) / entry_p) if entry_p > 0 else 0.0
                in_pullback_zone = -0.029 <= ret_ratio <= -0.012
                ai_pullback_on = self._ai_for_pullback()
                if not addon.should_add and not (ai_pullback_on and in_pullback_zone):
                    continue

                addon_reason = f"[2차 추가매수] {addon.summary}"
                if ai_pullback_on:
                    if not self._ai_can_eval("addon", sym):
                        continue
                    min_conf = float(getattr(self.config, "ai_min_confidence", 0.60) or 0.60)
                    dec = self.ai_advisor.evaluate_pullback_addon(
                        symbol=sym,
                        name=str(plan.get("name") or pos.name or sym),
                        entry_price=entry_p,
                        current_price=cur_price,
                        bars=bars,
                        addon_summary=addon.summary,
                        trigger_type=addon.trigger_type or "PULLBACK_CHECK",
                    )
                    self._record_ai_decision(dec)
                    if dec.used_ai:
                        if dec.action == "SELL" and dec.confidence >= min_conf:
                            self._split_addon_plans.pop(sym, None)
                            self._stopped_out_by_date.setdefault(self.today_str(), set()).add(sym)
                            exit_rec = self.sell_symbol(
                                sym,
                                price=cur_price,
                                reason=f"AI_PULLBACK_EXIT ({ret_ratio * 100:+.2f}% | {dec.reason})",
                                force_market=True,
                            )
                            records.append(exit_rec)
                            continue
                        if dec.action != "ADD" or dec.confidence < min_conf:
                            self._last_event = f"AI 눌림목 관망: {plan.get('name') or sym} ({ret_ratio * 100:+.2f}%) — {dec.reason}"
                            continue
                        addon_reason = f"[AI 2차 추가매수] {dec.reason} ({addon.summary})"
                    elif not addon.should_add:
                        continue

                rec = self.buy_symbol(
                    symbol=sym,
                    price=cur_price,
                    name=str(plan.get("name") or pos.name or sym),
                    reason=addon_reason,
                    slots=1,
                    max_order_value=addon_cap,
                )
                if rec.status in (OrderStatus.FILLED, OrderStatus.PENDING):
                    self._split_addon_plans.pop(sym, None)
                else:
                    retries = int(plan.get("addon_retries") or 0) + 1
                    plan["addon_retries"] = retries
                    reason_text = (rec.reason or "").lower()
                    no_cash_left = (
                        "주문 가능 수량 부족" in reason_text
                        or "insufficient cash" in reason_text
                    )
                    if no_cash_left or retries >= 3:
                        self._split_addon_plans.pop(sym, None)
                    else:
                        plan["retry_after"] = now + timedelta(seconds=30)
                self._persist_daystate()
                records.append(rec)

            if records and self.notifier and self.notifier.enabled:
                has_sell = any(r.side == Side.SELL for r in records)
                title = "🤖 AI 눌림목 개입 (추가매수/청산)" if has_sell else "2차 분할 추가매수"
                self.notifier.notify_trades(title, records)
            return records

    def liquidate_morning_positions(self) -> List[DayTradeRecord]:
        """Close remaining morning-session day-trade positions at morning cutoff (e.g. 10:30 KST)."""
        with self._lock:
            day = self.today_str()
            label = self.morning_exit_label or "10:30"
            # Cancel any pending morning add-on plans
            for sym, plan in list(self._split_addon_plans.items()):
                if plan.get("session") == "morning":
                    self._split_addon_plans.pop(sym, None)

            positions = self._safe_positions()
            self.sync_long_term_holdings(positions)
            targets = [
                (sym, pos)
                for sym, pos in positions.items()
                if pos.quantity > 0
                and sym.strip().upper() in self._morning_symbols
                and sym.strip().upper() in self.day_symbols
                and sym.strip().upper() not in self.long_term_symbols
            ]
            records: List[DayTradeRecord] = []
            for sym, pos in targets:
                cur_price = _resolve_live_price(pos, self.data_provider)
                records.append(
                    self.sell_symbol(
                        sym,
                        quantity=pos.quantity,
                        price=cur_price,
                        reason=f"MORNING_EXIT ({label} 오전 거래 종료 청산)",
                        force_market=True,
                    )
                )
            self._morning_symbols.clear()
            any_rejected = any(r.status == OrderStatus.REJECTED for r in records)
            if not any_rejected:
                self._morning_closed_dates.add(day)
            if records:
                self._last_event = (
                    f"오전 거래 종료 청산 일부 거절 (재시도 예정, {len(records)}건)"
                    if any_rejected
                    else f"오전 거래 종료 청산 완료 ({len(records)}건)"
                )
                if self.notifier and self.notifier.enabled:
                    self.notifier.notify_trades(f"{label} 오전 거래 종료 청산", records)
            else:
                self._last_event = f"{label} 오전 거래 종료 (보유 오전 종목 없음)"
            return records

    def run_evening_prep(self, notify: bool = True) -> Dict[str, Any]:
        """Pre-cache 80d daily bars & pre-screen technical watchlist for next trading day."""
        with self._lock:
            day = self.today_str()
            if self.daily_cache is None:
                cache_path = getattr(self.config, "daily_cache_path", "") or ".stockbot_daily_cache.json"
                self.daily_cache = DailyBarCache(cache_path, now_fn=self._now_fn)
                if hasattr(self.screener, "daily_cache"):
                    self.screener.daily_cache = self.daily_cache
                fallback = getattr(self.screener, "_fallback", None)
                if fallback is not None and hasattr(fallback, "daily_cache"):
                    fallback.daily_cache = self.daily_cache

            summary = build_evening_cache(
                cache=self.daily_cache,
                data_provider=self.data_provider,
                kis_broker=self.broker,
                universe_size=int(getattr(self.config, "evening_universe_size", 250) or 250),
                watchlist_size=int(getattr(self.config, "evening_watchlist_size", 50) or 50),
                min_price=self.config.min_price,
                max_price=getattr(self.config, "max_price", None),
                max_rsi=getattr(self.config, "max_rsi", None),
                max_prev_day_return_pct=getattr(self.config, "max_prev_day_return_pct", None),
                max_disparity_5d_pct=getattr(self.config, "max_disparity_5d_pct", None),
                max_bb_upper_excess_pct=getattr(self.config, "max_bb_upper_excess_pct", None),
                exclude_etf_spac=self.config.exclude_etf_spac,
                now_fn=self._now_fn,
            )
            self._evening_prep_dates.add(day)
            self._last_event = (
                f"저녁 사전 분석 완료: 일봉 캐시 {summary.get('cached_count', 0)}종목 · "
                f"관심후보 {summary.get('watchlist_count', 0)}종목 ({summary.get('elapsed_seconds', 0)}초)"
            )
            if notify and self.notifier and self.notifier.enabled:
                top_wl = summary.get("top_watchlist") or []
                lines = [
                    f"🌙 [저녁 사전 기술적 분석 완료] ({day})",
                    f"- 일봉 캐시: {summary.get('cached_count', 0)}종목 | 관심후보: {summary.get('watchlist_count', 0)}종목 ({summary.get('elapsed_seconds', 0)}초)",
                ]
                if top_wl:
                    lines.append("")
                    lines.append("⭐ 내일 관심후보 TOP 5:")
                    for idx, item in enumerate(top_wl[:5], start=1):
                        sigs = ", ".join((item.get("signals") or [])[:2])
                        lines.append(
                            f"{idx}. {item.get('name')}({item.get('symbol')}) "
                            f"{float(item.get('close') or 0):,.0f}원 | {sigs}"
                        )
                self.notifier.send("\n".join(lines))
            return summary

    @staticmethod
    def _are_intraday_bars(bars: Sequence[Bar]) -> bool:
        """Return True if *bars* look like genuine intraday (sub-hourly) candles."""
        if len(bars) < 3:
            return False
        gaps = [
            abs((bars[i].timestamp - bars[i - 1].timestamp).total_seconds())
            for i in range(1, len(bars))
        ]
        # Reject daily bars (86400s spacing) returned by daily-only providers
        small_gaps = [g for g in gaps if g < 3600]
        return len(small_gaps) >= max(1, len(gaps) // 2)

    def _fetch_intraday_bars(self, symbol: str, limit: int = 30) -> List[Bar]:
        """Fetch recent 1-minute intraday bars with a 15-second per-symbol cache."""
        sym = symbol.strip().upper()
        now = self.now()
        cached = self._intraday_bars_cache.get(sym)
        if cached is not None:
            cached_ts, cached_bars = cached
            if (now - cached_ts).total_seconds() < 15.0 and cached_bars:
                return list(cached_bars)

        bars: List[Bar] = []
        broker_fn = getattr(self.broker, "get_intraday_bars", None)
        if callable(broker_fn):
            try:
                cand = broker_fn(sym, limit=limit) or []
                if self._are_intraday_bars(cand):
                    bars = list(cand)
            except Exception as exc:
                _log.debug("Broker get_intraday_bars failed for %s: %s", sym, exc)

        if not bars and self.data_provider is not None:
            dp_intraday = getattr(self.data_provider, "get_intraday_bars", None)
            if callable(dp_intraday):
                try:
                    cand = dp_intraday(sym, limit=limit) or []
                    if self._are_intraday_bars(cand):
                        bars = list(cand)
                except Exception as exc:
                    _log.debug("DataProvider get_intraday_bars failed for %s: %s", sym, exc)

        if not bars and self.data_provider is not None:
            try:
                cand = self.data_provider.get_bars(sym, "1m", limit) or []
                if self._are_intraday_bars(cand):
                    bars = list(cand)
            except Exception as exc:
                _log.debug("DataProvider get_bars(1m) failed for %s: %s", sym, exc)

        if bars:
            self._intraday_bars_cache[sym] = (now, list(bars))
        return bars

    def _effective_stop_loss_thresholds(self) -> Tuple[float, float, bool]:
        """Return ``(soft_sl, hard_sl, two_tier_active)``."""
        soft_sl = max(0.0, float(getattr(self.config, "stop_loss_pct", 0.03) or 0.0))
        raw_hard = max(0.0, float(getattr(self.config, "hard_stop_loss_pct", 0.05) or 0.0))
        analysis_on = bool(getattr(self.config, "stop_loss_analysis_enabled", True))
        if not analysis_on:
            return (soft_sl, soft_sl, False)
        if soft_sl > 0 and raw_hard > soft_sl:
            return (soft_sl, raw_hard, True)
        # If hard_stop_loss_pct <= stop_loss_pct, treat stop_loss_pct as hard limit
        return (soft_sl, soft_sl if soft_sl > 0 else raw_hard, False)

    def _evaluate_profit_exit_decision(
        self,
        *,
        code: str,
        name: str,
        avg_price: float,
        cur_price: float,
        peak_price: float,
        ret_ratio: float,
        peak_ratio: float,
        bars: Sequence[Bar],
        p_eval: ProfitExitAnalysis,
        ai_exit_override: bool,
        now: datetime,
    ) -> Tuple[bool, str]:
        """Evaluate AI HOLD/SELL exit decision in profit zones."""
        sell_now = False
        sell_reason = ""
        if self._ai_for_profit_exit():
            prev_p_hold = self._ai_hold_state.get(("profit_exit", code))
            force_trail = bool(
                ai_exit_override
                and p_eval.trailing_triggered
                and (prev_p_hold is None or prev_p_hold[1] > ret_ratio + 0.01)
            )
            if self._ai_should_eval_exit("profit_exit", code, ret_ratio, force_now=force_trail):
                min_conf = float(getattr(self.config, "ai_min_confidence", 0.60) or 0.60)
                tp_pct_cfg = float(getattr(self.config, "take_profit_pct", 0.0) or 0.0)
                summary_for_ai = p_eval.summary
                if ai_exit_override and tp_pct_cfg > 0 and ret_ratio >= tp_pct_cfg and not p_eval.trailing_triggered:
                    summary_for_ai = f"+{tp_pct_cfg * 100:.1f}% 목표 초과 구간 | {p_eval.summary}"
                dec = self.ai_advisor.evaluate_profit_exit(
                    symbol=code,
                    name=name,
                    avg_price=avg_price,
                    current_price=cur_price,
                    peak_price=peak_price,
                    bars=bars,
                    profit_summary=summary_for_ai,
                    ai_exit_override=ai_exit_override,
                    take_profit_pct=(tp_pct_cfg * 100.0 if tp_pct_cfg > 0 else None),
                )
                self._record_ai_decision(dec)
                if dec.used_ai:
                    if dec.action == "SELL" and dec.confidence >= min_conf:
                        sell_now = True
                        sell_reason = f"AI_TAKE_PROFIT ({ret_ratio * 100:+.2f}% | {dec.reason})"
                        self._ai_hold_state.pop(("profit_exit", code), None)
                    else:
                        self._ai_hold_state[("profit_exit", code)] = (now, ret_ratio, dec.reason)
                        self._last_event = (
                            f"AI 수익 홀딩: {name or code} ({ret_ratio * 100:+.2f}%, "
                            f"고점 {peak_ratio * 100:+.2f}%) — {dec.reason}"
                        )
                else:
                    if ai_exit_override:
                        if p_eval.should_sell:
                            sell_now = True
                            sell_reason = f"DYNAMIC_TP_FALLBACK ({p_eval.summary})"
                    elif p_eval.should_sell or (tp_pct_cfg > 0 and ret_ratio >= tp_pct_cfg):
                        sell_now = True
                        sell_reason = f"DYNAMIC_TP_FALLBACK ({p_eval.summary})"
        elif p_eval.should_sell:
            sell_now = True
            sell_reason = f"DYNAMIC_TP ({p_eval.summary})"
        return (sell_now, sell_reason)

    def monitor_positions(self, include_all: bool = False) -> List[DayTradeRecord]:
        """Check held positions against TP (+5%) and 2-tier SL (-3% analyzed / -5% hard)."""
        with self._lock:
            # Avoid hammering KIS TTTC8434R every 5s when no day-traded positions exist
            if not include_all and self._long_term_synced and not self.day_symbols:
                return []
            positions = self._safe_positions()
            if not positions:
                return []
            self.sync_long_term_holdings(positions)

            soft_sl, hard_sl, two_tier_active = self._effective_stop_loss_thresholds()
            min_signals = max(1, int(getattr(self.config, "stop_loss_min_signals", 2) or 2))
            require_volume = bool(getattr(self.config, "stop_loss_require_volume", True))
            ai_exit_override = (
                bool(getattr(self.config, "ai_exit_override_enabled", False))
                and self._ai_for_profit_exit()
            )
            emergency_sl = max(
                0.0, float(getattr(self.config, "emergency_stop_loss_pct", 0.0) or 0.0)
            )
            now = self.now()
            records: List[DayTradeRecord] = []

            for sym, pos in list(positions.items()):
                code = sym.strip().upper()
                if pos.quantity <= 0 or pos.avg_price <= 0:
                    continue
                # Long-term holdings are strictly never auto-sold by day-trading rules
                if code in self.long_term_symbols or code not in self.day_symbols:
                    continue

                cur_price = _resolve_live_price(pos, self.data_provider)
                if cur_price <= 0:
                    continue
                self._position_entry_times.setdefault(code, now)
                ret_ratio = (cur_price - pos.avg_price) / pos.avg_price
                prev_peak = self._position_peak_prices.get(code, 0.0)
                peak_price = max(prev_peak, pos.avg_price, cur_price)
                self._position_peak_prices[code] = peak_price
                if peak_price > prev_peak:
                    self._persist_daystate()

                dyn_tp = bool(getattr(self.config, "dynamic_tp_enabled", False))
                tp_act = max(0.005, float(getattr(self.config, "dynamic_tp_activate_pct", 0.03) or 0.03))
                trail_pct = max(0.003, float(getattr(self.config, "trailing_stop_pct", 0.015) or 0.015))
                peak_ratio = (peak_price - pos.avg_price) / pos.avg_price
                no_sl = code in self._no_stoploss_symbols
                is_carryover = code in self._carryover_active_symbols
                sl_ai_override = ai_exit_override or (is_carryover and self._ai_for_soft_sl())
                in_loss_zone = (not no_sl) and sl_ai_override and (
                    (soft_sl > 0 and ret_ratio <= -soft_sl)
                    or (hard_sl > 0 and ret_ratio <= -hard_sl)
                )

                # 0) Optional emergency stop-loss floor (even when AI exit override is enabled)
                if not no_sl and emergency_sl > 0 and ret_ratio <= -emergency_sl:
                    reason = (
                        f"EMERGENCY_STOP_LOSS ({ret_ratio * 100:+.2f}% <= "
                        f"-{emergency_sl * 100:.1f}% | 비상 손절선 즉시 청산)"
                    )
                    self._clear_symbol_exit_state(code)
                    self._stopped_out_by_date.setdefault(self.today_str(), set()).add(code)
                    records.append(
                        self.sell_symbol(sym, price=cur_price, reason=reason, force_market=True)
                    )
                # 1) Hard stop-loss (-5%) ALWAYS enforced immediately unless sl_ai_override=True
                elif not no_sl and not sl_ai_override and hard_sl > 0 and ret_ratio <= -hard_sl:
                    if two_tier_active:
                        reason = (
                            f"HARD_STOP_LOSS ({ret_ratio * 100:+.2f}% <= "
                            f"-{hard_sl * 100:.1f}% | 무조건 시장가 청산)"
                        )
                    else:
                        reason = (
                            f"STOP_LOSS ({ret_ratio * 100:+.2f}% <= "
                            f"-{hard_sl * 100:.1f}%)"
                        )
                    self._clear_symbol_exit_state(code)
                    self._stopped_out_by_date.setdefault(self.today_str(), set()).add(code)
                    records.append(
                        self.sell_symbol(sym, price=cur_price, reason=reason, force_market=True)
                    )
                # 2a) Dynamic profit exit (+3% AI + -1.5% trailing stop, or AI HOLD/SELL override)
                elif dyn_tp and peak_ratio >= tp_act and not in_loss_zone:
                    bars = self._fetch_intraday_bars(sym, limit=30)
                    p_eval: ProfitExitAnalysis = analyze_intraday_profit_exit(
                        bars,
                        current_price=cur_price,
                        avg_price=pos.avg_price,
                        peak_price=peak_price,
                        activate_pct=tp_act,
                        trailing_drop_pct=trail_pct,
                    )
                    if p_eval.trailing_triggered and not ai_exit_override:
                        reason = f"TRAILING_TP ({p_eval.summary})"
                        self._clear_symbol_exit_state(code)
                        records.append(self.sell_symbol(sym, price=cur_price, reason=reason))
                    elif (ai_exit_override and (p_eval.trailing_triggered or ret_ratio >= tp_act)) or ret_ratio >= tp_act:
                        sell_now, sell_reason = self._evaluate_profit_exit_decision(
                            code=code,
                            name=pos.name or self.day_symbols.get(code, ""),
                            avg_price=pos.avg_price,
                            cur_price=cur_price,
                            peak_price=peak_price,
                            ret_ratio=ret_ratio,
                            peak_ratio=peak_ratio,
                            bars=bars,
                            p_eval=p_eval,
                            ai_exit_override=ai_exit_override,
                            now=now,
                        )
                        if sell_now:
                            self._clear_symbol_exit_state(code)
                            records.append(self.sell_symbol(sym, price=cur_price, reason=sell_reason))
                    elif ret_ratio < tp_act and not p_eval.trailing_triggered:
                        self._ai_hold_state.pop(("profit_exit", code), None)
                # 2b) Fixed take-profit (+5%), delegated to AI when ai_exit_override=True
                elif not dyn_tp and self.config.take_profit_pct > 0 and ret_ratio >= self.config.take_profit_pct:
                    if ai_exit_override:
                        bars = self._fetch_intraday_bars(sym, limit=30)
                        p_eval = analyze_intraday_profit_exit(
                            bars,
                            current_price=cur_price,
                            avg_price=pos.avg_price,
                            peak_price=peak_price,
                            activate_pct=tp_act,
                            trailing_drop_pct=trail_pct,
                        )
                        sell_now, sell_reason = self._evaluate_profit_exit_decision(
                            code=code,
                            name=pos.name or self.day_symbols.get(code, ""),
                            avg_price=pos.avg_price,
                            cur_price=cur_price,
                            peak_price=peak_price,
                            ret_ratio=ret_ratio,
                            peak_ratio=peak_ratio,
                            bars=bars,
                            p_eval=p_eval,
                            ai_exit_override=ai_exit_override,
                            now=now,
                        )
                        if sell_now:
                            self._clear_symbol_exit_state(code)
                            records.append(self.sell_symbol(sym, price=cur_price, reason=sell_reason))
                    else:
                        reason = (
                            f"TAKE_PROFIT ({ret_ratio * 100:+.2f}% >= "
                            f"+{self.config.take_profit_pct * 100:.1f}%)"
                        )
                        self._clear_symbol_exit_state(code)
                        records.append(self.sell_symbol(sym, price=cur_price, reason=reason))
                # 3) Soft stop-loss (-3%) AND (when sl_ai_override=True) -5% & deeper AI judgment
                elif (
                    not no_sl
                    and (
                        (two_tier_active and soft_sl > 0 and ret_ratio <= -soft_sl)
                        or (
                            sl_ai_override
                            and (
                                (soft_sl > 0 and ret_ratio <= -soft_sl)
                                or (hard_sl > 0 and ret_ratio <= -hard_sl)
                            )
                        )
                    )
                ):
                    breached_hard = bool(hard_sl > 0 and ret_ratio <= -hard_sl)
                    bars = self._fetch_intraday_bars(sym, limit=30)
                    analysis: StopLossAnalysis = analyze_intraday_stop_loss(
                        bars,
                        current_price=cur_price,
                        min_signals=min_signals,
                        require_volume_selloff=require_volume,
                    )
                    should_sell_soft = (
                        (analysis.should_sell or not analysis.data_available)
                        if breached_hard
                        else analysis.should_sell
                    )
                    soft_prefix = (
                        "STOP_LOSS"
                        if (breached_hard or not analysis.data_available)
                        else "SOFT_STOP_LOSS"
                    )
                    soft_detail = (
                        f"-{hard_sl * 100:.1f}% 손절 기준선 하회 ({ret_ratio * 100:+.2f}%) | {analysis.summary}"
                        if breached_hard
                        else analysis.summary
                    )

                    if self._ai_for_soft_sl():
                        min_conf = float(getattr(self.config, "ai_min_confidence", 0.60) or 0.60)
                        prev_hold = self._ai_hold_state.get(("soft_sl", code))
                        crossed_hard_freshly = bool(
                            breached_hard and (prev_hold is None or prev_hold[1] > -hard_sl)
                        )
                        if self._ai_should_eval_exit(
                            "soft_sl", code, ret_ratio, force_now=crossed_hard_freshly
                        ):
                            sl_summary_for_ai = (
                                f"[전일 이월 보유 — 당일 장 흐름 기준 보유/정리 판단] {soft_detail}"
                                if is_carryover
                                else soft_detail
                            )
                            dec = self.ai_advisor.evaluate_soft_stoploss(
                                symbol=code,
                                name=pos.name or self.day_symbols.get(code, ""),
                                avg_price=pos.avg_price,
                                current_price=cur_price,
                                bars=bars,
                                sl_summary=sl_summary_for_ai,
                                breached_hard_sl=breached_hard,
                                hard_stop_loss_pct=(hard_sl * 100.0 if hard_sl > 0 else None),
                                ai_exit_override=sl_ai_override,
                            )
                            self._record_ai_decision(dec)
                            if dec.used_ai and dec.confidence >= min_conf:
                                if dec.action == "SELL":
                                    should_sell_soft = True
                                    soft_prefix = (
                                        "AI_STOP_LOSS" if breached_hard else "AI_SOFT_STOP_LOSS"
                                    )
                                    soft_detail = f"{dec.reason} | {analysis.summary}"
                                    self._ai_hold_state.pop(("soft_sl", code), None)
                                elif dec.action == "HOLD":
                                    should_sell_soft = False
                                    soft_detail = f"AI 손절 보류: {dec.reason} | {analysis.summary}"
                                    self._ai_hold_state[("soft_sl", code)] = (
                                        now,
                                        ret_ratio,
                                        dec.reason,
                                    )
                            elif dec.used_ai and sl_ai_override:
                                should_sell_soft = False
                                soft_detail = f"AI 손절 보류(판단 유보): {dec.reason} | {analysis.summary}"
                                self._ai_hold_state[("soft_sl", code)] = (
                                    now,
                                    ret_ratio,
                                    dec.reason,
                                )
                        elif prev_hold is not None:
                            should_sell_soft = False
                            soft_detail = f"AI 손절 보류 유지: {prev_hold[2]} | {analysis.summary}"

                    if should_sell_soft:
                        thresh_ref = hard_sl if breached_hard else soft_sl
                        reason = (
                            f"{soft_prefix} ({ret_ratio * 100:+.2f}% <= "
                            f"-{thresh_ref * 100:.1f}% | {soft_detail})"
                        )
                        self._clear_symbol_exit_state(code)
                        self._stopped_out_by_date.setdefault(self.today_str(), set()).add(code)
                        records.append(
                            self.sell_symbol(sym, price=cur_price, reason=reason, force_market=True)
                        )
                    else:
                        name = pos.name or self.day_symbols.get(code, "")
                        self._soft_sl_holds[code] = {
                            "symbol": code,
                            "name": name,
                            "return_pct": round(ret_ratio * 100.0, 2),
                            "current_price": cur_price,
                            "avg_price": pos.avg_price,
                            "soft_stop_loss_pct": round(soft_sl * 100.0, 2),
                            "hard_stop_loss_pct": round(hard_sl * 100.0, 2),
                            "analysis": analysis.to_dict(),
                            "updated_at": now.isoformat(),
                        }
                        self._last_event = (
                            f"소프트 손절 보류: {name or code} ({ret_ratio * 100:+.2f}%) — {soft_detail}"
                        )
                        last_notified = self._soft_sl_notified_at.get(code)
                        if last_notified is None or (now - last_notified).total_seconds() >= 300.0:
                            self._soft_sl_notified_at[code] = now
                            _log.info(
                                "Soft stop-loss HOLD for %s (%s): %.2f%% | %s (hard SL: -%.1f%%)",
                                code,
                                name,
                                ret_ratio * 100.0,
                                soft_detail,
                                hard_sl * 100.0,
                            )
                            last_line = (
                                (
                                    f"- AI 감시: -{hard_sl * 100:.1f}% 포함 분봉 기반 보유/매도 판단 중"
                                    + (
                                        f" (비상 손절선 -{emergency_sl * 100:.1f}%)"
                                        if emergency_sl > 0
                                        else " (15:15 당일 청산)"
                                    )
                                )
                                if sl_ai_override
                                else f"- 하드 손절선: -{hard_sl * 100:.1f}% 도달 시 무조건 시장가 청산"
                            )
                            if self.notifier and self.notifier.enabled:
                                self.notifier.send(
                                    f"⚠️ [소프트 손절 보류] {name or code}({code})\n"
                                    f"- 현재가: {cur_price:,.0f}원 ({ret_ratio * 100:+.2f}% | 매입가 {pos.avg_price:,.0f}원)\n"
                                    f"- 분석 결과: {soft_detail}\n"
                                    f"{last_line}"
                                )
                else:
                    if code in self._soft_sl_holds:
                        self._soft_sl_holds.pop(code, None)
                        self._soft_sl_notified_at.pop(code, None)
                    self._ai_hold_state.pop(("soft_sl", code), None)
                    if ret_ratio < tp_act and not (dyn_tp and peak_ratio >= tp_act):
                        self._ai_hold_state.pop(("profit_exit", code), None)
                    # 4) Stagnation time-stop: free capital from dead sideways holdings
                    ts_mins = int(getattr(self.config, "time_stop_minutes", 0) or 0)
                    entry_ts = self._position_entry_times.get(code)
                    if not no_sl and ts_mins > 0 and entry_ts is not None:
                        held_secs = (now - entry_ts).total_seconds()
                        min_peak = float(getattr(self.config, "time_stop_min_peak_pct", 0.015) or 0.015)
                        max_ret = float(getattr(self.config, "time_stop_max_return_pct", 0.010))
                        if held_secs >= ts_mins * 60.0 and peak_ratio < min_peak and ret_ratio <= max_ret:
                            held_min = int(held_secs // 60)
                            reason = (
                                f"TIME_STOP (횡보 {held_min}분 >= {ts_mins}분 | "
                                f"현재 {ret_ratio * 100:+.2f}%, 최고 {peak_ratio * 100:+.2f}% < +{min_peak * 100:.1f}%)"
                            )
                            self._clear_symbol_exit_state(code)
                            records.append(self.sell_symbol(sym, price=cur_price, reason=reason))

            if records and self.notifier and self.notifier.enabled:
                self.notifier.notify_trades("장중 익절/손절 매도", records)
            return records

    def _is_nxt_aftermarket_now(self) -> bool:
        if not bool(getattr(self.config, "nxt_aftermarket_enabled", False)):
            return False
        now = self.now()
        return (15, 40) <= (now.hour, now.minute) < (20, 0)

    def _is_symbol_nxt_tradable(self, symbol: str) -> bool:
        fn = getattr(self.broker, "is_nxt_tradable", None)
        if not callable(fn):
            return False
        try:
            return bool(fn(symbol))
        except Exception as exc:
            _log.debug("is_nxt_tradable(%s) failed: %s", symbol, exc)
            return False

    def liquidate_day_positions(
        self,
        include_all: Optional[bool] = None,
        defer_nxt_tradable: Optional[bool] = None,
    ) -> List[DayTradeRecord]:
        """Liquidate remaining intraday positions before KRX close (e.g. 15:18 KST).

        When ``nxt_aftermarket_enabled`` is True and *defer_nxt_tradable* is not
        explicitly False, NXT-tradable symbols are carried into the NXT
        after-market (15:40~19:50) while KRX-only symbols are liquidated
        immediately before regular close to avoid forced overnight risk.
        """
        with self._lock:
            self._split_addon_plans.clear()
            positions = self._safe_positions()
            self.sync_long_term_holdings(positions)
            targets = [
                (sym, pos)
                for sym, pos in positions.items()
                if pos.quantity > 0
                and sym.strip().upper() in self.day_symbols
                and sym.strip().upper() not in self.long_term_symbols
                and (bool(include_all) or sym.strip().upper() not in self._no_stoploss_symbols)
            ]
            should_defer = (
                bool(getattr(self.config, "nxt_aftermarket_enabled", False))
                if defer_nxt_tradable is None
                else bool(defer_nxt_tradable)
            )
            records: List[DayTradeRecord] = []
            deferred_nxt: List[str] = []
            for sym, pos in targets:
                if should_defer and self._is_symbol_nxt_tradable(sym):
                    deferred_nxt.append(pos.name or self.day_symbols.get(sym, sym))
                    _log.info(
                        "Deferring %s (%s) to NXT after-market until %s",
                        sym,
                        pos.name or self.day_symbols.get(sym, sym),
                        getattr(self.config, "nxt_liquidation_time", "19:50"),
                    )
                    continue
                cur_price = _resolve_live_price(pos, self.data_provider)
                records.append(
                    self.sell_symbol(
                        sym,
                        quantity=pos.quantity,
                        price=cur_price,
                        reason=f"EOD_LIQUIDATION ({self.config.liquidation_time} 당일 청산)",
                        force_market=True,
                    )
                )
            any_rejected = any(r.status == OrderStatus.REJECTED for r in records)
            if not any_rejected:
                self._liquidated_dates.add(self.today_str())
            if records:
                suffix = f" · NXT 연장 {len(deferred_nxt)}건" if deferred_nxt else ""
                self._last_event = (
                    f"정규장 청산 일부 거절 — 재시도 예정 ({len(records)}건{suffix})"
                    if any_rejected
                    else f"정규장 청산 완료 ({len(records)}건{suffix})"
                )
                if self.notifier and self.notifier.enabled:
                    self.notifier.notify_trades(
                        f"{self.config.liquidation_time} 정규장 청산", records
                    )
            elif deferred_nxt:
                nxt_lbl = getattr(self.config, "nxt_liquidation_time", "19:50")
                self._last_event = (
                    f"NXT 애프터마켓 연장 보유 ({', '.join(deferred_nxt)} → {nxt_lbl} 청산)"
                )
            else:
                self._last_event = "당일 청산 대상 종목 없음"
            return records

    def liquidate_nxt_positions(self) -> List[DayTradeRecord]:
        """Liquidate remaining NXT after-market positions via aggressive NXT limit SELL."""
        with self._lock:
            nxt_lbl = str(getattr(self.config, "nxt_liquidation_time", "19:50") or "19:50")
            positions = self._safe_positions()
            self.sync_long_term_holdings(positions)
            targets = [
                (sym, pos)
                for sym, pos in positions.items()
                if pos.quantity > 0
                and sym.strip().upper() in self.day_symbols
                and sym.strip().upper() not in self.long_term_symbols
                and sym.strip().upper() not in self._no_stoploss_symbols
            ]
            records: List[DayTradeRecord] = []
            for sym, pos in targets:
                cur_price = _resolve_live_price(pos, self.data_provider)
                records.append(
                    self.sell_symbol(
                        sym,
                        quantity=pos.quantity,
                        price=cur_price,
                        reason=f"NXT_EOD_LIQUIDATION ({nxt_lbl} NXT 장마감 지정가 청산)",
                        force_market=True,
                        exchange_id="NXT",
                    )
                )
            any_rejected = any(r.status == OrderStatus.REJECTED for r in records)
            if not any_rejected:
                self._nxt_liquidated_dates.add(self.today_str())
            if records:
                self._last_event = (
                    f"NXT 애프터마켓 청산 일부 거절 — 재시도 예정 ({len(records)}건)"
                    if any_rejected
                    else f"NXT 애프터마켓 청산 완료 ({len(records)}건)"
                )
                if self.notifier and self.notifier.enabled:
                    self.notifier.notify_trades(
                        f"{nxt_lbl} NXT 애프터마켓 전량 청산", records
                    )
            else:
                self._last_event = "NXT 청산 대상 종목 없음"
            return records

    def cancel_stale_buy_orders(self) -> List[DayTradeRecord]:
        """Cancel pending BUY limit orders still unfilled after ``unfilled_cancel_seconds``."""
        with self._lock:
            timeout_sec = int(getattr(self.config, "unfilled_cancel_seconds", 60) or 0)
            if timeout_sec <= 0 or not self._pending_buy_orders:
                return []

            now = self.now()
            overdue = [
                info
                for info in list(self._pending_buy_orders.values())
                if (now - info["submitted_at"]).total_seconds() >= timeout_sec
            ]
            if not overdue:
                return []

            get_open = getattr(self.broker, "get_open_orders", None)
            if not callable(get_open):
                # Broker does not expose open-order status (e.g. synchronous PaperBroker)
                for info in overdue:
                    self._pending_buy_orders.pop(info["order_id"], None)
                return []

            try:
                open_rows = get_open() or []
            except Exception as exc:
                _log.warning("Could not query open orders for auto-cancel: %s", exc)
                return []

            open_by_id = {
                str(row.get("order_id") or "").strip(): row
                for row in open_rows
                if isinstance(row, dict) and row.get("order_id")
            }

            cancelled: List[DayTradeRecord] = []
            for info in overdue:
                oid = info["order_id"]
                sym = info["symbol"]
                name = info["name"]
                open_row = open_by_id.get(oid)
                if not open_row or int(open_row.get("open_qty") or 0) <= 0:
                    # Already filled or cancelled externally
                    self._pending_buy_orders.pop(oid, None)
                    continue

                orgno = str(open_row.get("orgno") or "").strip()
                open_qty = int(open_row.get("open_qty") or info["quantity"])
                try:
                    try:
                        self.broker.cancel_order(oid, orgno=orgno)  # type: ignore[call-arg]
                    except TypeError:
                        self.broker.cancel_order(oid)
                except Exception as exc:
                    _log.warning("Failed to auto-cancel unfilled buy %s (%s): %s", oid, sym, exc)
                    continue

                self._pending_buy_orders.pop(oid, None)
                rec = DayTradeRecord(
                    timestamp=now,
                    symbol=sym,
                    name=name,
                    side=Side.BUY,
                    quantity=open_qty,
                    price=float(open_row.get("order_price") or info["limit_price"]),
                    status=OrderStatus.CANCELLED,
                    order_id=oid,
                    reason=f"UNFILLED_TIMEOUT ({timeout_sec}초 미체결 자동 취소)",
                )
                self.trade_log.append(rec)
                cancelled.append(rec)
                _log.info("Auto-cancelled unfilled BUY %s (%s, open_qty=%d)", oid, sym, open_qty)

            if cancelled:
                # If full quantity went unfilled (0 shares held), clean up day_symbols
                # and refund the unused daily entry slot so an unfilled pullback order
                # does not silently exhaust MAX_DAILY_TRADES.
                day = self.today_str()
                positions = self._safe_positions()
                for rec in cancelled:
                    code = rec.symbol.strip().upper()
                    pos = positions.get(rec.symbol) or positions.get(code)
                    if pos is None or pos.quantity <= 0:
                        self.day_symbols.pop(code, None)
                        self._split_addon_plans.pop(code, None)
                        self._position_entry_times.pop(code, None)
                        self._position_peak_prices.pop(code, None)
                        cur_cnt = int(self._daily_entry_count_by_date.get(day, 0))
                        if cur_cnt > 0:
                            self._daily_entry_count_by_date[day] = cur_cnt - 1
                        self._ai_entry_cooldown_until[code] = now + timedelta(seconds=120)
                self._persist_daystate()
                self._last_event = f"매수 미체결 자동 취소 ({len(cancelled)}건)"
                if self.notifier and self.notifier.enabled:
                    self.notifier.notify_trades("매수 미체결 자동 취소", cancelled)

            return cancelled

    def send_daily_summary(
        self,
        date_str: Optional[str] = None,
        notify: bool = True,
    ) -> Dict[str, Any]:
        """Generate (and optionally push via Telegram) the post-market daily result summary."""
        with self._lock:
            day = date_str or self.today_str()
            day_records = [
                r
                for r in self.trade_log
                if r.timestamp.astimezone(self.tz).strftime("%Y-%m-%d") == day
            ]
            portfolio = self.get_holdings()
            text = self.notifier.format_daily_summary(
                date_str=day,
                broker=self.config.broker,
                dry_run=self.config.dry_run,
                records=day_records,
                portfolio=portfolio,
            )
            sent = False
            if notify and self.notifier and self.notifier.enabled:
                sent = self.notifier.send(text)
            if notify:
                self._summary_sent_dates.add(day)
                self._last_event = (
                    f"장 마감 투자 결과 알림 발송 완료 ({day})"
                    if sent
                    else f"장 마감 투자 결과 요약 생성 ({day})"
                )

            pnl_sells = [
                r
                for r in day_records
                if r.side == Side.SELL
                and r.status in (OrderStatus.FILLED, OrderStatus.PENDING)
                and r.pnl is not None
            ]
            realized_pnl = round(sum(float(r.pnl or 0.0) for r in pnl_sells), 2)
            return {
                "date": day,
                "sent": sent,
                "trade_count": len(day_records),
                "realized_pnl": realized_pnl,
                "equity": portfolio.equity,
                "cash": portfolio.cash,
                "text": text,
            }

    # -- 4. KST Schedule Tick & Background Loop --------------------------
    def tick(self, allow_weekends: bool = False) -> Dict[str, Any]:
        """Evaluate current KST time and trigger any due scan, buy, monitor, or liquidation."""
        with self._lock:
            now = self.now()
            self._last_tick_at = now
            day = now.strftime("%Y-%m-%d")
            self._rollover_day_if_needed(day)
            actions: List[str] = []

            if not allow_weekends and now.weekday() >= 5:
                return {"time": now.isoformat(), "actions": ["weekend_skip"]}

            if not allow_weekends and not self.is_trading_day(now):
                self._last_event = f"KRX 휴장일 ({day}) — 자동매매 휴무"
                return {"time": now.isoformat(), "actions": ["holiday_skip"]}

            t_now = now.time()
            t_first = _parse_hhmm(self.first_scan_label, (8, 35))
            t_second = _parse_hhmm(self.second_scan_label, (9, 7))
            morning_exit_lbl = self.morning_exit_label
            t_morning_exit = _parse_hhmm(morning_exit_lbl, (10, 30)) if morning_exit_lbl else None
            t_morning_cutoff = t_morning_exit if t_morning_exit is not None else _parse_hhmm(self.config.liquidation_time, (15, 15))
            t_liq = _parse_hhmm(self.config.liquidation_time, (15, 15))
            t_summary = _parse_hhmm(getattr(self.config, "summary_time", "15:35"), (15, 35))

            # 1) 08:35 1st scan (pre-market NXT / expected-match)
            continuous_on = bool(getattr(self.config, "continuous_trading_enabled", False))
            t_cont_start = _parse_hhmm(
                str(getattr(self.config, "continuous_start_time", "09:20") or "09:20"),
                (9, 20),
            )
            t_cont_end = min(
                _parse_hhmm(
                    str(getattr(self.config, "continuous_end_time", "14:40") or "14:40"),
                    (14, 40),
                ),
                t_liq,
            )
            first_end = t_cont_start if continuous_on else t_second
            first_key = (day, self.first_scan_label)
            first_last = self._empty_scan_last_ts.get(first_key)
            first_ready = first_last is None or (now - first_last).total_seconds() >= 15
            if t_first <= t_now < first_end and first_key not in self._completed_scans and first_ready:
                try:
                    self.run_scan(label=self.first_scan_label, scheduled=True)
                    actions.append(
                        f"scan:{self.first_scan_label}"
                        if first_key in self._completed_scans
                        else f"scan_retry:{self.first_scan_label}"
                    )
                except Exception as exc:
                    _log.error("Scheduled %s scan failed: %s", self.first_scan_label, exc)
                    actions.append(f"scan_error:{self.first_scan_label}")

            if continuous_on:
                # Continuous intraday monitoring & hybrid AI entry/exit (09:05 ~ 15:15)
                if t_cont_start <= t_now < t_liq:
                    cancelled = self.cancel_stale_buy_orders()
                    if cancelled:
                        actions.append(f"cancel_unfilled:{len(cancelled)}")
                    exits = self.monitor_positions()
                    if exits:
                        actions.append(f"monitor_exit:{len(exits)}")
                    addons = self.monitor_split_addons()
                    if addons:
                        actions.append(f"split_addon:{len(addons)}")

                    if t_cont_start <= t_now < t_cont_end:
                        scan_interval = max(
                            10, int(getattr(self.config, "continuous_scan_interval_seconds", 60) or 60)
                        )
                        due = (
                            self._continuous_last_scan_at is None
                            or (now - self._continuous_last_scan_at).total_seconds() >= scan_interval
                        )
                        if due:
                            allowed, _ = self._can_run_continuous_entry()
                            if allowed:
                                try:
                                    c_buys = self.execute_continuous_entry()
                                    actions.append(
                                        f"continuous_buy:{len(c_buys)}"
                                        if c_buys
                                        else "continuous_scan"
                                    )
                                except Exception as exc:
                                    _log.error("Continuous entry cycle failed: %s", exc)
                                    actions.append("continuous_error")
            else:
                # 2) Legacy scheduled 2nd scan + morning auto-buy (before morning cutoff)
                second_key = (day, self.second_scan_label)
                second_last = self._empty_scan_last_ts.get(second_key)
                second_ready = second_last is None or (now - second_last).total_seconds() >= 15
                if t_second <= t_now < t_morning_cutoff and second_key not in self._completed_scans and second_ready:
                    try:
                        self.run_scan(label=self.second_scan_label, scheduled=True)
                        actions.append(
                            f"scan:{self.second_scan_label}"
                            if second_key in self._completed_scans
                            else f"scan_retry:{self.second_scan_label}"
                        )
                    except Exception as exc:
                        _log.error("Scheduled %s scan failed: %s", self.second_scan_label, exc)
                        actions.append(f"scan_error:{self.second_scan_label}")

                if (
                    t_second <= t_now < t_morning_cutoff
                    and (day, self.second_scan_label) in self._completed_scans
                    and day not in self._buy_executed_dates
                ):
                    buys = self.execute_morning_buys()
                    actions.append(f"morning_buy:{len(buys)}")

                # 2a) Optional 10:30 morning trading cutoff liquidation
                if (
                    t_morning_exit is not None
                    and t_now >= t_morning_exit
                    and day not in self._morning_closed_dates
                ):
                    m_exits = self.liquidate_morning_positions()
                    actions.append(f"morning_exit:{len(m_exits)}")

                # 2b) Optional midday pre-scan (e.g. 12:30 KST) for 12:30 -> 13:00 afternoon momentum comparison
                prescan_lbl = self.afternoon_prescan_label
                afternoon_lbl = self.afternoon_buy_label
                if prescan_lbl:
                    t_prescan = _parse_hhmm(prescan_lbl, (12, 30))
                    t_prescan_end = (
                        _parse_hhmm(afternoon_lbl, (13, 0)) if afternoon_lbl else t_liq
                    )
                    prescan_key = (day, prescan_lbl)
                    prescan_last = self._empty_scan_last_ts.get(prescan_key)
                    prescan_ready = (
                        prescan_last is None or (now - prescan_last).total_seconds() >= 15
                    )
                    if (
                        t_prescan <= t_now < t_prescan_end
                        and prescan_key not in self._completed_scans
                        and prescan_ready
                    ):
                        try:
                            self.run_scan(label=prescan_lbl, scheduled=True)
                            actions.append(
                                f"scan:{prescan_lbl}"
                                if prescan_key in self._completed_scans
                                else f"scan_retry:{prescan_lbl}"
                            )
                        except Exception as exc:
                            _log.error("Scheduled %s afternoon prescan failed: %s", prescan_lbl, exc)
                            actions.append(f"scan_error:{prescan_lbl}")

                # 2c) Optional afternoon (13:00~14:00 KST) conditional scan + split auto-buy
                if afternoon_lbl:
                    t_afternoon = _parse_hhmm(afternoon_lbl, (13, 0))
                    afternoon_end_lbl = self.afternoon_buy_end_label
                    t_afternoon_end = (
                        min(_parse_hhmm(afternoon_end_lbl, (14, 0)), t_liq)
                        if afternoon_end_lbl
                        else t_liq
                    )
                    afternoon_key = (day, afternoon_lbl)
                    if (
                        t_afternoon <= t_now < t_afternoon_end
                        and day not in self._afternoon_buy_executed_dates
                    ):
                        allowed, gate_reason = self._can_run_afternoon_buy()
                        if not allowed:
                            self._last_event = gate_reason
                            actions.append("afternoon_skip")
                        else:
                            last_af_scan = self._afternoon_last_scan_at.get(day)
                            need_scan = (
                                afternoon_key not in self._completed_scans
                                and (
                                    self._empty_scan_last_ts.get(afternoon_key) is None
                                    or (now - self._empty_scan_last_ts[afternoon_key]).total_seconds() >= 15
                                )
                            ) or (
                                bool(afternoon_end_lbl)
                                and last_af_scan is not None
                                and (now - last_af_scan).total_seconds() >= 300
                            )
                            if need_scan:
                                try:
                                    self.run_scan(label=afternoon_lbl, scheduled=True)
                                    self._afternoon_last_scan_at[day] = now
                                    actions.append(
                                        f"scan:{afternoon_lbl}"
                                        if afternoon_key in self._completed_scans
                                        else f"scan_retry:{afternoon_lbl}"
                                    )
                                except Exception as exc:
                                    _log.error("Scheduled %s afternoon scan failed: %s", afternoon_lbl, exc)
                                    actions.append(f"scan_error:{afternoon_lbl}")

                            if afternoon_key in self._completed_scans:
                                af_buys = self.execute_afternoon_buys(
                                    mark_done_on_empty=(not bool(afternoon_end_lbl))
                                )
                                if af_buys or not afternoon_end_lbl:
                                    actions.append(f"afternoon_buy:{len(af_buys)}")
                                else:
                                    self._afternoon_last_scan_at.setdefault(day, now)

                # 3) Intraday unfilled-buy auto-cancel + TP/SL monitor + 2nd-tranche split add-on
                if t_second <= t_now < t_liq:
                    cancelled = self.cancel_stale_buy_orders()
                    if cancelled:
                        actions.append(f"cancel_unfilled:{len(cancelled)}")
                    exits = self.monitor_positions()
                    if exits:
                        actions.append(f"monitor_exit:{len(exits)}")
                    addons = self.monitor_split_addons()
                    if addons:
                        actions.append(f"split_addon:{len(addons)}")

            # 4) KRX regular-session EOD liquidation (e.g. 15:18; defers NXT-tradable when enabled)
            if t_now >= t_liq and day not in self._liquidated_dates:
                liqs = self.liquidate_day_positions()
                actions.append(f"liquidate:{len(liqs)}")

            # 4b) NXT after-market monitoring (15:40~19:50) & 19:50 NXT limit liquidation
            nxt_enabled = bool(getattr(self.config, "nxt_aftermarket_enabled", False))
            if nxt_enabled:
                t_nxt_liq = _parse_hhmm(
                    str(getattr(self.config, "nxt_liquidation_time", "19:50") or "19:50"),
                    (19, 50),
                )
                t_nxt_start = _parse_hhmm("15:40", (15, 40))
                if t_nxt_start <= t_now < t_nxt_liq and self.day_symbols:
                    nxt_exits = self.monitor_positions()
                    if nxt_exits:
                        actions.append(f"nxt_monitor_exit:{len(nxt_exits)}")
                if t_now >= t_nxt_liq and day not in self._nxt_liquidated_dates:
                    if self.day_symbols:
                        nxt_liqs = self.liquidate_nxt_positions()
                        actions.append(f"nxt_liquidate:{len(nxt_liqs)}")
                    else:
                        self._nxt_liquidated_dates.add(day)

            # 5) Post-market daily investment summary notification
            # (If carrying NXT positions past 15:35, wait until NXT positions close.)
            waiting_nxt_summary = bool(
                nxt_enabled and self.day_symbols and day not in self._nxt_liquidated_dates
            )
            if t_now >= t_summary and day not in self._summary_sent_dates and not waiting_nxt_summary:
                try:
                    self.send_daily_summary(date_str=day, notify=True)
                    actions.append("daily_summary")
                except Exception as exc:
                    _log.error("Post-market daily summary failed: %s", exc)
                    actions.append("daily_summary_error")

            # 6) 18:00 Evening daily-bar pre-cache & watchlist preparation for tomorrow
            evening_lbl = self.evening_prep_label
            if evening_lbl:
                t_evening = _parse_hhmm(evening_lbl, (18, 0))
                if t_now >= t_evening and day not in self._evening_prep_dates:
                    try:
                        self.run_evening_prep(notify=True)
                        actions.append("evening_prep")
                    except Exception as exc:
                        _log.error("Evening prep failed: %s", exc)
                        actions.append("evening_prep_error")

            return {"time": now.isoformat(), "actions": actions}

    @property
    def is_scheduler_running(self) -> bool:
        return self._scheduler_thread is not None and self._scheduler_thread.is_alive()

    def start_scheduler(self) -> bool:
        """Start the background KST day-trading loop."""
        with self._lock:
            if self.is_scheduler_running:
                return False
            self._stop_event.clear()
            self._scheduler_thread = threading.Thread(
                target=self._scheduler_loop,
                name="stockbot-daytrader",
                daemon=True,
            )
            self._scheduler_thread.start()
            self._last_event = "자동 당일매매 스케줄러 시작됨"
            _log.info("DayTrader scheduler started (interval=%ds)", self.config.monitor_interval_seconds)
            return True

    def stop_scheduler(self) -> bool:
        """Stop the background KST day-trading loop."""
        # Signal stop OUTSIDE self._lock so a long-running tick() sees it immediately
        self._stop_event.set()
        with self._lock:
            if not self.is_scheduler_running:
                return False
            thread = self._scheduler_thread
        if thread is not None:
            thread.join(timeout=5.0)
        with self._lock:
            self._scheduler_thread = None
            self._last_event = "자동 당일매매 스케줄러 중지됨"
        _log.info("DayTrader scheduler stopped")
        return True

    def _scheduler_loop(self) -> None:
        interval = max(2, int(self.config.monitor_interval_seconds))
        while not self._stop_event.is_set():
            try:
                self.tick()
            except Exception as exc:
                _log.error("DayTrader tick error: %s", exc)
            self._stop_event.wait(interval)

    # -- Status / Helpers ------------------------------------------------
    def status_dict(self) -> Dict[str, Any]:
        with self._lock:
            day = self.today_str()
            return {
                "now_kst": self.now().isoformat(),
                "broker": self.config.broker,
                "dry_run": self.config.dry_run,
                "scheduler_running": self.is_scheduler_running,
                "last_tick_at": self._last_tick_at.isoformat() if self._last_tick_at else None,
                "last_event": self._last_event,
                "rules": {
                    "scan_times": list(self.config.scan_times),
                    "morning_exit_time": self.morning_exit_label or None,
                    "afternoon_prescan_time": self.afternoon_prescan_label or None,
                    "afternoon_buy_time": self.afternoon_buy_label or None,
                    "afternoon_buy_end_time": self.afternoon_buy_end_label or None,
                    "afternoon_max_buy_count": (
                        int(getattr(self.config, "afternoon_max_buy_count", 0) or 0)
                        or self.config.max_buy_count
                    ),
                    "afternoon_max_order_value": (
                        getattr(self.config, "afternoon_max_order_value", None)
                        or self.config.max_order_value
                    ),
                    "max_order_value": self.config.max_order_value,
                    "budget_mode": (
                        "full_cash"
                        if (self.config.max_order_value is None and self.config.max_position_pct <= 0)
                        else "capped"
                    ),
                    "cash_fee_buffer_pct": round(
                        float(getattr(self.config, "cash_fee_buffer_pct", 0.002)) * 100, 2
                    ),
                    "max_price": getattr(self.config, "max_price", None),
                    "split_buy_enabled": bool(getattr(self.config, "split_buy_enabled", False)),
                    "split_first_ratio": round(float(getattr(self.config, "split_first_ratio", 0.50)) * 100, 1),
                    "split_addon_delay_seconds": int(
                        getattr(self.config, "split_addon_delay_seconds", 60) or 0
                    ),
                    "evening_prep_time": self.evening_prep_label or None,
                    "liquidation_time": self.config.liquidation_time,
                    "nxt_aftermarket_enabled": bool(
                        getattr(self.config, "nxt_aftermarket_enabled", False)
                    ),
                    "nxt_liquidation_time": str(
                        getattr(self.config, "nxt_liquidation_time", "19:50") or "19:50"
                    ),
                    "summary_time": getattr(self.config, "summary_time", "15:35"),
                    "top_n": self.config.top_n,
                    "max_buy_count": self.config.max_buy_count,
                    "take_profit_pct": round(self.config.take_profit_pct * 100, 2),
                    "stop_loss_pct": round(self.config.stop_loss_pct * 100, 2),
                    "hard_stop_loss_pct": round(float(getattr(self.config, "hard_stop_loss_pct", 0.05)) * 100, 2),
                    "stop_loss_analysis_enabled": bool(getattr(self.config, "stop_loss_analysis_enabled", True)),
                    "stop_loss_min_signals": int(getattr(self.config, "stop_loss_min_signals", 2)),
                    "stop_loss_require_volume": bool(getattr(self.config, "stop_loss_require_volume", True)),
                    "order_type": getattr(self.config, "order_type", "limit"),
                    "slippage_pct": round(float(getattr(self.config, "slippage_pct", 0.008)) * 100, 2),
                    "buy_limit_offset_pct": (
                        round(float(getattr(self.config, "buy_limit_offset_pct")) * 100, 2)
                        if getattr(self.config, "buy_limit_offset_pct", None) is not None
                        else None
                    ),
                    "max_return_pct": getattr(self.config, "max_return_pct", 15.0),
                    "unfilled_cancel_seconds": getattr(self.config, "unfilled_cancel_seconds", 60),
                    "monitor_interval_seconds": self.config.monitor_interval_seconds,
                    "min_volume": self.config.min_volume,
                    "min_trading_value": float(getattr(self.config, "min_trading_value", 0.0) or 0.0),
                    "min_return_pct": self.config.min_return_pct,
                    "max_position_pct": round(self.config.max_position_pct * 100, 1),
                    "max_positions": self.config.max_positions,
                    "daytrade_liquidate_all": self.config.daytrade_liquidate_all,
                    "enable_technical_analysis": self.config.enable_technical_analysis,
                    "require_technical_signal": self.config.require_technical_signal,
                    "technical_weight": round(self.config.technical_weight * 100, 0),
                    "max_rsi": getattr(self.config, "max_rsi", None),
                    "max_prev_day_return_pct": getattr(self.config, "max_prev_day_return_pct", None),
                    "max_disparity_5d_pct": getattr(self.config, "max_disparity_5d_pct", None),
                    "max_bb_upper_excess_pct": getattr(self.config, "max_bb_upper_excess_pct", None),
                    "entry_filter_enabled": bool(getattr(self.config, "entry_filter_enabled", False)),
                    "entry_max_pullback_from_high_pct": float(
                        getattr(self.config, "entry_max_pullback_from_high_pct", 2.5)
                    ),
                    "entry_max_zero_vol_ratio": round(
                        float(getattr(self.config, "entry_max_zero_vol_ratio", 0.0) or 0.0) * 100, 1
                    ),
                    "entry_gap_exhaustion_min_gap_pct": float(
                        getattr(self.config, "entry_gap_exhaustion_min_gap_pct", 0.0) or 0.0
                    ),
                    "entry_gap_exhaustion_max_intraday_pct": float(
                        getattr(self.config, "entry_gap_exhaustion_max_intraday_pct", 2.0) or 2.0
                    ),
                    "entry_stale_high_window_minutes": int(
                        getattr(self.config, "entry_stale_high_window_minutes", 0) or 0
                    ),
                    "sector_first_enabled": bool(getattr(self.config, "sector_first_enabled", False)),
                    "sector_strict_only": bool(getattr(self.config, "sector_strict_only", False)),
                    "sector_top_k": int(getattr(self.config, "sector_top_k", 5)),
                    "sector_max_rank": int(getattr(self.config, "sector_max_rank", 0) or 0),
                    "sector_max_20d_return_pct": float(
                        getattr(self.config, "sector_max_20d_return_pct", 0.0) or 0.0
                    ),
                    "sector_min_change_pct": float(getattr(self.config, "sector_min_change_pct", 1.5)),
                    "sector_min_leader_change_pct": float(
                        getattr(self.config, "sector_min_leader_change_pct", 0.0) or 0.0
                    ),
                    "sector_min_rise_ratio": round(
                        float(getattr(self.config, "sector_min_rise_ratio", 0.55)) * 100, 1
                    ),
                    "sector_bonus": float(getattr(self.config, "sector_bonus", 0.25)),
                    "early_breakout_mode": bool(getattr(self.config, "early_breakout_mode", False)),
                    "early_breakout_min_pct": float(getattr(self.config, "early_breakout_min_pct", 2.5)),
                    "early_breakout_max_pct": float(getattr(self.config, "early_breakout_max_pct", 8.5)),
                    "continuous_trading_enabled": bool(
                        getattr(self.config, "continuous_trading_enabled", False)
                    ),
                    "continuous_start_time": str(
                        getattr(self.config, "continuous_start_time", "09:05") or "09:05"
                    ),
                    "continuous_end_time": str(
                        getattr(self.config, "continuous_end_time", "14:40") or "14:40"
                    ),
                    "continuous_scan_interval_seconds": int(
                        getattr(self.config, "continuous_scan_interval_seconds", 60) or 60
                    ),
                    "max_daily_trades": int(getattr(self.config, "max_daily_trades", 3) or 0),
                    "reentry_cooldown_seconds": int(
                        getattr(self.config, "reentry_cooldown_seconds", 300) or 0
                    ),
                    "daily_loss_limit_pct": round(
                        float(getattr(self.config, "daily_loss_limit_pct", 0.07) or 0.0) * 100, 1
                    ),
                    "dynamic_tp_enabled": bool(getattr(self.config, "dynamic_tp_enabled", False)),
                    "dynamic_tp_activate_pct": round(
                        float(getattr(self.config, "dynamic_tp_activate_pct", 0.03) or 0.03) * 100, 2
                    ),
                    "trailing_stop_pct": round(
                        float(getattr(self.config, "trailing_stop_pct", 0.015) or 0.015) * 100, 2
                    ),
                    "time_stop_minutes": int(getattr(self.config, "time_stop_minutes", 0) or 0),
                    "ai_advisor_enabled": bool(self.ai_advisor.enabled),
                    "ai_intervention_mode": self._ai_mode(),
                    "ai_advisor_backend": self.ai_advisor.backend,
                    "ai_advisor_model": self.ai_advisor.model,
                    "ai_min_confidence": round(self.ai_advisor.min_confidence * 100, 0),
                    "ai_entry_fallback_buy": bool(getattr(self.config, "ai_entry_fallback_buy", False)),
                    "ai_entry_max_slippage_pct": float(
                        getattr(self.config, "ai_entry_max_slippage_pct", 0.0) or 0.0
                    ),
                    "ai_exit_override_enabled": bool(
                        getattr(self.config, "ai_exit_override_enabled", False)
                    ),
                    "emergency_stop_loss_pct": round(
                        float(getattr(self.config, "emergency_stop_loss_pct", 0.0) or 0.0) * 100, 2
                    ),
                },
                "today": {
                    "date": day,
                    "is_trading_day": self.is_trading_day(self.now()),
                    "daily_trades_used": int(self._daily_entry_count_by_date.get(day, 0)),
                    "daily_realized_pnl": round(float(self._daily_realized_pnl_by_date.get(day, 0.0)), 2),
                    "daily_loss_halted": day in self._daily_loss_halted_dates,
                    "leading_sectors": list(self._last_leading_sectors),
                    "recent_ai_decisions": list(reversed(self._ai_recent_decisions[-10:])),
                    "first_scan_done": (day, self.first_scan_label) in self._completed_scans,
                    "second_scan_done": (day, self.second_scan_label) in self._completed_scans,
                    "morning_buy_done": day in self._buy_executed_dates,
                    "morning_closed": day in self._morning_closed_dates,
                    "afternoon_prescan_done": bool(
                        self.afternoon_prescan_label
                        and (day, self.afternoon_prescan_label) in self._completed_scans
                    ),
                    "afternoon_scan_done": bool(
                        self.afternoon_buy_label
                        and (day, self.afternoon_buy_label) in self._completed_scans
                    ),
                    "afternoon_buy_done": day in self._afternoon_buy_executed_dates,
                    "evening_prep_done": day in self._evening_prep_dates,
                    "liquidated": day in self._liquidated_dates,
                    "nxt_liquidated": day in self._nxt_liquidated_dates,
                    "summary_sent": day in self._summary_sent_dates,
                    "day_symbols": [
                        {"symbol": s, "name": n} for s, n in self.day_symbols.items()
                    ],
                    "pending_split_addons": [
                        {
                            "symbol": p["symbol"],
                            "name": p["name"],
                            "session": p["session"],
                            "entry_price": p["entry_price"],
                            "remaining_budget": p["remaining_budget"],
                            "deadline_hhmm": p["deadline_hhmm"],
                        }
                        for p in self._split_addon_plans.values()
                    ],
                    "soft_stop_loss_holds": list(self._soft_sl_holds.values()),
                    "no_stoploss_symbols": sorted(self._no_stoploss_symbols),
                    "carryover_plans": dict(self._carryover_plans),
                    "carryover_active_symbols": sorted(self._carryover_active_symbols),
                    "daily_cache": self.daily_cache.summary_dict() if self.daily_cache is not None else None,
                    "long_term_count": len(self.long_term_symbols),
                    "long_term_symbols": sorted(self.long_term_symbols),
                },
                "trade_log": [r.to_dict() for r in reversed(self.trade_log[-100:])],
            }

    def _safe_account(self) -> AccountState:
        try:
            return self.broker.get_account()
        except Exception as exc:
            _log.warning("Could not fetch account: %s", exc)
            return AccountState(cash=0.0, equity=0.0, currency="KRW")

    def _safe_positions(self) -> Dict[str, Position]:
        try:
            return self.broker.get_positions()
        except Exception as exc:
            _log.warning("Could not fetch positions: %s", exc)
            return {}

    def _account_excluding_reserved_addons(self, account: AccountState) -> AccountState:
        """Subtract cash already reserved for pending 2nd-tranche split add-ons."""
        reserved = sum(
            max(0.0, float(p.get("remaining_budget") or 0.0))
            for p in self._split_addon_plans.values()
        )
        if reserved <= 0:
            return account
        return AccountState(
            cash=max(0.0, float(account.cash) - reserved),
            equity=account.equity,
            currency=account.currency,
        )

    def _lookup_broker_buyable(
        self,
        symbol: str,
        price: Optional[float],
        order_type: OrderType = OrderType.LIMIT,
    ) -> Optional[Dict[str, Any]]:
        """Query broker authoritative buying power / max buyable shares if supported."""
        fn = getattr(self.broker, "get_buyable_info", None)
        if not callable(fn):
            return None
        try:
            info = fn(symbol, price=price, order_type=order_type)
            return info if isinstance(info, dict) else None
        except Exception as exc:
            _log.warning("Broker get_buyable_info failed for %s: %s", symbol, exc)
            return None

    @staticmethod
    def _is_insufficient_cash_error(error_msg: Optional[str]) -> bool:
        if not error_msg:
            return False
        text = str(error_msg).lower()
        return any(
            token in text
            for token in (
                "주문가능금액",
                "주문 가능 금액",
                "예수금",
                "증거금",
                "잔고 부족",
                "잔액 부족",
                "잔액이 부족",
                "미수",
                "insufficient cash",
                "apbk0952",
                "apbk0656",
            )
        )

    def _lookup_broker_quote(self, symbol: str) -> Dict[str, float]:
        """Fetch real-time broker quote (price + daily upper/lower limits) if supported."""
        get_quote = getattr(self.broker, "get_quote", None)
        if callable(get_quote):
            try:
                q = get_quote(symbol)
                if isinstance(q, dict) and q.get("price") and float(q["price"]) > 0:
                    numeric: Dict[str, float] = {}
                    for key in ("price", "open", "high", "low", "upper_limit", "lower_limit", "prev_close", "change_pct"):
                        val = q.get(key)
                        if isinstance(val, (int, float)) and not isinstance(val, bool) and val > 0:
                            numeric[key] = float(val)
                    return numeric
            except Exception as exc:
                _log.debug("Broker get_quote failed for %s: %s", symbol, exc)
        return {}

    def _lookup_price(self, symbol: str) -> Optional[float]:
        get_price = getattr(self.data_provider, "get_price", None)
        if callable(get_price):
            try:
                p = get_price(symbol)
                if p is not None and float(p) > 0:
                    return float(p)
            except Exception:
                pass
        try:
            bars = self.data_provider.get_bars(symbol, self.config.interval, 1)
            return bars[-1].close if bars else None
        except Exception:
            return None
