"""Unit & integration tests for holdings, 08:00/09:00 TOP 10 screener, and day-trading."""
from __future__ import annotations

import json
import threading
import urllib.request
from datetime import datetime
from typing import Dict, List, Optional
from zoneinfo import ZoneInfo

import pytest

from stockbot.broker.paper import PaperBroker
from stockbot.broker.tossinvest import TossInvestBroker
from stockbot.config import Config
from stockbot.dashboard.server import build_server
from stockbot.data.base import DataProvider
from stockbot.data.tossinvest import TossInvestDataProvider
from stockbot.daytrader import DayTrader
from stockbot.models import Bar, Order, OrderStatus, ScanSnapshot, ScreenedStock, Side
from stockbot.portfolio import fetch_portfolio_summary, format_portfolio_table
from stockbot.risk import RiskManager
from stockbot.screener import (
    MarketScreener,
    NaverMarketScreener,
    ScanHistoryStore,
    compare_scans,
    format_screener_table,
    is_etf_or_spac,
)

KST = ZoneInfo("Asia/Seoul")


class FakeDataProvider(DataProvider):
    """In-memory price/bar source whose prices can be updated mid-test."""

    def __init__(self, prices: Dict[str, float]) -> None:
        self.prices = dict(prices)

    def get_price(self, symbol: str) -> Optional[float]:
        return self.prices.get(symbol)

    def get_bars(self, symbol: str, interval: str = "1d", limit: int = 60) -> List[Bar]:
        p = self.prices.get(symbol)
        if p is None:
            return []
        return [
            Bar(
                symbol=symbol,
                timestamp=datetime(2026, 12, 2, 9, 0, tzinfo=KST),
                open=p * 0.98,
                high=p * 1.01,
                low=p * 0.97,
                close=p,
                volume=500_000,
            )
        ]


class StubScreener(MarketScreener):
    """Returns scripted scan results by label."""

    def __init__(self, snapshots_by_label: Dict[str, List[ScreenedStock]]) -> None:
        self._data = snapshots_by_label

    def scan(
        self,
        top_n: int = 10,
        label: str = "manual",
        min_volume: Optional[int] = None,
        min_return_pct: Optional[float] = None,
    ) -> ScanSnapshot:
        rows = self._data.get(label) or next(iter(self._data.values()), [])
        return ScanSnapshot(
            label=label,
            scanned_at=datetime(2026, 12, 2, 9, 0, tzinfo=KST),
            stocks=list(rows)[:top_n],
            source="stub",
        )


# ---------------------------------------------------------------------------
# 1. Holdings & TossInvest regression tests
# ---------------------------------------------------------------------------
def test_holdings_summary_and_formatting():
    prices = {"005930": 77_000.0, "000660": 180_000.0}
    data = FakeDataProvider(prices)
    broker = PaperBroker(initial_cash=10_000_000.0, price_source=data.get_price)

    broker.place_order(Order(symbol="005930", side=Side.BUY, quantity=20, limit_price=70_000.0))
    broker.set_symbol_name("005930", "삼성전자")
    broker.place_order(Order(symbol="000660", side=Side.BUY, quantity=10, limit_price=200_000.0))
    broker.set_symbol_name("000660", "SK하이닉스")

    summary = fetch_portfolio_summary(broker, data_provider=data)
    assert len(summary.holdings) == 2
    assert summary.total_cost == pytest.approx(3_400_000.0)
    assert summary.total_market_value == pytest.approx(3_340_000.0)
    assert summary.total_unrealized_pnl == pytest.approx(-60_000.0)
    assert summary.equity == pytest.approx(9_940_000.0)

    by_sym = {h.symbol: h for h in summary.holdings}
    assert by_sym["005930"].return_pct == pytest.approx(10.0)
    assert by_sym["000660"].return_pct == pytest.approx(-10.0)

    table = format_portfolio_table(summary)
    assert "삼성전자" in table
    assert "SK하이닉스" in table
    assert "+10.00%" in table


def test_tossinvest_positions_and_bars_symbol_fix():
    class FakeTossClient:
        market = "KR"
        account_seq = 123

        def ensure_account(self):
            return None

        def get(self, path, account=True):
            if "holdings" in path:
                return {
                    "holdings": [
                        {
                            "ticker": "005930",
                            "tickerNm": "삼성전자",
                            "qty": 15,
                            "avgAcqPrc": 72000,
                            "curPrc": 75600,
                        }
                    ]
                }
            if "candles" in path:
                return {
                    "result": {
                        "candles": [
                            {
                                "timestamp": "2026-12-01T00:00:00Z",
                                "openPrice": "70000",
                                "highPrice": "73000",
                                "lowPrice": "69500",
                                "closePrice": "72000",
                                "volume": "12000000",
                            }
                        ]
                    }
                }
            return {}

    broker = TossInvestBroker(client_id="id", client_secret="sec")
    broker._client = FakeTossClient()  # type: ignore[assignment]
    positions = broker.get_positions()
    assert "005930" in positions
    pos = positions["005930"]
    assert pos.name == "삼성전자"
    assert pos.quantity == 15
    assert pos.current_price == 75600.0
    assert pos.return_pct == pytest.approx(5.0)

    provider = TossInvestDataProvider(client_id="id", client_secret="sec")
    provider._client = FakeTossClient()  # type: ignore[assignment]
    bars = provider.get_bars("005930", interval="1d", limit=10)
    assert len(bars) == 1
    assert bars[0].symbol == "005930"
    assert bars[0].close == 72000.0


# ---------------------------------------------------------------------------
# 2. TOP 10 Screener & 08:00 vs 09:00 comparison
# ---------------------------------------------------------------------------
def test_naver_screener_filters_and_ranks_top10():
    def fake_get_json(url: str):
        if "KOSPI" in url:
            return {
                "stocks": [
                    {
                        "itemCode": "005930",
                        "stockName": "삼성전자",
                        "closePrice": "75,000",
                        "fluctuationsRatio": "6.50",
                        "accumulatedTradingVolume": "12,000,000",
                    },
                    {
                        # ETF should be excluded
                        "itemCode": "122630",
                        "stockName": "KODEX 레버리지",
                        "closePrice": "20,000",
                        "fluctuationsRatio": "12.00",
                        "accumulatedTradingVolume": "30,000,000",
                    },
                    {
                        # Preferred stock should be excluded
                        "itemCode": "005935",
                        "stockName": "삼성전자우",
                        "closePrice": "62,000",
                        "fluctuationsRatio": "8.00",
                        "accumulatedTradingVolume": "2,000,000",
                    },
                    {
                        # Too low price (< 1000)
                        "itemCode": "000111",
                        "stockName": "동전주",
                        "closePrice": "500",
                        "fluctuationsRatio": "29.90",
                        "accumulatedTradingVolume": "5,000,000",
                    },
                ]
            }
        return {
            "stocks": [
                {
                    "itemCode": "247540",
                    "stockName": "에코프로비엠",
                    "closePrice": "210,000",
                    "fluctuationsRatio": "14.20",
                    "accumulatedTradingVolume": "3,500,000",
                },
                {
                    "itemCode": "086520",
                    "stockName": "에코프로",
                    "closePrice": "98,000",
                    "fluctuationsRatio": "9.10",
                    "accumulatedTradingVolume": "4,200,000",
                },
                {
                    # Negative return (code 5 = falling)
                    "itemCode": "035720",
                    "stockName": "카카오",
                    "closePrice": "40,000",
                    "fluctuationsRatio": "3.00",
                    "compareToPreviousPrice": {"code": "5"},
                    "accumulatedTradingVolume": "5,000,000",
                },
            ]
        }

    assert is_etf_or_spac("KODEX 레버리지", "122630")
    assert is_etf_or_spac("삼성전자우", "005935")
    assert not is_etf_or_spac("삼성전자", "005930")

    screener = NaverMarketScreener(
        min_volume=100_000,
        min_return_pct=2.0,
        min_price=1_000.0,
        exclude_etf_spac=True,
        http_get_json=fake_get_json,
    )
    snap = screener.scan(top_n=10, label="09:00")
    symbols = [s.symbol for s in snap.stocks]
    assert set(symbols) == {"247540", "086520", "005930"}
    assert symbols[0] == "247540"
    assert "122630" not in symbols
    assert "005935" not in symbols
    assert "000111" not in symbols
    assert "035720" not in symbols
    assert "에코프로비엠" in format_screener_table(snap.stocks)


def test_compare_scans_prioritizes_accelerating_dual_scan_stocks():
    t8 = datetime(2026, 12, 2, 8, 0, tzinfo=KST)
    t9 = datetime(2026, 12, 2, 9, 0, tzinfo=KST)

    scan_08 = ScanSnapshot(
        label="08:00",
        scanned_at=t8,
        stocks=[
            ScreenedStock("111111", "가속주", "KOSDAQ", 10_000, 4.0, 200_000, score=0.7, scanned_at=t8),
            ScreenedStock("222222", "약화주", "KOSPI", 20_000, 8.0, 500_000, score=0.9, scanned_at=t8),
        ],
    )
    scan_09 = ScanSnapshot(
        label="09:00",
        scanned_at=t9,
        stocks=[
            ScreenedStock("333333", "9시신규", "KOSDAQ", 15_000, 12.0, 1_000_000, score=0.95, scanned_at=t9),
            ScreenedStock("111111", "가속주", "KOSDAQ", 10_800, 10.5, 900_000, score=0.88, scanned_at=t9),
            ScreenedStock("222222", "약화주", "KOSPI", 19_500, 5.0, 600_000, score=0.60, scanned_at=t9),
        ],
    )

    picks = compare_scans(scan_08, scan_09, max_picks=3, require_both_scans=False)
    # 111111 appeared in BOTH scans AND accelerated (+6.5%p, 4.5x volume) -> #1
    assert picks[0].symbol == "111111"
    assert picks[0].matched_both_scans is True
    assert picks[0].momentum_delta_pct == pytest.approx(6.5)
    assert picks[0].volume_growth_ratio == pytest.approx(4.5)

    # With require_both_scans=True, 333333 (09:00-only) is excluded
    strict_picks = compare_scans(scan_08, scan_09, max_picks=3, require_both_scans=True)
    assert [p.symbol for p in strict_picks] == ["111111", "222222"]


def test_scan_history_store_persistence(tmp_path):
    store_file = str(tmp_path / "scans.json")
    store = ScanHistoryStore(store_file)
    snap = ScanSnapshot(
        label="08:00",
        scanned_at=datetime(2026, 12, 2, 8, 0, tzinfo=KST),
        stocks=[ScreenedStock("005930", "삼성전자", "KOSPI", 75000, 5.2, 1_500_000, score=0.85)],
    )
    store.save(snap, date_str="2026-12-02")

    reloaded = ScanHistoryStore(store_file)
    loaded = reloaded.get("08:00", "2026-12-02")
    assert loaded is not None
    assert loaded.stocks[0].symbol == "005930"
    assert loaded.stocks[0].name == "삼성전자"


# ---------------------------------------------------------------------------
# 3. Full Intraday Lifecycle: 08:00 scan -> 09:00 scan+buy -> TP/SL -> 15:15 EOD
# ---------------------------------------------------------------------------
def test_full_daytrade_lifecycle_kst():
    # Mutable clock (2026-12-02 is a Wednesday)
    clock = [datetime(2026, 12, 2, 8, 0, tzinfo=KST)]
    prices = {
        "005930": 70_000.0,  # pre-existing long-term holding (should NOT be liquidated!)
        "100001": 10_000.0,  # will hit +6% take-profit
        "100002": 20_000.0,  # will hit -4% stop-loss
        "100003": 50_000.0,  # stays flat -> liquidated at 15:15
    }
    data = FakeDataProvider(prices)
    broker = PaperBroker(initial_cash=10_000_000.0, price_source=data.get_price)
    # Pre-existing holding bought before today
    broker.place_order(Order(symbol="005930", side=Side.BUY, quantity=10, limit_price=70_000.0))

    screener = StubScreener(
        {
            "08:00": [
                ScreenedStock("100001", "급등A", "KOSDAQ", 10_000, 3.0, 200_000, score=0.8),
                ScreenedStock("100002", "급등B", "KOSDAQ", 20_000, 3.5, 250_000, score=0.82),
                ScreenedStock("100003", "급등C", "KOSPI", 50_000, 2.5, 300_000, score=0.75),
            ],
            "09:00": [
                ScreenedStock("100001", "급등A", "KOSDAQ", 10_000, 8.0, 900_000, score=0.92),
                ScreenedStock("100002", "급등B", "KOSDAQ", 20_000, 7.0, 850_000, score=0.88),
                ScreenedStock("100003", "급등C", "KOSPI", 50_000, 6.0, 700_000, score=0.85),
            ],
        }
    )

    cfg = Config(
        broker="paper",
        dry_run=False,
        scan_times=["08:00", "09:00"],
        max_buy_count=3,
        max_positions=5,
        max_position_pct=0.25,
        take_profit_pct=0.05,
        stop_loss_pct=0.03,
        daytrade_liquidate_all=False,
    )
    trader = DayTrader(
        config=cfg,
        broker=broker,
        data_provider=data,
        screener=screener,
        now_fn=lambda: clock[0],
    )

    # 08:00 -> 1st scan only, no buys
    r1 = trader.tick()
    assert "scan:08:00" in r1["actions"]
    assert len(trader.day_symbols) == 0

    # 09:00 -> 2nd scan + auto-buy 3 accelerating stocks
    clock[0] = datetime(2026, 12, 2, 9, 0, tzinfo=KST)
    r2 = trader.tick()
    assert "scan:09:00" in r2["actions"]
    assert "morning_buy:3" in r2["actions"]
    assert set(trader.day_symbols.keys()) == {"100001", "100002", "100003"}

    # 10:30 -> 100001 rises +6% (TP), 100002 drops -4% (SL), 100003 stays +1%
    clock[0] = datetime(2026, 12, 2, 10, 30, tzinfo=KST)
    data.prices["100001"] = 10_600.0
    data.prices["100002"] = 19_200.0
    data.prices["100003"] = 50_500.0
    r3 = trader.tick()
    assert "monitor_exit:2" in r3["actions"]
    assert "100001" not in broker.get_positions()
    assert "100002" not in broker.get_positions()
    assert "100003" in broker.get_positions()

    reasons = [rec.reason for rec in trader.trade_log if rec.side is Side.SELL]
    assert any("TAKE_PROFIT" in r for r in reasons)
    assert any("STOP_LOSS" in r for r in reasons)

    # 15:15 -> EOD liquidation closes 100003, keeps pre-existing 005930
    clock[0] = datetime(2026, 12, 2, 15, 15, tzinfo=KST)
    r4 = trader.tick()
    assert "liquidate:1" in r4["actions"]
    remaining = broker.get_positions()
    assert "100003" not in remaining
    assert "005930" in remaining
    assert remaining["005930"].quantity == 10


def test_dry_run_does_not_execute_broker_orders():
    data = FakeDataProvider({"100001": 10_000.0})
    broker = PaperBroker(initial_cash=5_000_000.0, price_source=data.get_price)
    cfg = Config(broker="paper", dry_run=True)
    trader = DayTrader(config=cfg, broker=broker, data_provider=data)

    rec = trader.buy_symbol("100001", price=10_000.0, name="테스트주", quantity=10)
    assert rec.status is OrderStatus.PENDING
    assert "[DRY_RUN]" in rec.reason
    assert broker.get_positions() == {}
    assert broker.get_account().cash == 5_000_000.0


def test_risk_manager_max_positions_and_exposure():
    cfg = Config(max_positions=1, max_position_pct=0.20)
    rm = RiskManager(cfg)
    from stockbot.models import AccountState, Position

    acct = AccountState(cash=10_000_000.0, equity=10_000_000.0, currency="KRW")
    order = Order(symbol="005930", side=Side.BUY, quantity=100)
    order._reference_price = 50_000.0  # type: ignore[attr-defined]  # 5M > 2M cap

    dec = rm.evaluate(order, acct, positions={})
    assert dec.approved is True
    assert order.quantity == 40  # capped to 20% of 10M = 2M / 50k

    # Already holding 1 position -> new symbol rejected
    order2 = Order(symbol="000660", side=Side.BUY, quantity=5)
    order2._reference_price = 100_000.0  # type: ignore[attr-defined]
    dec2 = rm.evaluate(
        order2,
        acct,
        positions={"005930": Position(symbol="005930", quantity=10, avg_price=50_000.0)},
    )
    assert dec2.approved is False
    assert "max_positions" in dec2.reason


# ---------------------------------------------------------------------------
# 4. Dashboard HTTP API integration test
# ---------------------------------------------------------------------------
def test_dashboard_api_end_to_end():
    prices = {"100001": 10_000.0}
    data = FakeDataProvider(prices)
    screener = StubScreener(
        {
            "08:00": [ScreenedStock("100001", "급등주", "KOSDAQ", 10_000, 4.0, 300_000, score=0.8)],
            "09:00": [ScreenedStock("100001", "급등주", "KOSDAQ", 10_000, 9.5, 900_000, score=0.95)],
        }
    )
    cfg = Config(broker="paper", initial_cash=5_000_000.0, dry_run=False, scan_times=["08:00", "09:00"])
    server = build_server("127.0.0.1", 0, config=cfg, screener=screener, data_provider=data)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    def _get(path: str):
        with urllib.request.urlopen(f"http://127.0.0.1:{port}{path}", timeout=5) as resp:
            return json.loads(resp.read().decode("utf-8"))

    def _post(path: str, payload: dict):
        req = urllib.request.Request(
            f"http://127.0.0.1:{port}{path}",
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            return json.loads(resp.read().decode("utf-8"))

    try:
        assert _get("/api/health")["status"] == "ok"

        # 08:00 & 09:00 scans
        _post("/api/screener/scan", {"label": "08:00"})
        _post("/api/screener/scan", {"label": "09:00"})
        top10 = _get("/api/screener/top10")
        assert top10["first_scan"]["count"] == 1
        assert top10["second_scan"]["count"] == 1
        assert top10["momentum_picks"][0]["matched_both_scans"] is True

        # Buy candidates & check holdings
        buy_res = _post("/api/daytrade/action", {"action": "buy_candidates"})
        assert buy_res["ok"] is True
        holdings = _get("/api/holdings")
        assert holdings["holdings_count"] == 1
        assert holdings["holdings"][0]["symbol"] == "100001"

        # Liquidate & verify empty
        liq_res = _post("/api/daytrade/action", {"action": "liquidate_all"})
        assert liq_res["ok"] is True
        holdings_after = _get("/api/holdings")
        assert holdings_after["holdings_count"] == 0
    finally:
        server.shutdown()
        server.server_close()


# ---------------------------------------------------------------------------
# 5. Chart Technical Analysis (정배열 전환, 신고가 돌파, 거래량 급증, 엄격 필터)
# ---------------------------------------------------------------------------
def _make_daily_bars(symbol: str, closes: List[float], volumes: Optional[List[float]] = None) -> List[Bar]:
    from datetime import timedelta

    base_dt = datetime(2026, 8, 1, 0, 0, tzinfo=KST)
    vols = volumes or [100_000.0] * len(closes)
    out: List[Bar] = []
    for i, (c, v) in enumerate(zip(closes, vols)):
        out.append(
            Bar(
                symbol=symbol,
                timestamp=base_dt + timedelta(days=i),
                open=c * 0.99,
                high=c * 1.01,
                low=c * 0.98,
                close=c,
                volume=v,
            )
        )
    return out


def test_technical_analysis_detects_ma_turn_new_high_and_volume_surge():
    from stockbot.technical import analyze_bars

    # 65 bars of downtrend/flat base (SMA20 < SMA60), then a 3-day breakout
    # that flips SMA5 > SMA20 > SMA60 (정배열 전환) AND breaks 60-day high (60일 신고가)
    closes = (
        [10_000.0] * 40
        + [9_800.0] * 25
        + [10_200.0, 10_600.0, 11_500.0, 12_500.0]
    )
    vols = [100_000.0] * (len(closes) - 1) + [450_000.0]  # 4.5x volume surge
    bars = _make_daily_bars("100001", closes, vols)

    rep = analyze_bars(bars)
    assert rep.ma_aligned is True
    assert rep.ma_turning_aligned is True
    assert rep.is_new_high_60d is True
    assert rep.volume_ratio_20d is not None and rep.volume_ratio_20d >= 4.0
    assert rep.macd_bullish is True
    assert rep.passes_strict is True
    assert rep.score >= 0.70
    assert "정배열 전환" in rep.signals
    assert "60일 신고가" in rep.signals


def test_enrich_with_technical_analysis_strict_filter():
    from stockbot.screener import enrich_with_technical_analysis

    # Stock A: strong breakout (aligned + 60d new high)
    up_closes = [10_000.0] * 50 + [10_100.0 + i * 250.0 for i in range(15)]
    # Stock B: persistent downtrend (reverse aligned, no new high)
    down_closes = [20_000.0 - i * 150.0 for i in range(65)]

    class MapDataProvider(DataProvider):
        def get_bars(self, symbol: str, interval: str = "1d", limit: int = 60) -> List[Bar]:
            if symbol == "100001":
                return _make_daily_bars(symbol, up_closes)
            return _make_daily_bars(symbol, down_closes)

    candidates = [
        ScreenedStock("200002", "역배열주", "KOSDAQ", down_closes[-1], 8.0, 500_000, score=0.90),
        ScreenedStock("100001", "돌파주", "KOSDAQ", up_closes[-1], 7.0, 450_000, score=0.80),
    ]

    # Soft mode: breakout stock overtakes downtrend stock via tech_score
    soft = enrich_with_technical_analysis(
        [ScreenedStock(**{**c.__dict__}) for c in candidates],
        data_provider=MapDataProvider(),
        technical_weight=0.40,
        require_technical_signal=False,
    )
    assert soft[0].symbol == "100001"
    assert soft[0].tech_score > soft[1].tech_score

    # Strict mode: only breakout stock passes
    strict = enrich_with_technical_analysis(
        [ScreenedStock(**{**c.__dict__}) for c in candidates],
        data_provider=MapDataProvider(),
        technical_weight=0.40,
        require_technical_signal=True,
    )
    assert [s.symbol for s in strict] == ["100001"]


def test_long_term_holdings_are_completely_isolated_from_daytrading():
    # Simulate an account with 13 existing long-term stocks and max_positions=5
    lt_symbols = [f"9000{i:02d}" for i in range(13)]
    prices = {s: 10_000.0 for s in lt_symbols}
    prices.update({"100001": 10_000.0, "100002": 20_000.0})

    data = FakeDataProvider(prices)
    broker = PaperBroker(initial_cash=20_000_000.0, price_source=data.get_price)
    for sym in lt_symbols:
        broker.place_order(Order(symbol=sym, side=Side.BUY, quantity=5, limit_price=10_000.0))

    screener = StubScreener(
        {
            "09:00": [
                # Existing long-term stock appears in TOP 10 -> MUST be skipped!
                ScreenedStock(lt_symbols[0], "기존장기주", "KOSPI", 10_000, 15.0, 900_000, score=0.99),
                ScreenedStock("100001", "신규급등1", "KOSDAQ", 10_000, 10.0, 800_000, score=0.90),
                ScreenedStock("100002", "신규급등2", "KOSDAQ", 20_000, 9.0, 700_000, score=0.85),
            ]
        }
    )
    cfg = Config(broker="paper", dry_run=False, max_positions=5, max_buy_count=3, scan_times=["08:00", "09:00"])
    trader = DayTrader(config=cfg, broker=broker, data_provider=data, screener=screener)

    # Scan and auto-buy: despite 13 existing holdings > max_positions=5,
    # both NEW surge stocks are bought, while lt_symbols[0] is skipped!
    trader.run_scan(label="09:00")
    buys = trader.execute_morning_buys()
    assert [r.symbol for r in buys] == ["100001", "100002"]
    assert all(r.status is OrderStatus.FILLED for r in buys)
    assert set(trader.day_symbols.keys()) == {"100001", "100002"}
    assert len(trader.long_term_symbols) == 13

    # Direct buy attempt on a long-term stock is rejected
    rej = trader.buy_symbol(lt_symbols[0], price=10_000.0)
    assert rej.status is OrderStatus.REJECTED
    assert "장기보유" in rej.reason

    # Holdings summary separates daytrade vs long_term accurately
    summary = trader.get_holdings()
    cats = {h.symbol: h.category for h in summary.holdings}
    assert cats["100001"] == "daytrade"
    assert cats["100002"] == "daytrade"
    assert all(cats[s] == "long_term" for s in lt_symbols)

    # Even if a long-term stock crashes -20% or rallies +20%, monitor & liquidate NEVER touch it
    data.prices[lt_symbols[0]] = 8_000.0
    data.prices[lt_symbols[1]] = 12_000.0
    exits = trader.monitor_positions(include_all=True)
    assert exits == []

    liqs = trader.liquidate_day_positions(include_all=True)
    assert {r.symbol for r in liqs} == {"100001", "100002"}
    remaining = broker.get_positions()
    assert set(remaining.keys()) == set(lt_symbols)


# ---------------------------------------------------------------------------
# 6. Korea Investment & Securities (KIS) Broker Tests
# ---------------------------------------------------------------------------
def test_kis_broker_token_cache_balance_orders_and_rate_limit_retry(tmp_path):
    from stockbot.broker.kis import KISBroker

    cache_file = str(tmp_path / "kis_token.json")
    calls: List[tuple[str, str, str]] = []
    balance_attempts = [0]

    def fake_http(method: str, url: str, headers: dict, body=None, timeout: float = 15.0):
        tr_id = headers.get("tr_id", "")
        calls.append((method, url, tr_id))
        if "/oauth2/tokenP" in url:
            return {"access_token": "kis-mock-token-123", "expires_in": 86400}
        if "inquire-balance" in url:
            balance_attempts[0] += 1
            if balance_attempts[0] == 1:
                # Simulate KIS TPS limit error on first call -> should retry automatically
                return {"rt_cd": "1", "msg_cd": "EGW00201", "msg1": "초당 거래건수를 초과하였습니다."}
            return {
                "rt_cd": "0",
                "output1": [
                    {
                        "pdno": "005930",
                        "prdt_name": "삼성전자",
                        "hldg_qty": "10",
                        "pchs_avg_pric": "70000",
                        "prpr": "73500",
                    }
                ],
                "output2": [
                    {
                        "dnca_tot_amt": "3000000",
                        "prvs_rcdl_excc_amt": "2500000",
                        "tot_evlu_amt": "3235000",
                    }
                ],
            }
        if "order-cash" in url:
            return {"rt_cd": "0", "output": {"ODNO": "0001234567"}}
        if "order-rvsecncl" in url:
            return {"rt_cd": "0", "output": {"ODNO": "0001234568"}}
        return {}

    broker = KISBroker(
        app_key="test-key",
        app_secret="test-secret",
        account_no="12345678-01",
        is_mock=True,
        token_cache_path=cache_file,
        http_request_fn=fake_http,
        sleep_fn=lambda _: None,
    )
    assert broker.base_url == KISBroker.MOCK_BASE_URL

    # Balance succeeds after automatic EGW00201 retry
    acct = broker.get_account()
    assert acct.cash == pytest.approx(2_500_000.0)
    assert acct.equity == pytest.approx(3_235_000.0)
    assert balance_attempts[0] == 2

    # Positions parsed with name, current_price, return_pct
    positions = broker.get_positions()
    assert "005930" in positions
    assert positions["005930"].name == "삼성전자"
    assert positions["005930"].return_pct == pytest.approx(5.0)

    # Buy & Sell use official VTTC0012U / VTTC0011U mock TR IDs
    buy_ord = broker.place_order(Order(symbol="005930", side=Side.BUY, quantity=5))
    assert buy_ord.status is OrderStatus.PENDING
    assert buy_ord.order_id == "0001234567"
    assert any(tr == "VTTC0012U" for _, _, tr in calls)

    sell_ord = broker.place_order(Order(symbol="005930", side=Side.SELL, quantity=5))
    assert sell_ord.status is OrderStatus.PENDING
    assert any(tr == "VTTC0011U" for _, _, tr in calls)

    broker.cancel_order("0001234567")
    assert any(tr == "VTTC0013U" for _, _, tr in calls)

    # Second instance reuses cached token from file without calling /oauth2/tokenP again
    token_calls_before = sum(1 for _, u, _ in calls if "/oauth2/tokenP" in u)
    broker2 = KISBroker(
        app_key="test-key",
        app_secret="test-secret",
        account_no="12345678-01",
        is_mock=True,
        token_cache_path=cache_file,
        http_request_fn=fake_http,
        sleep_fn=lambda _: None,
    )
    broker2.get_positions()
    token_calls_after = sum(1 for _, u, _ in calls if "/oauth2/tokenP" in u)
    assert token_calls_after == token_calls_before


# ---------------------------------------------------------------------------
# 7. Telegram Push Notifier & Manual Command Bot Tests
# ---------------------------------------------------------------------------
def test_telegram_notifier_and_command_bot():
    from stockbot.telegram_bot import TelegramCommandBot, TelegramNotifier

    sent: List[tuple[str, str]] = []

    def fake_tg(token: str, method: str, payload=None, timeout: float = 15.0):
        if method == "sendMessage":
            sent.append((str(payload["chat_id"]), str(payload["text"])))
        return {"ok": True}

    prices = {"100001": 10_000.0}
    data = FakeDataProvider(prices)
    broker = PaperBroker(initial_cash=5_000_000.0, price_source=data.get_price)
    screener = StubScreener(
        {
            "09:00": [
                ScreenedStock(
                    "100001", "급등주", "KOSDAQ", 10_000, 11.2, 500_000,
                    score=0.9, tech_signals=["정배열 전환", "60일 신고가"],
                )
            ]
        }
    )
    notifier = TelegramNotifier(bot_token="fake-token", chat_id="111", api_call=fake_tg)
    cfg = Config(broker="paper", dry_run=False, scan_times=["08:00", "09:00"])
    trader = DayTrader(
        config=cfg,
        broker=broker,
        data_provider=data,
        screener=screener,
        notifier=notifier,
    )

    # Scan + auto-buy automatically push Telegram alerts
    trader.run_scan(label="09:00")
    trader.execute_morning_buys()
    assert len(sent) == 2
    assert "급등주 TOP" in sent[0][1]
    assert "정배열 전환" in sent[0][1]
    assert "아침 급등주 자동매수" in sent[1][1]

    # Command bot enforces chat whitelist and handles manual commands
    bot = TelegramCommandBot(
        daytrader=trader,
        bot_token="fake-token",
        allowed_chat_ids=["111"],
        api_call=fake_tg,
    )
    assert "허용되지 않은" in bot.handle_command("999", "/holdings")
    assert "급등주" in bot.handle_command("111", "/holdings")
    assert "stockbot 상태" in bot.handle_command("111", "/status")
    assert "DRY_RUN" in bot.handle_command("111", "/mode dry")
    assert trader.config.dry_run is True
    assert "LIVE" in bot.handle_command("111", "/mode live")
    assert "청산 완료" in bot.handle_command("111", "/liquidate")
    assert broker.get_positions() == {}


def test_post_market_daily_summary_fires_once_at_1535_and_reports_pnl():
    from stockbot.telegram_bot import TelegramNotifier

    sent = []

    def fake_tg(token, method, payload, timeout=15.0):
        if method == "sendMessage":
            sent.append(payload["text"])
        return {"ok": True}

    prices = {"100001": 10_000.0}
    data = FakeDataProvider(prices)
    broker = PaperBroker(initial_cash=1_000_000.0, price_source=data.get_price)
    screener = StubScreener(
        {
            "09:00": [
                ScreenedStock("100001", "급등테스트", "KOSDAQ", 10_000.0, 9.5, 500_000, score=0.9)
            ]
        }
    )
    clock = [datetime(2026, 12, 3, 9, 1, tzinfo=KST)]
    notifier = TelegramNotifier(bot_token="fake-token", chat_id="111", api_call=fake_tg)
    cfg = Config(
        broker="paper",
        dry_run=False,
        scan_times=["08:00", "09:00"],
        summary_time="15:35",
        liquidation_time="15:15",
    )
    trader = DayTrader(
        config=cfg,
        broker=broker,
        data_provider=data,
        screener=screener,
        notifier=notifier,
        now_fn=lambda: clock[0],
    )

    # 09:01 scan + morning buy
    trader.tick()
    assert "100001" in broker.get_positions()

    # 15:15 liquidation at +6% gain
    prices["100001"] = 10_600.0
    clock[0] = datetime(2026, 12, 3, 15, 15, tzinfo=KST)
    res_liq = trader.tick()
    assert any(a.startswith("liquidate:") for a in res_liq["actions"])
    assert "daily_summary" not in res_liq["actions"]

    # 15:35 post-market daily summary fires once
    before = len(sent)
    clock[0] = datetime(2026, 12, 3, 15, 35, tzinfo=KST)
    res_sum = trader.tick()
    assert "daily_summary" in res_sum["actions"]
    assert len(sent) == before + 1
    assert "장 마감 투자 결과 요약" in sent[-1]
    assert "당일 실현손익" in sent[-1]
    assert "마감 계좌 현황" in sent[-1]
    assert trader.status_dict()["today"]["summary_sent"] is True

    # 15:40 second tick does not send duplicate summary
    clock[0] = datetime(2026, 12, 3, 15, 40, tzinfo=KST)
    res_again = trader.tick()
    assert "daily_summary" not in res_again["actions"]
    assert len(sent) == before + 1


def test_manual_sell_long_term_protection_and_explicit_override():
    prices = {"005930": 70_000.0}
    data = FakeDataProvider(prices)
    broker = PaperBroker(initial_cash=2_000_000.0, price_source=data.get_price)
    # Pre-existing long-term holding
    from stockbot.models import Order, OrderType, Side

    broker.place_order(Order(symbol="005930", side=Side.BUY, quantity=5, order_type=OrderType.MARKET))
    cfg = Config(broker="paper", dry_run=False)
    trader = DayTrader(config=cfg, broker=broker, data_provider=data, screener=StubScreener({}))

    # Default sell blocks long-term holding cleanly with Side.SELL (no UnboundLocalError)
    rejected = trader.sell_symbol("005930")
    assert rejected.status == OrderStatus.REJECTED
    assert rejected.side == Side.SELL
    assert "장기보유" in rejected.reason
    assert broker.get_positions()["005930"].quantity == 5

    # Explicit manual override sells cleanly when confirmed
    sold = trader.sell_symbol("005930", quantity=2, allow_long_term=True)
    assert sold.status == OrderStatus.FILLED
    assert sold.side == Side.SELL
    assert sold.quantity == 2
    assert broker.get_positions()["005930"].quantity == 3


def test_krx_tick_rounding_and_marketable_limit_clamping():
    from stockbot.krx_tick import compute_marketable_limit_price, krx_tick_size, round_to_krx_tick
    from stockbot.models import Side

    assert krx_tick_size(1_500) == 1
    assert krx_tick_size(3_600) == 5
    assert krx_tick_size(13_880) == 10
    assert krx_tick_size(36_000) == 50
    assert krx_tick_size(93_000) == 100
    assert krx_tick_size(250_000) == 500
    assert krx_tick_size(600_000) == 1_000

    # BUY +0.8% on 3,600 = 3,628.8 -> floored to 5 KRW tick = 3,625
    assert compute_marketable_limit_price("203650", 3_600, Side.BUY, 0.008) == 3_625.0
    # Clamped at KRX upper limit (상한가) so KIS never rejects
    assert compute_marketable_limit_price("203650", 3_600, Side.BUY, 0.02, upper_limit=3_610) == 3_610.0
    # SELL -0.8% on 93,000 = 92,256 -> ceiled to 100 KRW tick = 92,300
    assert compute_marketable_limit_price("064400", 93_000, Side.SELL, 0.008) == 92_300.0
    # Clamped at KRX lower limit (하한가)
    assert compute_marketable_limit_price("064400", 93_000, Side.SELL, 0.05, lower_limit=92_500) == 92_500.0
    assert round_to_krx_tick(19_996, "up") == 20_000


def test_kis_live_quote_refreshes_price_and_submits_limit_order(tmp_path):
    from stockbot.broker.kis import KISBroker

    calls = []

    def fake_http(method, url, headers, body=None, timeout=15.0):
        calls.append((method, url, headers.get("tr_id"), body))
        if "/oauth2/tokenP" in url:
            return {"access_token": "tok", "expires_in": 86400}
        if "/inquire-balance" in url:
            return {
                "rt_cd": "0",
                "output1": [],
                "output2": [{"dnca_tot_amt": "1000000", "tot_evlu_amt": "1000000"}],
            }
        if "/inquire-price" in url:
            # Real-time KIS quote is 10,200 (higher than stale scan price 10,000), upper limit 10,250
            return {
                "rt_cd": "0",
                "output": {
                    "stck_prpr": "10200",
                    "stck_mxpr": "10250",
                    "stck_llam": "7000",
                },
            }
        if "/order-cash" in url:
            return {"rt_cd": "0", "output": {"ODNO": "0001234567"}}
        return {}

    broker = KISBroker(
        app_key="k",
        app_secret="s",
        account_no="12345678-01",
        is_mock=False,
        token_cache_path=str(tmp_path / "kis_cache.json"),
        http_request_fn=fake_http,
        sleep_fn=lambda _s: None,
    )
    cfg = Config(broker="kis", dry_run=False, order_type="limit", slippage_pct=0.01)
    trader = DayTrader(
        config=cfg,
        broker=broker,
        data_provider=FakeDataProvider({"100001": 10_000.0}),
        screener=StubScreener({}),
    )

    # Pass stale scan price 10,000 -> broker refreshes to 10,200, +1% = 10,302 clamped to upper_limit 10,250
    rec = trader.buy_symbol("100001", price=10_000.0, name="급등주", quantity=5)
    assert rec.status == OrderStatus.PENDING
    order_calls = [c for c in calls if "/order-cash" in c[1]]
    assert len(order_calls) == 1
    order_body = order_calls[0][3]
    assert order_body["ORD_DVSN"] == "00"  # 지정가 (NOT 시장가 01)
    assert order_body["ORD_UNPR"] == "10250"  # Clamped to stck_mxpr
    assert order_body["ORD_QTY"] == "5"


def test_kis_market_screener_uses_nxt_at_0800_and_krx_at_0905():
    from stockbot.screener import KISMarketScreener, detect_krx_session

    assert detect_krx_session(datetime(2026, 12, 4, 8, 5, tzinfo=KST)) == "PRE_MARKET_NXT"
    assert detect_krx_session(datetime(2026, 12, 4, 8, 40, tzinfo=KST)) == "PRE_MARKET_NXT_AND_AUCTION"
    assert detect_krx_session(datetime(2026, 12, 4, 9, 5, tzinfo=KST)) == "REGULAR_KRX"
    assert detect_krx_session(datetime(2026, 12, 4, 17, 0, tzinfo=KST)) == "AFTER_MARKET_NXT"
    assert detect_krx_session(datetime(2026, 12, 5, 10, 0, tzinfo=KST)) == "CLOSED"

    calls = []

    class FakeKIS:
        is_mock = False

        def get_fluctuation_rank(self, market_code="J"):
            calls.append(("fluct", market_code))
            return [
                {
                    "stck_shrn_iscd": "203650",
                    "hts_kor_isnm": "드림시큐리티",
                    "stck_prpr": "3800",
                    "prdy_ctrt": "5.55",
                    "acml_vol": "150000",
                }
            ]

        def get_volume_rank(self, market_code="J"):
            calls.append(("vol", market_code))
            return []

        def get_expected_match_rank(self):
            calls.append(("exp", "J"))
            return [
                {
                    "stck_shrn_iscd": "356680",
                    "hts_kor_isnm": "엑스게이트",
                    "stck_prpr": "27000",
                    "prdy_ctrt": "4.45",
                    "acml_vol": "20000",
                }
            ]

    clock = [datetime(2026, 12, 4, 8, 5, tzinfo=KST)]
    screener = KISMarketScreener(
        kis_broker=FakeKIS(),
        enable_technical_analysis=False,
        now_fn=lambda: clock[0],
    )
    snap_0805 = screener.scan(top_n=5, label="08:00")
    assert snap_0805.source == "kis:PRE_MARKET_NXT"
    assert ("fluct", "NX") in calls and ("vol", "NX") in calls
    assert snap_0805.stocks[0].symbol == "203650"

    calls.clear()
    clock[0] = datetime(2026, 12, 4, 8, 40, tzinfo=KST)
    snap_0840 = screener.scan(top_n=5, label="08:40")
    assert snap_0840.source == "kis:PRE_MARKET_NXT_AND_AUCTION"
    assert ("exp", "J") in calls
    assert len(snap_0840.stocks) == 2

    calls.clear()
    clock[0] = datetime(2026, 12, 4, 9, 5, tzinfo=KST)
    snap_0905 = screener.scan(top_n=5, label="09:00")
    assert snap_0905.source == "kis:REGULAR_KRX"
    assert ("fluct", "J") in calls and ("vol", "J") in calls


def test_scheduled_scan_retries_when_0900_reset_returns_empty():
    class FlakyOpenScreener:
        def __init__(self):
            self.calls = 0

        def scan(self, top_n=10, label="manual", min_volume=None, min_return_pct=None):
            self.calls += 1
            if self.calls == 1:
                return ScanSnapshot(label=label, scanned_at=clock[0], stocks=[], source="kis:REGULAR_KRX")
            return ScanSnapshot(
                label=label,
                scanned_at=clock[0],
                stocks=[ScreenedStock("203650", "드림시큐리티", "KRX", 3800, 6.2, 500_000, score=0.9)],
                source="kis:REGULAR_KRX",
            )

    clock = [datetime(2026, 12, 4, 9, 0, 0, tzinfo=KST)]
    data = FakeDataProvider({"203650": 3800.0})
    broker = PaperBroker(initial_cash=1_000_000.0, price_source=data.get_price)
    flaky = FlakyOpenScreener()
    trader = DayTrader(
        config=Config(broker="paper", dry_run=False, scan_times=["08:00", "09:00"]),
        broker=broker,
        data_provider=data,
        screener=flaky,
        now_fn=lambda: clock[0],
    )

    # 09:00:00 -> empty reset, should NOT finalize scan yet
    res1 = trader.tick()
    assert "scan_retry:09:00" in res1["actions"]
    assert not trader.status_dict()["today"]["second_scan_done"]

    # 09:00:20 -> retries and gets real stocks + buys
    clock[0] = datetime(2026, 12, 4, 9, 0, 20, tzinfo=KST)
    res2 = trader.tick()
    assert "scan:09:00" in res2["actions"]
    assert trader.status_dict()["today"]["second_scan_done"] is True
    assert "203650" in broker.get_positions()


def test_kis_balance_cache_and_egw00215_retry(tmp_path):
    from stockbot.broker.kis import KISBroker, KISAPIError

    balance_calls = 0

    def fake_http(method, url, headers, body=None, timeout=15.0):
        nonlocal balance_calls
        if "/oauth2/tokenP" in url:
            return {"access_token": "tok", "expires_in": 86400}
        if "/inquire-balance" in url:
            balance_calls += 1
            if balance_calls == 1:
                raise KISAPIError('GET ... -> HTTP 500: {"rt_cd":"1","msg_cd":"EGW00215"}')
            return {
                "rt_cd": "0",
                "output1": [],
                "output2": [{"dnca_tot_amt": "1000000", "tot_evlu_amt": "1000000"}],
            }
        return {}

    broker = KISBroker(
        app_key="k",
        app_secret="s",
        account_no="12345678-01",
        is_mock=False,
        token_cache_path=str(tmp_path / "kis.json"),
        http_request_fn=fake_http,
        sleep_fn=lambda _s: None,
    )
    acct = broker.get_account()
    assert acct.cash == 1_000_000.0
    assert balance_calls == 2  # 1 failed EGW00215 + 1 retry succeeded

    # Immediate get_positions() reuses cached balance -> NO extra TTTC8434R call
    pos = broker.get_positions()
    assert pos == {}
    assert balance_calls == 2


def test_kis_holiday_calendar_caches_and_skips_weekday_holidays(tmp_path):
    from stockbot.broker.kis import KISBroker

    holiday_calls = 0

    def fake_http(method, url, headers, body=None, timeout=15.0):
        nonlocal holiday_calls
        if "/oauth2/tokenP" in url:
            return {"access_token": "tok", "expires_in": 86400}
        if "/chk-holiday" in url:
            holiday_calls += 1
            return {
                "rt_cd": "0",
                "output": [
                    {"bass_dt": "20261224", "bzdy_yn": "Y", "opnd_yn": "Y"},
                    {"bass_dt": "20261225", "bzdy_yn": "N", "opnd_yn": "N"},  # Christmas (Fri)
                    {"bass_dt": "20261231", "bzdy_yn": "Y", "opnd_yn": "N"},  # Year-end KRX holiday (Thu)
                ],
            }
        if "/inquire-price" in url:
            return {"rt_cd": "0", "output": {"stck_prpr": "190900", "prdy_ctrt": "0.0"}}
        return {}

    broker = KISBroker(
        app_key="k",
        app_secret="s",
        account_no="12345678-01",
        is_mock=False,
        token_cache_path=str(tmp_path / "kis.json"),
        http_request_fn=fake_http,
        sleep_fn=lambda _s: None,
    )
    assert broker.is_market_open_day("2026-12-24") is True
    assert broker.is_market_open_day("2026-12-25") is False
    assert broker.is_market_open_day("2026-12-31") is False
    assert holiday_calls == 1  # All 3 dates served from a single CTCA0903R response

    # Friday 2026-12-25 09:05 KST -> holiday_skip, no scans/orders
    clock = [datetime(2026, 12, 25, 9, 5, tzinfo=KST)]
    trader = DayTrader(
        config=Config(broker="kis", dry_run=False),
        broker=broker,
        data_provider=FakeDataProvider({"005930": 190900.0}),
        screener=StubScreener({}),
        now_fn=lambda: clock[0],
    )
    res = trader.tick()
    assert res["actions"] == ["holiday_skip"]
    assert trader.status_dict()["today"]["is_trading_day"] is False
    assert trader.get_realtime_quote("005930")["session"] == "HOLIDAY_CLOSED"


def test_max_return_pct_filters_out_overextended_stocks():
    from stockbot.screener import KISMarketScreener

    class FakeKIS:
        is_mock = False

        def get_fluctuation_rank(self, market_code="J"):
            return [
                {"stck_shrn_iscd": "111111", "hts_kor_isnm": "과열종목", "stck_prpr": "10000", "prdy_ctrt": "24.5", "acml_vol": "500000"},
                {"stck_shrn_iscd": "222222", "hts_kor_isnm": "적정급등", "stck_prpr": "10000", "prdy_ctrt": "8.2", "acml_vol": "500000"},
            ]

        def get_volume_rank(self, market_code="J"):
            return []

    screener = KISMarketScreener(
        kis_broker=FakeKIS(),
        min_return_pct=2.0,
        max_return_pct=15.0,
        enable_technical_analysis=False,
        now_fn=lambda: datetime(2026, 12, 4, 9, 7, tzinfo=KST),
    )
    snap = screener.scan(top_n=10, label="09:07")
    syms = [s.symbol for s in snap.stocks]
    assert "222222" in syms
    assert "111111" not in syms


def test_stop_loss_and_eod_use_market_while_tp_uses_limit_and_unfilled_buy_cancels(tmp_path):
    from stockbot.broker.kis import KISBroker

    order_bodies = []
    cancel_bodies = []
    state = {"price": 10_000, "held_qty": 0, "open_orders": []}

    def fake_http(method, url, headers, body=None, timeout=15.0):
        if "/oauth2/tokenP" in url:
            return {"access_token": "tok", "expires_in": 86400}
        if "/chk-holiday" in url:
            return {"rt_cd": "0", "output": [{"bass_dt": "20261204", "bzdy_yn": "Y", "opnd_yn": "Y"}]}
        if "/inquire-balance" in url:
            out1 = (
                [
                    {
                        "pdno": "100001",
                        "prdt_name": "테스트주",
                        "hldg_qty": str(state["held_qty"]),
                        "pchs_avg_pric": "10000",
                        "prpr": str(state["price"]),
                    }
                ]
                if state["held_qty"] > 0
                else []
            )
            return {
                "rt_cd": "0",
                "output1": out1,
                "output2": [{"dnca_tot_amt": "1000000", "tot_evlu_amt": "1000000"}],
            }
        if "/inquire-price" in url:
            return {
                "rt_cd": "0",
                "output": {"stck_prpr": str(state["price"]), "stck_mxpr": "13000", "stck_llam": "7000"},
            }
        if "/order-cash" in url:
            order_bodies.append((headers.get("tr_id"), dict(body or {})))
            return {"rt_cd": "0", "output": {"ODNO": "000999", "KRX_FWDG_ORD_ORGNO": "91252"}}
        if "/inquire-psbl-rvsecncl" in url:
            return {"rt_cd": "0", "output": list(state["open_orders"])}
        if "/order-rvsecncl" in url:
            cancel_bodies.append(dict(body or {}))
            state["open_orders"] = []
            return {"rt_cd": "0", "output": {}}
        return {}

    clock = [datetime(2026, 12, 4, 9, 7, 0, tzinfo=KST)]
    broker = KISBroker(
        app_key="k",
        app_secret="s",
        account_no="12345678-01",
        is_mock=False,
        token_cache_path=str(tmp_path / "kis.json"),
        http_request_fn=fake_http,
        sleep_fn=lambda _s: None,
    )
    cfg = Config(
        broker="kis",
        dry_run=False,
        order_type="limit",
        slippage_pct=0.008,
        unfilled_cancel_seconds=60,
    )
    trader = DayTrader(
        config=cfg,
        broker=broker,
        data_provider=FakeDataProvider({"100001": 10_000.0}),
        screener=StubScreener({}),
        now_fn=lambda: clock[0],
    )

    # 1) BUY uses LIMIT (ORD_DVSN=00) and tracks pending order for 60s auto-cancel
    buy_rec = trader.buy_symbol("100001", price=10_000.0, name="테스트주", quantity=5)
    assert buy_rec.status == OrderStatus.PENDING
    assert order_bodies[-1][1]["ORD_DVSN"] == "00"

    # Simulate order still unfilled at 30s -> should NOT cancel yet
    state["open_orders"] = [
        {"odno": "000999", "ord_gno_brno": "91252", "pdno": "100001", "prdt_name": "테스트주", "sll_buy_dvsn_cd": "02", "psbl_qty": "5", "ord_unpr": "10080"}
    ]
    clock[0] = datetime(2026, 12, 4, 9, 7, 30, tzinfo=KST)
    assert trader.cancel_stale_buy_orders() == []

    # At 65s -> auto-cancels with orgno=91252 and removes unfilled symbol from day_symbols
    clock[0] = datetime(2026, 12, 4, 9, 8, 5, tzinfo=KST)
    cancelled = trader.cancel_stale_buy_orders()
    assert len(cancelled) == 1
    assert cancelled[0].status == OrderStatus.CANCELLED
    assert cancel_bodies[-1]["ORGN_ODNO"] == "000999"
    assert cancel_bodies[-1]["KRX_FWDG_ORD_ORGNO"] == "91252"
    assert "100001" not in trader.day_symbols

    # 2) Simulate filled position: TAKE_PROFIT (+5%) uses LIMIT (00), STOP_LOSS (-3%) uses MARKET (01), EOD uses MARKET (01)
    trader.day_symbols["100001"] = "테스트주"
    state["held_qty"] = 5
    state["price"] = 10_600  # +6% -> TP
    broker.invalidate_balance_cache()
    tp_recs = trader.monitor_positions()
    assert len(tp_recs) == 1
    assert order_bodies[-1][1]["ORD_DVSN"] == "00"

    trader.day_symbols["100001"] = "테스트주"
    state["price"] = 9_600  # -4% -> SL
    broker.invalidate_balance_cache()
    sl_recs = trader.monitor_positions()
    assert len(sl_recs) == 1
    assert order_bodies[-1][1]["ORD_DVSN"] == "01"

    trader.day_symbols["100001"] = "테스트주"
    state["price"] = 10_100
    broker.invalidate_balance_cache()
    eod_recs = trader.liquidate_day_positions()
    assert len(eod_recs) == 1
    assert order_bodies[-1][1]["ORD_DVSN"] == "01"








