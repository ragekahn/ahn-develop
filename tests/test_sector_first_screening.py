"""Unit and integration tests for top-down leading-sector screening."""
from __future__ import annotations

import json
from datetime import datetime, timedelta
from typing import Any, Dict, List
from zoneinfo import ZoneInfo

from stockbot.ai_advisor import AIAdvisor
from stockbot.broker.paper import PaperBroker
from stockbot.config import Config
from stockbot.data.base import DataProvider
from stockbot.daytrader import DayTrader
from stockbot.models import Bar, ScanSnapshot, ScreenedStock
from stockbot.screener import MarketScreener, enrich_with_technical_analysis
from stockbot.sector import SectorLeaderScanner

KST = ZoneInfo("Asia/Seoul")


def _daily_bars(symbol: str, base: float = 10_000.0, count: int = 35) -> List[Bar]:
    bars: List[Bar] = []
    start = datetime(2026, 10, 1, 9, 0, tzinfo=KST)
    price = base * 0.96
    for i in range(count):
        price += (base * 0.04) / max(1, count - 1)
        bars.append(
            Bar(
                symbol=symbol,
                timestamp=start + timedelta(days=i),
                open=price * 0.995,
                high=price * 1.01,
                low=price * 0.99,
                close=price,
                volume=150_000 + i * 2_000,
            )
        )
    return bars


def _minute_bars(symbol: str, ohlcv: List[tuple]) -> List[Bar]:
    t0 = datetime(2026, 12, 9, 9, 20, tzinfo=KST)
    return [
        Bar(
            symbol=symbol,
            timestamp=t0 + timedelta(minutes=i),
            open=float(o),
            high=float(h),
            low=float(l),
            close=float(c),
            volume=float(v),
        )
        for i, (o, h, l, c, v) in enumerate(ohlcv)
    ]


class _FakeData(DataProvider):
    def __init__(self, prices: Dict[str, float]) -> None:
        self.prices = dict(prices)
        self.minute_bars: Dict[str, List[Bar]] = {}

    def get_bars(self, symbol: str, interval: str = "1d", limit: int = 60) -> List[Bar]:
        if interval == "1m":
            return list(self.minute_bars.get(symbol, []))[-limit:]
        return _daily_bars(symbol, base=self.prices.get(symbol, 10_000.0), count=max(35, min(limit, 60)))

    def get_price(self, symbol: str) -> float:
        return self.prices[symbol]


class _StubScreener(MarketScreener):
    def __init__(self, stocks: List[ScreenedStock]) -> None:
        self.stocks = list(stocks)
        self.calls = 0

    def scan(self, top_n: int = 10, label: str = "manual", min_volume=None, min_return_pct=None) -> ScanSnapshot:
        self.calls += 1
        return ScanSnapshot(
            label=label,
            scanned_at=datetime(2026, 12, 9, 9, 25, tzinfo=KST),
            stocks=list(self.stocks)[:top_n],
            source="stub",
        )


def _mock_sector_http_factory(calls: List[str]):
    def _http_get_json(url: str) -> Any:
        calls.append(url)
        if "/stocks/industry?" in url:
            return {
                "groups": [
                    {
                        "no": 270,
                        "name": "자동차부품",
                        "totalCount": 100,
                        "changeRate": "5.20",
                        "riseCount": 75,
                        "fallCount": 20,
                        "steadyCount": 5,
                    },
                    {
                        "no": 999,
                        "name": "약세업종",
                        "totalCount": 50,
                        "changeRate": "0.80",
                        "riseCount": 20,
                        "fallCount": 25,
                        "steadyCount": 5,
                    },
                    {
                        "no": 998,
                        "name": "소수급등업종",
                        "totalCount": 20,
                        "changeRate": "3.10",
                        "riseCount": 5,  # rise_ratio = 25% < 55% -> filtered out!
                        "fallCount": 12,
                        "steadyCount": 3,
                    },
                ]
            }
        if "/stocks/theme?" in url:
            return {
                "groups": [
                    {
                        "no": 497,
                        "name": "자율주행차",
                        "totalCount": 10,
                        "changeRate": "4.10",
                        "riseCount": 8,
                        "fallCount": 2,
                        "steadyCount": 0,
                    }
                ]
            }
        if "/stocks/industry/270?" in url:
            return {
                "stocks": [
                    {
                        "itemCode": "111111",
                        "stockName": "대장자동차",
                        "closePriceRaw": "25000",
                        "fluctuationsRatio": "16.50",
                        "accumulatedTradingVolumeRaw": "1500000",
                        "accumulatedTradingValueRaw": "37500000000",
                        "compareToPreviousPrice": {"code": "2"},
                        "tradeStopType": {"code": "1"},
                        "stockExchangeType": {"name": "KOSPI"},
                    },
                    {
                        "itemCode": "222222",
                        "stockName": "후속부품주",
                        "closePriceRaw": "10000",
                        "fluctuationsRatio": "3.80",
                        "accumulatedTradingVolumeRaw": "600000",
                        "accumulatedTradingValueRaw": "6000000000",
                        "compareToPreviousPrice": {"code": "2"},
                        "tradeStopType": {"code": "1"},
                        "stockExchangeType": {"name": "KOSDAQ"},
                    },
                ]
            }
        if "/stocks/theme/497?" in url:
            return {
                "stocks": [
                    {
                        "itemCode": "222222",  # duplicate across industry(270) & theme(497)
                        "stockName": "후속부품주",
                        "closePriceRaw": "10000",
                        "fluctuationsRatio": "3.80",
                        "accumulatedTradingVolumeRaw": "600000",
                        "accumulatedTradingValueRaw": "6000000000",
                        "compareToPreviousPrice": {"code": "2"},
                        "tradeStopType": {"code": "1"},
                        "stockExchangeType": {"name": "KOSDAQ"},
                    },
                    {
                        "itemCode": "333333",
                        "stockName": "센서테마주",
                        "closePriceRaw": "15000",
                        "fluctuationsRatio": "2.90",
                        "accumulatedTradingVolumeRaw": "400000",
                        "accumulatedTradingValueRaw": "6000000000",
                        "compareToPreviousPrice": {"code": "2"},
                        "tradeStopType": {"code": "1"},
                        "stockExchangeType": {"name": "KOSDAQ"},
                    },
                ]
            }
        raise AssertionError(f"Unexpected URL: {url}")

    return _http_get_json


def test_sector_leader_scanner_filters_dedups_and_caches():
    clock = [datetime(2026, 12, 9, 9, 25, 0, tzinfo=KST)]
    calls: List[str] = []
    scanner = SectorLeaderScanner(
        top_k=5,
        min_change_pct=1.5,
        min_rise_ratio=0.55,
        cache_ttl_seconds=60.0,
        http_get_json=_mock_sector_http_factory(calls),
        now_fn=lambda: clock[0],
    )

    sectors, stocks = scanner.scan(label="intraday")
    # Weak & low-breadth industries filtered out -> only 자동차부품 & 자율주행차 remain
    assert [s.name for s in sectors] == ["자동차부품", "자율주행차"]
    assert sectors[0].leader_symbol == "111111"
    assert sectors[0].leader_name == "대장자동차"
    assert sectors[0].leader_change_pct == 16.5

    by_sym = {s.symbol: s for s in stocks}
    assert set(by_sym.keys()) == {"111111", "222222", "333333"}
    # Duplicate 222222 keeps the stronger sector (자동차부품) and preserves leader info
    meta_222 = by_sym["222222"].technical
    assert isinstance(meta_222, dict)
    assert meta_222["sector_name"] == "자동차부품"
    assert meta_222["sector_leader_name"] == "대장자동차"
    assert meta_222["sector_leader_change_pct"] == 16.5
    assert meta_222["sector_rank"] == 2

    # 60s TTL cache prevents redundant HTTP calls
    first_call_count = len(calls)
    clock[0] = datetime(2026, 12, 9, 9, 25, 30, tzinfo=KST)
    scanner.scan(label="intraday")
    assert len(calls) == first_call_count

    # After 61s cache expires and refreshes
    clock[0] = datetime(2026, 12, 9, 9, 26, 35, tzinfo=KST)
    scanner.scan(label="intraday")
    assert len(calls) > first_call_count


def test_enrich_preserves_sector_metadata_and_boosts_early_follower():
    data = _FakeData({"222222": 10_000.0, "999999": 10_000.0})
    follower = ScreenedStock(
        symbol="222222",
        name="후속부품주",
        market="KOSDAQ",
        price=10_000.0,
        change_pct=3.8,
        volume=600_000,
        score=0.60,
        technical={
            "sector_name": "자동차부품",
            "sector_kind": "industry",
            "sector_change_pct": 5.2,
            "sector_rise_ratio": 75.0,
            "sector_leader_symbol": "111111",
            "sector_leader_name": "대장자동차",
            "sector_leader_change_pct": 16.5,
            "sector_rank": 2,
        },
    )
    solo = ScreenedStock(
        symbol="999999",
        name="개별단독주",
        market="KOSDAQ",
        price=10_000.0,
        change_pct=3.8,
        volume=600_000,
        score=0.60,
    )

    ranked = enrich_with_technical_analysis(
        [solo, follower],
        data_provider=data,
        sector_bonus=0.25,
        today_date=datetime(2026, 12, 9, 9, 30, tzinfo=KST).date(),
    )
    assert ranked[0].symbol == "222222"
    assert ranked[0].score > ranked[1].score + 0.25
    assert isinstance(ranked[0].technical, dict)
    assert ranked[0].technical["sector_name"] == "자동차부품"
    assert ranked[0].technical["sector_leader_name"] == "대장자동차"
    assert any("🔥자동차부품" in s for s in ranked[0].tech_signals)
    assert "⚡주도섹터후속" in ranked[0].tech_signals


def test_daytrader_sector_first_strict_and_ai_prompt_integration():
    clock = [datetime(2026, 12, 9, 9, 25, 0, tzinfo=KST)]
    calls: List[str] = []
    sector_scanner = SectorLeaderScanner(
        top_k=5,
        min_change_pct=1.5,
        min_rise_ratio=0.55,
        http_get_json=_mock_sector_http_factory(calls),
        now_fn=lambda: clock[0],
    )
    data = _FakeData({"111111": 25_000.0, "222222": 10_000.0, "333333": 15_000.0, "888888": 10_000.0})
    # Healthy pullback bars for 222222
    data.minute_bars["222222"] = _minute_bars(
        "222222",
        [
            (9_800, 10_000, 9_780, 9_980, 80_000),
            (9_980, 10_120, 9_960, 10_100, 90_000),
            (10_100, 10_120, 9_970, 9_990, 25_000),
            (9_990, 10_020, 9_970, 10_000, 30_000),
        ],
    )
    data.minute_bars["333333"] = _minute_bars(
        "333333",
        [(14_800, 15_100, 14_780, 15_000, 50_000)] * 3,
    )
    broker = PaperBroker(initial_cash=500_000.0, price_source=data.get_price)
    # General screener only returns a non-sector solo stock (888888)
    general_screener = _StubScreener(
        [ScreenedStock("888888", "단독급등주", "KOSDAQ", 10_000.0, 4.5, 900_000, score=0.99)]
    )

    seen_prompts: List[str] = []

    def _ai_runner(_sys: str, prompt: str) -> str:
        seen_prompts.append(prompt)
        return json.dumps({"action": "BUY", "confidence": 0.85, "reason": "주도섹터 후속 눌림 반등"})

    advisor = AIAdvisor(enabled=True, prompt_runner=_ai_runner, now_fn=lambda: clock[0])
    cfg = Config(
        broker="paper",
        dry_run=False,
        max_order_value=None,
        max_position_pct=0.0,
        max_buy_count=1,
        max_return_pct=15.0,  # excludes overheated leader 111111 (+16.5%)
        sector_first_enabled=True,
        sector_strict_only=True,
        sector_top_k=5,
        sector_min_change_pct=1.5,
        sector_min_rise_ratio=0.55,
        sector_bonus=0.25,
        early_breakout_mode=True,
        early_breakout_min_pct=1.5,
        early_breakout_max_pct=5.0,
        continuous_trading_enabled=True,
        continuous_start_time="09:20",
        ai_advisor_enabled=True,
        ai_entry_fallback_buy=False,
        split_buy_enabled=True,
    )
    trader = DayTrader(
        config=cfg,
        broker=broker,
        data_provider=data,
        screener=general_screener,
        ai_advisor=advisor,
        sector_scanner=sector_scanner,
        now_fn=lambda: clock[0],
    )

    recs = trader.execute_continuous_entry()
    # Strict sector-first: NEVER called general screener, ignored solo 888888, skipped +16.5% leader, bought 222222!
    assert general_screener.calls == 0
    assert len(recs) == 1
    assert recs[0].symbol == "222222"
    assert "[섹터:자동차부품]" in recs[0].reason
    assert "888888" not in broker.get_positions()
    assert "222222" in broker.get_positions()

    # AI prompt received leading sector context + preserved required header
    assert len(seen_prompts) == 1
    assert seen_prompts[0].startswith("[신규 1차 분할매수 진입 판단]")
    assert "소속 주도 섹터: [주도 #1] 자동차부품" in seen_prompts[0]
    assert "대장주 대장자동차 +16.5%" in seen_prompts[0]

    # Dashboard status exposes leading sectors & sector rules
    st = trader.status_dict()
    assert st["rules"]["sector_first_enabled"] is True
    assert st["rules"]["sector_strict_only"] is True
    assert len(st["today"]["leading_sectors"]) == 2
    assert st["today"]["leading_sectors"][0]["name"] == "자동차부품"


def test_daytrader_sector_strict_skips_broad_down_day():
    clock = [datetime(2026, 12, 9, 10, 0, 0, tzinfo=KST)]
    empty_sector_scanner = SectorLeaderScanner(
        top_k=5,
        min_change_pct=1.5,
        min_rise_ratio=0.55,
        http_get_json=lambda _url: {"groups": []},
        now_fn=lambda: clock[0],
    )
    data = _FakeData({"888888": 10_000.0})
    broker = PaperBroker(initial_cash=500_000.0, price_source=data.get_price)
    general_screener = _StubScreener(
        [ScreenedStock("888888", "단독급등주", "KOSDAQ", 10_000.0, 4.5, 900_000, score=0.99)]
    )
    cfg = Config(
        broker="paper",
        dry_run=False,
        sector_first_enabled=True,
        sector_strict_only=True,
        continuous_trading_enabled=True,
        continuous_start_time="09:20",
        ai_advisor_enabled=False,
    )
    trader = DayTrader(
        config=cfg,
        broker=broker,
        data_provider=data,
        screener=general_screener,
        sector_scanner=empty_sector_scanner,
        now_fn=lambda: clock[0],
    )

    recs = trader.execute_continuous_entry()
    assert recs == []
    assert broker.get_positions() == {}
    assert general_screener.calls == 0


def test_daytrader_sector_option1_priority_bonus_and_solo_ai_context():
    """Option 1 (sector_strict_only=False): leading-sector stocks rank first with bonus,
    while non-sector solo spikes remain eligible with explicit '미해당 (개별 단독)' AI warning."""
    clock = [datetime(2026, 12, 9, 9, 25, 0, tzinfo=KST)]
    calls: List[str] = []
    sector_scanner = SectorLeaderScanner(
        top_k=5,
        min_change_pct=1.5,
        min_rise_ratio=0.55,
        http_get_json=_mock_sector_http_factory(calls),
        now_fn=lambda: clock[0],
    )
    data = _FakeData({"111111": 25_000.0, "222222": 10_000.0, "333333": 15_000.0, "888888": 10_000.0})
    data.minute_bars["222222"] = _minute_bars("222222", [(9_900, 10_050, 9_880, 10_000, 50_000)] * 3)
    data.minute_bars["333333"] = _minute_bars("333333", [(14_900, 15_050, 14_880, 15_000, 50_000)] * 3)
    data.minute_bars["888888"] = _minute_bars("888888", [(9_900, 10_050, 9_880, 10_000, 50_000)] * 3)
    broker = PaperBroker(initial_cash=500_000.0, price_source=data.get_price)
    general_screener = _StubScreener(
        [ScreenedStock("888888", "단독급등주", "KOSDAQ", 10_000.0, 4.5, 900_000, score=0.75)]
    )

    seen_prompts: List[str] = []

    def _ai_runner(_sys: str, prompt: str) -> str:
        seen_prompts.append(prompt)
        # Skip the first two sector stocks so AI also evaluates solo 888888
        if "888888" in prompt:
            return json.dumps({"action": "BUY", "confidence": 0.80, "reason": "단독이지만 눌림 지지 양호"})
        return json.dumps({"action": "SKIP", "confidence": 0.70, "reason": "관망"})

    advisor = AIAdvisor(enabled=True, prompt_runner=_ai_runner, now_fn=lambda: clock[0])
    cfg = Config(
        broker="paper",
        dry_run=False,
        max_order_value=None,
        max_position_pct=0.0,
        max_buy_count=1,
        max_return_pct=15.0,
        sector_first_enabled=True,
        sector_strict_only=False,  # Option 1
        sector_bonus=0.25,
        early_breakout_mode=True,
        early_breakout_min_pct=1.5,
        early_breakout_max_pct=5.0,
        continuous_trading_enabled=True,
        continuous_start_time="09:20",
        ai_advisor_enabled=True,
        ai_entry_fallback_buy=False,
    )
    trader = DayTrader(
        config=cfg,
        broker=broker,
        data_provider=data,
        screener=general_screener,
        ai_advisor=advisor,
        sector_scanner=sector_scanner,
        now_fn=lambda: clock[0],
    )

    recs = trader.execute_continuous_entry()
    # General screener WAS merged in Option 1
    assert general_screener.calls == 1
    # Leading-sector follower 222222 was evaluated BEFORE solo 888888 thanks to sector_bonus!
    assert len(seen_prompts) == 3
    assert "222222" in seen_prompts[0]
    assert "소속 주도 섹터: [주도 #1] 자동차부품" in seen_prompts[0]
    assert "333333" in seen_prompts[1]
    assert "소속 주도 섹터: [주도 #2] 자율주행차" in seen_prompts[1]
    # Solo stock 888888 was evaluated with explicit non-sector warning context
    solo_prompt = [p for p in seen_prompts if "888888" in p][0]
    assert "소속 주도 섹터: 미해당 (개별 단독 상승 종목 — 오늘 주도 섹터: 자동차부품, 자율주행차" in solo_prompt
    assert len(recs) == 1
    assert recs[0].symbol == "888888"


def test_sector_cascade_moves_to_next_sector_when_first_unsuitable():
    """When Sector #1 has only peak-chasing stocks, cascade to Sector #2 and buy its clean pullback."""
    clock = [datetime(2026, 12, 9, 9, 25, 0, tzinfo=KST)]
    calls: List[str] = []
    sector_scanner = SectorLeaderScanner(
        top_k=5,
        min_change_pct=1.5,
        min_rise_ratio=0.55,
        http_get_json=_mock_sector_http_factory(calls),
        now_fn=lambda: clock[0],
    )
    data = _FakeData({"111111": 25_000.0, "222222": 10_000.0, "333333": 15_000.0})
    # Sector #1 stock 222222 just spiked +3.1% to exact intraday high -> REJECTED by 1m pullback filter!
    data.minute_bars["222222"] = _minute_bars(
        "222222",
        [
            (9_550, 9_620, 9_540, 9_600, 35_000),
            (9_600, 9_700, 9_580, 9_680, 40_000),
            (9_680, 10_000, 9_670, 10_000, 120_000),
        ],
    )
    # Sector #2 stock 333333 has a healthy -1.3% pullback near VWAP -> PASSED!
    data.minute_bars["333333"] = _minute_bars(
        "333333",
        [
            (14_700, 15_000, 14_680, 14_950, 80_000),
            (14_950, 15_200, 14_920, 15_180, 90_000),
            (15_180, 15_180, 14_960, 14_980, 25_000),
            (14_980, 15_040, 14_960, 15_000, 30_000),
        ],
    )
    broker = PaperBroker(initial_cash=500_000.0, price_source=data.get_price)
    general_screener = _StubScreener([])

    seen_prompts: List[str] = []

    def _ai_runner(_sys: str, prompt: str) -> str:
        seen_prompts.append(prompt)
        return json.dumps({"action": "BUY", "confidence": 0.82, "reason": "2등 섹터 눌림 지지 양호"})

    advisor = AIAdvisor(enabled=True, prompt_runner=_ai_runner, now_fn=lambda: clock[0])
    cfg = Config(
        broker="paper",
        dry_run=False,
        max_order_value=None,
        max_position_pct=0.0,
        max_buy_count=1,
        max_return_pct=15.0,
        sector_first_enabled=True,
        sector_strict_only=False,
        early_breakout_mode=True,
        early_breakout_min_pct=1.5,
        early_breakout_max_pct=5.0,
        entry_filter_enabled=True,
        entry_min_pullback_from_high_pct=0.5,
        entry_max_pullback_from_high_pct=2.5,
        entry_max_recent_spike_pct=1.5,
        entry_max_vwap_stretch_pct=2.0,
        continuous_trading_enabled=True,
        continuous_start_time="09:20",
        ai_advisor_enabled=True,
        ai_entry_fallback_buy=False,
    )
    trader = DayTrader(
        config=cfg,
        broker=broker,
        data_provider=data,
        screener=general_screener,
        ai_advisor=advisor,
        sector_scanner=sector_scanner,
        now_fn=lambda: clock[0],
    )

    recs = trader.execute_continuous_entry()
    # Sector #1 (222222) failed 1m pullback filter -> skipped without wasting AI call -> cascaded to Sector #2 (333333)!
    assert len(seen_prompts) == 1
    assert "333333" in seen_prompts[0]
    assert "[주도 #2] 자율주행차" in seen_prompts[0]
    assert len(recs) == 1
    assert recs[0].symbol == "333333"
    assert "[섹터:자율주행차]" in recs[0].reason


def test_sector_cascade_buys_nothing_when_all_sectors_unsuitable():
    """Never force a buy: when every leading sector's candidates fail AI/pullback checks, stay in cash."""
    clock = [datetime(2026, 12, 9, 9, 25, 0, tzinfo=KST)]
    calls: List[str] = []
    sector_scanner = SectorLeaderScanner(
        top_k=5,
        min_change_pct=1.5,
        min_rise_ratio=0.55,
        http_get_json=_mock_sector_http_factory(calls),
        now_fn=lambda: clock[0],
    )
    data = _FakeData({"111111": 25_000.0, "222222": 10_000.0, "333333": 15_000.0})
    data.minute_bars["222222"] = _minute_bars("222222", [(9_900, 10_050, 9_880, 10_000, 50_000)] * 3)
    data.minute_bars["333333"] = _minute_bars("333333", [(14_900, 15_050, 14_880, 15_000, 50_000)] * 3)
    broker = PaperBroker(initial_cash=500_000.0, price_source=data.get_price)
    general_screener = _StubScreener([])

    seen_prompts: List[str] = []

    def _ai_skip_all(_sys: str, prompt: str) -> str:
        seen_prompts.append(prompt)
        return json.dumps({"action": "SKIP", "confidence": 0.80, "reason": "적당한 진입 자리 아님"})

    advisor = AIAdvisor(enabled=True, prompt_runner=_ai_skip_all, now_fn=lambda: clock[0])
    cfg = Config(
        broker="paper",
        dry_run=False,
        max_buy_count=1,
        max_return_pct=15.0,
        sector_first_enabled=True,
        sector_strict_only=False,
        continuous_trading_enabled=True,
        continuous_start_time="09:20",
        ai_advisor_enabled=True,
        ai_entry_fallback_buy=False,
    )
    trader = DayTrader(
        config=cfg,
        broker=broker,
        data_provider=data,
        screener=general_screener,
        ai_advisor=advisor,
        sector_scanner=sector_scanner,
        now_fn=lambda: clock[0],
    )

    recs = trader.execute_continuous_entry()
    # Checked Sector #1 (222222) -> cascaded to Sector #2 (333333) -> neither suitable -> 0 buys!
    assert len(seen_prompts) == 2
    assert "222222" in seen_prompts[0]
    assert "333333" in seen_prompts[1]
    assert recs == []
    assert broker.get_positions() == {}
    assert "주도 섹터 순차 탐색 완료 (자동차부품→자율주행차)" in trader._last_event
    assert "매수 보류(관망)" in trader._last_event


def test_sector_min_leader_change_excludes_weak_sectors_and_warns_ai(tmp_path, monkeypatch):
    clock = [datetime(2026, 12, 16, 9, 40, 0, tzinfo=KST)]

    def _mock_http(url: str) -> Any:
        if "/stocks/industry?" in url:
            return {
                "groups": [
                    {
                        "no": 300,
                        "name": "항공사",
                        "totalCount": 9,
                        "changeRate": "2.60",
                        "riseCount": 6,
                        "fallCount": 3,
                        "steadyCount": 0,
                    },
                    {
                        "no": 270,
                        "name": "강관업체",
                        "totalCount": 11,
                        "changeRate": "5.36",
                        "riseCount": 10,
                        "fallCount": 1,
                        "steadyCount": 0,
                    },
                ]
            }
        if "/stocks/theme?" in url:
            return {"groups": []}
        if "/stocks/industry/300?" in url:
            return {
                "stocks": [
                    {
                        "itemCode": "089590",
                        "stockName": "제주항공",
                        "closePriceRaw": "11400",
                        "fluctuationsRatio": "8.58",
                        "accumulatedTradingVolumeRaw": "2000000",
                        "accumulatedTradingValueRaw": "22000000000",
                        "compareToPreviousPrice": {"code": "2"},
                        "tradeStopType": {"code": "1"},
                        "stockExchangeType": {"name": "KOSPI"},
                    },
                    {
                        "itemCode": "272450",
                        "stockName": "진에어",
                        "closePriceRaw": "9530",
                        "fluctuationsRatio": "4.73",
                        "accumulatedTradingVolumeRaw": "323888",
                        "accumulatedTradingValueRaw": "3070000000",
                        "compareToPreviousPrice": {"code": "2"},
                        "tradeStopType": {"code": "1"},
                        "stockExchangeType": {"name": "KOSPI"},
                    },
                ]
            }
        if "/stocks/industry/270?" in url:
            return {
                "stocks": [
                    {
                        "itemCode": "008970",
                        "stockName": "KBI동양철관",
                        "closePriceRaw": "1500",
                        "fluctuationsRatio": "16.50",
                        "accumulatedTradingVolumeRaw": "5000000",
                        "accumulatedTradingValueRaw": "7500000000",
                        "compareToPreviousPrice": {"code": "2"},
                        "tradeStopType": {"code": "1"},
                        "stockExchangeType": {"name": "KOSPI"},
                    },
                    {
                        "itemCode": "008971",
                        "stockName": "후속강관주",
                        "closePriceRaw": "10000",
                        "fluctuationsRatio": "4.20",
                        "accumulatedTradingVolumeRaw": "600000",
                        "accumulatedTradingValueRaw": "6000000000",
                        "compareToPreviousPrice": {"code": "2"},
                        "tradeStopType": {"code": "1"},
                        "stockExchangeType": {"name": "KOSPI"},
                    },
                ]
            }
        raise AssertionError(f"Unexpected URL: {url}")

    scanner = SectorLeaderScanner(
        top_k=1,
        min_change_pct=2.5,
        min_leader_change_pct=10.0,
        min_rise_ratio=0.55,
        http_get_json=_mock_http,
        now_fn=lambda: clock[0],
    )
    sectors, stocks = scanner.scan(label="intraday")
    # Weak-leader sector '항공사' (leader +8.58% < 10%) excluded; strong-leader '강관업체' (+16.5%) backfilled & re-indexed to #1
    assert [g.name for g in sectors] == ["강관업체"]
    assert sectors[0].order == 1
    syms = {s.symbol for s in stocks}
    assert "272450" not in syms
    assert "008971" in syms
    assert next(s for s in stocks if s.symbol == "008971").technical["sector_order"] == 1

    # AIAdvisor.evaluate_entry warns when sector/leader strength is weak
    captured: List[str] = []
    advisor = AIAdvisor(
        enabled=True,
        prompt_runner=lambda _s, p: (
            captured.append(p)
            or json.dumps({"action": "SKIP", "confidence": 0.9, "reason": "약한 섹터"})
        ),
    )
    bars = _minute_bars("272450", [(9_450, 9_560, 9_430, 9_530, 30_000)] * 3)
    advisor.evaluate_entry(
        symbol="272450",
        name="진에어",
        current_price=9_530.0,
        change_pct=4.73,
        volume=323_888,
        bars=bars,
        daily_meta={
            "sector_order": 2,
            "sector_name": "항공사",
            "sector_change_pct": 1.54,
            "sector_rise_ratio": 66.7,
            "sector_leader_name": "제주항공",
            "sector_leader_change_pct": 8.58,
            "sector_rank": 2,
        },
    )
    assert "섹터/대장주 강도 약함" in captured[0]

    # Config.from_env parses updated sector & liquidity thresholds
    env_file = tmp_path / ".env"
    env_file.write_text(
        "\n".join(
            [
                "MIN_TRADING_VALUE=5000000000",
                "SECTOR_MIN_CHANGE_PCT=2.5",
                "SECTOR_MIN_LEADER_CHANGE_PCT=10.0",
            ]
        ),
        encoding="utf-8",
    )
    for k in ("MIN_TRADING_VALUE", "SECTOR_MIN_CHANGE_PCT", "SECTOR_MIN_LEADER_CHANGE_PCT"):
        monkeypatch.delenv(k, raising=False)
    loaded = Config.from_env(str(env_file))
    assert loaded.min_trading_value == 5_000_000_000.0
    assert loaded.sector_min_change_pct == 2.5
    assert loaded.sector_min_leader_change_pct == 10.0


def test_sector_leader_recorded_before_max_price_filter():
    """High-priced sector leader (> MAX_PRICE) must still be recorded as leader
    so the sector passes min_leader_change_pct and affordable #2/#3 members remain eligible."""
    def fake_http(url: str):
        if "/industry?" in url:
            return {
                "groups": [
                    {
                        "no": "101",
                        "name": "반도체",
                        "totalCount": 10,
                        "changeRate": "3.5",
                        "riseCount": 8,
                        "fallCount": 2,
                        "steadyCount": 0,
                    }
                ]
            }
        if "/theme?" in url:
            return {"groups": []}
        return {
            "stocks": [
                {
                    "itemCode": "000660",
                    "stockName": "SK하이닉스",
                    "closePriceRaw": "200000",
                    "fluctuationsRatio": "18.5",
                    "accumulatedTradingVolumeRaw": "5000000",
                    "accumulatedTradingValueRaw": "900000000000",
                },
                {
                    "itemCode": "123456",
                    "stockName": "소부장후발주",
                    "closePriceRaw": "15000",
                    "fluctuationsRatio": "5.2",
                    "accumulatedTradingVolumeRaw": "300000",
                    "accumulatedTradingValueRaw": "4500000000",
                },
            ]
        }

    scanner = SectorLeaderScanner(
        top_k=5,
        min_change_pct=2.0,
        min_leader_change_pct=10.0,
        max_price=50_000.0,
        http_get_json=fake_http,
    )
    sectors, stocks = scanner.scan(force_refresh=True)
    assert len(sectors) == 1
    assert sectors[0].leader_symbol == "000660"
    assert sectors[0].leader_change_pct == 18.5
    # 000660 excluded by max_price, but affordable 123456 is kept with leader metadata!
    assert [s.symbol for s in stocks] == ["123456"]
    assert stocks[0].technical["sector_leader_change_pct"] == 18.5


def test_telegram_fail_closed_and_dashboard_parse_bool():
    from stockbot.dashboard.server import DashboardHandler
    from stockbot.telegram_bot import TelegramCommandBot

    assert DashboardHandler._parse_bool("false", default=True) is False
    assert DashboardHandler._parse_bool("0", default=True) is False
    assert DashboardHandler._parse_bool("true", default=False) is True
    assert DashboardHandler._parse_bool(False, default=True) is False

    bot = TelegramCommandBot(
        daytrader=None,  # type: ignore[arg-type]
        bot_token="fake-token",
        allowed_chat_ids=[],
    )
    assert "허용되지 않은" in bot.handle_command("12345", "/status")



