from __future__ import annotations

from stockbot.kr_etf_trader import KREtfConfig
from stockbot.quarterly_sector_review import evaluate_quarterly_rotation


def _trend_series(start: float, end: float, n: int = 210) -> list[float]:
    step = (end - start) / max(1, n - 1)
    return [start + i * step for i in range(n)]


def test_quarterly_review_evaluates_all_sectors_equally_and_caps_swaps():
    # Even core-like sectors (SOXX, GLDM, XLE) are eligible for exit when below 200MA
    active = ["QQQM", "SOXX", "GLDM", "XLE"]
    master = {
        "QQQM": "NASDAQ",
        "SOXX": "Semis",
        "GLDM": "Gold",
        "XLE": "Energy",
        "SLV": "Silver",
        "IGV": "Software",
        "COPX": "Copper",
    }
    series = {
        "QQQM": _trend_series(100, 125),  # strong uptrend (above 200MA)
        "SOXX": _trend_series(120, 85),   # weak #1 (below 200MA)
        "GLDM": _trend_series(115, 90),   # weak #2 (below 200MA)
        "XLE":  _trend_series(110, 95),   # weak #3 (below 200MA) -> 3 weak, but capped at max 2!
        "SLV":  _trend_series(100, 145),  # reserve #1
        "IGV":  _trend_series(100, 130),  # reserve #2
        "COPX": _trend_series(100, 120),  # reserve #3
    }

    res = evaluate_quarterly_rotation(
        active_symbols=active,
        master_pool=master,
        closes_fn=lambda s: series[s],
        max_replacements=2,
    )
    swaps = res["swaps"]
    assert len(swaps) == 2
    # Worst 2 below-200MA sectors (SOXX, GLDM) replaced by top 2 reserve leaders (SLV, IGV)
    assert [s["out_symbol"] for s in swaps] == ["SOXX", "GLDM"]
    assert [s["in_symbol"] for s in swaps] == ["SLV", "IGV"]
    assert res["proposed_universe"] == ["QQQM", "XLE", "SLV", "IGV"]

    # Next quarter: retired SOXX recovers strongly above 200MA and XLE remains weak -> SOXX re-enters!
    series["SOXX"] = _trend_series(90, 150)
    res_q2 = evaluate_quarterly_rotation(
        active_symbols=res["proposed_universe"],
        master_pool=master,
        closes_fn=lambda s: series[s],
        max_replacements=2,
    )
    assert len(res_q2["swaps"]) == 1
    assert res_q2["swaps"][0]["out_symbol"] == "XLE"
    assert res_q2["swaps"][0]["in_symbol"] == "SOXX"


def test_kr_etf_config_reads_custom_universe_from_env(monkeypatch):
    monkeypatch.setenv("KR_ETF_UNIVERSE", "449450:PLUS K방산,434730:HANARO 원자력,396500")
    cfg = KREtfConfig.from_env()
    assert list(cfg.universe.keys()) == ["449450", "434730", "396500"]
    assert cfg.universe["434730"] == "HANARO 원자력"
    assert cfg.universe["396500"] == "TIGER 반도체TOP10"
