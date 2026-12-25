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


def test_quarterly_manager_telegram_approval_flow_and_min_quarter(tmp_path):
    from datetime import datetime
    from zoneinfo import ZoneInfo
    from stockbot.quarterly_sector_review import QuarterlyReviewManager

    KST = ZoneInfo("Asia/Seoul")
    us_env = tmp_path / ".env.us"
    kr_env = tmp_path / ".env"
    us_env.write_text("US_KIS_APP_KEY=SECRET_STAY\nUS_ROTATION_UNIVERSE=QQQM,SOXX,GLDM,XLE\n", encoding="utf-8")
    kr_env.write_text("KIS_APP_KEY=KR_SECRET\n", encoding="utf-8")

    restarted = []
    cur_now = [datetime(2026, 12, 26, 10, 0, tzinfo=KST)]  # 2026Q4 -> before min_quarter 2027Q1

    us_series = {
        "QQQM": _trend_series(100, 125),
        "SOXX": _trend_series(120, 80),   # weak -> OUT
        "GLDM": _trend_series(100, 115),
        "XLE": _trend_series(100, 110),
        "IGV": _trend_series(100, 140),   # strong reserve -> IN
    }
    kr_series = {
        "449450": _trend_series(100, 120),
        "466920": _trend_series(100, 115),
        "396500": _trend_series(120, 75),  # weak -> OUT
        "487240": _trend_series(100, 110),
        "305720": _trend_series(100, 108),
        "244580": _trend_series(100, 107),
        "138540": _trend_series(100, 106),
        "091170": _trend_series(100, 105),
        "140710": _trend_series(100, 135),  # strong reserve -> IN
    }

    mgr = QuarterlyReviewManager(
        state_path=str(tmp_path / "qstate.json"),
        us_env_path=str(us_env),
        kr_env_path=str(kr_env),
        min_quarter="2027Q1",
        now_fn=lambda: cur_now[0],
        us_closes_fn=lambda s: us_series.get(s, _trend_series(100, 95)),
        kr_closes_fn=lambda s: kr_series.get(s, _trend_series(100, 95)),
        restart_fn=lambda lbl: (restarted.append(lbl) or True, f"{lbl} ok"),
    )

    # 1) 2026Q4 skipped automatically
    assert mgr.run_review(force=False) is None

    # 2) 2027Q1 quarter-end (Mar 26, 2027) triggers Telegram proposal once
    cur_now[0] = datetime(2027, 3, 26, 10, 0, tzinfo=KST)
    msg = mgr.run_review(force=False)
    assert msg is not None
    assert "2027Q1" in msg
    assert "OUT SOXX" in msg and "IN IGV" in msg
    assert "OUT 396500" in msg and "IN 140710" in msg
    assert "/qreview approve all" in msg
    # Does NOT modify env before user approval!
    assert "SOXX" in us_env.read_text(encoding="utf-8")
    assert restarted == []
    # Second scheduled check in same quarter does not spam
    assert mgr.run_review(force=False) is None

    # 3) User approves via Telegram command -> updates env preserving secrets & restarts both services
    reply = mgr.handle_command("/qreview approve all")
    assert reply is not None and "승인·반영 완료" in reply
    us_txt = us_env.read_text(encoding="utf-8")
    kr_txt = kr_env.read_text(encoding="utf-8")
    assert "US_KIS_APP_KEY=SECRET_STAY" in us_txt
    assert "US_ROTATION_UNIVERSE=QQQM,GLDM,XLE,IGV" in us_txt
    assert "KIS_APP_KEY=KR_SECRET" in kr_txt
    assert "140710:KODEX 운송" in kr_txt
    assert restarted == ["com.stockbot.ussoxl", "com.stockbot.kretf"]

