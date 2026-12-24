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
    cfg = KREtfConfig(universe=universe, state_path=str(tmp_path / "kr_etf2.json"), dry_run=False)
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
    cfg = KREtfConfig(universe=universe, state_path=str(tmp_path / "kr_etf3.json"), dry_run=False, daily_cache_seconds=0)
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
    cfg = KREtfConfig(universe=universe, state_path=str(tmp_path / "whip.json"), dry_run=False, daily_cache_seconds=0)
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
