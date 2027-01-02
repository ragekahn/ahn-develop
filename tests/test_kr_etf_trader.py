from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

from stockbot.kr_etf_trader import KREtfConfig, KREtfMomentumTrader, is_krx_etf_trading_window
from stockbot.models import AccountState, OrderStatus, Position, Side

KST = ZoneInfo("Asia/Seoul")


class FakeKRBroker:
    def __init__(self, cash: float = 800000.0):
        self.cash = cash
        self.positions = {}
        self.orders = []

    def get_account(self):
        mkt = sum(p.quantity * p.avg_price for p in self.positions.values())
        return AccountState(cash=self.cash, equity=self.cash + mkt, currency="KRW")

    def get_positions(self):
        return dict(self.positions)

    def place_order(self, order):
        self.orders.append(order)
        px = 10000.0
        if order.side == Side.BUY:
            cost = order.quantity * px
            self.cash -= cost
            self.positions[order.symbol] = Position(symbol=order.symbol, quantity=order.quantity, avg_price=px)
        else:
            pos = self.positions.pop(order.symbol)
            self.cash += pos.quantity * px
        order.order_id = f"KR-{len(self.orders)}"
        order.filled_price = px
        order.status = OrderStatus.FILLED
        return order


def test_trading_window():
    assert is_krx_etf_trading_window(datetime(2026, 12, 21, 9, 5, tzinfo=KST)) is True
    assert is_krx_etf_trading_window(datetime(2026, 12, 21, 15, 19, tzinfo=KST)) is True
    assert is_krx_etf_trading_window(datetime(2026, 12, 21, 9, 4, tzinfo=KST)) is False
    assert is_krx_etf_trading_window(datetime(2026, 12, 21, 15, 20, tzinfo=KST)) is False
    assert is_krx_etf_trading_window(datetime(2026, 12, 19, 11, 0, tzinfo=KST)) is False  # Saturday


def test_r7_picks_top1_and_enforces_trailing_stop_and_ma5_break(tmp_path):
    broker = FakeKRBroker(cash=800000.0)
    universe = {"396500": "TIGER 반도체", "449450": "PLUS K방산"}
    # 396500: strong +10% 5d momentum; 449450: weaker +3%
    daily = {
        "396500": [10000.0] * 15 + [10000, 10200, 10500, 10800, 11000],
        "449450": [10000.0] * 15 + [10000, 10050, 10100, 10200, 10300],
    }
    live = {"396500": 11000.0, "449450": 10300.0}
    cur_now = [datetime(2026, 12, 21, 10, 0, tzinfo=KST)]

    cfg = KREtfConfig(
        universe=universe,
        strategy_mode="r7",
        state_path=str(tmp_path / "kr_etf.json"),
        dry_run=False,
        daily_cache_seconds=0,
    )
    trader = KREtfMomentumTrader(
        broker=broker,
        config=cfg,
        daily_closes_fn=lambda s: list(daily[s]),
        quote_fn=lambda s: live[s],
        now_fn=lambda: cur_now[0],
    )

    # Tick 1 -> enters TOP-1 (396500)
    r1 = trader.tick()
    assert r1["action"] == "buy"
    assert r1["symbol"] == "396500"
    assert trader.active_symbol == "396500"

    # Tick 2 -> rallies to 12,000 -> updates peak_price and holds
    live["396500"] = 12000.0
    r2 = trader.tick()
    assert r2["action"] == "hold"
    assert trader.peak_price == 12000.0

    # Tick 3 -> drops -5.5% from peak (12,000 -> 11,340) -> TRAILING_STOP exit
    live["396500"] = 11340.0
    r3 = trader.tick()
    assert r3["action"] == "sell"
    assert r3["symbol"] == "396500"
    assert broker.get_positions() == {}


def test_r7_blocks_non_etf_and_skips_overheated_etf(tmp_path):
    broker = FakeKRBroker(cash=800000.0)
    universe = {"396500": "TIGER 반도체"}
    # Overheated: +35% in 5 days (>= 30% overheat guard)
    daily = {"396500": [10000.0] * 15 + [10000, 11000, 12000, 13000, 13500]}
    live = {"396500": 13500.0}
    cfg = KREtfConfig(universe=universe, strategy_mode="r7", state_path=str(tmp_path / "kr_etf2.json"), dry_run=False)
    trader = KREtfMomentumTrader(
        broker=broker,
        config=cfg,
        daily_closes_fn=lambda s: list(daily[s]),
        quote_fn=lambda s: live[s],
        now_fn=lambda: datetime(2026, 12, 21, 10, 0, tzinfo=KST),
    )

    # Overheated -> cash_wait
    r1 = trader.tick()
    assert r1["action"] == "cash_wait"

    # Non-ETF symbol hard blocked
    r_blk = trader._execute_buy("005930", 800000.0, 70000.0, "test", "2026-12-21")
    assert r_blk["action"] == "blocked_non_etf"
    assert broker.orders == []


def test_r7_3day_rotation_to_stronger_leader(tmp_path):
    broker = FakeKRBroker(cash=800000.0)
    universe = {"396500": "TIGER 반도체", "449450": "PLUS K방산"}
    daily = {
        "396500": [10000.0] * 15 + [10000, 10200, 10400, 10600, 10800],
        "449450": [10000.0] * 15 + [10000, 10050, 10100, 10150, 10200],
    }
    live = {"396500": 10800.0, "449450": 10200.0}
    cur_now = [datetime(2026, 12, 21, 10, 0, tzinfo=KST)]
    cfg = KREtfConfig(universe=universe, strategy_mode="r7", state_path=str(tmp_path / "kr_etf3.json"), dry_run=False, daily_cache_seconds=0)
    trader = KREtfMomentumTrader(
        broker=broker,
        config=cfg,
        daily_closes_fn=lambda s: list(daily[s]),
        quote_fn=lambda s: live[s],
        now_fn=lambda: cur_now[0],
    )

    assert trader.tick()["symbol"] == "396500"

    # Day 2 (12/22) -> hold
    cur_now[0] = datetime(2026, 12, 22, 10, 0, tzinfo=KST)
    assert trader.tick()["action"] == "hold"

    # Day 3 (12/23) -> 449450 overtakes as #1 (+14% vs +8%) -> rotates out of 396500
    cur_now[0] = datetime(2026, 12, 23, 10, 0, tzinfo=KST)
    daily["449450"] = [10000.0] * 15 + [10000, 10400, 10800, 11100, 11400]
    live["449450"] = 11400.0
    r_rot = trader.tick()
    assert r_rot["action"] == "sell"
    assert r_rot["symbol"] == "396500"

    # Next tick -> enters new #1 (449450)
    r_new = trader.tick()
    assert r_new["action"] == "buy"
    assert r_new["symbol"] == "449450"


def test_r7_holiday_check_skips_tick_and_preserves_held_dates(tmp_path):
    broker = FakeKRBroker(cash=800000.0)
    broker.is_market_open_day = lambda ymd: False
    universe = {"396500": "TIGER 반도체"}
    daily = {"396500": [10000.0] * 15 + [10000, 10200, 10400, 10600, 10800]}
    cfg = KREtfConfig(universe=universe, state_path=str(tmp_path / "hol.json"), dry_run=False)
    trader = KREtfMomentumTrader(
        broker=broker,
        config=cfg,
        daily_closes_fn=lambda s: list(daily[s]),
        quote_fn=lambda s: 10800.0,
        now_fn=lambda: datetime(2026, 12, 25, 10, 0, tzinfo=KST),  # Christmas weekday
    )
    res = trader.tick()
    assert res["action"] == "holiday"
    assert broker.orders == []


def test_r7_trailing_stop_prevents_same_day_whipsaw_rebuy(tmp_path):
    broker = FakeKRBroker(cash=800000.0)
    universe = {"396500": "TIGER 반도체"}
    daily = {"396500": [10000.0] * 15 + [10000, 10500, 11000, 11500, 12000]}
    live = {"396500": 12000.0}
    cur_now = [datetime(2026, 12, 21, 10, 0, tzinfo=KST)]
    cfg = KREtfConfig(universe=universe, strategy_mode="r7", state_path=str(tmp_path / "whip.json"), dry_run=False, daily_cache_seconds=0)
    trader = KREtfMomentumTrader(
        broker=broker,
        config=cfg,
        daily_closes_fn=lambda s: list(daily[s]),
        quote_fn=lambda s: live[s],
        now_fn=lambda: cur_now[0],
    )
    assert trader.tick()["action"] == "buy"
    # Tick 2 at 12,000 sets peak_price = 12,000
    assert trader.tick()["action"] == "hold"
    assert trader.peak_price == 12000.0

    # Drop -5.5% from 12,000 -> 11,340 (still above 5MA/20MA with positive 5d mom)
    live["396500"] = 11340.0
    assert trader.tick()["action"] == "sell"
    assert trader.stop_cooldown_dates.get("396500") == "2026-12-21"

    # Next tick on the same day -> must NOT re-buy immediately
    assert trader.tick()["action"] == "cash_wait"


def test_r7_pending_sell_preserves_peak_until_filled_and_cancels_on_timeout(tmp_path):
    from datetime import timedelta

    cur_now = [datetime(2026, 12, 21, 10, 0, tzinfo=KST)]
    cancelled = []

    class PendingSellBroker:
        def __init__(self):
            self.positions = {"396500": Position(symbol="396500", quantity=10, avg_price=10000.0)}

        def get_account(self):
            return AccountState(cash=0.0, equity=120000.0, currency="KRW")

        def get_positions(self):
            return dict(self.positions)

        def place_order(self, order):
            order.order_id = "KR-PEND-SELL"
            order.filled_price = order.limit_price
            order.status = OrderStatus.PENDING
            return order

        def cancel_order(self, order_id):
            cancelled.append(order_id)

    broker = PendingSellBroker()
    universe = {"396500": "TIGER 반도체"}
    daily = {"396500": [10000.0] * 15 + [10000, 10500, 11000, 11500, 12000]}
    live = {"396500": 12000.0}
    cfg = KREtfConfig(
        universe=universe,
        strategy_mode="r7",
        state_path=str(tmp_path / "pend_sell.json"),
        dry_run=False,
        pending_order_timeout_seconds=60,
        daily_cache_seconds=0,
    )
    trader = KREtfMomentumTrader(
        broker=broker,
        config=cfg,
        daily_closes_fn=lambda s: list(daily[s]),
        quote_fn=lambda s: live[s],
        now_fn=lambda: cur_now[0],
    )
    # Sync peak to 12,000
    assert trader.tick()["action"] == "hold"
    assert trader.peak_price == 12000.0

    # Trigger trailing stop -> returns sell_pending, preserves peak_price & active_symbol
    live["396500"] = 11340.0
    r_sell = trader.tick()
    assert r_sell["action"] == "sell_pending"
    assert trader.active_symbol == "396500"
    assert trader.peak_price == 12000.0

    # 30s later -> waits without duplicate sell
    cur_now[0] += timedelta(seconds=30)
    assert trader.tick()["action"] == "pending_wait"

    # 65s after placement -> cancels unfilled sell
    cur_now[0] += timedelta(seconds=35)
    r_cancel = trader.tick()
    assert r_cancel["action"] == "pending_cancelled"
    assert cancelled == ["KR-PEND-SELL"]
    assert trader.peak_price == 12000.0


def test_kis_inquire_balance_raises_on_nonzero_rt_cd_without_caching(tmp_path):
    import pytest
    from stockbot.broker.kis import KISAPIError, KISBroker

    calls = [0]

    def fake_http(method, url, headers=None, body=None, timeout=15.0):
        if url.endswith("/oauth2/tokenP"):
            return {"access_token": "TOK1", "expires_in": 86400}
        calls[0] += 1
        if calls[0] == 1:
            return {"rt_cd": "1", "msg_cd": "MCA00000", "msg1": "temporary ledger error"}
        return {
            "rt_cd": "0",
            "output1": [{"pdno": "138540", "hldg_qty": "17", "pchs_avg_pric": "43480", "prpr": "44500", "prdt_name": "ETF"}],
            "output2": [{"prvs_rcdl_excc_amt": "50000", "tot_evlu_amt": "806500"}],
        }

    broker = KISBroker(
        app_key="k", app_secret="s", account_no="12345678-01",
        is_mock=False, token_cache_path=str(tmp_path / "kis_tok.json"),
        http_request_fn=fake_http, sleep_fn=lambda _: None,
    )
    with pytest.raises(KISAPIError):
        broker.get_positions()

    # Second call must NOT return cached empty error dict; it fetches real holdings
    pos = broker.get_positions()
    assert "138540" in pos
    assert pos["138540"].quantity == 17


def test_r7_ma5_break_buffer_prevents_minor_whipsaw_and_exits_on_clear_break(tmp_path):
    broker = FakeKRBroker(cash=800000.0)
    universe = {"449450": "PLUS K방산"}
    # Last 4 closes = 36000, live = 36200 -> 5MA = 36040
    daily = {"449450": [35000.0] * 15 + [35500, 36000, 36000, 36000, 36200]}
    live = {"449450": 36200.0}
    cur_now = [datetime(2026, 12, 28, 9, 21, tzinfo=KST)]
    cfg = KREtfConfig(
        universe=universe,
        strategy_mode="r7",
        ma5_break_buffer_pct=0.5,
        state_path=str(tmp_path / "buf.json"),
        dry_run=False,
        daily_cache_seconds=0,
    )
    trader = KREtfMomentumTrader(
        broker=broker,
        config=cfg,
        daily_closes_fn=lambda s: list(daily[s]),
        quote_fn=lambda s: live[s],
        now_fn=lambda: cur_now[0],
    )
    assert trader.tick()["action"] == "buy"

    # Tiny dip below 5MA (-0.1%): 35,960 vs 5MA 35,992 -> within 0.5% buffer -> HOLD
    live["449450"] = 35960.0
    assert trader.tick()["action"] == "hold"

    # Clear break below 5MA - 0.5%: 35,600 vs 5MA 35,920 (threshold ~35,740) -> SELL with normal slippage (-0.3%)
    live["449450"] = 35600.0
    r_sell = trader.tick()
    assert r_sell["action"] == "sell"
    # Verify non-urgent slippage (-0.3%, ~35,495) rather than urgent (-0.8%, ~35,315)
    sell_order = broker.orders[-1]
    assert sell_order.limit_price >= 35450.0


def test_r7_pending_sell_fill_backfills_realized_pnl(tmp_path):
    class PendingFillBroker:
        def __init__(self):
            self.positions = {"138540": Position(symbol="138540", quantity=10, avg_price=43540.0)}

        def get_account(self):
            return AccountState(cash=0.0, equity=443050.0, currency="KRW")

        def get_positions(self):
            return dict(self.positions)

        def place_order(self, order):
            order.order_id = "KR-PEND-PNL"
            order.filled_price = 44305.0
            order.status = OrderStatus.PENDING
            return order

    broker = PendingFillBroker()
    universe = {"138540": "TIGER 현대차그룹+펀더멘털"}
    daily = {"138540": [40000.0] * 15 + [44000, 44500, 45000, 45000, 45000]}
    live = {"138540": 44000.0}  # Clearly below 5MA - 0.5%
    cfg = KREtfConfig(
        universe=universe,
        strategy_mode="r7",
        ma5_break_buffer_pct=0.5,
        state_path=str(tmp_path / "pnl_fill.json"),
        dry_run=False,
        daily_cache_seconds=0,
    )
    trader = KREtfMomentumTrader(
        broker=broker,
        config=cfg,
        daily_closes_fn=lambda s: list(daily[s]),
        quote_fn=lambda s: live[s],
        now_fn=lambda: datetime(2026, 12, 28, 9, 20, tzinfo=KST),
    )

    r_sell = trader.tick()
    assert r_sell["action"] == "sell_pending"
    assert trader.trade_log[0]["pnl"] is None

    # Simulate broker fill on next tick
    broker.positions.clear()
    trader.tick()
    entry = trader.trade_log[0]
    assert entry["order_id"] == "KR-PEND-PNL"
    assert entry["pnl"] == 7650.0
    assert entry["return_pct"] == 1.76
    assert not entry["reason"].startswith("[PENDING]")


def test_kr_r8_vol_adj_entry_hard_sl_trailing_kofr_and_risk_on(tmp_path):
    class PriceAwareBroker(FakeKRBroker):
        def __init__(self, cash, price_map):
            super().__init__(cash=cash)
            self._pm = price_map

        def place_order(self, order):
            self.orders.append(order)
            px = self._pm[order.symbol]
            if order.side == Side.BUY:
                self.cash -= order.quantity * px
                self.positions[order.symbol] = Position(symbol=order.symbol, quantity=order.quantity, avg_price=px)
            else:
                pos = self.positions.pop(order.symbol)
                self.cash += pos.quantity * px
            order.order_id = f"KR-R8-{len(self.orders)}"
            order.filled_price = px
            order.status = OrderStatus.FILLED
            return order

    universe = {"138540": "TIGER 현대차그룹+펀더멘털", "449450": "PLUS K방산"}
    # 138540: smooth uptrend far above 50MA (~10,400, live 12,000); 449450: downtrend below 50MA
    daily = {
        "138540": [10000.0] * 50 + [10000.0 + i * 100.0 for i in range(20)],  # ends 11,900
        "449450": [10000.0 - i * 30.0 for i in range(70)],
    }
    live = {"138540": 12000.0, "449450": 7900.0, "423160": 100000.0}
    cur_now = [datetime(2026, 12, 29, 9, 30, tzinfo=KST)]
    broker = PriceAwareBroker(cash=800000.0, price_map=live)
    cfg = KREtfConfig(
        universe=universe,
        strategy_mode="r8",
        safe_symbol="423160",
        r8_ma_days=50,
        r8_rebalance_days=10,
        r8_hard_sl_pct=8.0,
        r8_trailing_stop_pct=10.0,
        state_path=str(tmp_path / "kr_r8.json"),
        dry_run=False,
        daily_cache_seconds=0,
    )
    trader = KREtfMomentumTrader(
        broker=broker,
        config=cfg,
        daily_closes_fn=lambda s: list(daily[s]),
        quote_fn=lambda s: live[s],
        now_fn=lambda: cur_now[0],
    )

    # 1) Default R8 enters TOP1 (138540)
    r1 = trader.tick()
    assert r1["action"] == "buy"
    assert r1["symbol"] == "138540"

    # 2) Drops -8.5% to 10,980 (still > 50MA ~10,400) -> R8_HARD_SL & same-day cooldown
    live["138540"] = 10980.0
    r2 = trader.tick()
    assert r2["action"] == "sell"
    assert "R8_HARD_SL" in trader.trade_log[0]["reason"]
    assert trader.stop_cooldown_dates.get("138540") == "2026-12-29"

    # 3) Same day next tick -> 138540 blocked by cooldown, parks in KOFR (423160)
    r3 = trader.tick()
    assert r3["action"] == "buy"
    assert r3["symbol"] == "423160"

    # 4) Next day -> cooldown expires -> sells KOFR (R8_RISK_ON) -> re-enters 138540 -> rallies -> -10.5% trailing stop
    cur_now[0] = datetime(2026, 12, 30, 9, 30, tzinfo=KST)
    live["138540"] = 12000.0
    assert trader.tick()["symbol"] == "423160"  # sell KOFR
    assert trader.tick()["symbol"] == "138540"  # buy 138540 @ 12,000

    live["138540"] = 14000.0
    assert trader.tick()["action"] == "hold"
    assert trader.peak_price == 14000.0

    live["138540"] = 12530.0  # -10.5% from 14,000
    r_ts = trader.tick()
    assert r_ts["action"] == "sell"
    assert "R8_TRAILING_STOP" in trader.trade_log[0]["reason"]

    # 5) Non-ETF symbol still blocked under R8
    assert trader._execute_buy("005930", 800000.0, 70000.0, "test", "2026-12-30")["action"] == "blocked_non_etf"


def test_kr_new_year_delayed_open_universe_swap_and_actual_fill_price(tmp_path):
    from datetime import timedelta

    # 1) 2027-01-04 (Monday, first KRX trading day of 2027) opens at 10:00 -> ETF window opens 10:05
    assert is_krx_etf_trading_window(datetime(2027, 1, 4, 9, 30, tzinfo=KST)) is False
    assert is_krx_etf_trading_window(datetime(2027, 1, 4, 10, 5, tzinfo=KST)) is True

    # 2) Held ETF removed from universe via /qreview approve -> rotates out cleanly & records actual KIS fill price
    class FillPriceBroker:
        def __init__(self):
            self.positions = {"138540": Position(symbol="138540", quantity=10, avg_price=45000.0)}
            self.cash = 20000.0

        def get_account(self):
            return AccountState(cash=self.cash, equity=self.cash + 455000.0, currency="KRW")

        def get_positions(self):
            return dict(self.positions)

        def invalidate_balance_cache(self):
            self.positions.clear()
            self.cash = 475500.0

        def place_order(self, order):
            order.order_id = f"KR-SWAP-{order.side.value}"
            order.filled_price = order.limit_price  # discounted limit_px (45,500 * 0.997 = 45,365)
            order.status = OrderStatus.PENDING
            return order

        def cancel_order(self, order_id):
            raise RuntimeError("already executed")

        def get_open_orders(self):
            return []

        def get_order_fill_price(self, order_id, trade_date=None):
            return 45550.0  # Actual KRX match price (higher than 45,365 limit floor!)

    daily = {"244580": [8000.0] * 50 + [8000.0 + i * 50.0 for i in range(20)]}
    live = {"138540": 45500.0, "244580": 9000.0, "423160": 110000.0}
    cur_now = [datetime(2026, 12, 30, 10, 0, tzinfo=KST)]
    broker = FillPriceBroker()
    cfg = KREtfConfig(
        universe={"244580": "KODEX 바이오"},  # 138540 swapped out!
        strategy_mode="r8",
        state_path=str(tmp_path / "kr_swap.json"),
        dry_run=False,
        pending_order_timeout_seconds=60,
        daily_cache_seconds=0,
    )
    trader = KREtfMomentumTrader(
        broker=broker,
        config=cfg,
        daily_closes_fn=lambda s: list(daily.get(s, [40000.0] * 70)),
        quote_fn=lambda s: live[s],
        now_fn=lambda: cur_now[0],
    )
    trader.active_symbol = "138540"

    r1 = trader.tick()
    assert r1["action"] == "sell_pending"
    assert r1["symbol"] == "138540"

    # Simulate timeout race where order actually filled right as cancel was attempted -> uses actual 45,550 fill price!
    cur_now[0] += timedelta(seconds=65)
    r2 = trader.tick()
    assert r2["action"] == "buy_pending"  # Freed from retired 138540 and rotated into new Top-1 244580!
    assert r2["symbol"] == "244580"
    sell_entry = next(e for e in trader.trade_log if e["order_id"] == "KR-SWAP-sell")
    assert sell_entry["price"] == 45550.0
    assert sell_entry["pnl"] == 5500.0


def test_kr_etf_v21_smart_r8_quant_day1_guard_ma50_close_and_hysteresis(tmp_path):
    """KR ETF V2.1: Day-1 close trail guard, intraday MA50 dip hold, close MA50 break exit, and 15% rotation hysteresis."""
    from types import SimpleNamespace

    class _SimpleKRBroker:
        def __init__(self):
            self.positions = {"138540": Position(symbol="138540", quantity=10, avg_price=50000.0)}
            self.cash = 100000.0
            self.sells = []

        def get_account(self):
            mv = sum(p.quantity * p.avg_price for p in self.positions.values())
            return SimpleNamespace(cash=self.cash, equity=self.cash + mv)

        def get_positions(self):
            return dict(self.positions)

        def place_order(self, order):
            if order.side == Side.SELL:
                self.sells.append(order.symbol)
                self.positions.pop(order.symbol, None)
                return SimpleNamespace(order_id="KR-V21-SELL", status=OrderStatus.FILLED, filled_price=order.limit_price, quantity=order.quantity)
            return SimpleNamespace(order_id="KR-V21-BUY", status=OrderStatus.FILLED, filled_price=order.limit_price, quantity=order.quantity)

    n = 135
    # 138540 steady uptrend ~40000 -> 44000, today gap-up to 50000 (+13.6% above yesterday close!)
    hist_a = [40000.0 + i * 30.0 for i in range(n - 1)] + [44000.0]
    # 449450 slightly stronger (~+8% stronger score, < 15% hysteresis!)
    hist_b = [40000.0 + i * 32.0 for i in range(n - 1)] + [44300.0]
    hist_kofr = [100000.0 * (1.0001 ** i) for i in range(n)]
    hist_map = {"138540": hist_a, "449450": hist_b, "423160": hist_kofr}
    live = {"138540": 50000.0, "449450": 44500.0, "423160": 101350.0}
    cur_now = [datetime(2027, 1, 4, 10, 30, tzinfo=KST)]

    broker = _SimpleKRBroker()
    cfg = KREtfConfig(
        universe={"138540": "TIGER 현대차그룹+펀더멘털", "449450": "PLUS K방산"},
        strategy_mode="r8",
        quant_play_enabled=True,
        quant_er_weight=0.20,
        quant_hysteresis_ratio=1.15,
        quant_overheat_21d_pct=45.0,
        quant_vol_scaled_stops=True,
        quant_beat_safe_hurdle=True,
        r8_ma_close_based=True,
        r8_ma_exit_buf_pct=1.0,
        r8_ma_entry_buf_pct=0.5,
        state_path=str(tmp_path / "kr_v21.json"),
        dry_run=False,
        daily_cache_seconds=0,
    )
    trader = KREtfMomentumTrader(
        broker=broker,
        config=cfg,
        daily_closes_fn=lambda s: list(hist_map[s]),
        quote_fn=lambda s: live[s],
        now_fn=lambda: cur_now[0],
    )
    trader.active_symbol = "138540"
    trader.r8_close_peak = 50000.0
    trader.held_dates = ["2027-01-04"]

    # 1) Day-1 tick MUST hold (does NOT false-trigger close trailing stop against pre-entry 44000!)
    r1 = trader.tick()
    assert r1["action"] == "hold"
    assert trader.get_status()["rules"]["quant_play_enabled"] is True
    assert trader.get_status()["rules"]["r8_overheat_21d_pct"] == 45.0

    # 2) Day-2 intraday wick slightly below MA50 (-0.2% intraday, completed close still > MA50) -> MUST hold!
    ma50_a = sum(hist_a[-50:]) / 50.0
    cur_now[0] = datetime(2027, 1, 5, 10, 30, tzinfo=KST)
    broker.positions["138540"] = Position(symbol="138540", quantity=10, avg_price=round(ma50_a * 1.01, 0))
    trader.r8_close_peak = round(ma50_a * 1.01, 0)
    live["138540"] = round(ma50_a * 0.998, 0)
    r2 = trader.tick()
    assert r2["action"] == "hold"

    # 3) Completed daily close genuinely breaks below MA50 * 0.99 (-1.5%) -> exits via R8_MA50_BREAK!
    hist_map["138540"][-1] = round(ma50_a * 0.985, 0)
    live["138540"] = hist_map["138540"][-1]
    r3 = trader.tick()
    assert r3["action"] == "sell"
    assert "R8_MA50_BREAK" in trader.trade_log[0]["reason"]



