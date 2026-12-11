"""Unit tests for early-breakout scoring, hybrid AI advisor, dynamic trailing TP, and continuous trading."""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from typing import Dict, List

from stockbot.ai_advisor import AIAdvisor
from stockbot.broker.paper import PaperBroker
from stockbot.config import Config
from stockbot.daytrader import DayTrader
from stockbot.models import Bar, Order, ScreenedStock, Side
from stockbot.screener import MarketScreener, ScanSnapshot, score_candidates
from stockbot.technical import analyze_intraday_profit_exit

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





