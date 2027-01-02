from __future__ import annotations

import json
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from stockbot.broker.kis_us import (
    KISUSBroker,
    USMarketSession,
    USPaperBroker,
    USQuote,
    detect_us_session,
)
from stockbot.models import Order, OrderStatus, OrderType, Side
from stockbot.us_soxl_trader import USSoxlConfig, USSoxlSoxsTrader

ET = ZoneInfo("America/New_York")
KST = ZoneInfo("Asia/Seoul")


def test_detect_us_session_all_windows():
    # Monday 02:00 ET (= Monday 16:00 KST winter) -> US_DAYTIME
    assert detect_us_session(datetime(2026, 12, 14, 2, 0, tzinfo=ET)) == USMarketSession.US_DAYTIME
    # Monday 06:00 ET -> PRE_MARKET
    assert detect_us_session(datetime(2026, 12, 14, 6, 0, tzinfo=ET)) == USMarketSession.PRE_MARKET
    # Monday 11:00 ET -> REGULAR
    assert detect_us_session(datetime(2026, 12, 14, 11, 0, tzinfo=ET)) == USMarketSession.REGULAR
    # Monday 17:30 ET -> AFTER_MARKET
    assert detect_us_session(datetime(2026, 12, 14, 17, 30, tzinfo=ET)) == USMarketSession.AFTER_MARKET
    # Monday 19:30 ET -> CLOSED (transition gap)
    assert detect_us_session(datetime(2026, 12, 14, 19, 30, tzinfo=ET)) == USMarketSession.CLOSED
    # Monday 21:00 ET (= Tuesday 11:00 KST winter) -> US_DAYTIME
    assert detect_us_session(datetime(2026, 12, 14, 21, 0, tzinfo=ET)) == USMarketSession.US_DAYTIME
    # Friday 21:00 ET (= Saturday 11:00 KST) -> CLOSED (weekend)
    assert detect_us_session(datetime(2026, 12, 18, 21, 0, tzinfo=ET)) == USMarketSession.CLOSED
    # Saturday 12:00 ET -> CLOSED
    assert detect_us_session(datetime(2026, 12, 19, 12, 0, tzinfo=ET)) == USMarketSession.CLOSED
    # Sunday 20:30 ET (= Monday 10:30 KST winter) -> US_DAYTIME
    assert detect_us_session(datetime(2026, 12, 20, 20, 30, tzinfo=ET)) == USMarketSession.US_DAYTIME


def _make_trader(tmp_path, prices, soxx_closes, now_et):
    state_file = str(tmp_path / "us_state.json")
    paper_file = str(tmp_path / "us_paper.json")
    cur_now = [now_et]

    def quote_fn(sym: str) -> USQuote:
        info = prices[sym]
        if isinstance(info, tuple):
            px, bid, ask = info
        else:
            px, bid, ask = info, 0.0, 0.0
        return USQuote(symbol=sym, price=px, bid=bid, ask=ask, session=detect_us_session(cur_now[0]))

    broker = USPaperBroker(
        initial_cash_usd=10000.0,
        fee_rate=0.0,
        state_path=paper_file,
        quote_fn=quote_fn,
        now_fn=lambda: cur_now[0],
    )
    cfg = USSoxlConfig(
        state_path=state_file,
        dry_run=True,
        regime_refresh_seconds=0,
    )
    trader = USSoxlSoxsTrader(
        broker=broker,
        config=cfg,
        daily_closes_fn=lambda sym: list(soxx_closes),
        now_fn=lambda: cur_now[0],
    )
    return trader, broker, cur_now


def test_s4b_bull_entry_dca_and_take_profit_switch(tmp_path):
    # Moderate bull trend: SOXX above 20MA, RSI ~58 (not overbought)
    soxx = [100 + (i % 3) + i * 0.2 for i in range(25)]
    prices = {"SOXL": 50.0, "SOXS": 20.0}
    now_et = datetime(2026, 12, 14, 10, 0, tzinfo=ET)
    trader, broker, _ = _make_trader(tmp_path, prices, soxx, now_et)

    # Tick 1: enters 1/4 tranche of SOXL (25% of $10,000 = $2,500 -> 50 shares @ $50)
    r1 = trader.tick()
    assert r1["action"] == "buy"
    assert r1["symbol"] == "SOXL"
    assert r1["quantity"] == 50
    assert trader.tranches == 1

    # Tick 2: price drops -3% ($48.50) -> HOLD (DCA step is -5%)
    prices["SOXL"] = 48.50
    r2 = trader.tick()
    assert r2["action"] == "hold"
    assert trader.tranches == 1

    # Tick 3: price drops -5.2% from $50 ($47.40) -> 2/4 DCA buy
    prices["SOXL"] = 47.40
    r3 = trader.tick()
    assert r3["action"] == "buy"
    assert r3["symbol"] == "SOXL"
    assert trader.tranches == 2

    # Tick 4: price rallies +4.5% above avg price -> TAKE_PROFIT full exit
    avg = broker.get_positions()["SOXL"].avg_price
    prices["SOXL"] = round(avg * 1.045, 2)
    r4 = trader.tick()
    assert r4["action"] == "sell"
    assert r4["symbol"] == "SOXL"
    assert r4["pnl_usd"] > 0
    assert broker.get_positions() == {}
    assert trader.tranches == 0

    # Tick 5: SOXX turns moderate BEAR (below 20MA, RSI ~42) -> switches to SOXS (1/3 tranche)
    soxx[:] = [120 - i * 0.2 + (i % 3) * 1.2 for i in range(25)]
    soxx[-1] = 115.0
    r5 = trader.tick()
    assert r5["action"] == "buy"
    assert r5["symbol"] == "SOXS"
    assert trader.tranches == 1


def test_s4b_soxs_immediate_inverse_stop_loss_and_cooldown(tmp_path):
    # Moderate bear regime (below 20MA, RSI ~42) -> enters SOXS
    soxx = [120 - i * 0.2 + (i % 3) * 1.2 for i in range(25)]
    soxx[-1] = 115.0
    prices = {"SOXL": 40.0, "SOXS": 25.0}
    now_et = datetime(2026, 12, 14, 21, 0, tzinfo=ET)  # US_DAYTIME
    trader, broker, cur_now = _make_trader(tmp_path, prices, soxx, now_et)

    r1 = trader.tick()
    assert r1["action"] == "buy"
    assert r1["symbol"] == "SOXS"
    assert trader.tranches == 1

    # SOXS drops -8.4% right on 1st tranche -> immediate INVERSE_STOP_LOSS (-8%)
    prices["SOXS"] = 22.90
    r2 = trader.tick()
    assert r2["action"] == "sell"
    assert r2["symbol"] == "SOXS"
    assert broker.get_positions() == {}

    # Immediately next tick -> in cooldown
    r3 = trader.tick()
    assert r3["action"] == "cooldown"

    # After 125 minutes -> cooldown expired -> re-enters
    cur_now[0] = now_et + timedelta(minutes=125)
    r4 = trader.tick()
    assert r4["action"] == "buy"


def test_spread_guard_skips_entry_in_thin_daytime_book(tmp_path):
    soxx = [100 + i * 0.2 + (i % 2) for i in range(25)]
    # Wide spread: bid=49.50, ask=50.50 -> 2.0% > 0.4%
    prices = {"SOXL": (50.0, 49.50, 50.50), "SOXS": 20.0}
    now_et = datetime(2026, 12, 14, 21, 0, tzinfo=ET)  # US_DAYTIME
    trader, _, _ = _make_trader(tmp_path, prices, soxx, now_et)

    r = trader.tick()
    assert r["action"] == "spread_skip"
    assert r["symbol"] == "SOXL"


def test_kis_us_broker_daytime_vs_regular_tr_id_routing(tmp_path):
    calls = []

    def fake_http(method, url, headers, body):
        if url.endswith("/oauth2/tokenP"):
            return 200, json.dumps({"access_token": "TEST_TOK", "expires_in": 86400})
        calls.append((method, url, headers.get("tr_id"), json.loads(body.decode()) if body else None))
        if "quotations/price" in url:
            return 200, json.dumps({"rt_cd": "0", "output": {"last": "45.50", "base": "44.00", "rate": "3.41", "tvol": "1000"}})
        return 200, json.dumps({"rt_cd": "0", "output": {"ODNO": "990011"}})

    # 1) US_DAYTIME (live) -> TTTS6036U + daytime-order + EXCD=BAA
    daytime_et = datetime(2026, 12, 14, 21, 0, tzinfo=ET)
    b_day = KISUSBroker(
        app_key="k", app_secret="s", account_no="12345678-01",
        is_mock=False, token_cache_path=str(tmp_path / "tok.json"),
        http_request_fn=fake_http, now_fn=lambda: daytime_et,
    )
    q = b_day.get_quote("SOXL")
    assert q.price == 45.50
    assert q.source == "kis_us:BAA"
    ord_buy = b_day.place_order(Order(symbol="SOXL", side=Side.BUY, quantity=5, order_type=OrderType.LIMIT, limit_price=45.60))
    assert ord_buy.status == OrderStatus.PENDING
    assert calls[-1][2] == "TTTS6036U"
    assert "/daytime-order" in calls[-1][1]
    assert calls[-1][3]["OVRS_EXCG_CD"] == "AMEX"

    # 2) REGULAR (live) -> TTTT1006U + /order + EXCD=AMS
    reg_et = datetime(2026, 12, 14, 11, 0, tzinfo=ET)
    b_reg = KISUSBroker(
        app_key="k", app_secret="s", account_no="12345678-01",
        is_mock=False, token_cache_path=str(tmp_path / "tok.json"),
        http_request_fn=fake_http, now_fn=lambda: reg_et,
    )
    q2 = b_reg.get_quote("SOXS")
    assert q2.source == "kis_us:AMS"
    ord_sell = b_reg.place_order(Order(symbol="SOXS", side=Side.SELL, quantity=3, order_type=OrderType.LIMIT, limit_price=32.10))
    assert ord_sell.status == OrderStatus.PENDING
    assert calls[-1][2] == "TTTT1006U"
    assert calls[-1][1].endswith("/uapi/overseas-stock/v1/trading/order")


def test_pending_order_prevents_duplicate_and_cancels_after_timeout(tmp_path):
    from stockbot.models import AccountState

    soxx = [100 + i * 0.2 + (i % 2) for i in range(25)]
    cur_now = [datetime(2026, 12, 14, 21, 0, tzinfo=ET)]
    cancelled = []
    placed = []

    class FakePendingBroker:
        def get_account(self):
            return AccountState(cash=1000.0, equity=1000.0, currency="USD")

        def get_positions(self):
            return {}

        def get_quote(self, sym):
            return USQuote(symbol=sym, price=45.0, session=USMarketSession.US_DAYTIME)

        def place_order(self, order):
            placed.append(order.symbol)
            order.order_id = "ORD-777"
            order.filled_price = 45.0
            order.status = OrderStatus.PENDING
            return order

        def cancel_order(self, order_id):
            cancelled.append(order_id)

    cfg = USSoxlConfig(
        state_path=str(tmp_path / "pend_state.json"),
        dry_run=False,
        pending_order_timeout_seconds=90,
        regime_refresh_seconds=0,
    )
    trader = USSoxlSoxsTrader(
        broker=FakePendingBroker(),
        config=cfg,
        daily_closes_fn=lambda _: soxx,
        now_fn=lambda: cur_now[0],
    )

    # Tick 1 -> places pending buy
    r1 = trader.tick()
    assert r1["action"] == "buy_pending"
    assert len(placed) == 1

    # Tick 2 (30s later) -> waits, does NOT place duplicate order
    cur_now[0] = cur_now[0] + timedelta(seconds=30)
    r2 = trader.tick()
    assert r2["action"] == "pending_wait"
    assert len(placed) == 1
    assert cancelled == []

    # Tick 3 (95s after placement) -> cancels unfilled order
    cur_now[0] = cur_now[0] + timedelta(seconds=65)
    r3 = trader.tick()
    assert r3["action"] == "pending_cancelled"
    assert cancelled == ["ORD-777"]
    assert trader.pending_order is None


def test_trend_flip_mode_switches_full_position_on_20ma_cross(tmp_path):
    # Bull: IBIT above 20MA -> enters IBIT 100% (1 tranche)
    ibit_daily = [25.0] * 19 + [28.0]
    prices = {"IBIT": 28.0, "BITI": 55.0}
    now_et = datetime(2026, 12, 14, 10, 0, tzinfo=ET)
    state_file = str(tmp_path / "tf_state.json")
    paper_file = str(tmp_path / "tf_paper.json")

    broker = USPaperBroker(
        initial_cash_usd=750.0,
        fee_rate=0.0,
        state_path=paper_file,
        quote_fn=lambda s: USQuote(symbol=s, price=prices[s], session=USMarketSession.REGULAR),
        now_fn=lambda: now_et,
    )
    cfg = USSoxlConfig(
        strategy_mode="trend_flip",
        bull_symbol="IBIT",
        bear_symbol="BITI",
        regime_symbol="IBIT",
        max_tranches_bull=1,
        max_tranches_bear=1,
        state_path=state_file,
        dry_run=True,
        regime_refresh_seconds=0,
    )
    trader = USSoxlSoxsTrader(
        broker=broker,
        config=cfg,
        daily_closes_fn=lambda _: list(ibit_daily),
        now_fn=lambda: now_et,
    )

    r1 = trader.tick()
    assert r1["action"] == "buy"
    assert r1["symbol"] == "IBIT"
    assert r1["quantity"] == 26  # int(750 / 28)

    # Even if IBIT rallies +10%, trend_flip keeps holding (does NOT cap at +4% TP)
    prices["IBIT"] = 30.8
    ibit_daily[-1] = 30.8
    r2 = trader.tick()
    assert r2["action"] == "hold"

    # Regime flips BEAR (IBIT < 20MA) -> sells all IBIT, then next tick buys BITI 100%
    ibit_daily[:] = [30.0] * 19 + [24.0]
    prices["IBIT"] = 24.0
    r3 = trader.tick()
    assert r3["action"] == "sell"
    assert r3["symbol"] == "IBIT"
    r4 = trader.tick()
    assert r4["action"] == "buy"
    assert r4["symbol"] == "BITI"


def test_ai_momentum_blocks_short_on_oversold_bounce_and_triggers_fast_sl(tmp_path):
    # Daily IBIT deeply oversold (RSI < 32), but BTC 24h bouncing +6.5%
    ibit_daily = [32.0 - i * 0.35 for i in range(20)]  # strong downtrend -> RSI ~0
    proxy_state = {
        "symbol": "BTC-USD",
        "price": 48000.0,
        "chg_1h_pct": 0.5,
        "chg_4h_pct": 1.8,
        "chg_24h_pct": 6.5,
        "ema12_1h": 47200.0,
        "ema48_1h": 45800.0,
        "rsi_1h": 65.0,
        "low_5d": 44000.0,
        "high_5d": 48600.0,
        "pos_5d_pct": 87.0,
    }
    prices = {"IBIT": 26.6, "BITI": 56.6}
    now_et = datetime(2026, 12, 22, 10, 0, tzinfo=ET)
    ai_reply = [{"action": "SHORT", "confidence": 0.80, "reason": "macro bear", "used_ai": True}]

    broker = USPaperBroker(
        initial_cash_usd=750.0,
        fee_rate=0.0,
        state_path=str(tmp_path / "ai_p.json"),
        quote_fn=lambda s: USQuote(symbol=s, price=prices[s], session=USMarketSession.REGULAR),
        now_fn=lambda: now_et,
    )
    cfg = USSoxlConfig(
        strategy_mode="ai_momentum",
        bull_symbol="IBIT",
        bear_symbol="BITI",
        regime_symbol="IBIT",
        state_path=str(tmp_path / "ai_s.json"),
        dry_run=True,
        regime_refresh_seconds=0,
        ai_refresh_seconds=0,
    )
    trader = USSoxlSoxsTrader(
        broker=broker,
        config=cfg,
        daily_closes_fn=lambda _: list(ibit_daily),
        live_proxy_fn=lambda _: dict(proxy_state),
        ai_eval_fn=lambda ctx: dict(ai_reply[0]),
        now_fn=lambda: now_et,
    )

    # Even if AI says SHORT, guardrail blocks shorting an oversold bounce -> CASH
    r1 = trader.tick()
    assert r1["action"] == "cash_wait"
    assert broker.get_positions() == {}

    # AI switches to LONG -> enters IBIT 100%
    ai_reply[0] = {"action": "LONG", "confidence": 0.82, "reason": "강한 단기 반등 돌파", "used_ai": True}
    r2 = trader.tick()
    assert r2["action"] == "buy"
    assert r2["symbol"] == "IBIT"

    # Price drops -6.5% -> unconditional AI_HARD_SL exits to CASH
    prices["IBIT"] = 24.80
    r3 = trader.tick()
    assert r3["action"] == "sell"
    assert r3["symbol"] == "IBIT"
    assert broker.get_positions() == {}


def test_us_cancel_failure_preserves_pending_lock_and_passes_persisted_meta(tmp_path):
    from stockbot.models import AccountState

    soxx = [100 + i * 0.2 + (i % 2) for i in range(25)]
    cur_now = [datetime(2026, 12, 14, 21, 0, tzinfo=ET)]  # US_DAYTIME
    cancel_calls = []
    fail_cancel = [True]

    class FakeBrokerWithOpenOrders:
        def get_account(self):
            return AccountState(cash=1000.0, equity=1000.0, currency="USD")

        def get_positions(self):
            return {}

        def get_quote(self, sym):
            return USQuote(symbol=sym, price=45.0, bid=44.95, ask=45.05, session=USMarketSession.US_DAYTIME, source="kis_us:BAA")

        def place_order(self, order):
            order.order_id = "ORD-DAY-1"
            order.filled_price = order.limit_price
            order.status = OrderStatus.PENDING
            return order

        def get_open_orders(self, symbol=None):
            return [{"order_id": "ORD-DAY-1", "symbol": "SOXL", "remaining_qty": 5.0}]

        def cancel_order(self, order_id, symbol=None, qty=None, is_daytime=None):
            cancel_calls.append((order_id, symbol, qty, is_daytime))
            if fail_cancel[0]:
                raise RuntimeError("transient cancel error")

    state_file = str(tmp_path / "cancel_fail_state.json")
    cfg = USSoxlConfig(state_path=state_file, dry_run=False, pending_order_timeout_seconds=90, regime_refresh_seconds=0)
    trader = USSoxlSoxsTrader(broker=FakeBrokerWithOpenOrders(), config=cfg, daily_closes_fn=lambda _: soxx, now_fn=lambda: cur_now[0])

    r1 = trader.tick()
    assert r1["action"] == "buy_pending"
    assert trader.pending_order["is_daytime"] is True

    # Simulate process restart by loading state into a fresh trader instance
    trader2 = USSoxlSoxsTrader(broker=FakeBrokerWithOpenOrders(), config=cfg, daily_closes_fn=lambda _: soxx, now_fn=lambda: cur_now[0])
    cur_now[0] = cur_now[0] + timedelta(seconds=100)
    r2 = trader2.tick()
    assert r2["action"] == "pending_cancel_failed"
    assert trader2.pending_order is not None  # Kept locked to prevent duplicate order
    assert cancel_calls[-1] == ("ORD-DAY-1", "SOXL", 5, True)

    # Next tick succeeds in cancelling
    fail_cancel[0] = False
    r3 = trader2.tick()
    assert r3["action"] == "pending_cancelled"
    assert trader2.pending_order is None
    assert trader2.unfilled_retry_count == 1


def test_us_partial_buy_fill_cancels_only_remaining_qty(tmp_path):
    from stockbot.models import AccountState, Position

    soxx = [100 + i * 0.2 + (i % 2) for i in range(25)]
    cur_now = [datetime(2026, 12, 14, 10, 0, tzinfo=ET)]
    positions = {}
    cancel_calls = []

    class PartialFillBroker:
        def get_account(self):
            return AccountState(cash=1000.0, equity=1000.0, currency="USD")

        def get_positions(self):
            return dict(positions)

        def get_quote(self, sym):
            return USQuote(symbol=sym, price=25.0, bid=24.99, ask=25.01, session=USMarketSession.REGULAR, source="kis_us:AMS")

        def place_order(self, order):
            order.order_id = "ORD-PART-1"
            order.filled_price = order.limit_price
            order.status = OrderStatus.PENDING
            return order

        def cancel_order(self, order_id, symbol=None, qty=None, is_daytime=None):
            cancel_calls.append((order_id, symbol, qty, is_daytime))

    cfg = USSoxlConfig(state_path=str(tmp_path / "part.json"), dry_run=False, pending_order_timeout_seconds=90, regime_refresh_seconds=0)
    trader = USSoxlSoxsTrader(broker=PartialFillBroker(), config=cfg, daily_closes_fn=lambda _: soxx, now_fn=lambda: cur_now[0])

    r1 = trader.tick()
    assert r1["action"] == "buy_pending"
    ordered_qty = r1["quantity"]
    assert ordered_qty >= 5

    # Only 2 shares filled before timeout -> must NOT mark fully filled yet
    positions["SOXL"] = Position(symbol="SOXL", quantity=2, avg_price=25.01)
    cur_now[0] = cur_now[0] + timedelta(seconds=30)
    r2 = trader.tick()
    assert r2["action"] == "pending_wait"
    assert trader.pending_order is not None

    # After timeout -> cancels ONLY remaining (ordered_qty - 2) shares and preserves active position
    cur_now[0] = cur_now[0] + timedelta(seconds=70)
    r3 = trader.tick()
    assert r3["action"] == "pending_cancelled"
    assert cancel_calls[-1][2] == ordered_qty - 2
    assert trader.active_symbol == "SOXL"
    assert trader.tranches == 1


def test_us_yahoo_failure_does_not_block_hard_stop_loss(tmp_path):
    from stockbot.models import AccountState, Position

    cur_now = [datetime(2026, 12, 14, 11, 0, tzinfo=ET)]
    sold = []

    class SLBroker:
        def get_account(self):
            return AccountState(cash=100.0, equity=900.0, currency="USD")

        def get_positions(self):
            return {"BITO": Position(symbol="BITO", quantity=10, avg_price=20.0)}

        def get_quote(self, sym):
            return USQuote(symbol=sym, price=18.5, bid=18.48, ask=18.52, session=USMarketSession.REGULAR, source="kis_us:AMS")

        def place_order(self, order):
            sold.append((order.symbol, order.side, order.quantity, order.limit_price))
            order.order_id = "SL-1"
            order.filled_price = order.limit_price
            order.status = OrderStatus.FILLED
            return order

    cfg = USSoxlConfig(
        strategy_mode="ai_momentum",
        bull_symbol="BITO",
        bear_symbol="BITI",
        regime_symbol="BITO",
        hard_sl_ai_pct=6.0,
        state_path=str(tmp_path / "sl.json"),
        dry_run=False,
    )
    trader = USSoxlSoxsTrader(
        broker=SLBroker(),
        config=cfg,
        daily_closes_fn=lambda _: (_ for _ in ()).throw(RuntimeError("Yahoo HTTP 429")),
        now_fn=lambda: cur_now[0],
    )
    res = trader.tick()
    assert res["action"] == "sell"
    assert len(sold) == 1


def test_kis_us_token_refresh_on_egw00123_and_empty_odno_rejected(tmp_path):
    token_calls = [0]
    api_calls = [0]

    def fake_http(method, url, headers, body):
        if url.endswith("/oauth2/tokenP"):
            token_calls[0] += 1
            return 200, json.dumps({"access_token": f"TOK-{token_calls[0]}", "expires_in": 86400})
        api_calls[0] += 1
        if "quotations/price" in url:
            if api_calls[0] == 1:
                return 200, json.dumps({"rt_cd": "1", "msg_cd": "EGW00123", "msg1": "token expired"})
            return 200, json.dumps({"rt_cd": "0", "output": {"last": "12.50", "base": "12.00", "rate": "4.17", "tvol": "100"}})
        if "inquire-asking-price" in url:
            return 200, json.dumps({"rt_cd": "0", "output2": {"pbid1": "12.48", "pask1": "12.52"}})
        if "/trading/order" in url:
            return 200, json.dumps({"rt_cd": "0", "output": {"ODNO": ""}})
        return 200, json.dumps({"rt_cd": "0", "output": []})

    reg_et = datetime(2026, 12, 14, 11, 0, tzinfo=ET)
    broker = KISUSBroker(
        app_key="k", app_secret="s", account_no="12345678-01",
        is_mock=False, token_cache_path=str(tmp_path / "tok.json"),
        http_request_fn=fake_http, now_fn=lambda: reg_et,
    )
    q = broker.get_quote("BITO")
    assert q.price == 12.50
    assert q.bid == 12.48 and q.ask == 12.52
    assert token_calls[0] == 2  # Refreshed after EGW00123

    # Empty ODNO must be rejected
    ord_res = broker.place_order(Order(symbol="BITO", side=Side.BUY, quantity=1, order_type=OrderType.LIMIT, limit_price=12.52))
    assert ord_res.status == OrderStatus.REJECTED
    assert "empty ODNO" in (ord_res.error or "")


def test_us_live_daytime_skips_stale_yahoo_fallback_entry(tmp_path):
    from stockbot.models import AccountState

    soxx = [100 + i * 0.2 + (i % 2) for i in range(25)]
    cur_now = [datetime(2026, 12, 14, 21, 0, tzinfo=ET)]  # US_DAYTIME

    class YahooFallbackBroker:
        def get_account(self):
            return AccountState(cash=1000.0, equity=1000.0, currency="USD")

        def get_positions(self):
            return {}

        def get_quote(self, sym):
            return USQuote(symbol=sym, price=45.0, session=USMarketSession.US_DAYTIME, source="yahoo:prepost")

    cfg = USSoxlConfig(state_path=str(tmp_path / "stale.json"), dry_run=False, regime_refresh_seconds=0)
    trader = USSoxlSoxsTrader(broker=YahooFallbackBroker(), config=cfg, daily_closes_fn=lambda _: soxx, now_fn=lambda: cur_now[0])
    res = trader.tick()
    assert res["action"] == "stale_quote_skip"


def test_us_1x_r8_start_date_regular_only_rotation_and_safe_fallback(tmp_path):
    # 70-day series: SOXX steady strong uptrend, CIBR overheated (+45% in 21d), GLDM downtrend
    soxx_hist = [100.0 + i * 0.4 for i in range(70)]  # smooth +28% over 70d, low vol -> high score
    cibr_hist = [100.0] * 48 + [100.0 + i * 2.2 for i in range(22)]  # +46% in 21d -> overheated (>=35%)
    gldm_hist = [100.0 - i * 0.2 for i in range(70)]  # below 50MA -> ineligible
    daily_map = {"SOXX": soxx_hist, "CIBR": cibr_hist, "GLDM": gldm_hist}
    prices = {"SOXX": soxx_hist[-1], "CIBR": cibr_hist[-1], "GLDM": gldm_hist[-1], "SGOV": 100.0}

    # Start before Monday 2026-12-28 (Friday 2026-12-25) -> waits for start_date
    cur_now = [datetime(2026, 12, 25, 11, 0, tzinfo=ET)]
    broker = USPaperBroker(
        initial_cash_usd=1000.0,
        fee_rate=0.0,
        state_path=str(tmp_path / "r8_paper.json"),
        quote_fn=lambda s: USQuote(symbol=s, price=prices[s], bid=prices[s] - 0.01, ask=prices[s] + 0.01, session=detect_us_session(cur_now[0]), source="kis_us:NAS"),
        now_fn=lambda: cur_now[0],
    )
    cfg = USSoxlConfig(
        strategy_mode="us_1x_r8",
        rotation_universe=["SOXX", "CIBR", "GLDM"],
        safe_symbol="SGOV",
        rotation_ma_days=50,
        rotation_rebalance_days=3,
        rotation_overheat_21d_pct=35.0,
        start_date="2026-12-28",
        state_path=str(tmp_path / "r8_state.json"),
        dry_run=True,
        regime_refresh_seconds=0,
    )
    trader = USSoxlSoxsTrader(
        broker=broker,
        config=cfg,
        daily_closes_fn=lambda s: list(daily_map[s]),
        now_fn=lambda: cur_now[0],
    )

    # 1) Before start_date -> waiting_start_date
    assert trader.tick()["action"] == "waiting_start_date"

    # 2) Monday pre-market (08:00 ET) -> closed (regular session only)
    cur_now[0] = datetime(2026, 12, 28, 8, 0, tzinfo=ET)
    assert trader.tick()["action"] == "closed"

    # 3) Monday regular session (10:00 ET) -> skips overheated CIBR & downtrend GLDM, buys SOXX!
    cur_now[0] = datetime(2026, 12, 28, 10, 0, tzinfo=ET)
    r_buy = trader.tick()
    assert r_buy["action"] == "buy"
    assert r_buy["symbol"] == "SOXX"
    assert trader.active_symbol == "SOXX"

    # 4) SOXX breaks below 50MA -> immediate exit, then next tick enters SGOV (no eligible offensive ETF)
    prices["SOXX"] = 90.0
    r_exit = trader.tick()
    assert r_exit["action"] == "sell"
    assert r_exit["symbol"] == "SOXX"

    r_safe = trader.tick()
    assert r_safe["action"] == "buy"
    assert r_safe["symbol"] == "SGOV"

    # 5) GLDM turns into strong uptrend -> exits SGOV and enters GLDM
    daily_map["GLDM"] = [100.0 + i * 0.35 for i in range(70)]
    prices["GLDM"] = daily_map["GLDM"][-1]
    r_risk_on = trader.tick()
    assert r_risk_on["action"] == "sell"
    assert r_risk_on["symbol"] == "SGOV"

    r_new = trader.tick()
    assert r_new["action"] == "buy"
    assert r_new["symbol"] == "GLDM"


def test_us_1x_r8_hard_sl_trailing_stop_and_same_day_cooldown(tmp_path):
    # CIBR far above 50MA (50MA ~104, price 120) so a -9% drop (to 109.2) is still above 50MA!
    cibr_hist = [100.0] * 50 + [100.0 + i * 1.0 for i in range(20)]  # ends at 119.0
    daily_map = {"CIBR": cibr_hist}
    prices = {"CIBR": 120.0, "SGOV": 100.0}
    cur_now = [datetime(2026, 12, 28, 10, 0, tzinfo=ET)]

    broker = USPaperBroker(
        initial_cash_usd=1000.0,
        fee_rate=0.0,
        state_path=str(tmp_path / "r8_sl_paper.json"),
        quote_fn=lambda s: USQuote(symbol=s, price=prices[s], bid=prices[s] - 0.01, ask=prices[s] + 0.01, session=detect_us_session(cur_now[0]), source="kis_us:NAS"),
        now_fn=lambda: cur_now[0],
    )
    cfg = USSoxlConfig(
        strategy_mode="us_1x_r8",
        rotation_universe=["CIBR"],
        safe_symbol="SGOV",
        rotation_ma_days=50,
        rotation_rebalance_days=10,
        rotation_overheat_21d_pct=35.0,
        r8_hard_sl_pct=8.0,
        r8_trailing_stop_pct=10.0,
        state_path=str(tmp_path / "r8_sl_state.json"),
        dry_run=True,
        regime_refresh_seconds=0,
    )
    trader = USSoxlSoxsTrader(
        broker=broker,
        config=cfg,
        daily_closes_fn=lambda s: list(daily_map[s]),
        now_fn=lambda: cur_now[0],
    )

    # 1) Enter CIBR @ $120
    assert trader.tick()["symbol"] == "CIBR"

    # 2) Drops -8.5% to $109.80 (still > 50MA ~$104) -> triggers R8_HARD_SL, sets same-day cooldown
    prices["CIBR"] = 109.80
    r_sl = trader.tick()
    assert r_sl["action"] == "sell"
    assert r_sl["symbol"] == "CIBR"
    assert trader.stop_cooldown_dates.get("CIBR") == "2026-12-28"

    # 3) Same day next tick -> CIBR is in cooldown, so must NOT re-buy CIBR; enters SGOV instead
    r_next = trader.tick()
    assert r_next["action"] == "buy"
    assert r_next["symbol"] == "SGOV"

    # 4) Next trading day -> cooldown expires -> exits SGOV, re-enters CIBR, rallies to $140, then drops -10.5% to $125.3 -> R8_TRAILING_STOP
    cur_now[0] = datetime(2026, 12, 29, 10, 0, tzinfo=ET)
    prices["CIBR"] = 120.0
    assert trader.tick()["action"] == "sell"  # sell SGOV
    assert trader.tick()["symbol"] == "CIBR"  # buy CIBR @ 120

    prices["CIBR"] = 140.0
    assert trader.tick()["action"] == "hold"
    assert trader.peak_price == 140.0

    prices["CIBR"] = 125.30  # -10.5% from 140 peak, still > avg 120 & > 50MA
    r_ts = trader.tick()
    assert r_ts["action"] == "sell"
    assert r_ts["symbol"] == "CIBR"
    assert "R8_TRAILING_STOP" in trader.trade_log[0]["reason"]


def test_s4b_max_capital_usd_cap_protects_remaining_deposit(tmp_path):
    """Account has $6,495 cash, but max_capital_usd=1500 caps each 1/4 tranche to $375."""
    soxx = [100 + (i % 3) + i * 0.2 for i in range(25)]
    prices = {"SOXL": 40.0, "SOXS": 36.0}
    now_et = datetime(2026, 12, 29, 10, 0, tzinfo=ET)

    def quote_fn(sym: str) -> USQuote:
        return USQuote(symbol=sym, price=prices[sym], session=detect_us_session(now_et))

    broker = USPaperBroker(
        initial_cash_usd=6495.0,
        fee_rate=0.0,
        state_path=str(tmp_path / "cap_paper.json"),
        quote_fn=quote_fn,
        now_fn=lambda: now_et,
    )
    cfg = USSoxlConfig(
        state_path=str(tmp_path / "cap_state.json"),
        dry_run=True,
        max_capital_usd=1500.0,
        regime_refresh_seconds=0,
    )
    trader = USSoxlSoxsTrader(
        broker=broker,
        config=cfg,
        daily_closes_fn=lambda sym: list(soxx),
        now_fn=lambda: now_et,
    )

    # 1st tranche: 25% of $1,500 = $375 -> int(375 / 40) = 9 shares ($360), NOT 25% of $6,495!
    r1 = trader.tick()
    assert r1["action"] == "buy"
    assert r1["symbol"] == "SOXL"
    assert r1["quantity"] == 9
    assert broker.get_account().cash == pytest.approx(6495.0 - 360.0)
    assert trader.get_status()["rules"]["max_capital_usd"] == 1500.0


def test_s4b_trailing_take_profit_rides_trend_and_exits_on_pullback(tmp_path):
    """With tp_trailing_stop_pct=6.0, +4% activates trailing instead of selling; exits on -6% from peak."""
    soxx = [100 + (i % 3) + i * 0.2 for i in range(25)]
    prices = {"SOXL": 50.0, "SOXS": 20.0}
    now_et = datetime(2026, 12, 29, 10, 0, tzinfo=ET)

    def quote_fn(sym: str) -> USQuote:
        return USQuote(symbol=sym, price=prices[sym], session=detect_us_session(now_et))

    broker = USPaperBroker(
        initial_cash_usd=1500.0,
        fee_rate=0.0,
        state_path=str(tmp_path / "trail_paper.json"),
        quote_fn=quote_fn,
        now_fn=lambda: now_et,
    )
    cfg = USSoxlConfig(
        state_path=str(tmp_path / "trail_state.json"),
        dry_run=True,
        tp_pct=4.0,
        tp_trailing_stop_pct=6.0,
        regime_refresh_seconds=0,
    )
    trader = USSoxlSoxsTrader(
        broker=broker,
        config=cfg,
        daily_closes_fn=lambda sym: list(soxx),
        now_fn=lambda: now_et,
    )

    # 1) Enter SOXL @ $50
    assert trader.tick()["action"] == "buy"
    assert trader.tp_trail_active is False

    # 2) Rises +5% ($52.50) -> activates trailing stop, does NOT sell yet
    prices["SOXL"] = 52.50
    r2 = trader.tick()
    assert r2["action"] == "hold"
    assert trader.tp_trail_active is True
    assert trader.peak_price == 52.50

    # 3) Rides trend up to +20% ($60.00) -> still holds, updates peak
    prices["SOXL"] = 60.00
    r3 = trader.tick()
    assert r3["action"] == "hold"
    assert trader.peak_price == 60.00

    # 4) Pulls back -6.5% from $60 peak ($56.10) -> TRAILING_TAKE_PROFIT exit (+12.2% locked in!)
    prices["SOXL"] = 56.10
    r4 = trader.tick()
    assert r4["action"] == "sell"
    assert r4["symbol"] == "SOXL"
    assert r4["return_pct"] == pytest.approx(12.2, abs=0.1)
    assert "TRAILING_TAKE_PROFIT" in trader.trade_log[0]["reason"]
    assert trader.tp_trail_active is False


def test_s4b_intraday_5m_entry_filter_and_tp_cooldown(tmp_path):
    """5m intraday filter blocks overbought spikes & falling knives; TP sets 30m cooldown."""
    soxx = [100 + (i % 3) + i * 0.2 for i in range(25)]
    prices = {"SOXL": 50.0, "SOXS": 20.0}
    cur_now = [datetime(2026, 12, 29, 10, 0, tzinfo=ET)]
    intraday = [50.0] * 20

    def quote_fn(sym: str) -> USQuote:
        return USQuote(symbol=sym, price=prices[sym], session=detect_us_session(cur_now[0]))

    broker = USPaperBroker(
        initial_cash_usd=1500.0,
        fee_rate=0.0,
        state_path=str(tmp_path / "intra_paper.json"),
        quote_fn=quote_fn,
        now_fn=lambda: cur_now[0],
    )
    cfg = USSoxlConfig(
        state_path=str(tmp_path / "intra_state.json"),
        dry_run=True,
        tp_pct=4.0,
        tp_trailing_stop_pct=6.0,
        entry_intraday_filter=True,
        entry_intraday_rsi_max=70.0,
        cooldown_minutes_after_tp=30,
        regime_refresh_seconds=0,
    )
    trader = USSoxlSoxsTrader(
        broker=broker,
        config=cfg,
        daily_closes_fn=lambda sym: list(soxx),
        intraday_closes_fn=lambda sym: list(intraday),
        now_fn=lambda: cur_now[0],
    )

    # 1) Overbought 5m spike (straight up -> RSI ~100 > 70) -> skipped
    intraday[:] = [40.0 + i * 0.6 for i in range(20)]
    r_ob = trader.tick()
    assert r_ob["action"] == "intraday_overbought_skip"

    # 2) Falling knife (drops below 5m EMA5 and falling candle) -> skipped
    intraday[:] = [50.0 + (i % 2) * 0.3 for i in range(18)] + [49.0, 47.5]
    r_fk = trader.tick()
    assert r_fk["action"] == "intraday_falling_skip"

    # 3) Stabilized rebound (last >= EMA5, healthy RSI) -> enters BUY
    intraday[:] = [50.0 + (i % 3) * 0.2 for i in range(18)] + [49.9, 50.3]
    r_ok = trader.tick()
    assert r_ok["action"] == "buy"
    assert r_ok["symbol"] == "SOXL"

    # 4) Rally +10% then pull back -6.5% -> TRAILING_TAKE_PROFIT + 30m cooldown active
    prices["SOXL"] = 55.0
    assert trader.tick()["action"] == "hold"
    prices["SOXL"] = 51.40
    r_tp = trader.tick()
    assert r_tp["action"] == "sell"
    assert trader.cooldown_until is not None

    # 5) 10 minutes later -> still in 30m TP cooldown
    cur_now[0] = cur_now[0] + timedelta(minutes=10)
    assert trader.tick()["action"] == "cooldown"

    # 6) 35 minutes later -> cooldown expired, re-enters
    cur_now[0] = cur_now[0] + timedelta(minutes=25)
    assert trader.tick()["action"] == "buy"


def test_toss_broker_get_open_orders_parses_and_filters():
    from stockbot.broker.tossinvest import TossInvestBroker

    class _FakeClient:
        market = "US"

        def get(self, path, account=True):
            assert path == "/api/v1/orders?status=OPEN"
            assert account is True
            return {
                "result": {
                    "orders": [
                        {
                            "orderId": "ORD-1",
                            "symbol": "LABD",
                            "side": "BUY",
                            "quantity": "1",
                            "filledQuantity": "0",
                            "price": "5.00",
                            "status": "OPEN",
                        },
                        {
                            "orderId": "ORD-2",
                            "symbol": "SOXL",
                            "side": "SELL",
                            "quantity": "5",
                            "filledQuantity": "2",
                            "price": "40.00",
                            "status": "OPEN",
                        },
                    ]
                }
            }

    broker = TossInvestBroker.__new__(TossInvestBroker)
    broker._client = _FakeClient()
    broker._quote_fn = None

    all_open = broker.get_open_orders()
    assert len(all_open) == 2
    labd_open = broker.get_open_orders("labd")
    assert len(labd_open) == 1
    assert labd_open[0]["order_id"] == "ORD-1"
    assert labd_open[0]["remaining_qty"] == 1.0
    soxl_open = broker.get_open_orders("SOXL")
    assert len(soxl_open) == 1
    assert soxl_open[0]["remaining_qty"] == 3.0


def test_us_holiday_calendar_blocks_new_year_and_daytime_eve():
    from datetime import date
    from stockbot.broker.kis_us import is_us_market_holiday

    assert is_us_market_holiday(date(2026, 12, 31)) is False
    assert is_us_market_holiday(date(2027, 1, 1)) is True
    assert is_us_market_holiday(date(2027, 1, 18)) is True  # MLK Day
    assert is_us_market_holiday(date(2027, 3, 26)) is True  # Good Friday 2027

    # Dec 31 regular session is OPEN
    assert detect_us_session(datetime(2026, 12, 31, 11, 0, tzinfo=ET)) == USMarketSession.REGULAR
    # Dec 31 21:00 ET (= Jan 1 11:00 KST daytime for Jan 1 trading day) MUST be CLOSED
    assert detect_us_session(datetime(2026, 12, 31, 21, 0, tzinfo=ET)) == USMarketSession.CLOSED
    # Jan 1 11:00 ET regular hours MUST be CLOSED
    assert detect_us_session(datetime(2027, 1, 1, 11, 0, tzinfo=ET)) == USMarketSession.CLOSED


def test_kis_us_and_toss_shared_disk_token_prevents_duplicate_issuance(tmp_path):
    from stockbot.tossinvest_client import TossInvestClient

    # 1) KISUSBroker: Process B picks up token refreshed on disk by Process A without calling /oauth2/tokenP
    kis_tok_path = str(tmp_path / "shared_kis_us.json")
    kis_token_calls = [0]

    def fake_kis_http(method, url, headers, body):
        if url.endswith("/oauth2/tokenP"):
            kis_token_calls[0] += 1
            return 200, json.dumps({"access_token": f"KIS-TOK-{kis_token_calls[0]}", "expires_in": 86400})
        return 200, json.dumps({"rt_cd": "0", "output": {"last": "40.0", "base": "39.0", "rate": "2.5", "tvol": "10"}})

    reg_et = datetime(2026, 12, 30, 11, 0, tzinfo=ET)
    b1 = KISUSBroker(app_key="k1", app_secret="s1", account_no="12345678-01", is_mock=False, token_cache_path=kis_tok_path, http_request_fn=fake_kis_http, now_fn=lambda: reg_et)
    b2 = KISUSBroker(app_key="k1", app_secret="s1", account_no="12345678-01", is_mock=False, token_cache_path=kis_tok_path, http_request_fn=fake_kis_http, now_fn=lambda: reg_et)
    # Force b1 & b2 into expired state simultaneously (simulating 23:28:30 KST tonight)
    b1._token_expires_at = 0.0
    b2._token_expires_at = 0.0
    tok1 = b1._ensure_token()
    tok2 = b2._ensure_token()
    assert tok1 == tok2 == "KIS-TOK-1"
    assert kis_token_calls[0] == 1

    # 2) TossInvestClient: 2 instances share single OAuth2 token via disk cache without invalidating each other
    toss_tok_path = str(tmp_path / "shared_toss.json")
    toss_token_calls = [0]

    c1 = TossInvestClient(client_id="cid", client_secret="csec", token_cache_path=toss_tok_path)
    c2 = TossInvestClient(client_id="cid", client_secret="csec", token_cache_path=toss_tok_path)

    def fake_raw_bytes(method, url, payload=None, content_type="application/json", headers=None):
        if url.endswith("/oauth2/token"):
            toss_token_calls[0] += 1
            return {"access_token": f"TOSS-TOK-{toss_token_calls[0]}", "expires_in": 86400}
        return {"result": []}

    c1._raw_bytes = fake_raw_bytes  # type: ignore[method-assign]
    c2._raw_bytes = fake_raw_bytes  # type: ignore[method-assign]
    c1.ensure_token()
    c2.ensure_token()
    assert c1._access_token == c2._access_token == "TOSS-TOK-1"
    assert toss_token_calls[0] == 1


def test_toss_broker_openapi_v1_execution_market_filter_and_transition_gap():
    from stockbot.broker.tossinvest import TossInvestBroker

    posted = []

    class _SpecClient:
        market = "US"

        def get(self, path, account=True):
            if path == "/api/v1/holdings":
                return {
                    "result": {
                        "items": [
                            {"symbol": "005930", "name": "삼성전자", "marketCountry": "KR", "currency": "KRW", "quantity": "10", "averagePurchasePrice": "70000", "lastPrice": "72000"},
                            {"symbol": "SOXL", "name": "SOXL", "marketCountry": "US", "currency": "USD", "quantity": "5.85", "averagePurchasePrice": "38.35", "lastPrice": "39.10"},
                        ]
                    }
                }
            if path == "/api/v1/orders?status=OPEN":
                return {
                    "result": {
                        "orders": [
                            {
                                "orderId": "TOSS-OPEN-1",
                                "symbol": "SOXL",
                                "side": "BUY",
                                "quantity": "10",
                                "price": "38.50",
                                "status": "PARTIAL_FILLED",
                                "execution": {"filledQuantity": "4", "averageFilledPrice": "38.45"},
                            }
                        ]
                    }
                }
            if path == "/api/v1/orders/TOSS-OPEN-1":
                return {
                    "result": {
                        "orderId": "TOSS-OPEN-1",
                        "status": "FILLED",
                        "execution": {"filledQuantity": "10", "averageFilledPrice": "38.42"},
                    }
                }
            return {}

        def post(self, path, body=None, account=True):
            posted.append((path, body))
            return {"result": {"orderId": "TOSS-NEW-1", "clientOrderId": body.get("clientOrderId")}}

    broker = TossInvestBroker.__new__(TossInvestBroker)
    broker._client = _SpecClient()
    broker._quote_fn = None

    # Filters out KR holdings when market="US" and preserves fractional US quantity
    pos = broker.get_positions()
    assert "005930" not in pos
    assert pos["SOXL"].quantity == pytest.approx(5.85)

    # Reads nested execution.filledQuantity (10 - 4 = 6 remaining)
    open_orders = broker.get_open_orders("SOXL")
    assert len(open_orders) == 1
    assert open_orders[0]["remaining_qty"] == pytest.approx(6.0)
    assert broker.get_order_fill_price("TOSS-OPEN-1") == pytest.approx(38.42)

    # Sends clientOrderId and sets filled_price fallback from limit_price when OrderResponse has only orderId
    res = broker.place_order(Order(symbol="SOXL", side=Side.BUY, quantity=3, order_type=OrderType.LIMIT, limit_price=38.50))
    assert res.status == OrderStatus.PENDING
    assert res.order_id == "TOSS-NEW-1"
    assert res.filled_price == pytest.approx(38.50)
    assert posted[-1][1]["clientOrderId"].startswith("sb-")

    # Toss 03:50~04:00 ET daytime transition gap check
    assert broker.is_toss_daytime_transition_gap(datetime(2026, 12, 30, 3, 55, tzinfo=ET)) is True
    assert broker.is_toss_daytime_transition_gap(datetime(2026, 12, 30, 3, 45, tzinfo=ET)) is False


def test_s4b_trailing_tp_profit_floor_and_realized_pnl_budget_isolation(tmp_path):
    """Touching +4.2% then reversing must exit at +0.5% floor (not -2.2% loss); realized loss reduces bot budget cap."""
    soxx = [100 + (i % 3) + i * 0.2 for i in range(25)]
    prices = {"SOXL": 50.0, "SOXS": 20.0}
    cur_now = [datetime(2026, 12, 30, 10, 0, tzinfo=ET)]

    broker = USPaperBroker(
        initial_cash_usd=3000.0,  # Shared $3,000 Toss account across 2 bots
        fee_rate=0.0,
        state_path=str(tmp_path / "floor_paper.json"),
        quote_fn=lambda s: USQuote(symbol=s, price=prices[s], session=USMarketSession.REGULAR),
        now_fn=lambda: cur_now[0],
    )
    cfg = USSoxlConfig(
        state_path=str(tmp_path / "floor_state.json"),
        dry_run=True,
        max_capital_usd=1500.0,
        tp_pct=4.0,
        tp_trailing_stop_pct=6.0,
        regime_refresh_seconds=0,
    )
    trader = USSoxlSoxsTrader(broker=broker, config=cfg, daily_closes_fn=lambda _: list(soxx), now_fn=lambda: cur_now[0])

    # Enter 1/4 tranche @ $50 ($375 -> 7 shares)
    r1 = trader.tick()
    assert r1["action"] == "buy"
    assert r1["quantity"] == 7

    # Rises +4.2% ($52.10) -> activates trailing TP
    prices["SOXL"] = 52.10
    assert trader.tick()["action"] == "hold"
    assert trader.tp_trail_active is True

    # Reverses down to $50.20 (+0.40% <= +0.50% floor, whereas -6% from $52.10 would be $48.97 = -2.06% loss!)
    prices["SOXL"] = 50.20
    r_exit = trader.tick()
    assert r_exit["action"] == "sell"
    assert r_exit["pnl_usd"] > 0
    assert "TRAILING_TP_PROFIT_FLOOR" in trader.trade_log[0]["reason"]

    # Simulate a -$300 realized SL on this bot: next entry must size off ($1,500 - $300 = $1,200 -> $300/tranche), never stealing sibling bot's $1,500!
    trader.realized_pnl_usd = -300.0
    prices["SOXL"] = 50.0
    r_re = trader.tick()
    assert r_re["action"] == "buy"
    assert r_re["quantity"] == 6  # $1,200 / 4 = $300 -> 6 shares @ $50 (not 7!)


def test_us_r8_retired_universe_position_rotates_out_and_timeout_fill_race_keeps_cooldown(tmp_path):
    from stockbot.models import AccountState, Position

    # 1) CIBR was held as active_symbol, then removed from rotation_universe via /qreview approve -> must sell CIBR cleanly
    soxx_hist = [100.0 + i * 0.4 for i in range(70)]
    cibr_hist = [100.0 + i * 0.3 for i in range(70)]
    prices = {"SOXX": soxx_hist[-1], "CIBR": 120.0, "SGOV": 100.0}
    cur_now = [datetime(2026, 12, 30, 10, 0, tzinfo=ET)]

    paper = USPaperBroker(
        initial_cash_usd=100.0,
        fee_rate=0.0,
        state_path=str(tmp_path / "swap_paper.json"),
        quote_fn=lambda s: USQuote(symbol=s, price=prices[s], bid=prices[s] - 0.01, ask=prices[s] + 0.01, session=USMarketSession.REGULAR, source="kis_us:NAS"),
        now_fn=lambda: cur_now[0],
    )
    paper._positions["CIBR"] = Position(symbol="CIBR", quantity=5, avg_price=118.0)
    cfg = USSoxlConfig(
        strategy_mode="us_1x_r8",
        rotation_universe=["SOXX"],  # CIBR swapped out!
        safe_symbol="SGOV",
        state_path=str(tmp_path / "swap_state.json"),
        dry_run=True,
        regime_refresh_seconds=0,
    )
    trader = USSoxlSoxsTrader(
        broker=paper,
        config=cfg,
        daily_closes_fn=lambda s: list(soxx_hist if s == "SOXX" else cibr_hist),
        now_fn=lambda: cur_now[0],
    )
    trader.active_symbol = "CIBR"
    r_swap = trader.tick()
    assert r_swap["action"] == "sell"
    assert r_swap["symbol"] == "CIBR"
    assert "R8_UNIVERSE_SWAP_OUT" in trader.trade_log[0]["reason"]

    # 2) Timeout cancel race on SL sell: cancel fails (409 already-filled), open_orders=[], fresh positions={} -> records sell_filled + cooldown!
    pos_map = {"SOXS": Position(symbol="SOXS", quantity=10, avg_price=25.0)}

    class RaceFillBroker:
        def get_account(self):
            return AccountState(cash=250.0, equity=250.0, currency="USD")

        def get_positions(self, force_refresh=False):
            if force_refresh:
                pos_map.clear()
            return dict(pos_map)

        def get_quote(self, sym):
            return USQuote(symbol=sym, price=22.5, bid=22.49, ask=22.51, session=USMarketSession.REGULAR, source="kis_us:AMS")

        def place_order(self, order):
            order.order_id = "RACE-SL-1"
            order.filled_price = order.limit_price
            order.status = OrderStatus.PENDING
            return order

        def cancel_order(self, order_id, **kwargs):
            raise RuntimeError("HTTP 409: already-filled")

        def get_open_orders(self, symbol=None):
            return []

        def get_order_fill_price(self, order_id):
            return 22.48

    soxx_bear = [120 - i * 0.2 + (i % 3) * 1.2 for i in range(25)]
    soxx_bear[-1] = 115.0
    t_race = USSoxlSoxsTrader(
        broker=RaceFillBroker(),
        config=USSoxlConfig(state_path=str(tmp_path / "race.json"), dry_run=False, pending_order_timeout_seconds=90, regime_refresh_seconds=0),
        daily_closes_fn=lambda _: soxx_bear,
        now_fn=lambda: cur_now[0],
    )
    assert t_race.tick()["action"] == "sell_pending"
    cur_now[0] = cur_now[0] + timedelta(seconds=95)
    r_after = t_race.tick()
    # Cooldown WAS preserved, so instead of immediately re-buying SOXS, it enters post-SL cooldown!
    assert r_after["action"] == "cooldown"
    assert t_race.cooldown_until is not None
    assert t_race.trade_log[0]["side"] == "sell_filled"
    assert t_race.trade_log[0]["price"] == pytest.approx(22.48)








def test_h1_r8_hybrid_bull_ride_and_bear_r8_rotation(tmp_path):
    """H1+R8 hybrid: rotates into R8 TOP1 in bear/chop, switches to 3x Bull in H1 uptrend, rides trend without early TP, exits on MA10<MA20."""
    # Start in downtrend for SOXX (last < MA60), while CIBR is strong uptrend
    soxx_hist = [150.0 - i * 0.25 for i in range(70)]
    cibr_hist = [90.0 + i * 0.45 for i in range(70)]
    xle_hist = [70.0 - i * 0.1 for i in range(70)]
    prices = {"SOXL": 40.0, "CIBR": cibr_hist[-1], "XLE": xle_hist[-1], "SGOV": 100.0}
    cur_now = [datetime(2026, 12, 30, 10, 0, tzinfo=ET)]

    def daily_fn(sym):
        if sym == "SOXX":
            return list(soxx_hist)
        if sym == "CIBR":
            return list(cibr_hist)
        if sym == "XLE":
            return list(xle_hist)
        return [100.0] * 70

    broker = USPaperBroker(
        initial_cash_usd=1200.0,
        fee_rate=0.0,
        state_path=str(tmp_path / "h1r8_paper.json"),
        quote_fn=lambda s: USQuote(symbol=s, price=prices[s], bid=prices[s] - 0.01, ask=prices[s] + 0.01, session=USMarketSession.REGULAR, source="kis_us:NAS"),
        now_fn=lambda: cur_now[0],
    )
    cfg = USSoxlConfig(
        strategy_mode="h1_r8_hybrid",
        bull_symbol="SOXL",
        bear_symbol="SOXS",
        regime_symbol="SOXX",
        rotation_universe=["CIBR", "XLE"],
        safe_symbol="SGOV",
        h1_fast_ma_period=10,
        h1_mid_ma_period=20,
        h1_slow_ma_period=60,
        h1_hard_sl_pct=12.0,
        state_path=str(tmp_path / "h1r8_state.json"),
        dry_run=True,
        regime_refresh_seconds=0,
    )
    trader = USSoxlSoxsTrader(broker=broker, config=cfg, daily_closes_fn=daily_fn, now_fn=lambda: cur_now[0])

    # 1) SOXX in bear -> enters R8 TOP1 (CIBR)
    r1 = trader.tick()
    assert r1["action"] == "buy"
    assert r1["symbol"] == "CIBR"

    # 2) SOXX flips to strong H1 Bull (MA10 > MA20 & rc >= MA20 & rc >= MA60) -> switches out of CIBR
    soxx_hist[:] = [100.0 + i * 0.5 for i in range(70)]
    trader._rotation_daily_cache.clear()
    r2 = trader.tick()
    assert r2["action"] == "sell"
    assert r2["symbol"] == "CIBR"
    assert "H1_BULL_SWITCH" in trader.trade_log[0]["reason"]

    # 3) Next tick flat in H1 Bull -> enters SOXL 100%
    r3 = trader.tick()
    assert r3["action"] == "buy"
    assert r3["symbol"] == "SOXL"

    # 4) SOXL rallies +25% -> must HOLD (no early +4% TP!)
    prices["SOXL"] = 50.0
    r4 = trader.tick()
    assert r4["action"] == "hold_h1"
    assert r4["return_pct"] == pytest.approx(25.0)

    # 5) SOXX dead-crosses (MA10 < MA20) -> exits SOXL via H1_TREND_EXIT
    soxx_hist[-10:] = [110.0] * 10
    trader._rotation_daily_cache.clear()
    r5 = trader.tick()
    assert r5["action"] == "sell"
    assert r5["symbol"] == "SOXL"
    assert "H1_TREND_EXIT" in trader.trade_log[0]["reason"]


def test_h1_r8_hybrid_after_market_sl_only_guard(tmp_path):
    """After-market SL-only mode blocks new entries and normal exits, only executing Hard SL."""
    soxx_hist = [100.0 + i * 0.5 for i in range(70)]
    prices = {"SOXL": 40.0, "CIBR": 120.0, "SGOV": 100.0}
    cur_now = [datetime(2026, 12, 30, 17, 0, tzinfo=ET)]  # 17:00 ET = AFTER_MARKET

    broker = USPaperBroker(
        initial_cash_usd=1200.0,
        fee_rate=0.0,
        state_path=str(tmp_path / "am_paper.json"),
        quote_fn=lambda s: USQuote(symbol=s, price=prices[s], bid=prices[s] - 0.01, ask=prices[s] + 0.01, session=USMarketSession.AFTER_MARKET),
        now_fn=lambda: cur_now[0],
    )
    cfg = USSoxlConfig(
        strategy_mode="h1_r8_hybrid",
        bull_symbol="SOXL",
        regime_symbol="SOXX",
        rotation_universe=["CIBR"],
        safe_symbol="SGOV",
        h1_hard_sl_pct=12.0,
        allow_after_market=True,
        after_market_sl_only=True,
        state_path=str(tmp_path / "am_state.json"),
        dry_run=True,
        regime_refresh_seconds=0,
    )
    trader = USSoxlSoxsTrader(broker=broker, config=cfg, daily_closes_fn=lambda _: list(soxx_hist), now_fn=lambda: cur_now[0])

    # 1) Flat in AFTER_MARKET -> must NOT buy
    r1 = trader.tick()
    assert r1["action"] == "hold_after_market"
    assert broker.get_positions() == {}

    # 2) Enter SOXL during REGULAR session
    cur_now[0] = datetime(2026, 12, 30, 10, 30, tzinfo=ET)
    r2 = trader.tick()
    assert r2["action"] == "buy"
    assert r2["symbol"] == "SOXL"

    # 3) Back in AFTER_MARKET at -5% -> holds
    cur_now[0] = datetime(2026, 12, 30, 17, 30, tzinfo=ET)
    prices["SOXL"] = 38.0
    r3 = trader.tick()
    assert r3["action"] == "hold_after_market"

    # 4) Drops to -12.5% in AFTER_MARKET -> triggers AFTER_MARKET_HARD_SL
    prices["SOXL"] = 35.0
    r4 = trader.tick()
    assert r4["action"] == "sell"
    assert "AFTER_MARKET_HARD_SL" in trader.trade_log[0]["reason"]


def test_h1_r8_cold_start_legacy_bear_exit_and_fractional_dust_no_infinite_loop(tmp_path):
    """Cold-start LABD (active_symbol=None) is detected & exited; 5.85 fractional Toss position leaves 0.85 dust without looping."""
    from stockbot.models import AccountState, Position

    xbi_hist = [150.0 - i * 0.3 for i in range(70)]  # BEAR -> R8
    qqqm_hist = [200.0 + i * 0.8 for i in range(70)]  # Strong R8 TOP1
    cur_now = [datetime(2026, 12, 31, 10, 0, tzinfo=ET)]
    pos_store = {"LABD": Position(symbol="LABD", quantity=5.85, avg_price=6.60)}
    cash_box = [1200.0]
    orders = []

    class FractionalTossSimBroker:
        is_toss_broker = True

        def get_account(self):
            mv = sum(p.quantity * 6.65 for p in pos_store.values())
            return AccountState(cash=cash_box[0], equity=cash_box[0] + mv, currency="USD")

        def get_positions(self):
            return dict(pos_store)

        def get_quote(self, sym):
            px_map = {"LABD": 6.65, "QQQM": qqqm_hist[-1], "XBI": xbi_hist[-1], "BIL": 91.4}
            px = px_map[sym]
            return USQuote(symbol=sym, price=px, bid=px - 0.01, ask=px + 0.01, session=USMarketSession.REGULAR, source="toss:orderbook")

        def place_order(self, order):
            qty_int = int(order.quantity)
            if qty_int <= 0:
                order.status = OrderStatus.REJECTED
                order.error = "Quantity must be >= 1 whole share"
                return order
            orders.append((order.side.value, order.symbol, qty_int))
            order.order_id = f"TOSS-{len(orders)}"
            order.filled_price = order.limit_price
            # Simulate pending order on Toss OpenAPI
            order.status = OrderStatus.PENDING
            return order

    cfg = USSoxlConfig(
        strategy_mode="h1_r8_hybrid",
        bull_symbol="LABU",
        bear_symbol="LABD",
        regime_symbol="XBI",
        rotation_universe=["QQQM"],
        safe_symbol="BIL",
        max_capital_usd=1800.0,
        state_path=str(tmp_path / "frac_state.json"),
        dry_run=False,
        regime_refresh_seconds=0,
    )
    trader = USSoxlSoxsTrader(
        broker=FractionalTossSimBroker(),
        config=cfg,
        daily_closes_fn=lambda s: list(xbi_hist if s == "XBI" else qqqm_hist),
        now_fn=lambda: cur_now[0],
    )
    # Cold start: active_symbol is None, yet LABD (bear_symbol) has 5.85 shares on broker
    assert trader.active_symbol is None

    # Tick 1: detects LABD via _managed_symbols() and submits whole-share sell of 5 shares
    r1 = trader.tick()
    assert r1["action"] == "sell_pending"
    assert r1["symbol"] == "LABD"
    assert r1["quantity"] == 5

    # Simulate 5 whole shares filled on Toss, leaving 0.85 fractional dust!
    pos_store["LABD"] = Position(symbol="LABD", quantity=0.85, avg_price=6.60)
    cash_box[0] += 5 * 6.63

    # Tick 2: reconciles pending sell with 0.85 (<1.0) remaining -> MUST NOT try to sell 0 shares of LABD; rotates cleanly into QQQM!
    cur_now[0] = cur_now[0] + timedelta(seconds=60)
    r2 = trader.tick()
    assert r2["action"] == "buy_pending"
    assert r2["symbol"] == "QQQM"
    assert trader.active_symbol is None  # until pending buy fills


def test_h1_uses_completed_daily_closes_and_holds_until_dead_cross(tmp_path):
    """Pure H1 ignores intraday regime dip when MA10 > MA20 (no premature whipsaw exit before dead cross or -12% SL)."""
    soxx_hist = [150.0] * 40 + [135.0] * 15 + [144.0] * 9 + [139.5]
    cibr_hist = [100.0 + i * 0.4 for i in range(65)]
    prices = {"SOXL": 35.4, "SOXX": 137.5, "CIBR": cibr_hist[-1], "SGOV": 100.4}
    cur_now = [datetime(2026, 12, 31, 10, 0, tzinfo=ET)]

    broker = USPaperBroker(
        initial_cash_usd=700.0,
        fee_rate=0.0,
        state_path=str(tmp_path / "nml_paper.json"),
        quote_fn=lambda s: USQuote(symbol=s, price=prices[s], bid=prices[s] - 0.01, ask=prices[s] + 0.01, session=USMarketSession.REGULAR),
        now_fn=lambda: cur_now[0],
    )
    from stockbot.models import Position

    broker._positions["SOXL"] = Position(symbol="SOXL", quantity=13, avg_price=37.05)

    cfg = USSoxlConfig(
        strategy_mode="h1_r8_hybrid",
        bull_symbol="SOXL",
        bear_symbol="SOXS",
        regime_symbol="SOXX",
        rotation_universe=["CIBR"],
        safe_symbol="SGOV",
        state_path=str(tmp_path / "nml_state.json"),
        dry_run=True,
        regime_refresh_seconds=0,
    )
    trader = USSoxlSoxsTrader(broker=broker, config=cfg, daily_closes_fn=lambda s: list(soxx_hist if s == "SOXX" else cibr_hist), now_fn=lambda: cur_now[0])
    import time as _time

    # 1) Yesterday's completed close is used (ignores live quote)
    trader._rotation_daily_cache["SOXX"] = (_time.time() + 9999, list(soxx_hist), "2026-12-30")
    trader.cfg.regime_refresh_seconds = 9999

    h1_eval = trader._evaluate_h1_regime(today_et="2026-12-31")
    assert h1_eval["close"] == pytest.approx(139.5)  # Completed daily close, not intraday 137.5
    assert h1_eval["ma_fast"] > h1_eval["ma_mid"]

    # 2) If Yahoo includes today's unclosed intraday bar (last_dt == today_et), strip it cleanly
    trader._rotation_daily_cache["SOXX"] = (_time.time() + 9999, list(soxx_hist) + [120.0], "2026-12-31")
    h1_eval2 = trader._evaluate_h1_regime(today_et="2026-12-31")
    assert h1_eval2["close"] == pytest.approx(139.5)

    r1 = trader.tick()
    assert r1["action"] == "hold_h1"


def test_toss_quote_integrates_orderbook_bid_ask_and_exchange_map():
    from stockbot.broker.kis_us import SYMBOL_EXCHANGE_MAP
    from stockbot.broker.tossinvest import TossInvestBroker

    assert SYMBOL_EXCHANGE_MAP["XLP"] == ("AMEX", "AMS", "BAA")
    assert SYMBOL_EXCHANGE_MAP["USD"] == ("AMEX", "AMS", "BAA")

    class _OrderbookClient:
        market = "US"

        def get(self, path, account=False):
            if path.startswith("/api/v1/prices"):
                return {"result": [{"symbol": "SOXL", "lastPrice": "35.40", "currency": "USD"}]}
            if path.startswith("/api/v1/orderbook"):
                return {
                    "result": {
                        "currency": "USD",
                        "asks": [{"price": "35.50", "volume": "100"}, {"price": "35.55", "volume": "200"}],
                        "bids": [{"price": "35.30", "volume": "150"}, {"price": "35.25", "volume": "300"}],
                    }
                }
            return {}

    broker = TossInvestBroker.__new__(TossInvestBroker)
    broker._client = _OrderbookClient()
    broker._quote_fn = None

    q = broker.get_toss_quote("soxl")
    assert q.symbol == "SOXL"
    assert q.bid == pytest.approx(35.30)
    assert q.ask == pytest.approx(35.50)
    assert q.spread_pct > 0.50  # Spread guard now sees real 0.56% spread instead of 0.0%!
    assert q.source == "toss:orderbook"


def test_v2_oil_hysteresis_persistence_pre_spike_floor_and_1y_range(tmp_path):
    """WTI $81/$79 stateful hysteresis persists across restarts, blocks <$68 cheap-oil false alarms, and forces 1y Yahoo range."""
    prices = {"SOXL": 35.0, "SOXX": 140.0, "SGOV": 100.0}
    cur_now = [datetime(2026, 12, 31, 10, 0, tzinfo=ET)]
    state_file = str(tmp_path / "oil_state.json")

    broker = USPaperBroker(
        initial_cash_usd=1500.0,
        fee_rate=0.0,
        state_path=str(tmp_path / "oil_paper.json"),
        quote_fn=lambda s: USQuote(symbol=s, price=prices[s], session=USMarketSession.REGULAR),
        now_fn=lambda: cur_now[0],
    )

    # 1) Default range automatically upgrades to "1y" when oil_filter or quant_play is enabled
    cfg_default = USSoxlConfig(
        strategy_mode="h1_r8_hybrid",
        oil_filter_enabled=True,
        quant_play_enabled=True,
        state_path=state_file,
        dry_run=True,
    )
    t_range = USSoxlSoxsTrader(broker=broker, config=cfg_default, now_fn=lambda: cur_now[0])
    assert t_range._default_daily_range == "1y"

    # 2) Cheap oil rebound ($44 -> $54, +22% ROC20, < $68 floor) MUST stay Stage 1 (100% scale, no false alarm!)
    wti_series = [44.0] * 50 + [54.0] * 15
    cfg = USSoxlConfig(
        strategy_mode="h1_r8_hybrid",
        oil_filter_enabled=True,
        state_path=state_file,
        regime_refresh_seconds=0,
        dry_run=True,
    )
    trader = USSoxlSoxsTrader(broker=broker, config=cfg, daily_closes_fn=lambda _: list(wti_series), now_fn=lambda: cur_now[0])
    s1 = trader._evaluate_oil_regime(today_et="2026-12-31")
    assert s1["oil_high_regime"] is False
    assert s1["stage"] == 1
    assert s1["exposure_scale"] == pytest.approx(1.0)

    # 3) Pre-$80 inflation-zone spike ($62 -> $75, +21% ROC20, >= $68 floor) -> Stage 2 (85% scale)
    wti_series[:] = [62.0] * 50 + [75.0] * 5
    s2 = trader._evaluate_oil_regime(today_et="2026-12-31")
    assert s2["oil_high_regime"] is False
    assert s2["stage"] == 2
    assert s2["exposure_scale"] == pytest.approx(0.85)

    # 4) 2026-12-31 single-day bounce to $80.87 with 3d SMA = $78.72 (< $81.0 enter) -> stays LOW_OIL Stage 1!
    wti_series[:] = [88.0] * 45 + [80.0] * 17 + [79.0, 76.3, 80.87]
    s_nye = trader._evaluate_oil_regime(today_et="2026-12-31")
    assert s_nye["oil_high_regime"] is False
    assert s_nye["stage"] == 1

    # 5) Structural oil shock (60MA < 20MA < 3d SMA = $84.0 >= $81.0) -> Stage 4 (50% scale) & persisted to state.json
    wti_series[:] = [72.0] * 40 + [80.0] * 17 + [84.0, 84.0, 84.0]
    s4 = trader._evaluate_oil_regime(today_et="2026-12-31")
    assert s4["oil_high_regime"] is True
    assert s4["stage"] == 4
    assert s4["exposure_scale"] == pytest.approx(0.50)
    trader._save_state()

    # 6) Restart trader when WTI cools slightly to $79.8 (between $79 exit and $81 enter):
    #    Persisted oil_high_regime=True MUST hold, and cooling trend (3MA < 20MA) shifts to Stage 3 (75% scale)
    wti_series[:] = [75.0] * 40 + [83.0] * 17 + [79.8, 79.8, 79.8]
    restarted = USSoxlSoxsTrader(broker=broker, config=cfg, daily_closes_fn=lambda _: list(wti_series), now_fn=lambda: cur_now[0])
    assert restarted.oil_high_regime is True
    s3 = restarted._evaluate_oil_regime(today_et="2026-12-31")
    assert s3["oil_high_regime"] is True
    assert s3["stage"] == 3
    assert s3["exposure_scale"] == pytest.approx(0.75)

    # 7) WTI 3d SMA drops to $78.5 (<= $79.0 exit) -> exits HIGH_OIL back to Stage 1 (100%)
    wti_series[:] = [83.0] * 40 + [80.0] * 17 + [78.5, 78.5, 78.5]
    s_exit = restarted._evaluate_oil_regime(today_et="2026-12-31")
    assert s_exit["oil_high_regime"] is False
    assert s_exit["stage"] == 1
    assert s_exit["exposure_scale"] == pytest.approx(1.0)


def test_v2_h1_entry_scales_to_50pct_in_oil_shock_without_mid_hold_whipsaw(tmp_path):
    """In Stage 4 High-Oil Shock, H1 entry scales budget to 50% (leaving 50% USD cash) and holds without mid-trade resizing."""
    xlv_bull = [140.0 + i * 0.4 for i in range(75)]
    wti_shock = [70.0] * 45 + [80.0] * 15 + [86.0] * 10
    prices = {"CURE": 100.0, "XLV": xlv_bull[-1], "QQQM": 250.0, "BIL": 91.0}
    cur_now = [datetime(2026, 12, 29, 10, 30, tzinfo=ET)]

    broker = USPaperBroker(
        initial_cash_usd=1500.0,
        fee_rate=0.0,
        state_path=str(tmp_path / "cure_paper.json"),
        quote_fn=lambda s: USQuote(symbol=s, price=prices[s], bid=prices[s] - 0.02, ask=prices[s] + 0.02, session=USMarketSession.REGULAR),
        now_fn=lambda: cur_now[0],
    )
    cfg = USSoxlConfig(
        strategy_mode="h1_r8_hybrid",
        bull_symbol="CURE",
        bear_symbol="LABD",
        regime_symbol="XLV",
        rotation_universe=["QQQM"],
        safe_symbol="BIL",
        max_capital_usd=1500.0,
        oil_filter_enabled=True,
        state_path=str(tmp_path / "cure_state.json"),
        dry_run=True,
        regime_refresh_seconds=0,
    )
    hist_map = {"XLV": xlv_bull, "CL=F": wti_shock, "QQQM": [200.0 + i * 0.5 for i in range(75)]}
    trader = USSoxlSoxsTrader(broker=broker, config=cfg, daily_closes_fn=lambda s: list(hist_map[s]), now_fn=lambda: cur_now[0])

    # Entry in Stage 4 (50% of $1,500 = $750 -> 7 shares @ $100, leaving $800 USD cash reserve!)
    r1 = trader.tick()
    assert r1["action"] == "buy"
    assert r1["symbol"] == "CURE"
    assert r1["quantity"] == 7
    assert broker.get_account().cash == pytest.approx(800.0)
    assert "STAGE4_HIGH_OIL_SHOCK 비중 50%" in trader.trade_log[0]["reason"]

    # Next day WTI drops to $72 (Stage 1) while XLV stays in H1 uptrend -> holds existing 7 shares without whipsaw trade
    cur_now[0] = cur_now[0] + timedelta(days=1)
    hist_map["CL=F"] = [72.0] * 70
    r2 = trader.tick()
    assert r2["action"] == "hold_h1"
    assert broker.get_positions()["CURE"].quantity == 7


def test_v2_quant_play_negative_beta_clamp_oil_hedge_and_gated_extra_universe(tmp_path):
    """Verifies negative Beta_60d clamping (GLDM), oil-hedge exemption (XLE), high-beta Stage 4 filter (SMH), and gated USMV."""
    n = 140
    # Oscillating SPY (+1.5% / -1.2%)
    spy = [100.0]
    wti = [72.0]
    gldm = [50.0]   # Negative beta to SPY (rises when SPY drops), positive steady return
    smh = [200.0]   # High beta (~2.2x) to SPY
    xle = [60.0]    # High oil correlation (+0.85) + steady uptrend
    usmv = [90.0]   # Low-vol extra universe ETF (only gated in when High-Oil!)
    sgov = [100.0]
    soxx_bear = [180.0 - i * 0.3 for i in range(n)]

    for i in range(1, n):
        spy_r = 0.014 if (i % 2 == 0) else -0.012
        oil_r = (0.018 if (i % 3 != 0) else -0.006) if i >= 95 else 0.001
        spy.append(spy[-1] * (1.0 + spy_r))
        wti.append(wti[-1] * (1.0 + oil_r))
        # GLDM moves opposite to SPY (negative beta < -0.3) with net upward drift
        gldm.append(gldm[-1] * (1.0 - 0.5 * spy_r + 0.0022))
        # SMH moves 2.2x SPY (Beta_60d > 2.0 > 1.15) with net upward drift
        smh.append(smh[-1] * (1.0 + 2.2 * spy_r + 0.0015))
        # XLE moves strongly with WTI oil (OilCorr_60d > +0.50) and high beta
        xle.append(xle[-1] * (1.0 + 1.3 * spy_r + 0.7 * oil_r + 0.0005))
        usmv.append(usmv[-1] * (1.0 + 0.3 * spy_r + 0.0016))
        sgov.append(sgov[-1] * 1.00015)

    # Ensure WTI ends in Stage 4 High-Oil Shock (> $85, 20MA > 60MA, 3MA > 20MA)
    hist_map = {
        "SPY": spy,
        "CL=F": wti,
        "GLDM": gldm,
        "SMH": smh,
        "XLE": xle,
        "USMV": usmv,
        "SGOV": sgov,
        "SOXX": soxx_bear,
    }
    cur_now = [datetime(2026, 12, 31, 11, 0, tzinfo=ET)]
    broker = USPaperBroker(
        initial_cash_usd=1500.0,
        fee_rate=0.0,
        state_path=str(tmp_path / "qp_paper.json"),
        quote_fn=lambda s: USQuote(symbol=s, price=hist_map[s][-1], bid=hist_map[s][-1] - 0.01, ask=hist_map[s][-1] + 0.01, session=USMarketSession.REGULAR),
        now_fn=lambda: cur_now[0],
    )
    cfg = USSoxlConfig(
        strategy_mode="h1_r8_hybrid",
        bull_symbol="SOXL",
        bear_symbol="SOXS",
        regime_symbol="SOXX",
        rotation_universe=["SMH", "XLE", "GLDM"],
        oil_high_extra_universe=["USMV"],
        safe_symbol="SGOV",
        oil_filter_enabled=True,
        quant_play_enabled=True,
        state_path=str(tmp_path / "qp_state.json"),
        dry_run=True,
        regime_refresh_seconds=0,
    )
    trader = USSoxlSoxsTrader(broker=broker, config=cfg, daily_closes_fn=lambda s: list(hist_map[s]), now_fn=lambda: cur_now[0])

    # A) In Stage 4 High-Oil Shock:
    oil_snap = trader._evaluate_oil_regime(today_et="2026-12-31")
    assert oil_snap["oil_high_regime"] is True
    assert oil_snap["stage"] == 4
    ranks_hi = trader.score_us_1x_r8(today_et="2026-12-31", oil_snap=oil_snap)
    by_sym = {r["symbol"]: r for r in ranks_hi}

    # 1. USMV is dynamically gated INTO active rankings during High-Oil
    assert "USMV" in by_sym and by_sym["USMV"]["eligible"] is True
    # 2. GLDM has negative Beta_60d (< 0), yet clamped beta keeps its score strictly POSITIVE (no sign-inversion bug!)
    assert by_sym["GLDM"]["beta_60d"] < 0.0
    assert by_sym["GLDM"]["score"] > 0.0
    assert by_sym["GLDM"]["eligible"] is True
    # 3. SMH has Beta_60d > 1.15 and low oil correlation -> gated OUT in Stage 4
    assert by_sym["SMH"]["beta_60d"] > 1.15
    assert by_sym["SMH"]["eligible"] is False
    assert "고유가 고베타 제한" in by_sym["SMH"]["reason"]
    # 4. XLE also has Beta_60d > 1.15, BUT positive oil_corr_60d >= 0.15 -> exempted as inflation hedge!
    assert by_sym["XLE"]["oil_corr_60d"] >= 0.15
    assert by_sym["XLE"]["eligible"] is True

    # B) If USMV is held when oil cools back below $79 (LOW_OIL), it is NOT mistaken for a legacy bear symbol
    from stockbot.models import Position

    broker._positions["USMV"] = Position(symbol="USMV", quantity=14, avg_price=usmv[-1])
    hist_map["CL=F"] = [65.0] * n
    r_hold = trader.tick()
    # Day 1 of holding USMV after Low-Oil return (< 5 held days and > MA50): holds smoothly without legacy-exit panic
    assert r_hold["action"] == "hold"
    assert r_hold["symbol"] == "USMV"
    # After >= 5 held days in Low-Oil, rotates cleanly back into base high-alpha universe
    trader.held_dates = ["2026-12-23", "2026-12-24", "2026-12-28", "2026-12-29", "2026-12-31"]
    r_ret = trader.tick()
    assert r_ret["action"] == "sell"
    assert "R8_OIL_LOW_RETURN" in trader.trade_log[0]["reason"]


def test_v2_oil_outage_fallback_and_15pct_rebalance_hysteresis(tmp_path):
    """CL=F fetch error falls back safely without blocking trades; 15% hysteresis prevents marginal 10-day churn."""
    n = 140
    spy = [100.0 + i * 0.2 for i in range(n)]
    uso = [70.0 + i * 0.15 for i in range(n)]
    a_etf = [100.0 * (1.0020 ** i) for i in range(n)]
    b_etf = [100.0 * (1.0021 ** i) for i in range(n)]  # Only ~5% higher score than A (< 15% hysteresis!)
    sgov = [100.0 * (1.0001 ** i) for i in range(n)]
    soxx_bear = [160.0 - i * 0.2 for i in range(n)]

    hist_map = {"SPY": spy, "USO": uso, "CIBR": a_etf, "GLDM": b_etf, "SGOV": sgov, "SOXX": soxx_bear}

    def flaky_daily(sym: str):
        if sym == "CL=F":
            raise RuntimeError("Yahoo CL=F timeout")
        return list(hist_map[sym])

    cur_now = [datetime(2026, 12, 31, 11, 0, tzinfo=ET)]
    broker = USPaperBroker(
        initial_cash_usd=200.0,
        fee_rate=0.0,
        state_path=str(tmp_path / "fb_paper.json"),
        quote_fn=lambda s: USQuote(symbol=s, price=hist_map[s][-1], bid=hist_map[s][-1] - 0.01, ask=hist_map[s][-1] + 0.01, session=USMarketSession.REGULAR),
        now_fn=lambda: cur_now[0],
    )
    from stockbot.models import Position

    broker._positions["CIBR"] = Position(symbol="CIBR", quantity=10, avg_price=a_etf[-10])
    cfg = USSoxlConfig(
        strategy_mode="h1_r8_hybrid",
        bull_symbol="SOXL",
        regime_symbol="SOXX",
        rotation_universe=["CIBR", "GLDM"],
        safe_symbol="SGOV",
        oil_filter_enabled=True,
        quant_play_enabled=True,
        quant_hysteresis_ratio=1.15,
        state_path=str(tmp_path / "fb_state.json"),
        dry_run=True,
        regime_refresh_seconds=0,
    )
    trader = USSoxlSoxsTrader(broker=broker, config=cfg, daily_closes_fn=flaky_daily, now_fn=lambda: cur_now[0])
    trader.active_symbol = "CIBR"
    trader.held_dates = [f"2026-12-{d:02d}" for d in range(15, 26)]  # 11 held days (>= 10 rebalance days)

    # Even though GLDM is slightly #1, score advantage < 15% AND CL=F timed out -> holds CIBR safely without crashing!
    res = trader.tick()
    assert res["action"] == "hold"
    assert res["symbol"] == "CIBR"
    status = trader.get_status()
    assert status["oil_regime"]["source"] == "persisted_state_fallback"

    # When GLDM surges to > 15% higher score, 10-day rotation executes cleanly
    hist_map["GLDM"] = [100.0 * (1.0032 ** i) for i in range(n)]
    res2 = trader.tick()
    assert res2["action"] == "sell"
    assert "R8_ROTATE_OUT" in trader.trade_log[0]["reason"]


def test_toss_env_files_retain_primary_symbols_and_zero_symbol_overlap(monkeypatch, tmp_path):
    """Verifies .env.us.toss_soxl and .env.us.toss_labu preserve SOXL/CURE primary symbols, exchange map, and 0 symbol overlap."""
    from stockbot.broker.kis_us import SYMBOL_EXCHANGE_MAP
    from stockbot.us_soxl_server import load_us_env

    assert SYMBOL_EXCHANGE_MAP["PPH"] == ("NASD", "NAS", "BAQ")
    assert SYMBOL_EXCHANGE_MAP["USMV"] == ("AMEX", "AMS", "BAA")
    assert SYMBOL_EXCHANGE_MAP["SPLV"] == ("AMEX", "AMS", "BAA")
    assert SYMBOL_EXCHANGE_MAP["SCHD"] == ("AMEX", "AMS", "BAA")

    def _load_cfg(env_file: str) -> USSoxlConfig:
        for k in list(__import__("os").environ.keys()):
            if k.startswith("US_"):
                monkeypatch.delenv(k, raising=False)
        load_us_env(env_file)
        return USSoxlConfig.from_env()

    cfg1 = _load_cfg(".env.us.toss_soxl")
    cfg2 = _load_cfg(".env.us.toss_labu")

    # Primary symbols & configured universes (Bot 1: SOXL + AI Infra/Power; Bot 2: Option C CURE + AI SW/Medical AI)
    assert cfg1.bull_symbol == "SOXL" and cfg1.regime_symbol == "SOXX"
    assert cfg2.bull_symbol == "CURE" and cfg2.regime_symbol == "XLV"
    assert cfg1.rotation_universe == ["SMH", "CIBR", "URA", "XLE", "GLDM"]
    assert cfg2.rotation_universe == ["AIQ", "SKYY", "WCLD", "IBB", "HTEC"]
    assert (cfg1.h1_fast_ma_period, cfg1.h1_mid_ma_period, cfg1.h1_slow_ma_period) == (10, 20, 60)
    assert (cfg2.h1_fast_ma_period, cfg2.h1_mid_ma_period, cfg2.h1_slow_ma_period) == (20, 60, 120)
    assert cfg1.h1_nml_exit is False and cfg2.h1_nml_exit is True
    assert cfg1.r8_ma_close_based is True and cfg2.r8_ma_close_based is True
    assert cfg1.max_capital_usd == 1500.0 and cfg2.max_capital_usd == 1500.0

    # V2 mechanism enabled on both Toss bots
    assert cfg1.oil_filter_enabled is True and cfg1.quant_play_enabled is True
    assert cfg2.oil_filter_enabled is True and cfg2.quant_play_enabled is True
    assert cfg1.oil_high_extra_universe == ["USMV"]
    assert cfg2.oil_high_extra_universe == ["PPH", "XLP"]

    # Every configured symbol is registered in SYMBOL_EXCHANGE_MAP and strictly disjoint across Bot 1 & Bot 2
    b = USPaperBroker(initial_cash_usd=1500.0, state_path=str(tmp_path / "p.json"), quote_fn=lambda s: USQuote(symbol=s, price=10.0))
    t1 = USSoxlSoxsTrader(broker=b, config=replace_state(cfg1, str(tmp_path / "s1.json")))
    t2 = USSoxlSoxsTrader(broker=b, config=replace_state(cfg2, str(tmp_path / "s2.json")))
    m1 = set(t1._managed_symbols())
    m2 = set(t2._managed_symbols())
    assert m1.isdisjoint(m2), f"Overlap detected between Toss Bot 1 & Bot 2: {m1 & m2}"
    for sym in (m1 | m2 | {cfg1.regime_symbol, cfg2.regime_symbol}):
        assert sym in SYMBOL_EXCHANGE_MAP, f"Missing exchange mapping for {sym}"


def replace_state(cfg: USSoxlConfig, state_path: str) -> USSoxlConfig:
    from dataclasses import replace

    return replace(cfg, state_path=state_path)


def test_v21_day1_close_trail_guard_ma50_close_buffer_and_oil_state_persist(tmp_path):
    """V2.1 fixes: Day-1 gap-up never triggers false trailing stop on yesterday's close; MA50 close+buffer blocks intraday whipsaw; oil flip saves state."""
    from stockbot.models import Position

    n = 140
    # Steady uptrend ETF (~$100 -> $112), yesterday close = $112.0, today gap-up open = $126.0 (+12.5%!)
    etf_hist = [100.0 + i * 0.086 for i in range(n - 1)] + [112.0]
    sgov_hist = [100.0 * (1.0001 ** i) for i in range(n)]
    spy_hist = [100.0 + i * 0.1 for i in range(n)]
    wti_hist = [72.0] * 40 + [80.0] * 15 + [85.0] * (n - 55)  # Stage 4 HIGH_OIL
    soxx_bear = [160.0 - i * 0.2 for i in range(n)]

    live_px = {"CIBR": 126.0, "SGOV": 101.4}
    hist_map = {"CIBR": etf_hist, "SGOV": sgov_hist, "SPY": spy_hist, "CL=F": wti_hist, "SOXX": soxx_bear}
    cur_now = [datetime(2026, 12, 31, 10, 0, tzinfo=ET)]
    state_file = str(tmp_path / "v21_state.json")

    broker = USPaperBroker(
        initial_cash_usd=200.0,
        fee_rate=0.0,
        state_path=str(tmp_path / "v21_paper.json"),
        quote_fn=lambda s: USQuote(symbol=s, price=live_px[s], bid=live_px[s] - 0.01, ask=live_px[s] + 0.01, session=USMarketSession.REGULAR),
        now_fn=lambda: cur_now[0],
    )
    broker._positions["CIBR"] = Position(symbol="CIBR", quantity=10, avg_price=126.0)

    cfg = USSoxlConfig(
        strategy_mode="h1_r8_hybrid",
        bull_symbol="SOXL",
        regime_symbol="SOXX",
        rotation_universe=["CIBR"],
        safe_symbol="SGOV",
        oil_filter_enabled=True,
        quant_play_enabled=True,
        r8_ma_close_based=True,
        r8_ma_exit_buf_pct=1.0,
        r8_ma_entry_buf_pct=0.5,
        state_path=state_file,
        dry_run=True,
        regime_refresh_seconds=0,
    )
    trader = USSoxlSoxsTrader(broker=broker, config=cfg, daily_closes_fn=lambda s: list(hist_map[s]), now_fn=lambda: cur_now[0])
    # Simulate Day-1 holding right after gap-up fill @ $126.0 (yesterday close = $112.0 = -11.1% below $126!)
    trader.active_symbol = "CIBR"
    trader.r8_close_peak = 126.0
    trader.held_dates = ["2026-12-31"]

    # 1) Day-1 tick MUST hold (NOT trigger false R8_TRAILING_STOP against pre-entry $112 close!)
    r1 = trader.tick()
    assert r1["action"] == "hold"
    assert r1["symbol"] == "CIBR"

    # 2) Oil flip to HIGH was persisted immediately to disk even via get_status() / _evaluate_oil_regime()
    with open(state_file, "r", encoding="utf-8") as f:
        saved = json.load(f)
    assert saved["oil_high_regime"] is True
    assert trader.get_status()["rules"]["rotation_overheat_21d_pct"] == 45.0
    assert trader.get_status()["rules"]["r8_ma_close_based"] is True

    # 3) Day-2 intraday wick slightly below MA50 (-0.2% intraday, completed close still > MA50) -> MUST hold (no IBB -$9.48 whipsaw!)
    ma50_approx = sum(etf_hist[-50:]) / 50.0
    cur_now[0] = datetime(2027, 1, 4, 10, 30, tzinfo=ET)
    live_px["CIBR"] = round(ma50_approx * 0.998, 2)  # -0.2% intraday dip below MA50
    broker._positions["CIBR"] = Position(symbol="CIBR", quantity=10, avg_price=round(ma50_approx * 1.01, 2))
    trader.r8_close_peak = round(ma50_approx * 1.01, 2)
    r2 = trader.tick()
    assert r2["action"] == "hold"

    # 4) When completed daily close genuinely breaks below MA50 * 0.99 (-1.5%) -> exits cleanly!
    hist_map["CIBR"][-1] = round(ma50_approx * 0.985, 2)
    live_px["CIBR"] = hist_map["CIBR"][-1]
    r3 = trader.tick()
    assert r3["action"] == "sell"
    assert "R8_MA50_BREAK" in trader.trade_log[0]["reason"]


def test_v21_h1_nml_exit_guard_and_option_c_exchange_map(tmp_path):
    """Option C slow-MA H1_NML_EXIT exits CURE when XLV breaks below MA60 & MA120 before MA20<MA60 dead cross; Option C tickers mapped."""
    from stockbot.broker.kis_us import SYMBOL_EXCHANGE_MAP
    from stockbot.models import Position

    for sym in ("AIQ", "SKYY", "WCLD", "IBB", "PPH"):
        assert SYMBOL_EXCHANGE_MAP[sym] == ("NASD", "NAS", "BAQ")
    for sym in ("HTEC", "CURE", "XLV", "XLP", "BIL"):
        assert SYMBOL_EXCHANGE_MAP[sym] == ("AMEX", "AMS", "BAA")

    # Build XLV series where MA20 > MA60 (not dead-crossed yet), but last close < MA60*0.995 and < MA120!
    # 100 bars rising 100 -> 130, then 19 bars at 140, then sudden drop last bar = 110
    xlv_hist = [100.0 + i * 0.3 for i in range(100)] + [140.0] * 19 + [110.0]
    ma20 = sum(xlv_hist[-20:]) / 20.0
    ma60 = sum(xlv_hist[-60:]) / 60.0
    ma120 = sum(xlv_hist[-120:]) / 120.0
    assert ma20 > ma60  # No dead cross yet
    assert xlv_hist[-1] < ma60 * 0.995 and xlv_hist[-1] < ma120

    cur_now = datetime(2027, 1, 4, 10, 30, tzinfo=ET)
    live_px = {"CURE": 150.0, "BIL": 91.5}

    def _make_trader(nml_on: bool, tag: str) -> USSoxlSoxsTrader:
        broker = USPaperBroker(
            initial_cash_usd=200.0,
            fee_rate=0.0,
            state_path=str(tmp_path / f"{tag}_paper.json"),
            quote_fn=lambda s: USQuote(symbol=s, price=live_px[s], bid=live_px[s] - 0.01, ask=live_px[s] + 0.01, session=USMarketSession.REGULAR),
            now_fn=lambda: cur_now,
        )
        broker._positions["CURE"] = Position(symbol="CURE", quantity=10, avg_price=152.0)
        cfg = USSoxlConfig(
            strategy_mode="h1_r8_hybrid",
            bull_symbol="CURE",
            regime_symbol="XLV",
            h1_fast_ma_period=20,
            h1_mid_ma_period=60,
            h1_slow_ma_period=120,
            h1_hard_sl_pct=12.0,
            h1_nml_exit=nml_on,
            rotation_universe=["AIQ", "SKYY", "WCLD", "IBB", "HTEC"],
            safe_symbol="BIL",
            oil_filter_enabled=False,
            state_path=str(tmp_path / f"{tag}_state.json"),
            dry_run=True,
            regime_refresh_seconds=0,
        )
        tr = USSoxlSoxsTrader(broker=broker, config=cfg, daily_closes_fn=lambda s: list(xlv_hist), now_fn=lambda: cur_now)
        tr.active_symbol = "CURE"
        return tr

    # 1) Legacy (h1_nml_exit=False): holds CURE while MA20 > MA60
    t_off = _make_trader(False, "nml_off")
    r_off = t_off.tick()
    assert r_off["action"] == "hold_h1"

    # 2) Option C (h1_nml_exit=True): exits CURE promptly via H1_NML_EXIT
    t_on = _make_trader(True, "nml_on")
    r_on = t_on.tick()
    assert r_on["action"] == "sell"
    assert "H1_NML_EXIT" in t_on.trade_log[0]["reason"]
    assert t_on.get_status()["rules"]["h1_nml_exit"] is True


def test_peer_rebalance_drift_alert_cooldown_and_shared_live_equity(tmp_path):
    """Peer rebalance monitor alerts once when drift >= +/-10%p, respects 24h cooldown, and isolates live shared-account equity."""
    from types import SimpleNamespace
    from stockbot.models import Position

    sent_msgs: list[str] = []
    peer_state = {"bot_equity_usd": 1500.0}
    cur_now = datetime(2027, 1, 2, 12, 0, tzinfo=ET)  # weekend CLOSED session -> monitor still runs!

    # 1) Dry-run paper mode: Bot 1 = $1,650 vs Bot 2 = $1,500 -> 52.4% (+2.4%p < 10%p) -> NO alert
    broker = USPaperBroker(
        initial_cash_usd=1650.0,
        state_path=str(tmp_path / "rebal_paper.json"),
        quote_fn=lambda s: USQuote(symbol=s, price=50.0, session=USMarketSession.CLOSED),
        now_fn=lambda: cur_now,
    )
    cfg = USSoxlConfig(
        strategy_mode="h1_r8_hybrid",
        bull_symbol="SOXL",
        regime_symbol="SOXX",
        rotation_universe=["SMH", "CIBR"],
        safe_symbol="SGOV",
        max_capital_usd=1500.0,
        peer_rebal_url="http://127.0.0.1:8505/api/status",
        peer_rebal_label="CURE+AI(8505)",
        peer_rebal_target_pct=50.0,
        peer_rebal_drift_pct=10.0,
        peer_rebal_cooldown_hours=24.0,
        state_path=str(tmp_path / "rebal_state.json"),
        dry_run=True,
    )
    trader = USSoxlSoxsTrader(
        broker=broker,
        config=cfg,
        now_fn=lambda: cur_now,
        peer_status_fn=lambda url: dict(peer_state),
    )
    trader._notify = lambda text: sent_msgs.append(text)  # type: ignore[method-assign]

    snap1 = trader.check_peer_rebalance(force=True)
    assert snap1 is not None and snap1["needs_rebalance"] is False
    assert len(sent_msgs) == 0

    # 2) Bot 1 surges to $2,500 vs Bot 2 $1,500 -> 62.5% (+12.5%p >= 10%p) -> sends 1 Telegram alert!
    broker._cash = 2500.0
    snap2 = trader.check_peer_rebalance(force=True)
    assert snap2 is not None and snap2["needs_rebalance"] is True
    assert snap2["suggested_self_capital_usd"] == 2000.0
    assert snap2["suggested_peer_capital_usd"] == 2000.0
    assert len(sent_msgs) == 1
    assert "리밸런싱 알림" in sent_msgs[0]
    assert "$2,000" in sent_msgs[0]

    # 3) Immediate re-check within 24h cooldown MUST NOT spam duplicate alert
    snap3 = trader.check_peer_rebalance(force=True)
    assert snap3 is not None and snap3["needs_rebalance"] is True
    assert len(sent_msgs) == 1

    # 4) Live shared-account mode (dry_run=False): isolates own bot_equity_usd via max_capital + realized + managed_unrl
    class _SharedLiveBroker:
        def get_account(self):
            return SimpleNamespace(cash=1000.0, equity=4200.0)  # Combined Toss account ($4,200)

        def get_positions(self):
            return {
                "SOXL": Position(symbol="SOXL", quantity=10, avg_price=100.0, current_price=125.0),  # Bot 1 managed (+$250)
                "CURE": Position(symbol="CURE", quantity=10, avg_price=150.0, current_price=180.0),  # Bot 2 managed (ignored!)
            }

        def get_quote(self, sym):
            return USQuote(symbol=sym, price=125.0 if sym == "SOXL" else 180.0)

    cfg_live = USSoxlConfig(
        strategy_mode="h1_r8_hybrid",
        bull_symbol="SOXL",
        regime_symbol="SOXX",
        rotation_universe=["SMH", "CIBR"],
        safe_symbol="SGOV",
        max_capital_usd=1500.0,
        state_path=str(tmp_path / "rebal_live_state.json"),
        dry_run=False,
    )
    t_live = USSoxlSoxsTrader(broker=_SharedLiveBroker(), config=cfg_live, now_fn=lambda: cur_now)
    t_live.realized_pnl_usd = 400.0
    st_live = t_live.get_status()
    # Own bot equity = $1,500 + $400 realized + $250 unrealized (SOXL only) = $2,150 (NOT $4,200!)
    assert st_live["bot_equity_usd"] == 2150.0
