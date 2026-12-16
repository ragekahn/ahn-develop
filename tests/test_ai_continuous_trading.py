"""Unit tests for early-breakout scoring, hybrid AI advisor, dynamic trailing TP, and continuous trading."""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from typing import Dict, List

from stockbot.ai_advisor import AIAdvisor
from stockbot.broker.paper import PaperBroker
from stockbot.config import Config
from stockbot.daytrader import DayTrader
from stockbot.models import Bar, Order, OrderStatus, ScreenedStock, Side
from stockbot.screener import MarketScreener, ScanSnapshot, score_candidates
from stockbot.technical import analyze_intraday_entry_quality, analyze_intraday_profit_exit

KST = timezone(timedelta(hours=9))


class _FakeData:
    def __init__(self, prices: Dict[str, float]) -> None:
        self.prices = dict(prices)
        self.minute_bars: Dict[str, List[Bar]] = {}

    def get_price(self, symbol: str) -> float:
        return self.prices[symbol]

    def get_bars(self, symbol: str, interval: str = "1d", limit: int = 60) -> List[Bar]:
        if interval in {"1m", "minute", "intraday"}:
            return list(self.minute_bars.get(symbol, []))[-limit:]
        p = self.prices.get(symbol, 10_000.0)
        base = datetime(2026, 12, 8, 9, 0, tzinfo=KST)
        return [
            Bar(symbol, base - timedelta(days=limit - i), p, p * 1.01, p * 0.99, p, 100_000)
            for i in range(limit)
        ]


class _StubScreener(MarketScreener):
    def __init__(self, stocks: List[ScreenedStock]) -> None:
        self.stocks = stocks
        self.calls = 0

    def scan(self, top_n: int = 10, label: str = "manual", min_volume=None, min_return_pct=None) -> ScanSnapshot:
        self.calls += 1
        return ScanSnapshot(
            label=label,
            scanned_at=datetime(2026, 12, 9, 9, 10, tzinfo=KST),
            stocks=list(self.stocks)[:top_n],
            source="stub",
        )


def _bars_1m(symbol: str, ohlcv: List[tuple]) -> List[Bar]:
    base = datetime(2026, 12, 9, 9, 0, tzinfo=KST)
    return [
        Bar(
            symbol=symbol,
            timestamp=base + timedelta(minutes=i),
            open=float(o),
            high=float(h),
            low=float(l),
            close=float(c),
            volume=float(v),
        )
        for i, (o, h, l, c, v) in enumerate(ohlcv)
    ]


def test_early_breakout_scoring_prefers_early_over_overheated():
    overheated = ScreenedStock(
        symbol="111111", name="과열추격주", market="KOSDAQ",
        price=15_000, change_pct=14.6, volume=800_000, trading_value=12_000_000_000,
    )
    early = ScreenedStock(
        symbol="222222", name="과열초입주", market="KOSDAQ",
        price=15_000, change_pct=4.8, volume=900_000, trading_value=13_500_000_000,
    )
    ranked_legacy = score_candidates([overheated, early], early_breakout_mode=False)
    assert ranked_legacy[0].symbol == "111111"

    ranked_early = score_candidates(
        [overheated, early], early_breakout_mode=True, early_min_pct=2.5, early_max_pct=8.5
    )
    assert ranked_early[0].symbol == "222222"


def test_ai_advisor_structured_json_and_fallback():
    bars = _bars_1m("100001", [(10_000, 10_200, 9_950, 10_150, 50_000)] * 5)

    # Markdown-fenced JSON succeeds
    advisor_ok = AIAdvisor(
        enabled=True,
        prompt_runner=lambda sys, p: '```json\n{"action":"BUY","confidence":0.85,"reason":"초입 돌파"}\n```',
    )
    dec = advisor_ok.evaluate_entry(
        symbol="100001", name="초입주", current_price=10_150, change_pct=4.5, volume=500_000, bars=bars
    )
    assert dec.used_ai is True
    assert dec.action == "BUY"
    assert dec.confidence == 0.85

    # Broken backend falls back safely without raising
    def _boom(sys, p):
        raise RuntimeError("timeout")

    advisor_err = AIAdvisor(enabled=True, prompt_runner=_boom)
    dec_fb = advisor_err.evaluate_profit_exit(
        symbol="100001", name="초입주", avg_price=10_000, current_price=10_400, peak_price=10_400, bars=bars
    )
    assert dec_fb.used_ai is False
    assert dec_fb.action == "FALLBACK"


def test_analyze_intraday_profit_exit_trailing_and_exhaustion():
    bars = _bars_1m(
        "100001",
        [
            (10_000, 10_300, 9_980, 10_250, 50_000),
            (10_250, 10_600, 10_200, 10_550, 60_000),
            (10_550, 10_800, 10_500, 10_750, 70_000),
            (10_750, 10_780, 10_500, 10_550, 120_000),
        ],
    )
    # Peak +7.8%, dropped to +5.5% (-2.1% from peak >= -1.5% trailing stop)
    res = analyze_intraday_profit_exit(
        bars, current_price=10_550.0, avg_price=10_000.0, peak_price=10_780.0,
        activate_pct=0.03, trailing_drop_pct=0.015,
    )
    assert res.activated is True
    assert res.trailing_triggered is True
    assert res.should_sell is True


def test_continuous_ai_entry_pullback_addon_dynamic_trailing_exit_and_reentry():
    clock = [datetime(2026, 12, 9, 9, 10, 0, tzinfo=KST)]
    data = _FakeData(
        {
            "005930": 70_000.0,  # long-term holding (protected)
            "111111": 20_000.0,  # AI will SKIP
            "222222": 10_000.0,  # Round 1 early breakout
            "333333": 10_000.0,  # Round 2 early breakout
        }
    )
    good_bars = _bars_1m(
        "222222",
        [
            (9_800, 9_950, 9_780, 9_900, 40_000),
            (9_900, 10_020, 9_880, 9_980, 55_000),
            (9_980, 10_050, 9_960, 10_000, 75_000),
        ],
    )
    data.minute_bars["111111"] = _bars_1m(
        "111111",
        [(19_800, 20_100, 19_750, 20_000, 50_000)] * 3,
    )
    data.minute_bars["222222"] = list(good_bars)
    data.minute_bars["333333"] = _bars_1m(
        "333333",
        [
            (9_800, 9_920, 9_780, 9_900, 45_000),
            (9_900, 10_010, 9_890, 9_970, 60_000),
            (9_970, 10_040, 9_950, 10_000, 80_000),
        ],
    )

    broker = PaperBroker(initial_cash=540_000.0, price_source=data.get_price)
    broker.place_order(Order(symbol="005930", side=Side.BUY, quantity=2, limit_price=70_000.0))

    screener = _StubScreener(
        [
            ScreenedStock("111111", "과열윗꼬리", "KOSDAQ", 20_000, 13.5, 500_000, score=0.95),
            ScreenedStock("222222", "초입돌파1", "KOSDAQ", 10_000, 4.5, 700_000, score=0.90),
            ScreenedStock("333333", "초입돌파2", "KOSDAQ", 10_000, 4.2, 650_000, score=0.85),
        ]
    )

    ai_calls: List[str] = []

    def _mock_ai(system: str, prompt: str) -> str:
        ai_calls.append(prompt[:40])
        if "[신규 1차 분할매수 진입 판단]" in prompt:
            if "111111" in prompt:
                return json.dumps({"action": "SKIP", "confidence": 0.9, "reason": "이미 과열 윗꼬리"})
            return json.dumps({"action": "BUY", "confidence": 0.85, "reason": "거래량 동반 과열 초입"})
        if "[보유 중 눌림목 / 2차 분할 추가매수 개입 판단]" in prompt:
            return json.dumps({"action": "ADD", "confidence": 0.82, "reason": "무거래량 눌림 VWAP 지지 반등"})
        if "[수익 구간 동적 익절(탈출 시점) 판단]" in prompt:
            if "222222" in prompt:
                return json.dumps({"action": "HOLD", "confidence": 0.80, "reason": "거래량 강세 지속 홀딩"})
            return json.dumps({"action": "SELL", "confidence": 0.88, "reason": "고점 윗꼬리 출현 수익실현"})
        return json.dumps({"action": "HOLD", "confidence": 0.7, "reason": "관망"})

    advisor = AIAdvisor(enabled=True, prompt_runner=_mock_ai, now_fn=lambda: clock[0])
    cfg = Config(
        broker="paper",
        dry_run=False,
        max_order_value=None,
        max_position_pct=0.0,
        max_buy_count=1,
        cash_fee_buffer_pct=0.002,
        split_buy_enabled=True,
        split_first_ratio=0.50,
        split_addon_delay_seconds=60,
        entry_filter_enabled=True,
        early_breakout_mode=True,
        continuous_trading_enabled=True,
        continuous_start_time="09:05",
        continuous_end_time="14:40",
        continuous_scan_interval_seconds=60,
        max_daily_trades=3,
        reentry_cooldown_seconds=300,
        daily_loss_limit_pct=0.07,
        dynamic_tp_enabled=True,
        dynamic_tp_activate_pct=0.03,
        trailing_stop_pct=0.015,
        ai_advisor_enabled=True,
        ai_min_confidence=0.60,
        ai_eval_cooldown_seconds=30,
        liquidation_time="15:15",
    )
    trader = DayTrader(
        config=cfg,
        broker=broker,
        data_provider=data,
        screener=screener,
        ai_advisor=advisor,
        now_fn=lambda: clock[0],
    )

    # 1) 09:10 -> AI skips 111111, buys 1st 50% of 222222
    r1 = trader.tick()
    assert "continuous_buy:1" in r1["actions"]
    assert "111111" not in broker.get_positions()
    pos_r1 = broker.get_positions()["222222"]
    assert pos_r1.quantity == 19  # ~199,600 // 10,100 = 19 shares
    assert trader._daily_entry_count_by_date["2026-12-09"] == 1

    # 2) 09:15 -> pullback -1.8% (9,820) on low volume -> AI says ADD -> 2nd 50% tranche executes
    clock[0] = datetime(2026, 12, 9, 9, 15, 0, tzinfo=KST)
    data.prices["222222"] = 9_820.0
    data.minute_bars["222222"] = _bars_1m(
        "222222",
        [
            (9_900, 10_000, 9_850, 9_920, 60_000),
            (9_920, 9_940, 9_790, 9_800, 15_000),
            (9_800, 9_850, 9_790, 9_820, 18_000),
        ],
    )
    r2 = trader.tick()
    assert "split_addon:1" in r2["actions"]
    assert broker.get_positions()["222222"].quantity > pos_r1.quantity

    # 3) 09:30 -> rallies to +4.5% -> AI says HOLD (does NOT sell rigidly at +3% or +5%)
    clock[0] = datetime(2026, 12, 9, 9, 30, 0, tzinfo=KST)
    data.prices["222222"] = 10_360.0
    r3 = trader.tick()
    assert "monitor_exit:1" not in r3["actions"]
    assert "222222" in broker.get_positions()

    # 4) 09:35 -> peaks at 10,800 (+9%), then drops -1.6% from peak to 10,620 -> TRAILING_TP sells immediately!
    clock[0] = datetime(2026, 12, 9, 9, 35, 0, tzinfo=KST)
    data.prices["222222"] = 10_800.0
    trader.tick()
    clock[0] = datetime(2026, 12, 9, 9, 36, 0, tzinfo=KST)
    data.prices["222222"] = 10_620.0
    r4 = trader.tick()
    assert "monitor_exit:1" in r4["actions"]
    assert "222222" not in broker.get_positions()
    assert any("TRAILING_TP" in rec.reason for rec in trader.trade_log)

    # 5) 09:38 (within 300s cooldown) -> continuous entry is blocked
    clock[0] = datetime(2026, 12, 9, 9, 38, 0, tzinfo=KST)
    r5 = trader.tick()
    assert not any(a.startswith("continuous_buy") for a in r5["actions"])

    # 6) 09:42 (past 300s cooldown) -> Round 2 enters 333333 (switch screener top pick to 333333)
    screener.stocks = [ScreenedStock("333333", "초입돌파2", "KOSDAQ", 10_000, 4.2, 650_000, score=0.92)]
    clock[0] = datetime(2026, 12, 9, 9, 42, 0, tzinfo=KST)
    r6 = trader.tick()
    assert "continuous_buy:1" in r6["actions"]
    assert "333333" in broker.get_positions()
    assert trader._daily_entry_count_by_date["2026-12-09"] == 2

    # 7) 10:00 -> 333333 hits +3.8% -> AI says SELL -> AI_TAKE_PROFIT executes
    clock[0] = datetime(2026, 12, 9, 10, 0, 0, tzinfo=KST)
    data.prices["333333"] = 10_380.0
    r7 = trader.tick()
    assert "monitor_exit:1" in r7["actions"]
    assert "333333" not in broker.get_positions()
    assert any("AI_TAKE_PROFIT" in rec.reason for rec in trader.trade_log)
    assert "005930" in broker.get_positions()  # long-term untouched!


def test_daily_loss_limit_and_hard_stoploss_override():
    clock = [datetime(2026, 12, 9, 9, 10, 0, tzinfo=KST)]
    data = _FakeData({"100001": 10_000.0, "200002": 10_000.0})
    data.minute_bars["100001"] = _bars_1m("100001", [(10_000, 10_050, 9_950, 10_000, 50_000)] * 3)
    data.minute_bars["200002"] = _bars_1m("200002", [(10_000, 10_050, 9_950, 10_000, 50_000)] * 3)

    broker = PaperBroker(initial_cash=200_000.0, price_source=data.get_price)
    screener = _StubScreener(
        [ScreenedStock("100001", "테스트1", "KOSDAQ", 10_000, 4.0, 500_000, score=0.9)]
    )
    # Even if AI always says BUY / HOLD, hard stop-loss (-5%) MUST still exit!
    advisor = AIAdvisor(
        enabled=True,
        prompt_runner=lambda s, p: json.dumps(
            {"action": "BUY" if "진입" in p else "HOLD", "confidence": 0.9, "reason": "always hold"}
        ),
        now_fn=lambda: clock[0],
    )
    cfg = Config(
        broker="paper",
        dry_run=False,
        max_order_value=None,
        max_position_pct=0.0,
        max_buy_count=1,
        split_buy_enabled=False,
        continuous_trading_enabled=True,
        continuous_start_time="09:05",
        max_daily_trades=3,
        reentry_cooldown_seconds=0,
        daily_loss_limit_pct=0.07,
        hard_stop_loss_pct=0.05,
        stop_loss_pct=0.03,
        dynamic_tp_enabled=True,
        ai_advisor_enabled=True,
    )
    trader = DayTrader(
        config=cfg, broker=broker, data_provider=data, screener=screener, ai_advisor=advisor, now_fn=lambda: clock[0]
    )

    # Enter 100001 with full cash (~19 shares = 190k)
    r1 = trader.tick()
    assert "continuous_buy:1" in r1["actions"]

    # Crash -8% -> hard stop-loss MUST exit immediately despite AI always saying HOLD, AND halt further entries (-7% limit)!
    clock[0] = datetime(2026, 12, 9, 9, 15, 0, tzinfo=KST)
    data.prices["100001"] = 9_200.0
    r2 = trader.tick()
    assert "monitor_exit:1" in r2["actions"]
    assert "100001" not in broker.get_positions()
    assert "2026-12-09" in trader._daily_loss_halted_dates

    # Next tick with new candidate MUST be blocked by daily loss limit
    screener.stocks = [ScreenedStock("200002", "테스트2", "KOSDAQ", 10_000, 4.0, 500_000, score=0.9)]
    clock[0] = datetime(2026, 12, 9, 9, 20, 0, tzinfo=KST)
    ok, reason = trader._can_run_continuous_entry()
    assert ok is False
    assert "손실 한도" in reason


def test_continuous_start_time_0920_and_ai_timeout_fail_closed():
    """Verify 09:20 start gate blocks 09:05 entries AND AI timeout skips BUY (fail-closed)."""
    clock = [datetime(2026, 12, 9, 9, 5, 0, tzinfo=KST)]
    data = _FakeData({"351330": 3_000.0})
    data.minute_bars["351330"] = _bars_1m(
        "351330",
        [
            (2_900, 2_980, 2_890, 2_960, 50_000),
            (2_960, 3_020, 2_950, 3_000, 60_000),
            (3_000, 3_030, 2_990, 3_000, 70_000),
        ],
    )
    broker = PaperBroker(initial_cash=500_000.0, price_source=data.get_price)
    screener = _StubScreener(
        [ScreenedStock("351330", "이삭엔지니어링", "KOSDAQ", 3_000, 5.1, 400_000, score=0.90)]
    )

    def _timeout_runner(_sys: str, _usr: str) -> str:
        raise RuntimeError("agy CLI failed: print timeout after 25s")

    advisor = AIAdvisor(
        enabled=True,
        prompt_runner=_timeout_runner,
        now_fn=lambda: clock[0],
    )
    cfg = Config(
        broker="paper",
        dry_run=False,
        continuous_trading_enabled=True,
        continuous_start_time="09:20",
        continuous_end_time="14:40",
        ai_advisor_enabled=True,
        ai_entry_fallback_buy=False,
        max_buy_count=1,
    )
    trader = DayTrader(
        config=cfg,
        broker=broker,
        data_provider=data,
        screener=screener,
        ai_advisor=advisor,
        now_fn=lambda: clock[0],
    )

    # 1) 09:05 -> before 09:20 continuous_start_time -> MUST NOT scan/buy!
    r_early = trader.tick()
    assert not any(a.startswith("continuous_buy") for a in r_early["actions"])
    assert broker.get_positions() == {}

    # 2) 09:20 -> AI times out -> fail-closed MUST NOT blind-buy!
    clock[0] = datetime(2026, 12, 9, 9, 20, 0, tzinfo=KST)
    r_timeout = trader.tick()
    assert not any(a.startswith("continuous_buy") for a in r_timeout["actions"])
    assert broker.get_positions() == {}
    assert "AI 응답 실패/타임아웃 보류" in trader._last_event


def test_pullback_entry_blocks_peak_chase_and_uses_pullback_limit_bid():
    from stockbot.krx_tick import compute_buy_limit_price
    from stockbot.technical import analyze_intraday_entry_quality

    # 1) Pullback limit bid (-0.2%) places BUY limit BELOW spot (never chases +0.8% up)
    assert compute_buy_limit_price("307950", 432_000.0, offset_pct=-0.002) == 431_000.0
    assert compute_buy_limit_price("184230", 10_000.0, offset_pct=-0.002) == 9_980.0

    # 2) Fresh vertical spike candle at exact intraday high -> REJECTED (no peak chasing!)
    spike_bars = _bars_1m(
        "307950",
        [
            (415_000, 417_000, 414_000, 416_000, 30_000),
            (416_000, 419_000, 415_500, 418_000, 35_000),
            (418_000, 432_000, 417_500, 432_000, 90_000),  # +3.3% spike to exact high!
        ],
    )
    res_spike = analyze_intraday_entry_quality(
        spike_bars,
        current_price=432_000.0,
        day_open=415_000.0,
        day_high=432_000.0,
        max_pullback_from_high_pct=2.5,
        min_pullback_from_high_pct=0.5,
        max_recent_spike_pct=1.5,
        max_vwap_stretch_pct=2.0,
    )
    assert res_spike.passed is False
    assert any("꼭지 추격 금지" in r for r in res_spike.reject_reasons)
    assert any("직전 급등 양봉 추격 금지" in r for r in res_spike.reject_reasons)

    # 3) Healthy pullback (-1.1% from high, near VWAP +0.8%, gentle bounce) -> PASSED!
    pb_bars = _bars_1m(
        "307950",
        [
            (418_000, 422_000, 417_500, 421_000, 80_000),
            (421_000, 428_000, 420_500, 427_000, 90_000),
            (427_000, 428_000, 423_500, 424_500, 30_000),  # light-volume dip
            (424_500, 425_500, 423_500, 424_500, 25_000),  # holding VWAP (~423k)
            (424_500, 426_000, 424_000, 425_000, 28_000),  # gentle support bounce
        ],
    )
    res_ok = analyze_intraday_entry_quality(
        pb_bars,
        current_price=425_000.0,
        day_open=418_000.0,
        day_high=428_000.0,
        max_pullback_from_high_pct=2.5,
        min_pullback_from_high_pct=0.5,
        max_recent_spike_pct=1.5,
        max_vwap_stretch_pct=2.0,
    )
    assert res_ok.passed is True
    assert 0.5 <= res_ok.pullback_from_high_pct <= 2.5
    assert res_ok.vwap_stretch_pct <= 2.0


def test_pending_buy_blocks_duplicate_entry_and_retains_split_addon():
    """Unfilled pullback BUY limit orders must occupy MAX_BUY_COUNT slot AND keep 2nd split plan alive."""
    clock = [datetime(2026, 12, 10, 9, 25, 0, tzinfo=KST)]
    data = _FakeData({"092870": 61_400.0, "066570": 157_000.0})
    broker = PaperBroker(initial_cash=860_000.0, price_source=data.get_price)
    screener = _StubScreener(
        [ScreenedStock("066570", "LG전자", "KOSPI", 157_000.0, 5.2, 800_000, score=0.90)]
    )
    cfg = Config(
        broker="paper",
        dry_run=False,
        max_buy_count=1,
        split_buy_enabled=True,
        continuous_trading_enabled=True,
        continuous_start_time="09:25",
        ai_advisor_enabled=False,
    )
    trader = DayTrader(
        config=cfg,
        broker=broker,
        data_provider=data,
        screener=screener,
        now_fn=lambda: clock[0],
    )

    # Simulate KIS pending pullback BUY limit order (not yet in broker.get_positions())
    trader.day_symbols["092870"] = "엑시콘"
    trader._pending_buy_orders["0005938300"] = {
        "order_id": "0005938300",
        "symbol": "092870",
        "name": "엑시콘",
        "quantity": 7,
        "limit_price": 61_400.0,
        "submitted_at": clock[0],
    }
    trader._split_addon_plans["092870"] = {
        "symbol": "092870",
        "name": "엑시콘",
        "entry_price": 61_400.0,
        "first_qty": 7,
        "remaining_budget": 430_000.0,
        "use_full_cash": True,
        "session": "continuous",
        "deadline_hhmm": "14:55",
        "created_at": clock[0],
    }

    # 1) 25 seconds later, position still hasn't settled -> MUST block duplicate buy of LG전자!
    clock[0] = datetime(2026, 12, 10, 9, 25, 25, tzinfo=KST)
    ok, reason = trader._can_run_continuous_entry()
    assert ok is False
    assert "092870" in reason
    assert trader.execute_continuous_entry() == []

    # 2) monitor_split_addons() MUST retain the 2nd-tranche plan while 1st-tranche BUY is pending!
    trader.monitor_split_addons()
    assert "092870" in trader._split_addon_plans

    # 3) If order is cancelled and >15s elapsed with no position -> plan is cleaned up
    trader._pending_buy_orders.clear()
    trader.monitor_split_addons()
    assert "092870" not in trader._split_addon_plans


def test_daystate_persists_across_restart_and_time_stop_exits_sideways(tmp_path):
    """Mid-day restart must restore day_symbols (not misclassify as long-term) and honor TIME_STOP."""
    clock = [datetime(2026, 12, 10, 9, 25, 0, tzinfo=KST)]
    data = _FakeData({"066570": 157_000.0})
    broker = PaperBroker(initial_cash=860_000.0, price_source=data.get_price)
    scan_path = str(tmp_path / ".stockbot_scans.json")
    cfg = Config(
        broker="paper",
        dry_run=False,
        max_buy_count=1,
        max_position_pct=0.0,
        scan_store_path=scan_path,
        time_stop_minutes=75,
        time_stop_min_peak_pct=0.015,
        time_stop_max_return_pct=0.010,
        ai_advisor_enabled=False,
    )
    trader1 = DayTrader(config=cfg, broker=broker, data_provider=data, now_fn=lambda: clock[0])
    rec = trader1.buy_symbol("066570", price=157_000.0, name="LG전자", quantity=2, reason="ENTRY")
    assert rec.status.value == "filled"
    assert (tmp_path / ".stockbot_daystate.json").is_file()

    # Simulate mid-day process restart with the same broker holding 066570
    clock[0] = datetime(2026, 12, 10, 10, 45, 0, tzinfo=KST)  # 80 min later
    data.prices["066570"] = 156_000.0  # stagnant -0.64%, never hit +1.5%
    trader2 = DayTrader(config=cfg, broker=broker, data_provider=data, now_fn=lambda: clock[0])

    # 066570 restored as day_symbol, NOT misclassified as long-term!
    assert "066570" in trader2.day_symbols
    trader2.sync_long_term_holdings()
    assert "066570" not in trader2.long_term_symbols

    # monitor_positions triggers TIME_STOP after 80m >= 75m stagnation
    exits = trader2.monitor_positions()
    assert len(exits) == 1
    assert "TIME_STOP" in exits[0].reason
    assert "066570" not in broker.get_positions()


def test_kis_inquire_balance_serializes_concurrent_calls():
    """Concurrent get_account/get_positions calls must share 1 serialized TTTC8434R HTTP call."""
    import threading
    import time as _time
    from stockbot.broker.kis import KISBroker

    call_count = {"n": 0}

    def _fake_http(method, url, headers=None, body=None, timeout=15.0):
        if "/oauth2/tokenP" in url:
            return {"access_token": "tok", "expires_in": 86400}
        if "/inquire-balance" in url:
            call_count["n"] += 1
            _time.sleep(0.05)
            return {
                "rt_cd": "0",
                "output1": [],
                "output2": [{"dnca_tot_amt": "864825", "tot_evlu_amt": "864825"}],
            }
        raise AssertionError(url)

    broker = KISBroker(
        app_key="k",
        app_secret="s",
        account_no="12345678-01",
        is_mock=False,
        token_cache_path="",
        http_request_fn=_fake_http,
        sleep_fn=lambda _s: None,
    )

    threads = [
        threading.Thread(target=broker.get_account if i % 2 == 0 else broker.get_positions)
        for i in range(6)
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert call_count["n"] == 1


def test_unfilled_cancel_refunds_daily_entry_count():
    """A 100% unfilled BUY cancel (0 shares held) must refund daily_entry_count and clean up state."""
    clock = [datetime(2026, 12, 10, 12, 37, 0, tzinfo=KST)]
    data = _FakeData({"458870": 19_880.0})
    broker = PaperBroker(initial_cash=848_000.0, price_source=data.get_price)
    cancelled_ids: List[str] = []
    broker.get_open_orders = lambda: [
        {"order_id": "0023705300", "symbol": "458870", "open_qty": 21, "order_price": 19_840.0, "orgno": "91252"}
    ]
    broker.cancel_order = lambda oid, orgno="": cancelled_ids.append(oid)

    cfg = Config(
        broker="paper",
        dry_run=False,
        max_buy_count=1,
        max_daily_trades=3,
        unfilled_cancel_seconds=60,
        continuous_trading_enabled=True,
        ai_advisor_enabled=False,
    )
    trader = DayTrader(config=cfg, broker=broker, data_provider=data, now_fn=lambda: clock[0])
    day = "2026-12-10"
    trader.day_symbols["458870"] = "씨어스"
    trader._daily_entry_count_by_date[day] = 3
    trader._pending_buy_orders["0023705300"] = {
        "order_id": "0023705300",
        "symbol": "458870",
        "name": "씨어스",
        "quantity": 21,
        "limit_price": 19_840.0,
        "submitted_at": clock[0],
    }

    clock[0] = datetime(2026, 12, 10, 12, 38, 5, tzinfo=KST)
    cancelled = trader.cancel_stale_buy_orders()
    assert len(cancelled) == 1
    assert cancelled_ids == ["0023705300"]
    assert "458870" not in trader.day_symbols
    assert trader._daily_entry_count_by_date[day] == 2
    ok, _ = trader._can_run_continuous_entry()
    assert ok is True


def test_scan_telegram_alert_sent_only_once_at_trading_start():
    """Automatic surge-list alerts must fire only once per day at trading start (not every 60s)."""
    clock = [datetime(2026, 12, 10, 8, 35, 0, tzinfo=KST)]
    data = _FakeData({"111111": 10_000.0})
    broker = PaperBroker(initial_cash=500_000.0, price_source=data.get_price)
    screener = _StubScreener(
        [ScreenedStock("111111", "테스트종목", "KOSDAQ", 10_000.0, 3.5, 500_000, score=0.9)]
    )

    class _FakeNotifier:
        enabled = True

        def __init__(self) -> None:
            self.scans: List[str] = []

        def notify_scan(self, snap) -> bool:
            self.scans.append(snap.label)
            return True

    notifier = _FakeNotifier()
    cfg = Config(broker="paper", dry_run=True, ai_advisor_enabled=False)
    trader = DayTrader(
        config=cfg,
        broker=broker,
        data_provider=data,
        screener=screener,
        notifier=notifier,
        now_fn=lambda: clock[0],
    )

    # 1) 08:35 pre-market scan -> no surge-list spam before trading opens
    trader.run_scan(label="08:35", scheduled=True)
    assert notifier.scans == []

    # 2) 09:25 trading start -> sends ONCE!
    clock[0] = datetime(2026, 12, 10, 9, 25, 0, tzinfo=KST)
    trader.run_scan(label="intraday", scheduled=False)
    assert notifier.scans == ["intraday"]

    # 3) 09:26, 09:27, 13:00 repeated intraday scans -> silent!
    clock[0] = datetime(2026, 12, 10, 9, 26, 0, tzinfo=KST)
    trader.run_scan(label="intraday", scheduled=False)
    clock[0] = datetime(2026, 12, 10, 13, 0, 0, tzinfo=KST)
    trader.run_scan(label="intraday", scheduled=False)
    assert notifier.scans == ["intraday"]

    # 4) Explicit manual /scan still notifies when user asks
    trader.run_scan(label="manual", scheduled=False)
    assert notifier.scans == ["intraday", "manual"]


def test_kis_get_account_zero_prvs_does_not_fallback_to_dnca():
    """When prvs_rcdl_excc_amt is '0' or negative after full buy, cash must be 0 (not dnca_tot_amt)."""
    from stockbot.broker.kis import KISBroker

    state = {"prvs": "0"}

    def _fake_http(method, url, headers=None, body=None, timeout=15.0):
        if "/oauth2/tokenP" in url:
            return {"access_token": "tok", "expires_in": 86400}
        if "/inquire-balance" in url:
            out2 = {"dnca_tot_amt": "841360", "tot_evlu_amt": "832450"}
            if state["prvs"] is not None:
                out2["prvs_rcdl_excc_amt"] = state["prvs"]
            return {"rt_cd": "0", "output1": [], "output2": [out2]}
        raise AssertionError(url)

    broker = KISBroker(
        app_key="k",
        app_secret="s",
        account_no="12345678-01",
        is_mock=False,
        token_cache_path="",
        http_request_fn=_fake_http,
        sleep_fn=lambda _s: None,
    )

    # 1) prvs_rcdl_excc_amt == "0" -> must report 0.0, NOT 841,360!
    assert broker.get_account().cash == 0.0

    # 2) prvs_rcdl_excc_amt == "-50" (fee rounding) -> clamped to 0.0
    state["prvs"] = "-50"
    broker.invalidate_balance_cache()
    assert broker.get_account().cash == 0.0

    # 3) Missing prvs_rcdl_excc_amt -> falls back to dnca_tot_amt
    state["prvs"] = None
    broker.invalidate_balance_cache()
    assert broker.get_account().cash == 841_360.0


def test_kis_split_addon_uses_inquire_psbl_order_no_margin_qty():
    """2nd split-buy tranche must cap qty via KIS TTTC8908R (nrcvb_buy_amt / nrcvb_buy_qty)."""
    from stockbot.broker.kis import KISBroker

    placed_orders: List[dict] = []

    def _fake_http(method, url, headers=None, body=None, timeout=15.0):
        if "/oauth2/tokenP" in url:
            return {"access_token": "tok", "expires_in": 86400}
        if "/inquire-balance" in url:
            return {
                "rt_cd": "0",
                "output1": [
                    {
                        "pdno": "203650",
                        "prdt_name": "드림시큐리티",
                        "hldg_qty": "112",
                        "pchs_avg_pric": "3730",
                        "prpr": "3795",
                    }
                ],
                "output2": [
                    {
                        "dnca_tot_amt": "841360",
                        "prvs_rcdl_excc_amt": "425890",
                        "tot_evlu_amt": "850930",
                    }
                ],
            }
        if "/inquire-price" in url:
            return {
                "rt_cd": "0",
                "output": {"stck_prpr": "3795", "stck_mxpr": "4645", "stck_llam": "2505"},
            }
        if "/inquire-psbl-order" in url:
            assert headers.get("tr_id") == "TTTC8908R"
            assert "ORD_UNPR=3785" in url
            assert "ORD_DVSN=00" in url
            return {
                "rt_cd": "0",
                "output": {
                    "ord_psbl_cash": "419934",
                    "nrcvb_buy_amt": "409531",
                    "nrcvb_buy_qty": "108",
                    "max_buy_amt": "409531",
                    "max_buy_qty": "108",
                    "psbl_qty_calc_unpr": "3785",
                },
            }
        if "/order-cash" in url:
            placed_orders.append(dict(body or {}))
            qty = int((body or {}).get("ORD_QTY", "0"))
            if qty > 108:
                return {"rt_cd": "1", "msg_cd": "APBK0952", "msg1": "주문가능금액을 초과 했습니다"}
            return {"rt_cd": "0", "output": {"ODNO": "000888", "KRX_FWDG_ORD_ORGNO": "91252"}}
        raise AssertionError(url)

    broker = KISBroker(
        app_key="k",
        app_secret="s",
        account_no="12345678-01",
        is_mock=False,
        token_cache_path="",
        http_request_fn=_fake_http,
        sleep_fn=lambda _s: None,
    )
    cfg = Config(
        broker="kis",
        dry_run=False,
        max_order_value=None,
        max_position_pct=0.0,
        cash_fee_buffer_pct=0.002,
        order_type="limit",
        buy_limit_offset_pct=-0.002,
        split_buy_enabled=True,
        ai_advisor_enabled=False,
    )
    trader = DayTrader(
        config=cfg,
        broker=broker,
        data_provider=_FakeData({"203650": 3795.0}),
        now_fn=lambda: datetime(2026, 12, 14, 9, 48, 45, tzinfo=KST),
    )
    trader.day_symbols["203650"] = "드림시큐리티"

    rec = trader.buy_symbol("203650", price=3795.0, name="드림시큐리티", reason="[2차 추가매수]", slots=1)
    assert rec.status == OrderStatus.PENDING
    assert 1 <= rec.quantity <= 108
    assert len(placed_orders) == 1
    assert int(placed_orders[0]["ORD_QTY"]) <= 108
    assert placed_orders[0]["ORD_UNPR"] == "3785"


def test_buy_symbol_retries_with_reduced_qty_on_insufficient_cash_rejection():
    """If broker still rejects with '주문가능금액을 초과 했습니다', buy_symbol steps down qty and succeeds."""
    from stockbot.broker.kis import KISBroker

    attempts: List[int] = []

    def _fake_http(method, url, headers=None, body=None, timeout=15.0):
        if "/oauth2/tokenP" in url:
            return {"access_token": "tok", "expires_in": 86400}
        if "/inquire-balance" in url:
            return {
                "rt_cd": "0",
                "output1": [],
                "output2": [{"dnca_tot_amt": "425890", "prvs_rcdl_excc_amt": "425890", "tot_evlu_amt": "425890"}],
            }
        if "/inquire-price" in url:
            return {"rt_cd": "0", "output": {"stck_prpr": "3795"}}
        if "/inquire-psbl-order" in url:
            # First call fails transiently; second call during retry returns exact 108 shares
            if not attempts:
                return {"rt_cd": "1", "msg_cd": "EGW99999", "msg1": "temporary error"}
            return {
                "rt_cd": "0",
                "output": {
                    "ord_psbl_cash": "419934",
                    "nrcvb_buy_amt": "409531",
                    "nrcvb_buy_qty": "108",
                    "max_buy_qty": "108",
                    "psbl_qty_calc_unpr": "3785",
                },
            }
        if "/order-cash" in url:
            qty = int((body or {}).get("ORD_QTY", "0"))
            attempts.append(qty)
            if qty > 108:
                return {"rt_cd": "1", "msg_cd": "APBK0952", "msg1": "주문가능금액을 초과 했습니다"}
            return {"rt_cd": "0", "output": {"ODNO": "000999", "KRX_FWDG_ORD_ORGNO": "91252"}}
        raise AssertionError(url)

    broker = KISBroker(
        app_key="k",
        app_secret="s",
        account_no="12345678-01",
        is_mock=False,
        token_cache_path="",
        http_request_fn=_fake_http,
        sleep_fn=lambda _s: None,
    )
    cfg = Config(
        broker="kis",
        dry_run=False,
        max_order_value=None,
        max_position_pct=0.0,
        cash_fee_buffer_pct=0.002,
        order_type="limit",
        buy_limit_offset_pct=-0.002,
        ai_advisor_enabled=False,
    )
    trader = DayTrader(
        config=cfg,
        broker=broker,
        data_provider=_FakeData({"203650": 3795.0}),
        now_fn=lambda: datetime(2026, 12, 14, 9, 48, 45, tzinfo=KST),
    )

    rec = trader.buy_symbol("203650", price=3795.0, name="드림시큐리티", reason="RETRY_TEST", slots=1)
    assert rec.status == OrderStatus.PENDING
    assert attempts == [112, 108]
    assert rec.quantity == 108


def test_multi_slot_split_buy_allocates_equal_total_and_preserves_2nd_tranche_cash(tmp_path):
    """With 2 slots and 50/50 split, each stock must get 25% on 1st buy and leave 50% for both 2nd buys."""
    clock = [datetime(2026, 12, 14, 9, 25, 0, tzinfo=KST)]
    data = _FakeData({"100001": 10_000.0, "200002": 10_000.0})
    broker = PaperBroker(initial_cash=1_000_000.0, price_source=data.get_price)
    cfg = Config(
        broker="paper",
        dry_run=False,
        max_buy_count=2,
        max_positions=5,
        max_order_value=None,
        max_position_pct=0.0,
        cash_fee_buffer_pct=0.0,
        order_type="market",
        split_buy_enabled=True,
        split_first_ratio=0.50,
        entry_filter_enabled=False,
        ai_advisor_enabled=False,
        scan_store_path=str(tmp_path / "scans.json"),
    )
    trader = DayTrader(config=cfg, broker=broker, data_provider=data, now_fn=lambda: clock[0])

    cands = [
        ScreenedStock("100001", "종목A", "KOSDAQ", 10_000.0, 4.0, 500_000, score=0.9),
        ScreenedStock("200002", "종목B", "KOSDAQ", 10_000.0, 3.8, 400_000, score=0.85),
    ]
    recs = trader.execute_morning_buys(candidates=cands)
    assert len(recs) == 2
    # Each stock gets 500,000 total -> 250,000 (25 shares) on 1st buy, NOT 25 + 50!
    assert recs[0].quantity == 25
    assert recs[1].quantity == 25
    assert broker.get_account().cash == 500_000.0
    assert trader._split_addon_plans["100001"]["remaining_budget"] == 250_000.0
    assert trader._split_addon_plans["200002"]["remaining_budget"] == 250_000.0

    # Verify _split_addon_plans survives restart via daystate persistence
    trader2 = DayTrader(config=cfg, broker=broker, data_provider=data, now_fn=lambda: clock[0])
    assert "100001" in trader2._split_addon_plans
    assert "200002" in trader2._split_addon_plans
    assert trader2._split_addon_plans["100001"]["remaining_budget"] == 250_000.0


def test_liquidity_sector_rank_and_zero_volume_pre_filters_block_illiquid_laggards():
    """Low trading value, #9+ sector laggards, and 0-vol 1m bars must be blocked before AI calls."""
    from stockbot.technical import analyze_intraday_entry_quality

    base_t = datetime(2026, 12, 14, 12, 0, 0, tzinfo=KST)
    # 1) Zero-volume lunch-hour bar check
    dead_bars = [
        Bar("220180", base_t + timedelta(minutes=i), 10_000, 10_050, 9_980, 10_020, 0 if i < 7 else 50)
        for i in range(11)
    ]
    res_dead = analyze_intraday_entry_quality(
        dead_bars, current_price=10_020.0, day_open=9_800.0, day_high=10_100.0, max_zero_vol_ratio=0.50
    )
    assert res_dead.passed is False
    assert any("거래절벽" in r for r in res_dead.reject_reasons)

    live_bars = [
        Bar("015760", base_t + timedelta(minutes=i), 10_000, 10_050, 9_980, 10_020, 5_000)
        for i in range(11)
    ]
    res_live = analyze_intraday_entry_quality(
        live_bars, current_price=10_020.0, day_open=9_800.0, day_high=10_100.0, max_zero_vol_ratio=0.50
    )
    assert res_live.passed is True

    # 2) Pre-AI sector_max_rank & min_trading_value filter in execute_continuous_entry
    ai_called: List[str] = []

    class _SpyAI:
        enabled = True
        backend = "spy"
        model = "spy"
        min_confidence = 0.60

        def evaluate_entry(self, **kwargs):
            from stockbot.ai_advisor import AIDecision
            ai_called.append(kwargs["symbol"])
            return AIDecision("entry", kwargs["symbol"], "SKIP", 0.8, "spy", used_ai=True)

    data = _FakeData({"220180": 5_000.0, "203650": 3_730.0, "015760": 28_250.0})
    broker = PaperBroker(initial_cash=800_000.0, price_source=data.get_price)
    cfg = Config(
        broker="paper",
        dry_run=True,
        max_buy_count=1,
        max_position_pct=0.0,
        min_trading_value=3_000_000_000.0,
        sector_first_enabled=True,
        sector_max_rank=8,
        entry_filter_enabled=False,
        continuous_trading_enabled=True,
        ai_advisor_enabled=True,
    )
    trader = DayTrader(
        config=cfg,
        broker=broker,
        data_provider=data,
        ai_advisor=_SpyAI(),
        now_fn=lambda: datetime(2026, 12, 14, 12, 15, 0, tzinfo=KST),
    )
    picks = [
        # Illiquid 1.6억 stock (sector rank 2)
        ScreenedStock("220180", "잡주", "KOSDAQ", 5_000.0, 3.0, 32_000, trading_value=160_000_000.0, technical={"sector_name": "바이오", "sector_order": 1, "sector_rank": 2}),
        # Liquid but #13 laggard in sector
        ScreenedStock("203650", "후발주", "KOSDAQ", 3_730.0, 3.9, 4_000_000, trading_value=15_000_000_000.0, technical={"sector_name": "블록체인", "sector_order": 1, "sector_rank": 13}),
        # Liquid #1 sector leader -> ONLY this should reach AI
        ScreenedStock("015760", "한국전력", "KOSPI", 28_250.0, 6.5, 2_500_000, trading_value=70_000_000_000.0, technical={"sector_name": "전기유틸리티", "sector_order": 1, "sector_rank": 1}),
    ]
    trader.execute_continuous_entry(candidates=picks)
    assert ai_called == ["015760"]


def test_peak_price_persists_across_restart_and_prevents_false_time_stop(tmp_path):
    """Intraday peak price updated in monitor_positions must persist to daystate across restarts."""
    clock = [datetime(2026, 12, 14, 9, 35, 0, tzinfo=KST)]
    data = _FakeData({"203650": 3_730.0})
    broker = PaperBroker(initial_cash=840_000.0, price_source=data.get_price)
    cfg = Config(
        broker="paper",
        dry_run=False,
        max_buy_count=1,
        max_position_pct=0.0,
        scan_store_path=str(tmp_path / ".stockbot_scans.json"),
        time_stop_minutes=75,
        time_stop_min_peak_pct=0.015,
        time_stop_max_return_pct=0.010,
        ai_advisor_enabled=False,
    )
    trader1 = DayTrader(config=cfg, broker=broker, data_provider=data, now_fn=lambda: clock[0])
    trader1.buy_symbol("203650", price=3_730.0, name="드림시큐리티", quantity=112, reason="ENTRY")

    # 13 min later price hits 3,795 (+1.74% >= +1.5% peak threshold)
    clock[0] = datetime(2026, 12, 14, 9, 48, 0, tzinfo=KST)
    data.prices["203650"] = 3_795.0
    assert trader1.monitor_positions() == []

    # Process restarts at 11:27 (112 min later) when price pulled back to 3,670 (-1.61%)
    clock[0] = datetime(2026, 12, 14, 11, 27, 0, tzinfo=KST)
    data.prices["203650"] = 3_670.0
    trader2 = DayTrader(config=cfg, broker=broker, data_provider=data, now_fn=lambda: clock[0])
    assert trader2._position_peak_prices["203650"] == 3_795.0
    # Because peak (+1.74%) was persisted, TIME_STOP must NOT falsely fire on restart
    assert trader2.monitor_positions() == []


def test_kis_sell_records_actual_fill_price_and_egw00215_backoff():
    """KIS sell_symbol must use TTTC0081R actual fill price (not slippage floor) and >=1.25s EGW00215 backoff."""
    from stockbot.broker.kis import KISBroker

    slept: List[float] = []
    bal_calls = {"n": 0}

    def _fake_http(method, url, headers=None, body=None, timeout=15.0):
        if "/oauth2/tokenP" in url:
            return {"access_token": "tok", "expires_in": 86400}
        if "/inquire-balance" in url:
            bal_calls["n"] += 1
            if bal_calls["n"] == 1:
                return {"rt_cd": "1", "msg_cd": "EGW00215", "msg1": "원장에서 허용 가능한 초당 거래건수를 초과하였습니다."}
            return {
                "rt_cd": "0",
                "output1": [
                    {
                        "pdno": "203650",
                        "prdt_name": "드림시큐리티",
                        "hldg_qty": "112",
                        "pchs_avg_pric": "3730",
                        "prpr": "3670",
                    }
                ],
                "output2": [{"dnca_tot_amt": "841360", "prvs_rcdl_excc_amt": "425890", "tot_evlu_amt": "836930"}],
            }
        if "/inquire-price" in url:
            return {"rt_cd": "0", "output": {"stck_prpr": "3670", "stck_mxpr": "4645", "stck_llam": "2505"}}
        if "/order-cash" in url:
            assert (body or {}).get("ORD_UNPR") == "3645"
            return {"rt_cd": "0", "output": {"ODNO": "0015276000", "KRX_FWDG_ORD_ORGNO": "91252"}}
        if "/inquire-daily-ccld" in url:
            assert headers.get("tr_id") == "TTTC0081R"
            return {
                "rt_cd": "0",
                "output1": [
                    {"odno": "0015276000", "tot_ccld_qty": "112", "avg_prvs": "3670"}
                ],
            }
        raise AssertionError(url)

    broker = KISBroker(
        app_key="k",
        app_secret="s",
        account_no="12345678-01",
        is_mock=False,
        token_cache_path="",
        http_request_fn=_fake_http,
        sleep_fn=lambda s: slept.append(s),
    )
    assert broker._balance_cache_ttl >= 8.0

    cfg = Config(broker="kis", dry_run=False, order_type="limit", slippage_pct=0.008, ai_advisor_enabled=False)
    trader = DayTrader(
        config=cfg,
        broker=broker,
        data_provider=_FakeData({"203650": 3_670.0}),
        now_fn=lambda: datetime(2026, 12, 14, 11, 27, 30, tzinfo=KST),
    )
    trader.day_symbols["203650"] = "드림시큐리티"

    rec = trader.sell_symbol("203650", price=3_670.0, reason="TIME_STOP")
    assert rec.price == 3_670.0
    assert rec.pnl == -6_720.0  # (3670 - 3730) * 112, NOT -9,520 from 3,645 floor!
    assert any(s >= 1.2 for s in slept)  # EGW00215 waited >= 1.25s


def test_gap_exhaustion_filter_and_ai_prompt_context():
    from stockbot.ai_advisor import _SYSTEM_PROMPT
    from stockbot.technical import analyze_intraday_entry_quality

    # 1) KEPCO-style: large pre-market gap (+4.72%), sluggish intraday from open (+1.80%)
    kepco_bars = _bars_1m(
        "015760",
        [
            (28_000, 28_300, 27_950, 28_200, 30_000),
            (28_200, 28_500, 28_150, 28_250, 25_000),
            (28_250, 28_300, 28_180, 28_250, 15_000),
        ],
    )
    res_blocked = analyze_intraday_entry_quality(
        kepco_bars,
        current_price=28_250.0,
        day_open=27_750.0,
        day_high=28_500.0,
        prev_close=26_500.0,
        max_pullback_from_high_pct=2.5,
        min_pullback_from_high_pct=0.5,
        gap_exhaustion_min_gap_pct=4.0,
        gap_exhaustion_max_intraday_pct=2.0,
    )
    assert res_blocked.passed is False
    assert any("갭상승 소진" in r for r in res_blocked.reject_reasons)
    assert res_blocked.gap_pct is not None and round(res_blocked.gap_pct, 2) == 4.72
    assert (
        res_blocked.intraday_from_open_pct is not None
        and round(res_blocked.intraday_from_open_pct, 2) == 1.80
    )

    # 2) Low-gap breakout (+2.5% gap, +3.4% intraday) -> passes
    low_gap_bars = _bars_1m(
        "100001",
        [
            (10_400, 10_580, 10_380, 10_550, 40_000),
            (10_550, 10_700, 10_520, 10_620, 50_000),
            (10_620, 10_650, 10_560, 10_600, 30_000),
        ],
    )
    res_low_gap = analyze_intraday_entry_quality(
        low_gap_bars,
        current_price=10_600.0,
        day_open=10_250.0,
        day_high=10_700.0,
        prev_close=10_000.0,
        max_pullback_from_high_pct=2.5,
        min_pullback_from_high_pct=0.5,
        gap_exhaustion_min_gap_pct=4.0,
        gap_exhaustion_max_intraday_pct=2.0,
    )
    assert res_low_gap.passed is True

    # 3) True gap-and-go breakout (+4.5% gap AND +2.82% intraday) -> passes
    gap_go_bars = _bars_1m(
        "100002",
        [
            (10_550, 10_720, 10_520, 10_680, 50_000),
            (10_680, 10_850, 10_650, 10_760, 60_000),
            (10_760, 10_790, 10_700, 10_745, 35_000),
        ],
    )
    res_gap_go = analyze_intraday_entry_quality(
        gap_go_bars,
        current_price=10_745.0,
        day_open=10_450.0,
        day_high=10_850.0,
        prev_close=10_000.0,
        max_pullback_from_high_pct=2.5,
        min_pullback_from_high_pct=0.5,
        gap_exhaustion_min_gap_pct=4.0,
        gap_exhaustion_max_intraday_pct=2.0,
    )
    assert res_gap_go.passed is True

    # 4) System prompt & evaluate_entry prompt include gap / intraday / max_return_pct context
    assert "+12%" not in _SYSTEM_PROMPT
    assert "갭상승" in _SYSTEM_PROMPT

    captured: List[str] = []
    advisor = AIAdvisor(
        enabled=True,
        prompt_runner=lambda _s, p: (
            captured.append(p)
            or json.dumps({"action": "SKIP", "confidence": 0.9, "reason": "갭 소진"})
        ),
    )
    dec = advisor.evaluate_entry(
        symbol="015760",
        name="한국전력",
        current_price=28_250.0,
        change_pct=6.60,
        volume=1_386_488,
        bars=kepco_bars,
        day_open=27_750.0,
        day_high=28_500.0,
        day_low=27_600.0,
        prev_close=26_500.0,
        max_return_pct=7.0,
    )
    assert dec.action == "SKIP"
    assert len(captured) == 1
    assert captured[0].startswith("[신규 1차 분할매수 진입 판단]")
    assert "장전 갭 +4.72%" in captured[0]
    assert "시가 대비 +1.80%" in captured[0]
    assert "설정 상한 +7.0%" in captured[0]


def test_buy_symbol_reuses_fresh_prefetched_quote_and_avoids_duplicate_call():
    data = _FakeData({"100001": 10_000.0})
    broker = PaperBroker(initial_cash=500_000.0, price_source=data.get_price)
    quote_calls = {"n": 0}

    def _counting_get_quote(symbol: str):
        quote_calls["n"] += 1
        return {
            "symbol": symbol,
            "price": 10_000.0,
            "open": 9_700.0,
            "high": 10_100.0,
            "low": 9_650.0,
            "prev_close": 9_500.0,
        }

    broker.get_quote = _counting_get_quote  # type: ignore[attr-defined]
    trader = DayTrader(
        config=Config(broker="paper", dry_run=False, max_position_pct=0.0, ai_advisor_enabled=False),
        broker=broker,
        data_provider=data,
    )

    # Fresh prefetched quote skips broker.get_quote
    r1 = trader.buy_symbol(
        "100001",
        price=10_000.0,
        quantity=5,
        prefetched_quote={"price": 10_000.0, "upper_limit": 13_000.0, "lower_limit": 7_000.0},
    )
    assert r1.status == OrderStatus.FILLED
    assert quote_calls["n"] == 0

    # Without prefetched_quote, broker.get_quote is called once
    r2 = trader.buy_symbol("100001", price=10_000.0, quantity=5, prefetched_quote=None)
    assert r2.status == OrderStatus.FILLED
    assert quote_calls["n"] == 1


def test_ai_exit_override_holds_above_5pct_and_below_minus5pct_with_cooldown(tmp_path, monkeypatch):
    clock = [datetime(2026, 12, 14, 10, 0, 0, tzinfo=KST)]
    data = _FakeData({"111111": 10_000.0, "222222": 10_000.0, "333333": 10_000.0})
    strong_bars = _bars_1m(
        "111111",
        [
            (10_200, 10_450, 10_180, 10_420, 50_000),
            (10_420, 10_650, 10_400, 10_620, 70_000),
            (10_620, 10_750, 10_580, 10_700, 80_000),
        ],
    )
    breakdown_bars = _bars_1m(
        "222222",
        [
            (10_000, 10_050, 9_950, 10_000, 50_000),
            (10_000, 10_020, 9_850, 9_880, 60_000),
            (9_880, 9_900, 9_750, 9_780, 70_000),
            (9_780, 9_800, 9_620, 9_650, 200_000),
        ],
    )
    data.minute_bars["111111"] = strong_bars
    data.minute_bars["222222"] = breakdown_bars
    data.minute_bars["333333"] = breakdown_bars

    broker = PaperBroker(initial_cash=2_000_000.0, price_source=data.get_price)
    ai_state = {
        "profit_action": "HOLD",
        "loss_action": "HOLD",
        "calls": [],
    }

    def _mock_ai(_sys: str, prompt: str) -> str:
        ai_state["calls"].append(prompt.splitlines()[0])
        if "[수익 구간 동적 익절(탈출 시점) 판단]" in prompt:
            act = ai_state["profit_action"]
            return json.dumps(
                {"action": act, "confidence": 0.85, "reason": f"수익판단 {act}"}
            )
        if "손절" in prompt:
            act = ai_state["loss_action"]
            return json.dumps(
                {"action": act, "confidence": 0.85, "reason": f"손절판단 {act}"}
            )
        return json.dumps({"action": "HOLD", "confidence": 0.7, "reason": "관망"})

    advisor = AIAdvisor(enabled=True, prompt_runner=_mock_ai, now_fn=lambda: clock[0])
    cfg = Config(
        broker="paper",
        dry_run=False,
        max_position_pct=0.0,
        take_profit_pct=0.05,
        stop_loss_pct=0.03,
        hard_stop_loss_pct=0.05,
        stop_loss_analysis_enabled=True,
        stop_loss_min_signals=2,
        dynamic_tp_enabled=True,
        dynamic_tp_activate_pct=0.03,
        trailing_stop_pct=0.015,
        ai_advisor_enabled=True,
        ai_min_confidence=0.60,
        ai_eval_cooldown_seconds=45,
        ai_exit_override_enabled=True,
        emergency_stop_loss_pct=0.10,
    )
    trader = DayTrader(
        config=cfg,
        broker=broker,
        data_provider=data,
        screener=_StubScreener([]),
        ai_advisor=advisor,
        now_fn=lambda: clock[0],
    )

    # --- A) Profit override: > +5% AND trailing pullback hold on HOLD, exit on SELL ---
    b1 = trader.buy_symbol("111111", price=10_000.0, name="강세주", quantity=10)
    assert b1.status == OrderStatus.FILLED

    clock[0] = datetime(2026, 12, 14, 10, 1, 0, tzinfo=KST)
    data.prices["111111"] = 10_600.0  # +6.0% (above +5% legacy TP)
    assert trader.monitor_positions() == []
    assert "111111" in broker.get_positions()

    # Rallies to 10,800 (+8%), then drops -1.67% to 10,620 (trailing triggered) -> AI HOLD overrides
    clock[0] = datetime(2026, 12, 14, 10, 2, 0, tzinfo=KST)
    data.prices["111111"] = 10_800.0
    trader.monitor_positions()

    clock[0] = datetime(2026, 12, 14, 10, 2, 10, tzinfo=KST)
    data.prices["111111"] = 10_620.0
    assert trader.monitor_positions() == []
    assert "111111" in broker.get_positions()

    # Past 45s cooldown -> AI says SELL -> AI_TAKE_PROFIT executes
    clock[0] = datetime(2026, 12, 14, 10, 3, 10, tzinfo=KST)
    ai_state["profit_action"] = "SELL"
    exits_p = trader.monitor_positions()
    assert len(exits_p) == 1
    assert "AI_TAKE_PROFIT" in exits_p[0].reason
    assert "111111" not in broker.get_positions()

    # --- B) Loss override: -3.5% hold (even within cooldown), -5.5% hold, -7.0% re-eval, SELL ---
    clock[0] = datetime(2026, 12, 14, 10, 10, 0, tzinfo=KST)
    b2 = trader.buy_symbol("222222", price=10_000.0, name="반등대기", quantity=10)
    assert b2.status == OrderStatus.FILLED

    # Tick 1 at -3.5% (quantitative analysis.should_sell=True) -> AI HOLD overrides
    clock[0] = datetime(2026, 12, 14, 10, 11, 0, tzinfo=KST)
    data.prices["222222"] = 9_650.0
    assert trader.monitor_positions() == []
    assert "222222" in broker.get_positions()
    calls_before_cd = len(ai_state["calls"])

    # Tick 2 (5s later, within 45s cooldown) -> stays HOLD without reverting to quant sell
    clock[0] = datetime(2026, 12, 14, 10, 11, 5, tzinfo=KST)
    assert trader.monitor_positions() == []
    assert "222222" in broker.get_positions()
    assert len(ai_state["calls"]) == calls_before_cd

    # Tick 3 (10s later, crosses -5.5%) -> immediately re-evaluates & holds on AI HOLD
    clock[0] = datetime(2026, 12, 14, 10, 11, 15, tzinfo=KST)
    data.prices["222222"] = 9_450.0
    assert trader.monitor_positions() == []
    assert "222222" in broker.get_positions()
    assert len(ai_state["calls"]) == calls_before_cd + 1
    assert "-5.0% 이하 포함" in ai_state["calls"][-1]

    # Tick 4 (10s later, drops another -1.5%p to -7.0%) -> bypasses cooldown & AI SELL exits
    clock[0] = datetime(2026, 12, 14, 10, 11, 25, tzinfo=KST)
    data.prices["222222"] = 9_300.0
    ai_state["loss_action"] = "SELL"
    exits_l = trader.monitor_positions()
    assert len(exits_l) == 1
    assert "AI_STOP_LOSS" in exits_l[0].reason
    assert "222222" not in broker.get_positions()

    # --- C) Optional emergency stop-loss ceiling (-10%) overrides AI HOLD ---
    clock[0] = datetime(2026, 12, 14, 10, 20, 0, tzinfo=KST)
    ai_state["loss_action"] = "HOLD"
    b3 = trader.buy_symbol("333333", price=10_000.0, name="폭락주", quantity=10)
    assert b3.status == OrderStatus.FILLED

    clock[0] = datetime(2026, 12, 14, 10, 21, 0, tzinfo=KST)
    data.prices["333333"] = 8_950.0  # -10.5% <= -10% emergency floor
    exits_e = trader.monitor_positions()
    assert len(exits_e) == 1
    assert "EMERGENCY_STOP_LOSS" in exits_e[0].reason
    assert "333333" not in broker.get_positions()

    # --- D) Config.from_env parses new env vars ---
    env_file = tmp_path / ".env"
    env_file.write_text(
        "\n".join(
            [
                "ENTRY_GAP_EXHAUSTION_MIN_GAP_PCT=4.0",
                "ENTRY_GAP_EXHAUSTION_MAX_INTRADAY_PCT=2.0",
                "AI_EXIT_OVERRIDE_ENABLED=true",
                "EMERGENCY_STOP_LOSS_PCT=0.10",
            ]
        ),
        encoding="utf-8",
    )
    for k in (
        "ENTRY_GAP_EXHAUSTION_MIN_GAP_PCT",
        "ENTRY_GAP_EXHAUSTION_MAX_INTRADAY_PCT",
        "AI_EXIT_OVERRIDE_ENABLED",
        "EMERGENCY_STOP_LOSS_PCT",
    ):
        monkeypatch.delenv(k, raising=False)
    loaded = Config.from_env(str(env_file))
    assert loaded.entry_gap_exhaustion_min_gap_pct == 4.0
    assert loaded.entry_gap_exhaustion_max_intraday_pct == 2.0
    assert loaded.ai_exit_override_enabled is True
    assert loaded.emergency_stop_loss_pct == 0.10


def test_stale_high_window_blocks_old_intraday_high_and_allows_fresh_high(tmp_path, monkeypatch):
    """Stale-high filter rejects stocks whose intraday high was formed >N min ago without retest."""
    # Simulate 30 recent 1m bars hovering around 28,250~28,300 while day_high was 28,500 hours ago
    stale_bars = _bars_1m("015760", [(28_250, 28_300, 28_200, 28_250, 10_000)] * 30)
    res_stale = analyze_intraday_entry_quality(
        stale_bars,
        current_price=28_250.0,
        day_open=27_300.0,
        day_high=28_500.0,
        prev_close=26_500.0,
        max_pullback_from_high_pct=2.5,
        min_pullback_from_high_pct=0.5,
        stale_high_window_bars=30,
    )
    assert res_stale.passed is False
    assert any("고점 노후화" in r for r in res_stale.reject_reasons)

    # Fresh high: a bar inside the recent 30m window reached 28,500
    fresh_ohlcv = (
        [(28_200, 28_250, 28_150, 28_200, 10_000)] * 20
        + [(28_300, 28_500, 28_250, 28_400, 20_000)]
        + [(28_300, 28_350, 28_250, 28_300, 10_000)] * 9
    )
    fresh_bars = _bars_1m("015760", fresh_ohlcv)
    res_fresh = analyze_intraday_entry_quality(
        fresh_bars,
        current_price=28_300.0,
        day_open=27_300.0,
        day_high=28_500.0,
        prev_close=26_500.0,
        max_pullback_from_high_pct=2.5,
        min_pullback_from_high_pct=0.5,
        stale_high_window_bars=30,
    )
    assert res_fresh.passed is True

    # Config.from_env parses ENTRY_STALE_HIGH_WINDOW_MINUTES & AI_INTERVENTION_MODE
    env_file = tmp_path / ".env"
    env_file.write_text(
        "ENTRY_STALE_HIGH_WINDOW_MINUTES=30\nAI_INTERVENTION_MODE=entry_only\n",
        encoding="utf-8",
    )
    monkeypatch.delenv("ENTRY_STALE_HIGH_WINDOW_MINUTES", raising=False)
    monkeypatch.delenv("AI_INTERVENTION_MODE", raising=False)
    loaded = Config.from_env(str(env_file))
    assert loaded.entry_stale_high_window_minutes == 30
    assert loaded.ai_intervention_mode == "entry_only"


def test_ai_intervention_mode_entry_only_skips_exit_and_addon_ai_calls(tmp_path):
    """In entry_only mode, AI is never invoked for pullback/profit-exit/stop-loss (mechanical exits run immediately)."""
    clock = [datetime(2026, 12, 14, 10, 0, 0, tzinfo=KST)]
    flat_1m = _bars_1m("111111", [(10_000, 10_050, 9_950, 10_000, 10_000)] * 20)
    data = _FakeData(prices={"111111": 10_000.0})
    data.minute_bars["111111"] = flat_1m
    broker = PaperBroker(initial_cash=1_000_000.0, price_source=data.get_price)
    ai_calls: list[str] = []

    def _forbidden_llm(_sys: str, prompt: str) -> str:
        ai_calls.append(prompt[:40])
        return '{"action":"HOLD","confidence":0.95,"reason":"hold"}'

    advisor = AIAdvisor(enabled=True, backend="agy", prompt_runner=_forbidden_llm)
    cfg = Config(
        dry_run=False,
        order_type="market",
        take_profit_pct=0.05,
        dynamic_tp_enabled=True,
        dynamic_tp_activate_pct=0.03,
        trailing_stop_pct=0.015,
        stop_loss_pct=0.03,
        hard_stop_loss_pct=0.05,
        stop_loss_analysis_enabled=True,
        ai_advisor_enabled=True,
        ai_intervention_mode="entry_only",
        ai_exit_override_enabled=True,  # ignored in entry_only mode
        scan_store_path=str(tmp_path / "scans.json"),
    )
    trader = DayTrader(
        broker=broker,
        data_provider=data,
        config=cfg,
        ai_advisor=advisor,
        now_fn=lambda: clock[0],
    )
    assert trader._ai_for_pullback() is False
    assert trader._ai_for_profit_exit() is False
    assert trader._ai_for_soft_sl() is False

    # 1) Buy, rally to +5.5% (peak), then pull back -1.9% -> mechanical trailing TP exits without calling AI
    b1 = trader.buy_symbol("111111", price=10_000.0, name="익절테스트", quantity=10)
    assert b1.status == OrderStatus.FILLED
    data.prices["111111"] = 10_550.0
    assert trader.monitor_positions() == []
    assert ai_calls == []
    data.prices["111111"] = 10_350.0
    exits1 = trader.monitor_positions()
    assert len(exits1) == 1
    assert "TRAILING_TP" in exits1[0].reason
    assert ai_calls == []

    # 2) Buy and hit -5.5% -> mechanical hard SL exits immediately without calling AI
    data.prices["222222"] = 10_000.0
    data.minute_bars["222222"] = _bars_1m("222222", [(10_000, 10_050, 9_950, 10_000, 10_000)] * 20)
    b2 = trader.buy_symbol("222222", price=10_000.0, name="손절테스트", quantity=10)
    assert b2.status == OrderStatus.FILLED
    data.prices["222222"] = 9_450.0
    exits2 = trader.monitor_positions()
    assert len(exits2) == 1
    assert "STOP_LOSS" in exits2[0].reason
    assert ai_calls == []


def test_nxt_aftermarket_defer_and_1950_limit_liquidation_and_entry_and_sl_mode(tmp_path, monkeypatch):
    """At 15:18 KRX-only stocks liquidate immediately while NXT-tradable stocks carry to 19:50 NXT limit exit."""
    clock = [datetime(2026, 12, 14, 15, 10, 0, tzinfo=KST)]
    data = _FakeData(prices={"203650": 3_700.0, "015760": 28_300.0})
    data.minute_bars["203650"] = _bars_1m("203650", [(3_700, 3_720, 3_680, 3_700, 10_000)] * 20)
    data.minute_bars["015760"] = _bars_1m("015760", [(28_300, 28_400, 28_200, 28_300, 10_000)] * 20)

    class _NxtPaperBroker(PaperBroker):
        def __init__(self, **kwargs):
            super().__init__(**kwargs)
            self.placed_orders: list[Order] = []

        def is_nxt_tradable(self, symbol: str) -> bool:
            return symbol.strip().upper() == "015760"

        def place_order(self, order: Order) -> Order:
            self.placed_orders.append(order)
            return super().place_order(order)

    broker = _NxtPaperBroker(initial_cash=2_000_000.0, price_source=data.get_price)
    advisor = AIAdvisor(enabled=True, backend="agy", prompt_runner=lambda _s, _p: '{"action":"HOLD","confidence":0.8,"reason":"ok"}')
    cfg = Config(
        dry_run=False,
        order_type="limit",
        liquidation_time="15:18",
        nxt_aftermarket_enabled=True,
        nxt_liquidation_time="19:50",
        summary_time="15:35",
        ai_advisor_enabled=True,
        ai_intervention_mode="entry_and_sl",
        scan_store_path=str(tmp_path / "scans.json"),
    )
    trader = DayTrader(
        broker=broker,
        data_provider=data,
        config=cfg,
        ai_advisor=advisor,
        now_fn=lambda: clock[0],
    )
    # entry_and_sl: pullback/profit AI OFF, soft SL AI ON
    assert trader._ai_for_pullback() is False
    assert trader._ai_for_profit_exit() is False
    assert trader._ai_for_soft_sl() is True

    trader.buy_symbol("203650", price=3_700.0, name="드림시큐리티", quantity=10)
    trader.buy_symbol("015760", price=28_300.0, name="한국전력", quantity=5)
    assert set(broker.get_positions().keys()) == {"203650", "015760"}

    # At 15:18 -> KRX-only 203650 is liquidated; NXT-tradable 015760 is deferred
    clock[0] = datetime(2026, 12, 14, 15, 18, 0, tzinfo=KST)
    res_1518 = trader.tick()
    assert "liquidate:1" in res_1518["actions"]
    assert set(broker.get_positions().keys()) == {"015760"}

    # At 15:36 -> summary waits because 015760 is still carried in NXT
    clock[0] = datetime(2026, 12, 14, 15, 36, 0, tzinfo=KST)
    res_1536 = trader.tick()
    assert "daily_summary" not in res_1536["actions"]

    # At 19:50 -> 015760 liquidated via NXT LIMIT sell order, then daily summary sent
    clock[0] = datetime(2026, 12, 14, 19, 50, 0, tzinfo=KST)
    res_1950 = trader.tick()
    assert "nxt_liquidate:1" in res_1950["actions"]
    assert "daily_summary" in res_1950["actions"]
    assert broker.get_positions() == {}
    last_sell = [o for o in broker.placed_orders if o.symbol == "015760" and o.side == Side.SELL][-1]
    assert last_sell.order_type.value == "limit"
    assert getattr(last_sell, "_exchange_id", "") == "NXT"
    assert last_sell.limit_price is not None and last_sell.limit_price < 28_300.0

    # Config.from_env parses NXT settings & entry_and_sl
    env_file = tmp_path / ".env"
    env_file.write_text(
        "LIQUIDATION_TIME=15:18\nNXT_AFTERMARKET_ENABLED=true\nNXT_LIQUIDATION_TIME=19:50\nAI_INTERVENTION_MODE=entry_and_sl\n",
        encoding="utf-8",
    )
    for k in ("LIQUIDATION_TIME", "NXT_AFTERMARKET_ENABLED", "NXT_LIQUIDATION_TIME", "AI_INTERVENTION_MODE"):
        monkeypatch.delenv(k, raising=False)
    loaded = Config.from_env(str(env_file))
    assert loaded.liquidation_time == "15:18"
    assert loaded.nxt_aftermarket_enabled is True
    assert loaded.nxt_liquidation_time == "19:50"
    assert loaded.ai_intervention_mode == "entry_and_sl"


def test_overheated_sector_20d_return_excluded_from_candidates(tmp_path, monkeypatch):
    """Sectors with 20-day avg cumulative return >= sector_max_20d_return_pct are excluded from scan candidates."""
    from stockbot.sector import SectorGroup

    clock = [datetime(2026, 12, 14, 10, 0, 0, tzinfo=KST)]
    base = datetime(2026, 12, 14, 9, 0, tzinfo=KST)

    class _FakeDailyCache:
        def __init__(self, bars_by_sym):
            self._bars = bars_by_sym

        def get_bars(self, symbol: str, max_age_days: int = 5):
            return self._bars.get(symbol)

        def is_watchlisted(self, symbol: str) -> bool:
            return False

        def watchlist_symbols(self):
            return set()

    # Overheated security stock: 20d ago = 10,000 -> today = 18,000 (+80%)
    hot_bars = [Bar("290270", base - timedelta(days=20 - i), 10_000, 10_100, 9_900, 10_000 + i * 400, 100_000) for i in range(21)]
    # Fresh blockchain stock: 20d ago = 10,000 -> today = 11,500 (+15%)
    ok_bars = [Bar("111111", base - timedelta(days=20 - i), 10_000, 10_100, 9_900, 10_000 + i * 75, 100_000) for i in range(21)]
    dcache = _FakeDailyCache({"290270": hot_bars, "111111": ok_bars})

    hot_sec = SectorGroup(kind="theme", group_id="1", name="보안주(정보)", change_pct=9.2, rise_count=48, total_count=53, order=1)
    ok_sec = SectorGroup(kind="theme", group_id="2", name="블록체인", change_pct=7.1, rise_count=21, total_count=23, order=2)
    hot_stock = ScreenedStock(
        symbol="290270", name="휴네시온", market="KOSDAQ", price=18_000.0, change_pct=5.0, volume=500_000, trading_value=9_000_000_000,
        technical={"sector_name": "보안주(정보)", "sector_order": 1, "sector_rank": 1},
    )
    ok_stock = ScreenedStock(
        symbol="111111", name="블록주", market="KOSDAQ", price=11_500.0, change_pct=4.5, volume=500_000, trading_value=6_000_000_000,
        technical={"sector_name": "블록체인", "sector_order": 2, "sector_rank": 1},
    )

    class _FakeSectorScanner:
        def scan(self, label: str = "sector", force_refresh: bool = False):
            return ([hot_sec, ok_sec], [hot_stock, ok_stock])

    data = _FakeData(prices={"290270": 18_000.0, "111111": 11_500.0})
    broker = PaperBroker(initial_cash=1_000_000.0, price_source=data.get_price)
    cfg = Config(
        dry_run=False,
        enable_technical_analysis=False,
        sector_first_enabled=True,
        sector_strict_only=False,
        sector_max_20d_return_pct=60.0,
        min_volume=100_000,
        min_return_pct=2.0,
        scan_store_path=str(tmp_path / "scans.json"),
    )
    # Even if general screener returns 290270, it must stay excluded because its sector is overheated
    trader = DayTrader(
        broker=broker,
        data_provider=data,
        screener=_StubScreener([hot_stock, ok_stock]),
        daily_cache=dcache,
        sector_scanner=_FakeSectorScanner(),
        config=cfg,
        now_fn=lambda: clock[0],
    )
    snap = trader.run_scan(label="intraday")
    syms = [s.symbol for s in snap.stocks]
    assert "290270" not in syms
    assert "111111" in syms
    assert [g["name"] for g in trader._last_leading_sectors] == ["블록체인"]

    env_file = tmp_path / ".env"
    env_file.write_text("SECTOR_MAX_20D_RETURN_PCT=60.0\n", encoding="utf-8")
    monkeypatch.delenv("SECTOR_MAX_20D_RETURN_PCT", raising=False)
    assert Config.from_env(str(env_file)).sector_max_20d_return_pct == 60.0


def test_post_ai_entry_slippage_guard_blocks_chase_and_reuses_quote(tmp_path, monkeypatch):
    import stockbot.daytrader as dt_mod

    clock = [datetime(2026, 12, 15, 9, 28, 0, tzinfo=KST)]
    mono = [100.0]
    monkeypatch.setattr(dt_mod.time, "monotonic", lambda: mono[0])

    data = _FakeData({"328130": 17_680.0, "234340": 23_850.0})
    data.minute_bars["328130"] = _bars_1m(
        "328130",
        [
            (17_300, 17_600, 17_280, 17_550, 40_000),
            (17_550, 17_890, 17_500, 17_650, 50_000),
            (17_650, 17_720, 17_600, 17_680, 25_000),
        ],
    )
    data.minute_bars["234340"] = _bars_1m(
        "234340",
        [
            (23_500, 23_800, 23_450, 23_750, 40_000),
            (23_750, 24_300, 23_700, 23_830, 50_000),
            (23_830, 23_920, 23_790, 23_850, 25_000),
        ],
    )

    quote_calls = {"n": 0}
    quote_meta = {
        "328130": {"open": 17_010.0, "high": 17_890.0, "low": 16_100.0, "prev_close": 16_720.0},
        "234340": {"open": 22_600.0, "high": 24_300.0, "low": 22_250.0, "prev_close": 22_550.0},
    }

    broker = PaperBroker(initial_cash=500_000.0, price_source=data.get_price)

    def _counting_get_quote(symbol: str):
        quote_calls["n"] += 1
        meta = quote_meta[symbol]
        return {
            "symbol": symbol,
            "price": data.prices[symbol],
            "open": meta["open"],
            "high": meta["high"],
            "low": meta["low"],
            "prev_close": meta["prev_close"],
            "upper_limit": 30_000.0,
            "lower_limit": 10_000.0,
        }

    broker.get_quote = _counting_get_quote  # type: ignore[attr-defined]

    def _mock_ai(_sys: str, prompt: str) -> str:
        # Simulate 4s AI latency during which live prices move
        mono[0] += 4.0
        if "328130" in prompt:
            data.prices["328130"] = 17_860.0  # +1.02% spike -> >= 0.7% guard triggers
        elif "234340" in prompt:
            data.prices["234340"] = 23_900.0  # +0.21% move -> < 0.7% allowed
        return json.dumps({"action": "BUY", "confidence": 0.85, "reason": "눌림목 반등"})

    advisor = AIAdvisor(enabled=True, prompt_runner=_mock_ai, now_fn=lambda: clock[0])
    screener = _StubScreener(
        [
            ScreenedStock(
                "328130",
                "루닛",
                "KOSDAQ",
                17_680.0,
                5.74,
                636_110,
                trading_value=11_112_000_000.0,
                score=1.0,
            )
        ]
    )
    cfg = Config(
        broker="paper",
        dry_run=False,
        max_position_pct=0.0,
        max_buy_count=1,
        split_buy_enabled=True,
        split_first_ratio=0.50,
        split_addon_delay_seconds=180,
        entry_filter_enabled=True,
        entry_max_pullback_from_high_pct=2.5,
        entry_min_pullback_from_high_pct=0.5,
        continuous_trading_enabled=True,
        continuous_start_time="09:25",
        continuous_end_time="14:40",
        ai_advisor_enabled=True,
        ai_min_confidence=0.60,
        ai_entry_max_slippage_pct=0.7,
    )
    trader = DayTrader(
        config=cfg,
        broker=broker,
        data_provider=data,
        screener=screener,
        ai_advisor=advisor,
        now_fn=lambda: clock[0],
    )

    # 1) Lunit-style chase: AI approved 17,680, price jumped +1.02% to 17,860 -> cancelled
    recs1 = trader.execute_continuous_entry()
    assert recs1 == []
    assert "328130" not in broker.get_positions()
    assert trader._daily_entry_count_by_date.get("2026-12-15", 0) == 0
    assert "328130" in trader._ai_entry_cooldown_until
    assert "추격 취소" in trader._last_event
    assert quote_calls["n"] == 2  # pre-AI + post-AI check

    # 2) Hecto-style small move: AI approved 23,850, live is 23,900 (+0.21%) -> executes & reuses quote
    quote_calls["n"] = 0
    screener.stocks = [
        ScreenedStock(
            "234340",
            "헥토파이낸셜",
            "KOSDAQ",
            23_850.0,
            5.76,
            749_581,
            trading_value=17_465_000_000.0,
            score=1.1,
        )
    ]
    clock[0] = datetime(2026, 12, 15, 13, 57, 0, tzinfo=KST)
    recs2 = trader.execute_continuous_entry()
    assert len(recs2) == 1
    assert recs2[0].status == OrderStatus.FILLED
    assert "234340" in broker.get_positions()
    assert quote_calls["n"] == 2  # pre-AI + post-AI check ONLY (buy_symbol reused order_q)

    # 3) Config.from_env parses AI_ENTRY_MAX_SLIPPAGE_PCT and SPLIT_ADDON_DELAY_SECONDS
    env_file = tmp_path / ".env"
    env_file.write_text(
        "AI_ENTRY_MAX_SLIPPAGE_PCT=0.7\nSPLIT_ADDON_DELAY_SECONDS=180\n",
        encoding="utf-8",
    )
    for k in ("AI_ENTRY_MAX_SLIPPAGE_PCT", "SPLIT_ADDON_DELAY_SECONDS"):
        monkeypatch.delenv(k, raising=False)
    loaded = Config.from_env(str(env_file))
    assert loaded.ai_entry_max_slippage_pct == 0.7
    assert loaded.split_addon_delay_seconds == 180


def test_no_stoploss_symbol_blocks_sl_timestop_eod_persists_and_allows_tp(tmp_path):
    clock = [datetime(2026, 12, 16, 9, 40, 0, tzinfo=KST)]
    data = _FakeData({"272450": 9_525.0})
    data.minute_bars["272450"] = _bars_1m(
        "272450",
        [
            (9_550, 9_580, 9_480, 9_500, 40_000),
            (9_500, 9_510, 9_380, 9_400, 60_000),
            (9_400, 9_410, 9_150, 9_190, 150_000),
        ],
    )
    broker = PaperBroker(initial_cash=1_000_000.0, price_source=data.get_price)
    scan_store_file = tmp_path / "scans.json"
    cfg = Config(
        broker="paper",
        dry_run=False,
        max_position_pct=0.0,
        take_profit_pct=0.05,
        stop_loss_pct=0.03,
        hard_stop_loss_pct=0.05,
        emergency_stop_loss_pct=0.10,
        stop_loss_analysis_enabled=True,
        stop_loss_min_signals=2,
        time_stop_minutes=75,
        dynamic_tp_enabled=False,
        ai_advisor_enabled=False,
        scan_store_path=str(scan_store_file),
    )
    trader = DayTrader(
        config=cfg,
        broker=broker,
        data_provider=data,
        screener=_StubScreener([]),
        now_fn=lambda: clock[0],
    )
    rec = trader.buy_symbol("272450", price=9_525.0, name="진에어", quantity=10)
    assert rec.status == OrderStatus.FILLED

    res = trader.set_no_stoploss("272450", True)
    assert res["no_stoploss_symbols"] == ["272450"]
    assert trader.status_dict()["today"]["no_stoploss_symbols"] == ["272450"]

    # Soft SL (-3.5%), Hard SL (-6.0%), Emergency SL (-11.0%), and 90-min TIME_STOP must NOT sell
    for drop_px, mins in ((9_190.0, 10), (8_950.0, 20), (8_470.0, 90)):
        clock[0] = datetime(2026, 12, 16, 9, 40, 0, tzinfo=KST) + timedelta(minutes=mins)
        data.prices["272450"] = drop_px
        assert trader.monitor_positions() == []
        assert "272450" in broker.get_positions()

    # EOD & NXT liquidation must skip 272450 while keeping daytrade slot occupied
    assert trader.liquidate_day_positions() == []
    assert trader.liquidate_nxt_positions() == []
    assert "272450" in broker.get_positions()
    assert "272450" in trader.day_symbols

    # Persistence across restart restores no_stoploss_symbols
    trader2 = DayTrader(
        config=cfg,
        broker=broker,
        data_provider=data,
        screener=_StubScreener([]),
        now_fn=lambda: clock[0],
    )
    assert trader2.status_dict()["today"]["no_stoploss_symbols"] == ["272450"]
    assert trader2.monitor_positions() == []
    assert "272450" in broker.get_positions()

    # Rally to +5.5% STILL allows take-profit and cleans up no_stoploss_symbols
    clock[0] = datetime(2026, 12, 16, 13, 0, 0, tzinfo=KST)
    data.prices["272450"] = 10_050.0
    tp_recs = trader2.monitor_positions()
    assert len(tp_recs) == 1
    assert "TAKE_PROFIT" in tp_recs[0].reason
    assert "272450" not in broker.get_positions()
    assert trader2.status_dict()["today"]["no_stoploss_symbols"] == []


def test_next_day_carryover_protects_today_and_hands_off_to_ai_tomorrow(tmp_path):
    clock = [datetime(2026, 12, 16, 17, 36, 0, tzinfo=KST)]
    data = _FakeData({"272450": 9_525.0})
    data.minute_bars["272450"] = _bars_1m(
        "272450",
        [
            (9_550, 9_580, 9_450, 9_470, 40_000),
            (9_470, 9_490, 9_150, 9_200, 60_000),
            (9_200, 9_220, 8_980, 9_000, 120_000),
        ],
    )
    broker = PaperBroker(initial_cash=1_000_000.0, price_source=data.get_price)
    ai_state = {"action": "HOLD", "prompts": []}

    def _mock_ai(_sys: str, prompt: str) -> str:
        ai_state["prompts"].append(prompt)
        return json.dumps(
            {
                "action": ai_state["action"],
                "confidence": 0.85,
                "reason": f"이월 장중 판단 {ai_state['action']}",
            }
        )

    advisor = AIAdvisor(enabled=True, prompt_runner=_mock_ai, now_fn=lambda: clock[0])
    scan_store_a = tmp_path / "a_scans.json"
    cfg_a = Config(
        broker="paper",
        dry_run=False,
        max_position_pct=0.0,
        max_buy_count=1,
        take_profit_pct=0.05,
        stop_loss_pct=0.03,
        hard_stop_loss_pct=0.05,
        stop_loss_analysis_enabled=True,
        stop_loss_min_signals=2,
        continuous_trading_enabled=True,
        continuous_start_time="09:25",
        continuous_end_time="14:40",
        liquidation_time="15:18",
        nxt_aftermarket_enabled=True,
        nxt_liquidation_time="19:50",
        ai_advisor_enabled=True,
        ai_intervention_mode="entry_and_sl",
        ai_exit_override_enabled=False,
        ai_eval_cooldown_seconds=45,
        scan_store_path=str(scan_store_a),
    )
    trader = DayTrader(
        config=cfg_a,
        broker=broker,
        data_provider=data,
        screener=_StubScreener([]),
        ai_advisor=advisor,
        now_fn=lambda: clock[0],
    )
    rec = trader.buy_symbol("272450", price=9_525.0, name="진에어", quantity=10)
    assert rec.status == OrderStatus.FILLED

    # 1) Day 1 (2026-12-16): drop to -5.5% and schedule next-day carryover
    data.prices["272450"] = 9_000.0
    res = trader.schedule_next_day_carryover("272450")
    assert res["active_date"] == "2026-12-17"
    assert "272450" in res["no_stoploss_symbols"]
    assert trader.monitor_positions() == []
    assert trader.liquidate_day_positions() == []
    assert trader.liquidate_nxt_positions() == []
    assert "272450" in broker.get_positions()

    # Save a snapshot of Day 1 daystate for Path B (overnight restart)
    daystate_a = scan_store_a.parent / ".stockbot_daystate.json"
    saved_day1_json = daystate_a.read_text(encoding="utf-8")

    # 2) Path A (continuous run past midnight into 2026-12-17 09:26)
    clock[0] = datetime(2026, 12, 17, 9, 26, 0, tzinfo=KST)
    r_next = trader.tick()
    assert "monitor_exit" not in ",".join(r_next["actions"])
    st_next = trader.status_dict()["today"]
    assert st_next["day_symbols"] == [{"symbol": "272450", "name": "진에어"}]
    assert st_next["no_stoploss_symbols"] == []
    assert st_next["carryover_active_symbols"] == ["272450"]
    assert st_next["long_term_symbols"] == []
    assert len(ai_state["prompts"]) == 1
    assert "전일 이월" in ai_state["prompts"][0]
    assert "272450" in broker.get_positions()  # AI HOLD protected against blind -5% SL

    # Past 45s cooldown -> AI says SELL -> AI_STOP_LOSS sells cleanly & clears carryover state
    clock[0] = datetime(2026, 12, 17, 9, 27, 0, tzinfo=KST)
    ai_state["action"] = "SELL"
    exits = trader.monitor_positions()
    assert len(exits) == 1
    assert "AI_STOP_LOSS" in exits[0].reason
    assert "272450" not in broker.get_positions()
    assert trader.status_dict()["today"]["carryover_active_symbols"] == []

    # 3) Path B (fresh restart on next morning 2026-12-17 08:30)
    b_dir = tmp_path / "restart_b"
    b_dir.mkdir()
    scan_store_b = b_dir / "scans.json"
    (b_dir / ".stockbot_daystate.json").write_text(saved_day1_json, encoding="utf-8")
    broker_b = PaperBroker(initial_cash=1_000_000.0, price_source=data.get_price)
    broker_b.place_order(Order(symbol="272450", side=Side.BUY, quantity=10, limit_price=9_525.0))
    clock_b = [datetime(2026, 12, 17, 8, 30, 0, tzinfo=KST)]
    cfg_b = Config(
        broker="paper",
        dry_run=False,
        max_position_pct=0.0,
        scan_store_path=str(scan_store_b),
        ai_advisor_enabled=True,
        ai_intervention_mode="entry_and_sl",
    )
    trader_b = DayTrader(
        config=cfg_b,
        broker=broker_b,
        data_provider=data,
        screener=_StubScreener([]),
        ai_advisor=AIAdvisor(enabled=True, prompt_runner=_mock_ai, now_fn=lambda: clock_b[0]),
        now_fn=lambda: clock_b[0],
    )
    trader_b.sync_long_term_holdings()
    st_b = trader_b.status_dict()["today"]
    assert st_b["day_symbols"] == [{"symbol": "272450", "name": "진에어"}]
    assert st_b["carryover_active_symbols"] == ["272450"]
    assert st_b["long_term_symbols"] == []
    assert st_b["no_stoploss_symbols"] == []
    assert st_b["carryover_plans"] == {}














