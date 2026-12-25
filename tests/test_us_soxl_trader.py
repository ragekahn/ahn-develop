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
