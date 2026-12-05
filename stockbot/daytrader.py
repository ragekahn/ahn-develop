"""Intraday surge day-trading engine & KST scheduler.

Orchestrates the full KRX day-trading lifecycle:
  1. 08:00 KST — 1st TOP 10 scan (high volume + rising return)
  2. 09:00 KST — 2nd TOP 10 scan -> compare 08:00 vs 09:00 momentum -> auto-buy
  3. 09:00~15:14 KST — intraday monitoring for take-profit (+5%) & stop-loss (-3%)
  4. 15:15 KST — end-of-day liquidation of day-traded positions before close
"""
from __future__ import annotations

import threading
from datetime import datetime, time as dtime
from typing import Any, Callable, Dict, List, Optional, Sequence, Set, Tuple
from zoneinfo import ZoneInfo

from .broker.base import Broker
from .config import Config
from .data.base import DataProvider
from .krx_tick import compute_marketable_limit_price
from .logger import get_logger
from .models import (
    AccountState,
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
from .risk import RiskManager
from .screener import (
    KISMarketScreener,
    MarketScreener,
    NaverMarketScreener,
    ScanHistoryStore,
    compare_scans,
    detect_krx_session,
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
        notifier: Optional[TelegramNotifier] = None,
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
        if screener is not None:
            self.screener = screener
        else:
            naver_screener = NaverMarketScreener(
                min_volume=config.min_volume,
                min_return_pct=config.min_return_pct,
                max_return_pct=getattr(config, "max_return_pct", None),
                min_price=config.min_price,
                exclude_etf_spac=config.exclude_etf_spac,
                data_provider=data_provider,
                enable_technical_analysis=config.enable_technical_analysis,
                require_technical_signal=config.require_technical_signal,
                technical_weight=config.technical_weight,
                tech_pool_size=config.tech_pool_size,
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
                    exclude_etf_spac=config.exclude_etf_spac,
                    data_provider=data_provider,
                    enable_technical_analysis=config.enable_technical_analysis,
                    require_technical_signal=config.require_technical_signal,
                    technical_weight=config.technical_weight,
                    tech_pool_size=config.tech_pool_size,
                    now_fn=self._now_fn,
                )
            else:
                self.screener = naver_screener

        self._lock = threading.RLock()
        self.day_symbols: Dict[str, str] = {}  # symbols bought today: code -> name
        self.long_term_symbols: Set[str] = set()  # pre-existing holdings excluded from day-trading
        self.trade_log: List[DayTradeRecord] = []
        self._completed_scans: Set[Tuple[str, str]] = set()
        self._empty_scan_retries: Dict[Tuple[str, str], int] = {}
        self._empty_scan_last_ts: Dict[Tuple[str, str], datetime] = {}
        self._trading_day_cache: Dict[str, bool] = {}
        self._pending_buy_orders: Dict[str, Dict[str, Any]] = {}
        self._buy_executed_dates: Set[str] = set()
        self._liquidated_dates: Set[str] = set()
        self._summary_sent_dates: Set[str] = set()
        self._last_tick_at: Optional[datetime] = None
        self._last_event: str = "대기 중"
        self._long_term_synced: bool = False

        # Background scheduler state
        self._stop_event = threading.Event()
        self._scheduler_thread: Optional[threading.Thread] = None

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

    # -- 2. TOP 10 Surge Screener ----------------------------------------
    def run_scan(
        self,
        label: str = "manual",
        min_volume: Optional[int] = None,
        min_return_pct: Optional[float] = None,
        scheduled: bool = False,
    ) -> ScanSnapshot:
        """Execute a TOP-N market scan and store the snapshot."""
        with self._lock:
            snap = self.screener.scan(
                top_n=self.config.top_n,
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
                self.notifier.notify_scan(snap)
            return snap

    def get_today_scans(self) -> Dict[str, Optional[ScanSnapshot]]:
        day = self.today_str()
        first_lbl = self.first_scan_label
        second_lbl = self.second_scan_label
        return {
            "first": self.store.get(first_lbl, day),
            "second": self.store.get(second_lbl, day),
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

    # -- 3. Order Execution (Buy / Sell) ---------------------------------
    def buy_symbol(
        self,
        symbol: str,
        price: Optional[float] = None,
        name: str = "",
        quantity: Optional[int] = None,
        reason: str = "SURGE_BUY",
        slots: int = 1,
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

            live_quote = self._lookup_broker_quote(sym)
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
            limit_price: Optional[float] = None
            sizing_price = float(ref_price)
            if use_limit:
                limit_price = compute_marketable_limit_price(
                    symbol=sym,
                    ref_price=ref_price,
                    side=Side.BUY,
                    slippage_pct=slippage_pct,
                    upper_limit=live_quote.get("upper_limit"),
                    lower_limit=live_quote.get("lower_limit"),
                )
                sizing_price = limit_price

            qty = (
                int(quantity)
                if quantity is not None and int(quantity) > 0
                else self.risk.calculate_buy_quantity(sizing_price, account, slots=slots)
            )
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
                order_type=OrderType.LIMIT if use_limit else OrderType.MARKET,
                limit_price=limit_price,
            )
            order._reference_price = sizing_price  # type: ignore[attr-defined]

            # Evaluate MAX_POSITIONS strictly against day-trading positions,
            # so existing long-term holdings do NOT block new day-trade entries.
            day_positions = self._daytrade_positions(positions)
            decision = self.risk.evaluate(order, account, day_positions)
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
            fill_price = filled.filled_price or ref_price
            if filled.status in (OrderStatus.FILLED, OrderStatus.PENDING):
                self.day_symbols[sym] = name or sym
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

            use_limit = (
                not force_market
                and (getattr(self.config, "order_type", "limit") or "limit").lower() == "limit"
            )
            slippage_pct = max(0.0, float(getattr(self.config, "slippage_pct", 0.008)))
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
            realized_pnl = (fill_price - pos.avg_price) * order.quantity if pos.avg_price > 0 else 0.0
            realized_ret = (
                ((fill_price - pos.avg_price) / pos.avg_price * 100.0)
                if pos.avg_price > 0
                else 0.0
            )

            if filled.status in (OrderStatus.FILLED, OrderStatus.PENDING) and order.quantity >= pos.quantity:
                self.day_symbols.pop(sym, None)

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

    def execute_morning_buys(
        self, candidates: Optional[Sequence[ScreenedStock]] = None
    ) -> List[DayTradeRecord]:
        """Auto-buy the top momentum candidates after the 09:00 scan."""
        with self._lock:
            picks = (
                list(candidates)
                if candidates is not None
                else self.get_momentum_candidates(max_picks=self.config.max_buy_count)
            )
            if not picks:
                self._last_event = "매수 후보 종목 없음"
                return []

            positions = self._safe_positions()
            self.sync_long_term_holdings(positions)
            to_buy = [
                c
                for c in picks
                if c.symbol.strip().upper() not in self.long_term_symbols
                and (c.symbol not in positions or positions[c.symbol].quantity <= 0)
            ][: max(1, self.config.max_buy_count)]

            if not to_buy:
                self._last_event = "추천 종목 이미 보유 중"
                return []

            records: List[DayTradeRecord] = []
            remaining_slots = len(to_buy)
            for cand in to_buy:
                tag = (
                    f"8시→9시 연속급등 (+{cand.change_pct:.2f}%, Δ{cand.momentum_delta_pct:+.2f}%p)"
                    if cand.matched_both_scans and cand.momentum_delta_pct is not None
                    else f"9시 급등주 (+{cand.change_pct:.2f}%, 거래량 {cand.volume:,d})"
                )
                rec = self.buy_symbol(
                    symbol=cand.symbol,
                    price=cand.price,
                    name=cand.name,
                    reason=tag,
                    slots=remaining_slots,
                )
                records.append(rec)
                remaining_slots = max(1, remaining_slots - 1)

            self._buy_executed_dates.add(self.today_str())
            if records and self.notifier and self.notifier.enabled:
                self.notifier.notify_trades("아침 급등주 자동매수", records)
            return records

    def monitor_positions(self, include_all: bool = False) -> List[DayTradeRecord]:
        """Check held positions against take-profit (+5%) and stop-loss (-3%) thresholds."""
        with self._lock:
            # Avoid hammering KIS TTTC8434R every 5s when no day-traded positions exist
            if not include_all and self._long_term_synced and not self.day_symbols:
                return []
            positions = self._safe_positions()
            if not positions:
                return []
            self.sync_long_term_holdings(positions)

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
                ret_ratio = (cur_price - pos.avg_price) / pos.avg_price

                if self.config.take_profit_pct > 0 and ret_ratio >= self.config.take_profit_pct:
                    reason = (
                        f"TAKE_PROFIT ({ret_ratio * 100:+.2f}% >= "
                        f"+{self.config.take_profit_pct * 100:.1f}%)"
                    )
                    records.append(self.sell_symbol(sym, price=cur_price, reason=reason))
                elif self.config.stop_loss_pct > 0 and ret_ratio <= -self.config.stop_loss_pct:
                    reason = (
                        f"STOP_LOSS ({ret_ratio * 100:+.2f}% <= "
                        f"-{self.config.stop_loss_pct * 100:.1f}%)"
                    )
                    # Emergency stop-loss always uses MARKET order for guaranteed exit
                    records.append(
                        self.sell_symbol(sym, price=cur_price, reason=reason, force_market=True)
                    )

            if records and self.notifier and self.notifier.enabled:
                self.notifier.notify_trades("장중 익절/손절 매도", records)
            return records

    def liquidate_day_positions(
        self, include_all: Optional[bool] = None
    ) -> List[DayTradeRecord]:
        """Liquidate remaining intraday positions before market close (15:15 KST)."""
        with self._lock:
            positions = self._safe_positions()
            self.sync_long_term_holdings(positions)
            targets = [
                (sym, pos)
                for sym, pos in positions.items()
                if pos.quantity > 0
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
                        reason=f"EOD_LIQUIDATION ({self.config.liquidation_time} 당일 청산)",
                        force_market=True,
                    )
                )
            self._liquidated_dates.add(self.today_str())
            if records:
                self._last_event = f"당일 청산 완료 ({len(records)}건)"
                if self.notifier and self.notifier.enabled:
                    self.notifier.notify_trades(
                        f"{self.config.liquidation_time} 당일 전량 청산", records
                    )
            else:
                self._last_event = "당일 청산 대상 종목 없음"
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
                positions = self._safe_positions()
                for rec in cancelled:
                    pos = positions.get(rec.symbol)
                    if pos is None or pos.quantity <= 0:
                        self.day_symbols.pop(rec.symbol, None)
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
            actions: List[str] = []

            if not allow_weekends and now.weekday() >= 5:
                return {"time": now.isoformat(), "actions": ["weekend_skip"]}

            if not allow_weekends and not self.is_trading_day(now):
                self._last_event = f"KRX 휴장일 ({day}) — 자동매매 휴무"
                return {"time": now.isoformat(), "actions": ["holiday_skip"]}

            t_now = now.time()
            t_first = _parse_hhmm(self.first_scan_label, (8, 35))
            t_second = _parse_hhmm(self.second_scan_label, (9, 7))
            t_liq = _parse_hhmm(self.config.liquidation_time, (15, 15))
            t_summary = _parse_hhmm(getattr(self.config, "summary_time", "15:35"), (15, 35))

            # 1) 08:00 1st scan (pre-market NXT / expected-match)
            first_key = (day, self.first_scan_label)
            first_last = self._empty_scan_last_ts.get(first_key)
            first_ready = first_last is None or (now - first_last).total_seconds() >= 15
            if t_first <= t_now < t_second and first_key not in self._completed_scans and first_ready:
                try:
                    snap = self.run_scan(label=self.first_scan_label, scheduled=True)
                    actions.append(
                        f"scan:{self.first_scan_label}"
                        if first_key in self._completed_scans
                        else f"scan_retry:{self.first_scan_label}"
                    )
                except Exception as exc:
                    _log.error("Scheduled %s scan failed: %s", self.first_scan_label, exc)
                    actions.append(f"scan_error:{self.first_scan_label}")

            # 2) 09:00 2nd scan (regular KRX) + auto-buy
            second_key = (day, self.second_scan_label)
            second_last = self._empty_scan_last_ts.get(second_key)
            second_ready = second_last is None or (now - second_last).total_seconds() >= 15
            if t_second <= t_now < t_liq and second_key not in self._completed_scans and second_ready:
                try:
                    snap = self.run_scan(label=self.second_scan_label, scheduled=True)
                    actions.append(
                        f"scan:{self.second_scan_label}"
                        if second_key in self._completed_scans
                        else f"scan_retry:{self.second_scan_label}"
                    )
                except Exception as exc:
                    _log.error("Scheduled %s scan failed: %s", self.second_scan_label, exc)
                    actions.append(f"scan_error:{self.second_scan_label}")

            if (
                t_second <= t_now < t_liq
                and (day, self.second_scan_label) in self._completed_scans
                and day not in self._buy_executed_dates
            ):
                buys = self.execute_morning_buys()
                actions.append(f"morning_buy:{len(buys)}")

            # 3) Intraday unfilled-buy auto-cancel + TP/SL monitor
            if t_second <= t_now < t_liq:
                cancelled = self.cancel_stale_buy_orders()
                if cancelled:
                    actions.append(f"cancel_unfilled:{len(cancelled)}")
                exits = self.monitor_positions()
                if exits:
                    actions.append(f"monitor_exit:{len(exits)}")

            # 4) 15:15 EOD liquidation
            if t_now >= t_liq and day not in self._liquidated_dates:
                liqs = self.liquidate_day_positions()
                actions.append(f"liquidate:{len(liqs)}")

            # 5) 15:35 Post-market daily investment summary notification
            if t_now >= t_summary and day not in self._summary_sent_dates:
                try:
                    self.send_daily_summary(date_str=day, notify=True)
                    actions.append("daily_summary")
                except Exception as exc:
                    _log.error("Post-market daily summary failed: %s", exc)
                    actions.append("daily_summary_error")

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
        with self._lock:
            if not self.is_scheduler_running:
                return False
            self._stop_event.set()
            thread = self._scheduler_thread
        if thread is not None:
            thread.join(timeout=3.0)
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
                    "liquidation_time": self.config.liquidation_time,
                    "summary_time": getattr(self.config, "summary_time", "15:35"),
                    "top_n": self.config.top_n,
                    "max_buy_count": self.config.max_buy_count,
                    "take_profit_pct": round(self.config.take_profit_pct * 100, 2),
                    "stop_loss_pct": round(self.config.stop_loss_pct * 100, 2),
                    "order_type": getattr(self.config, "order_type", "limit"),
                    "slippage_pct": round(float(getattr(self.config, "slippage_pct", 0.008)) * 100, 2),
                    "max_return_pct": getattr(self.config, "max_return_pct", 15.0),
                    "unfilled_cancel_seconds": getattr(self.config, "unfilled_cancel_seconds", 60),
                    "monitor_interval_seconds": self.config.monitor_interval_seconds,
                    "min_volume": self.config.min_volume,
                    "min_return_pct": self.config.min_return_pct,
                    "max_position_pct": round(self.config.max_position_pct * 100, 1),
                    "max_positions": self.config.max_positions,
                    "daytrade_liquidate_all": self.config.daytrade_liquidate_all,
                    "enable_technical_analysis": self.config.enable_technical_analysis,
                    "require_technical_signal": self.config.require_technical_signal,
                    "technical_weight": round(self.config.technical_weight * 100, 0),
                },
                "today": {
                    "date": day,
                    "is_trading_day": self.is_trading_day(self.now()),
                    "first_scan_done": (day, self.first_scan_label) in self._completed_scans,
                    "second_scan_done": (day, self.second_scan_label) in self._completed_scans,
                    "morning_buy_done": day in self._buy_executed_dates,
                    "liquidated": day in self._liquidated_dates,
                    "summary_sent": day in self._summary_sent_dates,
                    "day_symbols": [
                        {"symbol": s, "name": n} for s, n in self.day_symbols.items()
                    ],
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

    def _lookup_broker_quote(self, symbol: str) -> Dict[str, float]:
        """Fetch real-time broker quote (price + daily upper/lower limits) if supported."""
        get_quote = getattr(self.broker, "get_quote", None)
        if callable(get_quote):
            try:
                q = get_quote(symbol)
                if isinstance(q, dict) and q.get("price") and float(q["price"]) > 0:
                    numeric: Dict[str, float] = {}
                    for key in ("price", "upper_limit", "lower_limit", "prev_close", "change_pct"):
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
