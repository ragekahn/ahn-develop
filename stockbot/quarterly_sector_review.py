"""Quarterly Sector Rotation Review (KR ETF R7 & US 1x R8).

Evaluates ALL active sector ETFs on equal footing (no sacred/fixed core sectors)
while capping quarterly churn to at most ``max_replacements`` (default: 2) swaps:

  * **Exit rule**: ``price < 200MA`` AND bottom 6-month (126d) return among active ETFs.
  * **Entry rule**: Reserve-pool 1x ETF with ``price >= 200MA`` AND positive 3m+6m
    composite trend, ranked highest.
  * **Re-entry allowed**: Any retired ETF remains in the reserve pool and can be
    promoted back in a future quarter once it reclaims 200MA and leads in trend.

Usage:
    .venv/bin/python -m stockbot.quarterly_sector_review --market all
    .venv/bin/python -m stockbot.quarterly_sector_review --market us
    .venv/bin/python -m stockbot.quarterly_sector_review --market kr
"""
from __future__ import annotations

import argparse
import json
import os
import urllib.parse
import urllib.request
from dataclasses import asdict, dataclass
from typing import Callable, Dict, List, Optional, Sequence, Tuple

from .http_utils import urlopen as _urlopen
from .kr_etf_trader import DEFAULT_ETF_UNIVERSE, KREtfConfig
from .us_soxl_server import load_us_env
from .us_soxl_trader import DEFAULT_US_ROTATION_UNIVERSE, USSoxlConfig

_USER_AGENT = "Mozilla/5.0 (compatible; stockbot-quarterly/1.0)"

# Pre-verified 1x high-liquidity US ETF master pool (all KIS exchange-mapped)
US_MASTER_POOL: Dict[str, str] = {
    "QQQM": "Invesco NASDAQ 100",
    "SOXX": "iShares Semiconductor",
    "CIBR": "First Trust Cybersecurity",
    "XBI": "SPDR S&P Biotech",
    "IGV": "iShares Expanded Tech-Software",
    "XLC": "Communication Services",
    "URA": "Global X Uranium/Nuclear",
    "XLE": "Energy Select Sector",
    "XLI": "Industrial Select Sector",
    "XLF": "Financial Select Sector",
    "PAVE": "Global X US Infrastructure",
    "GLDM": "SPDR Gold MiniShares",
    "SLV": "iShares Silver Trust",
    "GDX": "VanEck Gold Miners",
    "COPX": "Global X Copper Miners",
}

# 1x non-leveraged KRX sector ETF master pool (zero leverage deposit rule)
KR_MASTER_POOL: Dict[str, str] = {
    **DEFAULT_ETF_UNIVERSE,
    "465580": "ACE 미국빅테크TOP7 Plus",
    "445290": "KODEX 로봇액티브",
    "434730": "HANARO 원자력iSelect",
    "228790": "TIGER 화장품",
    "228800": "TIGER 여행레저",
    "139260": "TIGER 200 IT",
    "091180": "KODEX 자동차",
    "140710": "KODEX 운송",
    "453850": "ACE 인도Nifty50",
    "411060": "ACE KRX금현물",
}


@dataclass
class SectorEval:
    symbol: str
    name: str
    is_active: bool
    price: float
    ma200: float
    above_ma200: bool
    ret_3m_pct: float
    ret_6m_pct: float
    trend_score: float


@dataclass
class SwapProposal:
    out_symbol: str
    out_name: str
    out_ret_6m_pct: float
    in_symbol: str
    in_name: str
    in_ret_6m_pct: float
    in_trend_score: float


def fetch_daily_closes_1y(symbol: str, is_kr: bool = False, timeout: float = 12.0) -> List[float]:
    yahoo_sym = f"{symbol}.KS" if (is_kr and not symbol.endswith((".KS", ".KQ"))) else symbol
    url = (
        f"https://query1.finance.yahoo.com/v8/finance/chart/{urllib.parse.quote(yahoo_sym)}"
        "?range=1y&interval=1d"
    )
    req = urllib.request.Request(url, headers={"User-Agent": _USER_AGENT})
    with _urlopen(req, timeout=timeout) as resp:
        payload = json.loads(resp.read().decode("utf-8"))
    res = (payload.get("chart") or {}).get("result") or []
    if not res:
        raise RuntimeError(f"Empty Yahoo 1y closes for {yahoo_sym}")
    closes = ((res[0].get("indicators") or {}).get("quote") or [{}])[0].get("close") or []
    return [float(c) for c in closes if c is not None and c > 0]


def evaluate_quarterly_rotation(
    active_symbols: Sequence[str],
    master_pool: Dict[str, str],
    closes_fn: Callable[[str], List[float]],
    max_replacements: int = 2,
    ma_days: int = 200,
) -> Dict[str, object]:
    """Evaluate all active & reserve ETFs equally and propose up to ``max_replacements`` swaps."""
    active_set = [s.strip().upper() for s in active_symbols if s.strip()]
    active_lookup = set(active_set)
    all_syms = list(dict.fromkeys(active_set + [s.strip().upper() for s in master_pool.keys()]))

    evals: List[SectorEval] = []
    errors: Dict[str, str] = {}
    for sym in all_syms:
        name = master_pool.get(sym, sym)
        try:
            closes = closes_fn(sym)
            if len(closes) < max(ma_days, 127):
                errors[sym] = f"insufficient bars ({len(closes)})"
                continue
            px = float(closes[-1])
            ma200 = sum(closes[-ma_days:]) / ma_days
            ret_3m = ((px / closes[-64]) - 1.0) * 100.0
            ret_6m = ((px / closes[-127]) - 1.0) * 100.0
            trend_score = 0.5 * ret_3m + 0.5 * ret_6m
            evals.append(
                SectorEval(
                    symbol=sym,
                    name=name,
                    is_active=sym in active_lookup,
                    price=round(px, 2),
                    ma200=round(ma200, 2),
                    above_ma200=(px >= ma200),
                    ret_3m_pct=round(ret_3m, 2),
                    ret_6m_pct=round(ret_6m, 2),
                    trend_score=round(trend_score, 2),
                )
            )
        except Exception as exc:
            errors[sym] = str(exc)[:120]

    active_evals = sorted(
        [e for e in evals if e.is_active],
        key=lambda e: (e.above_ma200, e.ret_6m_pct),
    )
    reserve_evals = sorted(
        [e for e in evals if not e.is_active],
        key=lambda e: (e.above_ma200, e.trend_score),
        reverse=True,
    )

    # Exit candidates: strictly below 200MA, worst 6m return first (no sacred core!)
    exit_candidates = [e for e in active_evals if not e.above_ma200]
    # Entry candidates: strictly above 200MA with positive 3m+6m composite trend
    entry_candidates = [e for e in reserve_evals if e.above_ma200 and e.trend_score > 0.0]

    swaps: List[SwapProposal] = []
    limit = max(0, int(max_replacements))
    for out_e, in_e in zip(exit_candidates[:limit], entry_candidates[:limit]):
        if in_e.trend_score > out_e.trend_score:
            swaps.append(
                SwapProposal(
                    out_symbol=out_e.symbol,
                    out_name=out_e.name,
                    out_ret_6m_pct=out_e.ret_6m_pct,
                    in_symbol=in_e.symbol,
                    in_name=in_e.name,
                    in_ret_6m_pct=in_e.ret_6m_pct,
                    in_trend_score=in_e.trend_score,
                )
            )

    out_syms = {s.out_symbol for s in swaps}
    new_universe = [s for s in active_set if s not in out_syms] + [s.in_symbol for s in swaps]
    return {
        "active": [asdict(e) for e in active_evals],
        "reserve": [asdict(e) for e in reserve_evals],
        "swaps": [asdict(s) for s in swaps],
        "proposed_universe": new_universe,
        "errors": errors,
    }


def _print_report(title: str, result: Dict[str, object]) -> None:
    print(f"\n=== {title} ===")
    print("[현재 활성 8종 — 200MA & 6개월 수익률 하위순]")
    for e in result["active"]:  # type: ignore[index]
        flag = "OK  " if e["above_ma200"] else "WEAK"
        print(
            f"  [{flag}] {e['symbol']:6s} ({e['name']:<24s}) | "
            f"px={e['price']:8.2f} / 200MA={e['ma200']:8.2f} | 3m={e['ret_3m_pct']:+6.1f}% | 6m={e['ret_6m_pct']:+6.1f}%"
        )
    print("[예비 후보군 상위 5종]")
    for e in list(result["reserve"])[:5]:  # type: ignore[index]
        flag = "OK  " if e["above_ma200"] else "WEAK"
        print(
            f"  [{flag}] {e['symbol']:6s} ({e['name']:<24s}) | "
            f"px={e['price']:8.2f} / 200MA={e['ma200']:8.2f} | 3m={e['ret_3m_pct']:+6.1f}% | 6m={e['ret_6m_pct']:+6.1f}% | score={e['trend_score']:+6.1f}"
        )
    swaps = result["swaps"]  # type: ignore[index]
    if swaps:
        print(f"[권장 교체안 (최대 2건): {len(swaps)}건]")
        for s in swaps:
            print(
                f"  OUT {s['out_symbol']}({s['out_name']}, 6m {s['out_ret_6m_pct']:+.1f}%) "
                f"-> IN {s['in_symbol']}({s['in_name']}, 6m {s['in_ret_6m_pct']:+.1f}%, score {s['in_trend_score']:+.1f})"
            )
    else:
        print("[권장 교체안] 교체 대상 없음 (전 활성 섹터가 200MA 이상 유지 중)")


def main() -> None:
    parser = argparse.ArgumentParser(description="Quarterly sector rotation review (KR & US)")
    parser.add_argument("--market", choices=["all", "us", "kr"], default="all")
    parser.add_argument("--max-replacements", type=int, default=2)
    args = parser.parse_args()

    if args.market in ("all", "us"):
        load_us_env(".env.us")
        us_cfg = USSoxlConfig.from_env()
        us_res = evaluate_quarterly_rotation(
            active_symbols=us_cfg.rotation_universe,
            master_pool=US_MASTER_POOL,
            closes_fn=lambda s: fetch_daily_closes_1y(s, is_kr=False),
            max_replacements=args.max_replacements,
        )
        _print_report("US 1x R8 분기 섹터 점검 (전 종목 동일 기준)", us_res)

    if args.market in ("all", "kr"):
        kr_cfg = KREtfConfig.from_env()
        kr_res = evaluate_quarterly_rotation(
            active_symbols=list(kr_cfg.universe.keys()),
            master_pool=KR_MASTER_POOL,
            closes_fn=lambda s: fetch_daily_closes_1y(s, is_kr=True),
            max_replacements=args.max_replacements,
        )
        _print_report("KR ETF R7 분기 섹터 점검 (전 종목 동일 기준)", kr_res)


if __name__ == "__main__":
    main()
