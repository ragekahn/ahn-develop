"""Pension ETF Top-3 Momentum Rotation + 5-Tranche Pyramiding Strategy, Backtester & CLI.

Designed for Korean pension accounts (연금저축 / IRP) trading domestic-listed
domestic & overseas ETFs without brokerage API order execution:
  1. Monthly evaluation (first trading day of each month):
     - Rank curated ETF universe by 1M/3M/6M weighted momentum score.
     - Absolute momentum filter: only ETFs with score > 0 qualify; unfilled
       slots stay in cash / KOFR parking ETF (423160).
     - Rotate into Top-3 qualified ETFs (exit dropped holdings, enter new ones
       at Tranche 1).
  2. 5-Tranche Pyramiding (초반 작게, 후반 불타기):
     - Default tranche weights: [10%, 15%, 20%, 25%, 30%] of each slot (1/3 equity).
     - Next tranche triggers when price rises >= +2.0% above the previous fill price.
  3. Risk Defense (-5% Stop-Loss):
     - Exit 100% if price drops >= 5.0% below avg entry price (or peak price in
       trailing mode), and block re-entry until the next monthly evaluation.

Usage:
    .venv/bin/python -m stockbot.pension_etf backtest --range 3y
    .venv/bin/python -m stockbot.pension_etf backtest --range 3y --compare
    .venv/bin/python -m stockbot.pension_etf rank
    .venv/bin/python -m stockbot.pension_etf signal
    .venv/bin/python -m stockbot.pension_etf ledger show
"""
from __future__ import annotations

import argparse
import concurrent.futures
import json
import math
import os
import sys
import time
import urllib.parse
import urllib.request
from dataclasses import asdict, dataclass, field
from datetime import datetime
from typing import Any, Dict, List, Optional, Sequence, Tuple
from zoneinfo import ZoneInfo

from .http_utils import urlopen as _urlopen
from .state_utils import atomic_write_json

_KST = ZoneInfo("Asia/Seoul")
_USER_AGENT = "Mozilla/5.0 (compatible; stockbot-pension-etf/1.0)"

DEFAULT_SAFE_SYMBOL = "423160"
DEFAULT_SAFE_NAME = "KODEX KOFR금리액티브(합성)"

DEFAULT_PENSION_UNIVERSE: Dict[str, str] = {
    # 미국 대표 지수 & 빅테크
    "360750": "TIGER 미국S&P500",
    "133690": "TIGER 미국나스닥100",
    "381170": "TIGER 미국테크TOP10 INDXX",
    "381180": "TIGER 미국필라델피아반도체나스닥",
    "458730": "TIGER 미국배당다우존스",
    # AI / 반도체 / 전력
    "0173Y0": "KODEX 미국AI광통신네트워크",
    "0174B0": "KoAct 글로벌AI메모리반도체액티브",
    "455850": "SOL AI반도체소부장",
    "487230": "KODEX 미국AI전력핵심인프라",
    "487240": "KODEX AI전력핵심설비",
    "396500": "TIGER 반도체TOP10",
    # 국내 대표 지수 & 섹터
    "069500": "KODEX 200",
    "449450": "PLUS K방산",
    "466920": "SOL 조선TOP3플러스",
    "305720": "KODEX 2차전지산업",
    "244580": "KODEX 바이오",
    "138540": "TIGER 현대차그룹+펀더멘털",
    "091170": "KODEX 은행",
    # 글로벌 주식
    "371460": "TIGER 차이나전기차SOLACTIVE",
    "241180": "TIGER 일본니케이225",
}

DEFAULT_TRANCHE_WEIGHTS: Tuple[float, ...] = (0.10, 0.15, 0.20, 0.25, 0.30)
DEFAULT_MOMENTUM_WEIGHTS: Tuple[float, float, float] = (0.40, 0.35, 0.25)  # 1M, 3M, 6M


@dataclass
class PensionStrategyConfig:
    universe: Dict[str, str] = field(default_factory=lambda: dict(DEFAULT_PENSION_UNIVERSE))
    safe_symbol: str = DEFAULT_SAFE_SYMBOL
    safe_name: str = DEFAULT_SAFE_NAME
    top_n: int = 3
    lookback_1m: int = 21
    lookback_3m: int = 63
    lookback_6m: int = 126
    momentum_weights: Tuple[float, float, float] = DEFAULT_MOMENTUM_WEIGHTS
    abs_momentum_filter: bool = True
    tranche_weights: Tuple[float, ...] = DEFAULT_TRANCHE_WEIGHTS
    pyramid_step_pct: float = 2.0
    stop_loss_pct: float = 5.0
    stop_mode: str = "avg"  # "avg" (평단가 대비 -5%) or "trailing" (고점 대비 -5%)
    use_parking_etf: bool = True
    fee_rate: float = 0.00015  # 0.015% ETF commission (0% tax)
    slippage_rate: float = 0.0005  # 0.05% slippage
    initial_capital: float = 30_000_000.0
    config_path: str = "data/pension_etf_config.json"
    cache_path: str = "data/pension_etf_price_cache.json"
    ledger_path: str = "data/pension_etf_ledger.json"

    @classmethod
    def load(cls, path: str = "data/pension_etf_config.json") -> "PensionStrategyConfig":
        cfg = cls(config_path=path)
        if not os.path.isfile(path):
            return cfg
        with open(path, "r", encoding="utf-8") as f:
            raw = json.load(f)
        if isinstance(raw.get("universe"), dict) and raw["universe"]:
            cfg.universe = {str(k): str(v) for k, v in raw["universe"].items()}
        for k in (
            "safe_symbol",
            "safe_name",
            "top_n",
            "lookback_1m",
            "lookback_3m",
            "lookback_6m",
            "abs_momentum_filter",
            "pyramid_step_pct",
            "stop_loss_pct",
            "stop_mode",
            "use_parking_etf",
            "fee_rate",
            "slippage_rate",
            "initial_capital",
            "cache_path",
            "ledger_path",
        ):
            if k in raw:
                setattr(cfg, k, raw[k])
        if "momentum_weights" in raw:
            mw = tuple(float(x) for x in raw["momentum_weights"])
            if len(mw) == 3:
                cfg.momentum_weights = (mw[0], mw[1], mw[2])
        if "tranche_weights" in raw:
            tw = tuple(float(x) for x in raw["tranche_weights"])
            if tw:
                cfg.tranche_weights = tw
        return cfg

    def save(self, path: Optional[str] = None) -> None:
        target = path or self.config_path
        payload = asdict(self)
        payload["momentum_weights"] = list(self.momentum_weights)
        payload["tranche_weights"] = list(self.tranche_weights)
        atomic_write_json(target, payload)


# ---------------------------------------------------------------------------
# Market Data Fetching & Local Disk Cache
# ---------------------------------------------------------------------------

def fetch_yahoo_daily_closes(
    symbol: str, range_str: str = "3y", timeout: float = 12.0
) -> List[Tuple[str, float]]:
    """Fetch KRX ETF daily (YYYY-MM-DD KST, close) via Yahoo Finance v8 chart API."""
    yahoo_sym = f"{symbol}.KS" if not symbol.endswith((".KS", ".KQ")) else symbol
    url = (
        f"https://query1.finance.yahoo.com/v8/finance/chart/{urllib.parse.quote(yahoo_sym)}"
        f"?range={urllib.parse.quote(range_str)}&interval=1d"
    )
    req = urllib.request.Request(url, headers={"User-Agent": _USER_AGENT})
    with _urlopen(req, timeout=timeout) as resp:
        payload = json.loads(resp.read().decode("utf-8"))
    res = (payload.get("chart") or {}).get("result") or []
    if not res:
        raise RuntimeError(f"Empty Yahoo Finance result for {yahoo_sym}")
    item = res[0]
    timestamps = item.get("timestamp") or []
    closes = ((item.get("indicators") or {}).get("quote") or [{}])[0].get("close") or []
    by_day: Dict[str, float] = {}
    for ts, c in zip(timestamps, closes):
        if c is not None and float(c) > 0:
            day_str = datetime.fromtimestamp(float(ts), tz=_KST).strftime("%Y-%m-%d")
            by_day[day_str] = float(c)
    return sorted(by_day.items())


def load_universe_prices(
    symbols: Sequence[str],
    range_str: str = "3y",
    cache_path: str = "data/pension_etf_price_cache.json",
    cache_ttl_seconds: int = 3600,
    force_refresh: bool = False,
) -> Dict[str, List[Tuple[str, float]]]:
    """Fetch daily closes for all symbols in parallel with local JSON caching."""
    cache_data: Dict[str, Any] = {}
    if not force_refresh and cache_path and os.path.isfile(cache_path):
        try:
            with open(cache_path, "r", encoding="utf-8") as f:
                cache_data = json.load(f)
        except Exception:
            cache_data = {}

    now_ts = time.time()
    result: Dict[str, List[Tuple[str, float]]] = {}
    to_fetch: List[str] = []

    for sym in dict.fromkeys(symbols):
        key = f"{sym}:{range_str}"
        entry = cache_data.get(key)
        if (
            not force_refresh
            and isinstance(entry, dict)
            and (now_ts - float(entry.get("fetched_at", 0))) < cache_ttl_seconds
            and entry.get("series")
        ):
            result[sym] = [(str(d), float(c)) for d, c in entry["series"]]
        else:
            to_fetch.append(sym)

    if to_fetch:
        def _worker(sym: str) -> Tuple[str, Optional[List[Tuple[str, float]]], Optional[str]]:
            try:
                return sym, fetch_yahoo_daily_closes(sym, range_str=range_str), None
            except Exception as exc:
                return sym, None, str(exc)

        with concurrent.futures.ThreadPoolExecutor(max_workers=min(8, len(to_fetch))) as pool:
            for sym, series, err in pool.map(_worker, to_fetch):
                if series:
                    result[sym] = series
                    cache_data[f"{sym}:{range_str}"] = {
                        "fetched_at": now_ts,
                        "series": [[d, c] for d, c in series],
                    }
                else:
                    print(f"[WARN] Failed to fetch {sym}: {err}", file=sys.stderr)

        if cache_path:
            atomic_write_json(cache_path, cache_data)

    return result


# ---------------------------------------------------------------------------
# Momentum Scoring
# ---------------------------------------------------------------------------

@dataclass
class MomentumScore:
    symbol: str
    name: str
    as_of: str
    price: float
    ret_1m: float
    ret_3m: float
    ret_6m: float
    score: float
    eligible: bool


def compute_momentum_score(
    symbol: str,
    name: str,
    series: Sequence[Tuple[str, float]],
    end_idx: int,
    cfg: PensionStrategyConfig,
) -> Optional[MomentumScore]:
    """Compute weighted 1M/3M/6M momentum score at ``series[end_idx]``."""
    max_lb = max(cfg.lookback_1m, cfg.lookback_3m, cfg.lookback_6m)
    if end_idx < max_lb or end_idx >= len(series):
        return None
    as_of, p_now = series[end_idx]
    p_1m = series[end_idx - cfg.lookback_1m][1]
    p_3m = series[end_idx - cfg.lookback_3m][1]
    p_6m = series[end_idx - cfg.lookback_6m][1]
    if p_now <= 0 or p_1m <= 0 or p_3m <= 0 or p_6m <= 0:
        return None

    r1 = (p_now / p_1m - 1.0) * 100.0
    r3 = (p_now / p_3m - 1.0) * 100.0
    r6 = (p_now / p_6m - 1.0) * 100.0
    w1, w3, w6 = cfg.momentum_weights
    w_sum = w1 + w3 + w6
    score = (w1 * r1 + w3 * r3 + w6 * r6) / (w_sum if w_sum > 0 else 1.0)
    eligible = (score > 0.0) if cfg.abs_momentum_filter else True
    return MomentumScore(
        symbol=symbol,
        name=name,
        as_of=as_of,
        price=p_now,
        ret_1m=r1,
        ret_3m=r3,
        ret_6m=r6,
        score=score,
        eligible=eligible,
    )


def rank_universe_on_date(
    price_map: Dict[str, List[Tuple[str, float]]],
    day_index_map: Dict[str, Dict[str, int]],
    day: str,
    cfg: PensionStrategyConfig,
) -> List[MomentumScore]:
    """Rank all universe ETFs that have data on ``day`` by descending momentum score."""
    scores: List[MomentumScore] = []
    for sym, name in cfg.universe.items():
        series = price_map.get(sym)
        idx = day_index_map.get(sym, {}).get(day)
        if series is None or idx is None:
            continue
        ms = compute_momentum_score(sym, name, series, idx, cfg)
        if ms is not None:
            scores.append(ms)
    scores.sort(key=lambda s: s.score, reverse=True)
    return scores


# ---------------------------------------------------------------------------
# Backtester
# ---------------------------------------------------------------------------

@dataclass
class BacktestPosition:
    symbol: str
    name: str
    qty: int
    avg_price: float
    last_entry_price: float
    peak_price: float
    tranche: int  # 1..len(tranche_weights)
    slot_budget: float
    entry_date: str


@dataclass
class BacktestTrade:
    date: str
    symbol: str
    name: str
    side: str  # "BUY" or "SELL"
    qty: int
    price: float
    amount: float
    reason: str
    pnl: Optional[float] = None
    pnl_pct: Optional[float] = None


@dataclass
class BacktestResult:
    start_date: str
    end_date: str
    initial_capital: float
    final_equity: float
    total_return_pct: float
    cagr_pct: float
    mdd_pct: float
    sharpe: float
    total_trades: int
    sell_trades: int
    win_rate_pct: float
    stop_loss_count: int
    pyramid_buy_count: int
    avg_invested_ratio_pct: float
    yearly_returns: Dict[str, float]
    equity_curve: List[Tuple[str, float]]
    trades: List[BacktestTrade]
    benchmark_returns: Dict[str, float]


def run_backtest(
    price_map: Dict[str, List[Tuple[str, float]]],
    cfg: PensionStrategyConfig,
) -> BacktestResult:
    """Run daily simulation of Top-3 Monthly Momentum + 5-Tranche Pyramiding + -5% Stop-Loss."""
    # Build aligned date index across universe
    day_index_map: Dict[str, Dict[str, int]] = {}
    all_days_set = set()
    for sym, series in price_map.items():
        idx_map = {d: i for i, (d, _) in enumerate(series)}
        day_index_map[sym] = idx_map
        if sym in cfg.universe:
            all_days_set.update(idx_map.keys())

    all_days = sorted(all_days_set)
    if not all_days:
        raise ValueError("No price data available for backtest")

    # Helper to get price (or last known price on or before day)
    last_price: Dict[str, float] = {}
    safe_prices: Dict[str, float] = {d: c for d, c in price_map.get(cfg.safe_symbol, [])}

    # Find first day where at least top_n ETFs have valid momentum scores
    start_idx = None
    for i, d in enumerate(all_days):
        ranked = rank_universe_on_date(price_map, day_index_map, d, cfg)
        if len(ranked) >= cfg.top_n:
            start_idx = i
            break
    if start_idx is None:
        raise ValueError("Insufficient history to compute 6-month momentum for universe")

    sim_days = all_days[start_idx:]
    cash = float(cfg.initial_capital)
    positions: Dict[str, BacktestPosition] = {}
    trades: List[BacktestTrade] = []
    equity_curve: List[Tuple[str, float]] = []
    invested_ratios: List[float] = []

    stopped_this_month: set[str] = set()
    prev_month: Optional[str] = None
    prev_safe_price: Optional[float] = None
    stop_loss_count = 0
    pyramid_buy_count = 0

    cost_buy = 1.0 + cfg.fee_rate + cfg.slippage_rate
    cost_sell = 1.0 - cfg.fee_rate - cfg.slippage_rate
    tranche_weights = cfg.tranche_weights

    def _portfolio_equity() -> float:
        eq = cash
        for sym, pos in positions.items():
            px = last_price.get(sym, pos.avg_price)
            eq += pos.qty * px
        return eq

    def _sell_all(sym: str, day: str, price: float, reason: str) -> None:
        nonlocal cash
        pos = positions.pop(sym)
        fill_px = price * cost_sell
        proceeds = pos.qty * fill_px
        cost_basis = pos.qty * pos.avg_price
        pnl = proceeds - cost_basis
        pnl_pct = (pnl / cost_basis * 100.0) if cost_basis > 0 else 0.0
        cash += proceeds
        trades.append(
            BacktestTrade(
                date=day,
                symbol=sym,
                name=pos.name,
                side="SELL",
                qty=pos.qty,
                price=price,
                amount=proceeds,
                reason=reason,
                pnl=pnl,
                pnl_pct=pnl_pct,
            )
        )

    def _buy_tranche(
        sym: str,
        name: str,
        day: str,
        price: float,
        slot_budget: float,
        tranche_idx: int,
        reason: str,
    ) -> bool:
        nonlocal cash
        fill_px = price * cost_buy
        target_amt = slot_budget * tranche_weights[tranche_idx]
        usable_amt = min(target_amt, cash)
        qty = int(usable_amt // fill_px)
        if qty <= 0:
            return False
        spent = qty * fill_px
        cash -= spent
        if sym in positions:
            pos = positions[sym]
            new_qty = pos.qty + qty
            new_avg = (pos.qty * pos.avg_price + spent) / new_qty
            pos.qty = new_qty
            pos.avg_price = new_avg
            pos.last_entry_price = price
            pos.peak_price = max(pos.peak_price, price)
            pos.tranche = tranche_idx + 1
            pos.slot_budget = slot_budget
        else:
            positions[sym] = BacktestPosition(
                symbol=sym,
                name=name,
                qty=qty,
                avg_price=fill_px,
                last_entry_price=price,
                peak_price=price,
                tranche=1,
                slot_budget=slot_budget,
                entry_date=day,
            )
        trades.append(
            BacktestTrade(
                date=day,
                symbol=sym,
                name=name,
                side="BUY",
                qty=qty,
                price=price,
                amount=spent,
                reason=reason,
            )
        )
        return True

    for day in sim_days:
        # 1. Update latest prices for all symbols available today
        for sym in cfg.universe:
            idx = day_index_map.get(sym, {}).get(day)
            if idx is not None:
                last_price[sym] = price_map[sym][idx][1]

        # 2. Accrue KOFR parking return on idle cash (if enabled)
        cur_safe = safe_prices.get(day)
        if cfg.use_parking_etf and cur_safe and prev_safe_price and prev_safe_price > 0:
            safe_ret = cur_safe / prev_safe_price - 1.0
            if -0.05 < safe_ret < 0.05:  # guard against bad ticks
                cash *= 1.0 + safe_ret
        if cur_safe:
            prev_safe_price = cur_safe

        # 3. Monthly evaluation & rotation on first trading day of each month
        cur_month = day[:7]
        is_rebalance_day = cur_month != prev_month
        if is_rebalance_day:
            prev_month = cur_month
            stopped_this_month.clear()

            ranked = rank_universe_on_date(price_map, day_index_map, day, cfg)
            qualified = [m for m in ranked if m.eligible][: cfg.top_n]
            target_syms = {m.symbol for m in qualified}

            # Exit holdings not in new Top-3
            for sym in list(positions.keys()):
                if sym not in target_syms:
                    px = last_price.get(sym, positions[sym].avg_price)
                    _sell_all(sym, day, px, "ROTATE_OUT")

            # Compute slot budget from current total equity
            total_eq = _portfolio_equity()
            slot_budget = total_eq / float(cfg.top_n)

            # Refresh slot budget for retained holdings
            for sym, pos in positions.items():
                pos.slot_budget = slot_budget

            # Enter new Top-3 ETFs at Tranche 1 (small initial position)
            for m in qualified:
                if m.symbol not in positions:
                    _buy_tranche(
                        sym=m.symbol,
                        name=m.name,
                        day=day,
                        price=m.price,
                        slot_budget=slot_budget,
                        tranche_idx=0,
                        reason="ENTRY_T1",
                    )

        # 4. Daily Stop-Loss (-5%) and 5-Tranche Pyramiding (+2%) checks
        for sym in list(positions.keys()):
            pos = positions[sym]
            px = last_price.get(sym)
            if px is None:
                continue

            # Update peak before trailing check
            if px > pos.peak_price:
                pos.peak_price = px

            # Stop-loss check
            if cfg.stop_mode == "trailing":
                stop_ref = pos.peak_price
            else:
                stop_ref = pos.avg_price

            if px <= stop_ref * (1.0 - cfg.stop_loss_pct / 100.0):
                _sell_all(sym, day, px, f"STOP_LOSS_{cfg.stop_mode.upper()}")
                stopped_this_month.add(sym)
                stop_loss_count += 1
                continue

            # Pyramiding check (only if not newly entered on this same day)
            if pos.entry_date != day and pos.tranche < len(tranche_weights):
                trigger_px = pos.last_entry_price * (1.0 + cfg.pyramid_step_pct / 100.0)
                if px >= trigger_px:
                    next_idx = pos.tranche
                    bought = _buy_tranche(
                        sym=sym,
                        name=pos.name,
                        day=day,
                        price=px,
                        slot_budget=pos.slot_budget,
                        tranche_idx=next_idx,
                        reason=f"PYRAMID_T{next_idx + 1}",
                    )
                    if bought:
                        pyramid_buy_count += 1

        # 5. Record daily equity curve
        eq = _portfolio_equity()
        equity_curve.append((day, eq))
        invested_val = eq - cash
        invested_ratios.append((invested_val / eq * 100.0) if eq > 0 else 0.0)

    # Metrics computation
    start_date = equity_curve[0][0]
    end_date = equity_curve[-1][0]
    final_equity = equity_curve[-1][1]
    total_return_pct = (final_equity / cfg.initial_capital - 1.0) * 100.0

    d0 = datetime.strptime(start_date, "%Y-%m-%d")
    d1 = datetime.strptime(end_date, "%Y-%m-%d")
    years = max((d1 - d0).days / 365.25, 1.0 / 365.25)
    cagr_pct = ((final_equity / cfg.initial_capital) ** (1.0 / years) - 1.0) * 100.0

    peak = equity_curve[0][1]
    mdd_pct = 0.0
    daily_rets: List[float] = []
    for i, (_, eq) in enumerate(equity_curve):
        if eq > peak:
            peak = eq
        dd = (eq / peak - 1.0) * 100.0
        if dd < mdd_pct:
            mdd_pct = dd
        if i > 0 and equity_curve[i - 1][1] > 0:
            daily_rets.append(eq / equity_curve[i - 1][1] - 1.0)

    if len(daily_rets) >= 2:
        mean_r = sum(daily_rets) / len(daily_rets)
        var_r = sum((r - mean_r) ** 2 for r in daily_rets) / (len(daily_rets) - 1)
        std_r = math.sqrt(var_r)
        sharpe = (mean_r / std_r * math.sqrt(252.0)) if std_r > 0 else 0.0
    else:
        sharpe = 0.0

    sell_trades = [t for t in trades if t.side == "SELL"]
    wins = [t for t in sell_trades if (t.pnl or 0.0) > 0]
    win_rate_pct = (len(wins) / len(sell_trades) * 100.0) if sell_trades else 0.0

    # Yearly returns
    yearly_returns: Dict[str, float] = {}
    by_year: Dict[str, List[float]] = {}
    for d, eq in equity_curve:
        by_year.setdefault(d[:4], []).append(eq)
    prev_yr_end = cfg.initial_capital
    for yr in sorted(by_year.keys()):
        yr_end = by_year[yr][-1]
        yearly_returns[yr] = (yr_end / prev_yr_end - 1.0) * 100.0
        prev_yr_end = yr_end

    # Benchmark comparisons over exact [start_date, end_date]
    benchmark_returns: Dict[str, float] = {}
    for b_sym, b_label in (
        ("360750", "TIGER 미국S&P500"),
        ("133690", "TIGER 미국나스닥100"),
        ("069500", "KODEX 200"),
    ):
        b_series = price_map.get(b_sym, [])
        b_filtered = [(d, c) for d, c in b_series if start_date <= d <= end_date]
        if len(b_filtered) >= 2:
            benchmark_returns[f"{b_label} ({b_sym})"] = (
                b_filtered[-1][1] / b_filtered[0][1] - 1.0
            ) * 100.0

    return BacktestResult(
        start_date=start_date,
        end_date=end_date,
        initial_capital=cfg.initial_capital,
        final_equity=final_equity,
        total_return_pct=total_return_pct,
        cagr_pct=cagr_pct,
        mdd_pct=mdd_pct,
        sharpe=sharpe,
        total_trades=len(trades),
        sell_trades=len(sell_trades),
        win_rate_pct=win_rate_pct,
        stop_loss_count=stop_loss_count,
        pyramid_buy_count=pyramid_buy_count,
        avg_invested_ratio_pct=(sum(invested_ratios) / len(invested_ratios)) if invested_ratios else 0.0,
        yearly_returns=yearly_returns,
        equity_curve=equity_curve,
        trades=trades,
        benchmark_returns=benchmark_returns,
    )


# ---------------------------------------------------------------------------
# Manual Portfolio Ledger & Daily Actionable Signal Generator
# ---------------------------------------------------------------------------

@dataclass
class LedgerHolding:
    symbol: str
    name: str
    qty: int
    avg_price: float
    last_entry_price: float
    peak_price: float
    tranche: int = 1
    slot_budget: float = 0.0
    entry_date: str = ""


@dataclass
class PensionLedger:
    cash: float = 0.0
    holdings: Dict[str, LedgerHolding] = field(default_factory=dict)
    last_rebalance_month: str = ""
    stopped_this_month: List[str] = field(default_factory=list)
    updated_at: str = ""

    @classmethod
    def load(cls, path: str = "data/pension_etf_ledger.json") -> "PensionLedger":
        if not os.path.isfile(path):
            return cls()
        with open(path, "r", encoding="utf-8") as f:
            raw = json.load(f)
        holdings: Dict[str, LedgerHolding] = {}
        for sym, h in (raw.get("holdings") or {}).items():
            holdings[sym] = LedgerHolding(
                symbol=sym,
                name=str(h.get("name", sym)),
                qty=int(h.get("qty", 0)),
                avg_price=float(h.get("avg_price", 0.0)),
                last_entry_price=float(h.get("last_entry_price", h.get("avg_price", 0.0))),
                peak_price=float(h.get("peak_price", h.get("avg_price", 0.0))),
                tranche=int(h.get("tranche", 1)),
                slot_budget=float(h.get("slot_budget", 0.0)),
                entry_date=str(h.get("entry_date", "")),
            )
        return cls(
            cash=float(raw.get("cash", 0.0)),
            holdings=holdings,
            last_rebalance_month=str(raw.get("last_rebalance_month", "")),
            stopped_this_month=list(raw.get("stopped_this_month") or []),
            updated_at=str(raw.get("updated_at", "")),
        )

    def save(self, path: str = "data/pension_etf_ledger.json") -> None:
        self.updated_at = datetime.now(_KST).strftime("%Y-%m-%d %H:%M:%S KST")
        payload = {
            "cash": round(self.cash, 2),
            "last_rebalance_month": self.last_rebalance_month,
            "stopped_this_month": self.stopped_this_month,
            "updated_at": self.updated_at,
            "holdings": {sym: asdict(h) for sym, h in self.holdings.items()},
        }
        atomic_write_json(path, payload)

    def record_fill(
        self,
        side: str,
        symbol: str,
        name: str,
        qty: int,
        price: float,
        tranche: Optional[int] = None,
        slot_budget: Optional[float] = None,
    ) -> None:
        side_u = side.upper()
        today = datetime.now(_KST).strftime("%Y-%m-%d")
        if side_u == "BUY":
            cost = qty * price
            self.cash = max(0.0, self.cash - cost)
            if symbol in self.holdings:
                h = self.holdings[symbol]
                new_qty = h.qty + qty
                h.avg_price = (h.qty * h.avg_price + cost) / new_qty
                h.qty = new_qty
                h.last_entry_price = price
                h.peak_price = max(h.peak_price, price)
                h.tranche = tranche if tranche is not None else min(h.tranche + 1, 5)
                if slot_budget is not None:
                    h.slot_budget = slot_budget
            else:
                self.holdings[symbol] = LedgerHolding(
                    symbol=symbol,
                    name=name,
                    qty=qty,
                    avg_price=price,
                    last_entry_price=price,
                    peak_price=price,
                    tranche=tranche if tranche is not None else 1,
                    slot_budget=slot_budget or 0.0,
                    entry_date=today,
                )
        elif side_u == "SELL":
            if symbol not in self.holdings:
                raise ValueError(f"Holding not found: {symbol}")
            h = self.holdings[symbol]
            sell_qty = min(qty, h.qty)
            self.cash += sell_qty * price
            h.qty -= sell_qty
            if h.qty <= 0:
                del self.holdings[symbol]
        else:
            raise ValueError(f"Invalid side: {side}")


@dataclass
class OrderTicket:
    action: str  # "STOP_LOSS", "ROTATE_OUT", "ENTRY_T1", "PYRAMID", "HOLD"
    symbol: str
    name: str
    qty: int
    ref_price: float
    est_amount: float
    note: str


def generate_daily_signals(
    ledger: PensionLedger,
    price_map: Dict[str, List[Tuple[str, float]]],
    cfg: PensionStrategyConfig,
    force_rebalance: bool = False,
) -> Tuple[str, List[MomentumScore], List[OrderTicket]]:
    """Evaluate current ledger against strategy rules and produce actionable order tickets."""
    # Find latest common date
    latest_days = [series[-1][0] for sym, series in price_map.items() if sym in cfg.universe and series]
    if not latest_days:
        raise ValueError("No price data loaded")
    as_of = max(latest_days)

    day_index_map: Dict[str, Dict[str, int]] = {
        sym: {d: i for i, (d, _) in enumerate(series)} for sym, series in price_map.items()
    }
    latest_px: Dict[str, float] = {sym: series[-1][1] for sym, series in price_map.items() if series}

    # Rank using each symbol's latest available bar
    ranked: List[MomentumScore] = []
    for sym, name in cfg.universe.items():
        series = price_map.get(sym)
        if not series:
            continue
        ms = compute_momentum_score(sym, name, series, len(series) - 1, cfg)
        if ms is not None:
            ranked.append(ms)
    ranked.sort(key=lambda s: s.score, reverse=True)
    top3 = [m for m in ranked if m.eligible][: cfg.top_n]
    top3_syms = {m.symbol for m in top3}

    # Total equity
    total_eq = ledger.cash + sum(
        h.qty * latest_px.get(sym, h.avg_price) for sym, h in ledger.holdings.items()
    )
    slot_budget = total_eq / float(cfg.top_n) if cfg.top_n > 0 else 0.0

    cur_month = as_of[:7]
    do_rebalance = force_rebalance or (ledger.last_rebalance_month != cur_month)
    tickets: List[OrderTicket] = []
    projected_cash = ledger.cash

    # 1. Check stop-loss on all current holdings first
    exited_syms: set[str] = set()
    for sym, h in ledger.holdings.items():
        px = latest_px.get(sym, h.avg_price)
        stop_ref = max(h.peak_price, px) if cfg.stop_mode == "trailing" else h.avg_price
        stop_px = stop_ref * (1.0 - cfg.stop_loss_pct / 100.0)
        pnl_pct = (px / h.avg_price - 1.0) * 100.0 if h.avg_price > 0 else 0.0
        if px <= stop_px:
            est = h.qty * px
            projected_cash += est
            exited_syms.add(sym)
            tickets.append(
                OrderTicket(
                    action="STOP_LOSS",
                    symbol=sym,
                    name=h.name,
                    qty=h.qty,
                    ref_price=px,
                    est_amount=est,
                    note=f"손절선({cfg.stop_mode} -{cfg.stop_loss_pct:.1f}%) 이탈 | 현재 {pnl_pct:+.2f}%",
                )
            )

    # 2. Monthly rotation exits (편출)
    if do_rebalance:
        for sym, h in ledger.holdings.items():
            if sym in exited_syms:
                continue
            if sym not in top3_syms:
                px = latest_px.get(sym, h.avg_price)
                est = h.qty * px
                projected_cash += est
                exited_syms.add(sym)
                tickets.append(
                    OrderTicket(
                        action="ROTATE_OUT",
                        symbol=sym,
                        name=h.name,
                        qty=h.qty,
                        ref_price=px,
                        est_amount=est,
                        note="월간 평가 Top-3 탈락 → 전량 편출",
                    )
                )

        # New entrants (편입 1차)
        for m in top3:
            if m.symbol not in ledger.holdings or m.symbol in exited_syms:
                t1_budget = slot_budget * cfg.tranche_weights[0]
                usable = min(t1_budget, projected_cash)
                qty = int(usable // m.price) if m.price > 0 else 0
                if qty > 0:
                    projected_cash -= qty * m.price
                    tickets.append(
                        OrderTicket(
                            action="ENTRY_T1",
                            symbol=m.symbol,
                            name=m.name,
                            qty=qty,
                            ref_price=m.price,
                            est_amount=qty * m.price,
                            note=f"신규 Top-3 편입 1차({cfg.tranche_weights[0]*100:.0f}%) | 모멘텀 {m.score:+.2f}%",
                        )
                    )

    # 3. Pyramiding check for retained holdings
    for sym, h in ledger.holdings.items():
        if sym in exited_syms:
            continue
        px = latest_px.get(sym, h.avg_price)
        if h.tranche < len(cfg.tranche_weights):
            trigger_px = h.last_entry_price * (1.0 + cfg.pyramid_step_pct / 100.0)
            if px >= trigger_px:
                eff_slot = h.slot_budget if h.slot_budget > 0 else slot_budget
                w = cfg.tranche_weights[h.tranche]
                usable = min(eff_slot * w, projected_cash)
                qty = int(usable // px) if px > 0 else 0
                if qty > 0:
                    projected_cash -= qty * px
                    tickets.append(
                        OrderTicket(
                            action="PYRAMID",
                            symbol=sym,
                            name=h.name,
                            qty=qty,
                            ref_price=px,
                            est_amount=qty * px,
                            note=f"불타기 {h.tranche + 1}차({w*100:.0f}%) 도달 (직전 {h.last_entry_price:,.0f} → +{cfg.pyramid_step_pct:.1f}%)",
                        )
                    )
                    continue
        tickets.append(
            OrderTicket(
                action="HOLD",
                symbol=sym,
                name=h.name,
                qty=h.qty,
                ref_price=px,
                est_amount=h.qty * px,
                note=f"보유 유지 ({h.tranche}/{len(cfg.tranche_weights)}차) | 다음 불타기 {h.last_entry_price*(1+cfg.pyramid_step_pct/100):,.0f}원 | 손절 {h.avg_price*(1-cfg.stop_loss_pct/100):,.0f}원",
            )
        )

    return as_of, ranked, tickets


# ---------------------------------------------------------------------------
# Pretty Printing & CLI
# ---------------------------------------------------------------------------

def _fmt_krw(v: float) -> str:
    return f"{v:,.0f}원"


def print_backtest_report(res: BacktestResult, label: str = "") -> None:
    title = f"=== 연금 ETF 모멘텀+5분할 불타기 백테스트 결과{f' ({label})' if label else ''} ==="
    print(title)
    print(f"기간: {res.start_date} ~ {res.end_date}")
    print(f"초기자본: {_fmt_krw(res.initial_capital)} -> 최종자산: {_fmt_krw(res.final_equity)}")
    print(
        f"총 수익률: {res.total_return_pct:+.2f}% | CAGR: {res.cagr_pct:+.2f}% | "
        f"MDD: {res.mdd_pct:.2f}% | Sharpe: {res.sharpe:.2f}"
    )
    print(
        f"총 거래: {res.total_trades}회 (매도 {res.sell_trades}회, 승률 {res.win_rate_pct:.1f}%) | "
        f"손절: {res.stop_loss_count}회 | 불타기 추가매수: {res.pyramid_buy_count}회 | "
        f"평균 주식비중: {res.avg_invested_ratio_pct:.1f}%"
    )
    print("\n[연도별 수익률]")
    for yr, r in res.yearly_returns.items():
        print(f"  {yr}: {r:+.2f}%")
    if res.benchmark_returns:
        print("\n[동기간 벤치마크 비교 (Buy & Hold)]")
        for b_name, b_ret in res.benchmark_returns.items():
            print(f"  {b_name}: {b_ret:+.2f}%")
    print()


def _cmd_backtest(args: argparse.Namespace, cfg: PensionStrategyConfig) -> int:
    cfg.stop_mode = args.stop_mode
    cfg.stop_loss_pct = args.stop_loss
    cfg.pyramid_step_pct = args.pyramid_pct
    cfg.use_parking_etf = not args.no_parking
    cfg.initial_capital = args.capital

    all_syms = list(cfg.universe.keys()) + [cfg.safe_symbol]
    print(f"데이터 로딩 중 ({len(all_syms)}개 ETF, range={args.range})...")
    price_map = load_universe_prices(
        all_syms,
        range_str=args.range,
        cache_path=cfg.cache_path,
        force_refresh=args.refresh,
    )

    if args.compare:
        variants = [
            ("기본: 5분할 불타기 + 평단 -5% 손절", cfg),
            (
                "비교1: 5분할 불타기 + 고점 트레일링 -5%",
                PensionStrategyConfig(**{**asdict(cfg), "stop_mode": "trailing"}),
            ),
            (
                "비교2: 5분할 불타기 + 평단 -7% 손절",
                PensionStrategyConfig(**{**asdict(cfg), "stop_loss_pct": 7.0}),
            ),
            (
                "비교3: 일괄매수(100%) + 평단 -5% 손절",
                PensionStrategyConfig(**{**asdict(cfg), "tranche_weights": (1.0,)}),
            ),
            (
                "비교4: 5분할 불타기 (손절 없음, 월간로테이션만)",
                PensionStrategyConfig(**{**asdict(cfg), "stop_loss_pct": 99.0}),
            ),
        ]
        print(f"\n{'전략 변형':<42} {'총수익률':>9} {'CAGR':>8} {'MDD':>8} {'Sharpe':>7} {'승률':>7} {'손절':>5}")
        print("-" * 92)
        for name, vcfg in variants:
            r = run_backtest(price_map, vcfg)
            print(
                f"{name:<42} {r.total_return_pct:>+8.2f}% {r.cagr_pct:>+7.2f}% "
                f"{r.mdd_pct:>7.2f}% {r.sharpe:>7.2f} {r.win_rate_pct:>6.1f}% {r.stop_loss_count:>5d}"
            )
        base_res = run_backtest(price_map, cfg)
        if base_res.benchmark_returns:
            print("\n[벤치마크 Buy & Hold]")
            for b_name, b_ret in base_res.benchmark_returns.items():
                print(f"  {b_name}: {b_ret:+.2f}%")
        return 0

    res = run_backtest(price_map, cfg)
    print_backtest_report(res, label=f"stop={cfg.stop_mode} -{cfg.stop_loss_pct}%, pyramid=+{cfg.pyramid_step_pct}%")

    if args.show_trades > 0 and res.trades:
        print(f"[최근 거래 {min(args.show_trades, len(res.trades))}건]")
        for t in res.trades[-args.show_trades :]:
            pnl_s = f" | PnL {t.pnl:+,.0f}원 ({t.pnl_pct:+.2f}%)" if t.pnl is not None else ""
            print(
                f"  {t.date} {t.side:<4} {t.symbol} {t.name:<22} "
                f"{t.qty:>5}주 @ {t.price:>9,.0f}원 [{t.reason}]{pnl_s}"
            )
    return 0


def _cmd_rank(args: argparse.Namespace, cfg: PensionStrategyConfig) -> int:
    all_syms = list(cfg.universe.keys())
    price_map = load_universe_prices(
        all_syms,
        range_str="1y",
        cache_path=cfg.cache_path,
        force_refresh=args.refresh,
    )
    ranked: List[MomentumScore] = []
    for sym, name in cfg.universe.items():
        series = price_map.get(sym)
        if not series:
            continue
        ms = compute_momentum_score(sym, name, series, len(series) - 1, cfg)
        if ms is not None:
            ranked.append(ms)
    ranked.sort(key=lambda s: s.score, reverse=True)

    print(f"\n=== 연금 ETF 모멘텀 랭킹 (1M 40% / 3M 35% / 6M 25%) ===")
    print(f"{'순위':>4} {'코드':<7} {'종목명':<26} {'현재가':>9} {'1M':>8} {'3M':>8} {'6M':>8} {'점수':>8} {'상태'}")
    print("-" * 96)
    selected = 0
    for i, m in enumerate(ranked, 1):
        if m.eligible and selected < cfg.top_n:
            selected += 1
            tag = f"★ TOP-{selected}"
        elif m.eligible:
            tag = "통과"
        else:
            tag = "음수(제외)"
        print(
            f"{i:>4} {m.symbol:<7} {m.name:<26} {m.price:>9,.0f} "
            f"{m.ret_1m:>+7.2f}% {m.ret_3m:>+7.2f}% {m.ret_6m:>+7.2f}% {m.score:>+7.2f}% {tag}"
        )
    if selected < cfg.top_n:
        print(f"\n* 절대 모멘텀 통과 종목이 {selected}개이므로 나머지 {cfg.top_n - selected}슬롯은 현금/KOFR({cfg.safe_symbol}) 대피")
    return 0


def _cmd_signal(args: argparse.Namespace, cfg: PensionStrategyConfig) -> int:
    ledger = PensionLedger.load(cfg.ledger_path)
    syms = list(dict.fromkeys(list(cfg.universe.keys()) + list(ledger.holdings.keys())))
    price_map = load_universe_prices(
        syms,
        range_str="1y",
        cache_path=cfg.cache_path,
        force_refresh=args.refresh,
    )
    as_of, ranked, tickets = generate_daily_signals(
        ledger, price_map, cfg, force_rebalance=args.rebalance
    )
    print(f"\n=== 연금 ETF 오늘의 주문 시그널 (기준일: {as_of}) ===")
    top3 = [m for m in ranked if m.eligible][: cfg.top_n]
    print("현재 모멘텀 TOP-3:", ", ".join(f"{m.name}({m.symbol}, {m.score:+.2f}%)" for m in top3) or "없음(전액 현금/KOFR)")
    print()
    if not tickets:
        print("실행할 시그널이 없습니다. (먼저 `ledger` 명령으로 현재 보유종목과 예수금을 등록하세요)")
        return 0
    for t in tickets:
        print(f"  [{t.action:<10}] {t.symbol} {t.name} | {t.qty:,}주 @ {t.ref_price:,.0f}원 (약 {t.est_amount:,.0f}원)")
        print(f"               → {t.note}")
    return 0


def _cmd_ledger(args: argparse.Namespace, cfg: PensionStrategyConfig) -> int:
    ledger = PensionLedger.load(cfg.ledger_path)
    sub = args.ledger_action
    if sub == "show":
        syms = list(ledger.holdings.keys())
        price_map = (
            load_universe_prices(syms, range_str="1mo", cache_path=cfg.cache_path)
            if syms
            else {}
        )
        print(f"\n=== 연금 계좌 원장 ({cfg.ledger_path}) ===")
        print(f"예수금: {_fmt_krw(ledger.cash)} | 최근 리밸런싱월: {ledger.last_rebalance_month or '미기록'}")
        if not ledger.holdings:
            print("보유 종목 없음")
            return 0
        total_eval = ledger.cash
        print(f"\n{'코드':<7} {'종목명':<24} {'수량':>6} {'평단가':>9} {'현재가':>9} {'수익률':>8} {'차수':>5} {'손절가':>9}")
        print("-" * 86)
        for sym, h in ledger.holdings.items():
            px = price_map[sym][-1][1] if price_map.get(sym) else h.avg_price
            pnl_pct = (px / h.avg_price - 1.0) * 100.0 if h.avg_price > 0 else 0.0
            stop_px = h.avg_price * (1.0 - cfg.stop_loss_pct / 100.0)
            total_eval += h.qty * px
            print(
                f"{sym:<7} {h.name:<24} {h.qty:>6,} {h.avg_price:>9,.0f} {px:>9,.0f} "
                f"{pnl_pct:>+7.2f}% {h.tranche:>2}/5 {stop_px:>9,.0f}"
            )
        print(f"\n총 평가자산 (예수금 포함): {_fmt_krw(total_eval)}")
        return 0
    if sub == "cash":
        ledger.cash = float(args.amount)
        ledger.save(cfg.ledger_path)
        print(f"예수금을 {_fmt_krw(ledger.cash)}으로 설정했습니다.")
        return 0
    if sub == "fill":
        name = args.name or cfg.universe.get(args.symbol, args.symbol)
        ledger.record_fill(
            side=args.side,
            symbol=args.symbol,
            name=name,
            qty=args.qty,
            price=args.price,
            tranche=args.tranche,
        )
        ledger.save(cfg.ledger_path)
        print(f"체결 기록 완료: {args.side.upper()} {args.symbol} ({name}) {args.qty:,}주 @ {args.price:,.0f}원")
        return 0
    return 1


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="연금 ETF 모멘텀 Top-3 + 5분할 불타기 백테스터 & CLI")
    p.add_argument("--config", default="data/pension_etf_config.json", help="설정 JSON 경로")
    sub = p.add_subparsers(dest="command", required=True)

    pb = sub.add_parser("backtest", help="과거 데이터 백테스트 실행")
    pb.add_argument("--range", default="3y", help="Yahoo Finance 조회 기간 (1y, 2y, 3y, 5y)")
    pb.add_argument("--capital", type=float, default=30_000_000.0, help="초기자본(원)")
    pb.add_argument("--stop-loss", type=float, default=5.0, help="손절선 %% (기본 5.0)")
    pb.add_argument("--stop-mode", choices=("avg", "trailing"), default="avg", help="손절 기준 (avg=평단가, trailing=고점)")
    pb.add_argument("--pyramid-pct", type=float, default=2.0, help="불타기 추가진입 간격 %% (기본 2.0)")
    pb.add_argument("--no-parking", action="store_true", help="유휴 현금 KOFR 파킹 수익률 미적용")
    pb.add_argument("--compare", action="store_true", help="전략 파라미터 변형 비교표 출력")
    pb.add_argument("--show-trades", type=int, default=15, help="최근 거래 출력 개수")
    pb.add_argument("--refresh", action="store_true", help="시세 캐시 무시하고 새로 조회")

    pr = sub.add_parser("rank", help="현재 유니버스 모멘텀 랭킹 및 Top-3 조회")
    pr.add_argument("--refresh", action="store_true", help="시세 캐시 무시하고 새로 조회")

    ps = sub.add_parser("signal", help="현재 원장 기준 오늘의 매매 시그널(주문서) 생성")
    ps.add_argument("--rebalance", action="store_true", help="월간 편입/편출 평가 강제 실행")
    ps.add_argument("--refresh", action="store_true", help="시세 캐시 무시하고 새로 조회")

    pl = sub.add_parser("ledger", help="수동 보유현황(원장) 관리")
    lsub = pl.add_subparsers(dest="ledger_action", required=True)
    lsub.add_parser("show", help="현재 보유현황 및 손절가/불타기가 조회")
    plc = lsub.add_parser("cash", help="예수금 설정")
    plc.add_argument("--amount", type=float, required=True, help="예수금(원)")
    plf = lsub.add_parser("fill", help="체결 내역 수동 기록")
    plf.add_argument("--side", choices=("BUY", "SELL", "buy", "sell"), required=True)
    plf.add_argument("--symbol", required=True)
    plf.add_argument("--name", default="")
    plf.add_argument("--qty", type=int, required=True)
    plf.add_argument("--price", type=float, required=True)
    plf.add_argument("--tranche", type=int, default=None)
    return p


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    cfg = PensionStrategyConfig.load(args.config)
    if args.command == "backtest":
        return _cmd_backtest(args, cfg)
    if args.command == "rank":
        return _cmd_rank(args, cfg)
    if args.command == "signal":
        return _cmd_signal(args, cfg)
    if args.command == "ledger":
        return _cmd_ledger(args, cfg)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
