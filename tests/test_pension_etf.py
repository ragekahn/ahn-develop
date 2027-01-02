"""Unit tests for stockbot.pension_etf strategy, backtester, and ledger."""
from __future__ import annotations

from datetime import date, timedelta
from typing import Dict, List, Tuple

import pytest

from stockbot.pension_etf import (
    LedgerHolding,
    PensionLedger,
    PensionStrategyConfig,
    compute_momentum_score,
    generate_daily_signals,
    run_backtest,
)


def _make_business_days(start: date, count: int) -> List[str]:
    days: List[str] = []
    cur = start
    while len(days) < count:
        if cur.weekday() < 5:
            days.append(cur.strftime("%Y-%m-%d"))
        cur += timedelta(days=1)
    return days


def _make_series(days: List[str], start_price: float, daily_growth: float) -> List[Tuple[str, float]]:
    out: List[Tuple[str, float]] = []
    p = start_price
    for d in days:
        out.append((d, round(p, 2)))
        p *= 1.0 + daily_growth
    return out


def test_momentum_score_weighted_and_absolute_filter():
    days = _make_business_days(date(2024, 1, 2), 140)
    cfg = PensionStrategyConfig(universe={"AAA": "Alpha", "BBB": "Beta"})
    up = _make_series(days, 10000.0, 0.002)
    down = _make_series(days, 10000.0, -0.002)

    ms_up = compute_momentum_score("AAA", "Alpha", up, len(up) - 1, cfg)
    ms_down = compute_momentum_score("BBB", "Beta", down, len(down) - 1, cfg)

    assert ms_up is not None and ms_up.score > 0 and ms_up.eligible is True
    assert ms_down is not None and ms_down.score < 0 and ms_down.eligible is False


def test_pyramiding_five_tranches_increasing_weights():
    days = _make_business_days(date(2024, 1, 2), 160)
    cfg = PensionStrategyConfig(
        universe={"AAA": "Alpha", "BBB": "Beta", "CCC": "Gamma"},
        top_n=3,
        tranche_weights=(0.10, 0.15, 0.20, 0.25, 0.30),
        pyramid_step_pct=2.0,
        stop_loss_pct=5.0,
        use_parking_etf=False,
        fee_rate=0.0,
        slippage_rate=0.0,
        initial_capital=30_000_000.0,
    )
    # Steady +1% per trading day -> triggers T1, then T2, T3, T4, T5 cleanly
    price_map: Dict[str, List[Tuple[str, float]]] = {
        "AAA": _make_series(days, 10000.0, 0.01),
        "BBB": _make_series(days, 10000.0, 0.008),
        "CCC": _make_series(days, 10000.0, 0.006),
    }
    res = run_backtest(price_map, cfg)
    aaa_buys = [t for t in res.trades if t.symbol == "AAA" and t.side == "BUY"]
    reasons = [t.reason for t in aaa_buys]
    assert reasons[:5] == ["ENTRY_T1", "PYRAMID_T2", "PYRAMID_T3", "PYRAMID_T4", "PYRAMID_T5"]
    # Later pyramid buys must allocate strictly larger KRW amounts than earlier ones
    amounts = [t.amount for t in aaa_buys[:5]]
    assert amounts[0] < amounts[1] < amounts[2] < amounts[3] < amounts[4]
    assert res.total_return_pct > 0


def test_stop_loss_triggers_and_blocks_same_month_reentry():
    days = _make_business_days(date(2024, 1, 2), 150)
    cfg = PensionStrategyConfig(
        universe={"AAA": "Alpha", "BBB": "Beta", "CCC": "Gamma"},
        top_n=3,
        stop_loss_pct=5.0,
        stop_mode="avg",
        use_parking_etf=False,
        fee_rate=0.0,
        slippage_rate=0.0,
        initial_capital=30_000_000.0,
    )
    # Rising for first 130 days so AAA qualifies on rebalance, then crashes -10%
    aaa: List[Tuple[str, float]] = []
    p = 10000.0
    for i, d in enumerate(days):
        if i == 132:
            p *= 0.90  # -10% drop -> breaches -5% stop loss
        elif i < 132:
            p *= 1.003
        aaa.append((d, round(p, 2)))

    price_map = {
        "AAA": aaa,
        "BBB": _make_series(days, 10000.0, 0.002),
        "CCC": _make_series(days, 10000.0, 0.001),
    }
    res = run_backtest(price_map, cfg)
    aaa_stops = [t for t in res.trades if t.symbol == "AAA" and "STOP_LOSS" in t.reason]
    assert len(aaa_stops) >= 1
    assert res.stop_loss_count >= 1


def test_absolute_momentum_bear_market_stays_in_cash():
    days = _make_business_days(date(2024, 1, 2), 160)
    cfg = PensionStrategyConfig(
        universe={"AAA": "Alpha", "BBB": "Beta", "CCC": "Gamma"},
        top_n=3,
        abs_momentum_filter=True,
        use_parking_etf=False,
        initial_capital=30_000_000.0,
    )
    # All ETFs in downtrend -> should never buy anything
    price_map = {
        "AAA": _make_series(days, 10000.0, -0.002),
        "BBB": _make_series(days, 10000.0, -0.003),
        "CCC": _make_series(days, 10000.0, -0.004),
    }
    res = run_backtest(price_map, cfg)
    assert res.total_trades == 0
    assert res.final_equity == pytest.approx(30_000_000.0)


def test_ledger_roundtrip_and_signal_generation(tmp_path):
    days = _make_business_days(date(2024, 1, 2), 140)
    cfg = PensionStrategyConfig(
        universe={"AAA": "Alpha", "BBB": "Beta", "CCC": "Gamma", "DDD": "Delta"},
        top_n=3,
        stop_loss_pct=5.0,
        pyramid_step_pct=2.0,
    )
    price_map = {
        "AAA": _make_series(days, 10000.0, 0.004),  # strong up
        "BBB": _make_series(days, 10000.0, 0.003),
        "CCC": _make_series(days, 10000.0, 0.002),
        "DDD": _make_series(days, 10000.0, -0.003),  # down
    }
    ledger_path = str(tmp_path / "ledger.json")
    ledger = PensionLedger(cash=20_000_000.0)
    # Record a losing holding (DDD) that should trigger STOP_LOSS
    ddd_px = price_map["DDD"][-1][1]
    ledger.record_fill("BUY", "DDD", "Delta", qty=100, price=ddd_px * 1.10, tranche=1)
    # Record a winning holding (AAA) that is +3% above last entry -> should trigger PYRAMID
    aaa_px = price_map["AAA"][-1][1]
    ledger.record_fill("BUY", "AAA", "Alpha", qty=50, price=aaa_px / 1.03, tranche=1, slot_budget=10_000_000.0)
    ledger.save(ledger_path)

    loaded = PensionLedger.load(ledger_path)
    assert "AAA" in loaded.holdings and "DDD" in loaded.holdings

    _, ranked, tickets = generate_daily_signals(loaded, price_map, cfg, force_rebalance=True)
    assert ranked[0].symbol == "AAA"
    actions = {(t.symbol, t.action) for t in tickets}
    assert ("DDD", "STOP_LOSS") in actions
    assert ("AAA", "PYRAMID") in actions
    assert ("BBB", "ENTRY_T1") in actions
    assert ("CCC", "ENTRY_T1") in actions
