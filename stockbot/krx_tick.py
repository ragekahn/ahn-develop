"""KRX (KOSPI / KOSDAQ) official tick-size rounding & marketable limit pricing.

Unified KRX stock tick-size table (effective 2023-01-25):
  * < 2,000 KRW            : 1 KRW
  * 2,000 ~ < 5,000 KRW    : 5 KRW
  * 5,000 ~ < 20,000 KRW   : 10 KRW
  * 20,000 ~ < 50,000 KRW  : 50 KRW
  * 50,000 ~ < 200,000 KRW : 100 KRW
  * 200,000 ~ < 500,000    : 500 KRW
  * >= 500,000 KRW         : 1,000 KRW
"""
from __future__ import annotations

import math
from typing import Optional

from .data.base import is_korean_symbol
from .models import Side


def krx_tick_size(price: float) -> int:
    """Return the official KRX tick size (KRW) for *price*."""
    p = float(price)
    if p < 2_000:
        return 1
    if p < 5_000:
        return 5
    if p < 20_000:
        return 10
    if p < 50_000:
        return 50
    if p < 200_000:
        return 100
    if p < 500_000:
        return 500
    return 1_000


def round_to_krx_tick(price: float, direction: str = "nearest") -> int:
    """Round *price* to a valid KRX tick unit.

    ``direction`` may be ``"down"`` (floor), ``"up"`` (ceil), or ``"nearest"``.
    """
    p = max(1.0, float(price))
    tick = krx_tick_size(p)
    if direction == "down":
        rounded = int(math.floor(p / tick) * tick)
    elif direction == "up":
        rounded = int(math.ceil(p / tick) * tick)
    else:
        rounded = int(round(p / tick) * tick)

    # Re-align if rounding crossed into a coarser tick tier (e.g. 19,996 -> 20,000 ok,
    # or 49,990 ceil -> 50,000 ok; ensure final price is valid for its own tier).
    rounded = max(1, rounded)
    final_tick = krx_tick_size(rounded)
    if rounded % final_tick != 0:
        if direction == "down":
            rounded = int(math.floor(rounded / final_tick) * final_tick)
        elif direction == "up":
            rounded = int(math.ceil(rounded / final_tick) * final_tick)
        else:
            rounded = int(round(rounded / final_tick) * final_tick)
    return max(1, rounded)


def compute_marketable_limit_price(
    symbol: str,
    ref_price: float,
    side: Side,
    slippage_pct: float = 0.008,
    upper_limit: Optional[float] = None,
    lower_limit: Optional[float] = None,
) -> float:
    """Compute a marketable limit price bounded by *slippage_pct* and KRX limits.

    * BUY : ``ref_price * (1 + slippage_pct)``, capped at ``upper_limit`` if known,
      floored to a valid KRX tick (never exceeding the slippage cap).
    * SELL: ``ref_price * (1 - slippage_pct)``, floored at ``lower_limit`` if known,
      ceiled to a valid KRX tick (never going below the slippage floor).
    """
    base = float(ref_price)
    slip = max(0.0, float(slippage_pct))

    if side is Side.BUY:
        raw = base * (1.0 + slip)
        if upper_limit is not None and upper_limit > 0:
            raw = min(raw, float(upper_limit))
    else:
        raw = base * max(0.01, 1.0 - slip)
        if lower_limit is not None and lower_limit > 0:
            raw = max(raw, float(lower_limit))

    if is_korean_symbol(symbol):
        direction = "down" if side is Side.BUY else "up"
        price = float(round_to_krx_tick(raw, direction=direction))
        if side is Side.BUY:
            # Ensure BUY limit is at least the valid tick at ref_price (unless upper_limit is lower)
            min_valid = float(round_to_krx_tick(base, direction="down"))
            if upper_limit is not None and upper_limit > 0:
                cap_valid = float(round_to_krx_tick(upper_limit, direction="down"))
                price = min(price, cap_valid)
                min_valid = min(min_valid, cap_valid)
            price = max(price, min_valid)
        else:
            max_valid = float(round_to_krx_tick(base, direction="up"))
            if lower_limit is not None and lower_limit > 0:
                floor_valid = float(round_to_krx_tick(lower_limit, direction="up"))
                price = max(price, floor_valid)
                max_valid = max(max_valid, floor_valid)
            price = min(price, max_valid)
        return price

    # Non-KRX (e.g. USD stocks): round to 2 decimal places
    return round(max(0.01, raw), 2)


def compute_buy_limit_price(
    symbol: str,
    ref_price: float,
    offset_pct: float = 0.0,
    upper_limit: Optional[float] = None,
    lower_limit: Optional[float] = None,
) -> float:
    """Compute a BUY limit price using a signed *offset_pct* (negative = pullback bid).

    * ``offset_pct = -0.002`` -> ``ref_price * 0.998`` (bids 0.2% below spot to catch pullbacks
      instead of chasing upward asks; unfilled orders auto-cancel after ``UNFILLED_CANCEL_SECONDS``).
    * ``offset_pct >= 0`` -> delegates to :func:`compute_marketable_limit_price`.
    """
    off = float(offset_pct)
    if off >= 0.0:
        return compute_marketable_limit_price(
            symbol=symbol,
            ref_price=ref_price,
            side=Side.BUY,
            slippage_pct=off,
            upper_limit=upper_limit,
            lower_limit=lower_limit,
        )

    base = float(ref_price)
    raw = base * max(0.01, 1.0 + off)
    if upper_limit is not None and upper_limit > 0:
        raw = min(raw, float(upper_limit))
    if lower_limit is not None and lower_limit > 0:
        raw = max(raw, float(lower_limit))

    if is_korean_symbol(symbol):
        price = float(round_to_krx_tick(raw, direction="down"))
        if lower_limit is not None and lower_limit > 0:
            floor_valid = float(round_to_krx_tick(lower_limit, direction="up"))
            price = max(price, floor_valid)
        if upper_limit is not None and upper_limit > 0:
            cap_valid = float(round_to_krx_tick(upper_limit, direction="down"))
            price = min(price, cap_valid)
        return max(1.0, price)

    return round(max(0.01, raw), 2)
