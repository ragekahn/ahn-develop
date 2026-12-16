"""Chart technical analysis for surging stock screening.

Evaluates daily OHLCV bars for breakout and trend-reversal setups:
  * Moving average alignment (SMA 5 > SMA 20 > SMA 60 — 정배열 / 정배열 전환)
  * Short-term golden cross (SMA 5 crossing above SMA 20)
  * New high breakouts (20-day, 60-day, 52-week 신고가 갱신)
  * Volume surge relative to 20-day average (거래량 급증)
  * Momentum confirmation: RSI(14), MACD(12, 26, 9), Bollinger Band(20, 2σ)
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence, Tuple

from .models import Bar


def sma_series(values: Sequence[float], window: int) -> List[Optional[float]]:
    """Return simple moving average series aligned to *values*."""
    n = len(values)
    out: List[Optional[float]] = [None] * n
    if window <= 0 or n < window:
        return out
    running = sum(values[:window])
    out[window - 1] = running / window
    for i in range(window, n):
        running += values[i] - values[i - window]
        out[i] = running / window
    return out


def ema_series(values: Sequence[float], window: int) -> List[Optional[float]]:
    """Return exponential moving average series aligned to *values*."""
    n = len(values)
    out: List[Optional[float]] = [None] * n
    if window <= 0 or n < window:
        return out
    k = 2.0 / (window + 1.0)
    ema = sum(values[:window]) / window
    out[window - 1] = ema
    for i in range(window, n):
        ema = values[i] * k + ema * (1.0 - k)
        out[i] = ema
    return out


def compute_rsi(closes: Sequence[float], period: int = 14) -> Optional[float]:
    """Compute Wilder's RSI(period) for the latest close."""
    if len(closes) < period + 1:
        return None
    gains: List[float] = []
    losses: List[float] = []
    for i in range(1, len(closes)):
        diff = closes[i] - closes[i - 1]
        gains.append(max(diff, 0.0))
        losses.append(max(-diff, 0.0))

    avg_gain = sum(gains[:period]) / period
    avg_loss = sum(losses[:period]) / period
    for i in range(period, len(gains)):
        avg_gain = (avg_gain * (period - 1) + gains[i]) / period
        avg_loss = (avg_loss * (period - 1) + losses[i]) / period

    if avg_loss == 0.0:
        return 100.0 if avg_gain > 0 else 50.0
    rs = avg_gain / avg_loss
    return 100.0 - (100.0 / (1.0 + rs))


def compute_macd(
    closes: Sequence[float],
    fast: int = 12,
    slow: int = 26,
    signal_period: int = 9,
) -> Tuple[Optional[float], Optional[float], Optional[float], Optional[float]]:
    """Return ``(macd, signal, histogram, prev_histogram)``."""
    if len(closes) < slow + signal_period:
        return (None, None, None, None)
    ema_fast = ema_series(closes, fast)
    ema_slow = ema_series(closes, slow)
    macd_line = [
        (f - s) for f, s in zip(ema_fast, ema_slow) if f is not None and s is not None
    ]
    if len(macd_line) < signal_period + 1:
        return (None, None, None, None)
    sig_line = ema_series(macd_line, signal_period)
    if sig_line[-1] is None or sig_line[-2] is None:
        return (None, None, None, None)
    macd_now = macd_line[-1]
    sig_now = sig_line[-1]
    hist_now = macd_now - sig_now
    hist_prev = macd_line[-2] - sig_line[-2]
    return (macd_now, sig_now, hist_now, hist_prev)


def compute_bollinger(
    closes: Sequence[float], window: int = 20, num_std: float = 2.0
) -> Tuple[Optional[float], Optional[float], Optional[float]]:
    """Return latest ``(middle, upper, lower)`` Bollinger Band values."""
    if len(closes) < window:
        return (None, None, None)
    recent = closes[-window:]
    mid = sum(recent) / window
    var = sum((x - mid) ** 2 for x in recent) / window
    std = math.sqrt(max(var, 0.0))
    return (mid, mid + num_std * std, mid - num_std * std)


@dataclass
class TechnicalReport:
    """Structured chart analysis result for a single stock."""

    bars_count: int = 0
    sma5: Optional[float] = None
    sma20: Optional[float] = None
    sma60: Optional[float] = None
    ma_aligned: bool = False
    ma_turning_aligned: bool = False
    golden_cross: bool = False
    is_new_high_20d: bool = False
    is_new_high_60d: bool = False
    is_new_high_52w: bool = False
    high_60d: Optional[float] = None
    high_proximity_pct: Optional[float] = None
    volume_ratio_20d: Optional[float] = None
    rsi_14: Optional[float] = None
    macd: Optional[float] = None
    macd_signal: Optional[float] = None
    macd_hist: Optional[float] = None
    macd_bullish: bool = False
    bb_upper: Optional[float] = None
    bb_breakout: bool = False
    score: float = 0.0
    signals: List[str] = field(default_factory=list)

    @property
    def passes_strict(self) -> bool:
        """True if at least one core trend/breakout condition is satisfied."""
        return bool(
            self.ma_turning_aligned
            or self.ma_aligned
            or self.golden_cross
            or self.is_new_high_52w
            or self.is_new_high_60d
            or self.is_new_high_20d
        )

    def to_dict(self) -> Dict[str, Any]:
        return {
            "bars_count": self.bars_count,
            "sma5": round(self.sma5, 2) if self.sma5 is not None else None,
            "sma20": round(self.sma20, 2) if self.sma20 is not None else None,
            "sma60": round(self.sma60, 2) if self.sma60 is not None else None,
            "ma_aligned": self.ma_aligned,
            "ma_turning_aligned": self.ma_turning_aligned,
            "golden_cross": self.golden_cross,
            "is_new_high_20d": self.is_new_high_20d,
            "is_new_high_60d": self.is_new_high_60d,
            "is_new_high_52w": self.is_new_high_52w,
            "high_60d": round(self.high_60d, 2) if self.high_60d is not None else None,
            "high_proximity_pct": (
                round(self.high_proximity_pct, 2)
                if self.high_proximity_pct is not None
                else None
            ),
            "volume_ratio_20d": (
                round(self.volume_ratio_20d, 2)
                if self.volume_ratio_20d is not None
                else None
            ),
            "rsi_14": round(self.rsi_14, 2) if self.rsi_14 is not None else None,
            "macd": round(self.macd, 2) if self.macd is not None else None,
            "macd_signal": (
                round(self.macd_signal, 2) if self.macd_signal is not None else None
            ),
            "macd_hist": (
                round(self.macd_hist, 2) if self.macd_hist is not None else None
            ),
            "macd_bullish": self.macd_bullish,
            "bb_upper": round(self.bb_upper, 2) if self.bb_upper is not None else None,
            "bb_breakout": self.bb_breakout,
            "score": round(self.score, 4),
            "signals": list(self.signals),
            "passes_strict": self.passes_strict,
        }


def _is_aligned_at(
    s5: Sequence[Optional[float]],
    s20: Sequence[Optional[float]],
    s60: Sequence[Optional[float]],
    idx: int,
) -> bool:
    v5, v20, v60 = s5[idx], s20[idx], s60[idx]
    if v5 is None or v20 is None:
        return False
    if v60 is not None:
        return v5 > v20 > v60
    return v5 > v20


def analyze_bars(
    bars: Sequence[Bar],
    current_price: Optional[float] = None,
    current_volume: Optional[float] = None,
    turn_lookback: int = 5,
    new_high_tolerance: float = 0.995,
) -> TechnicalReport:
    """Analyze chronological OHLCV *bars* and compute technical breakout score & tags.

    When *current_price* / *current_volume* are supplied from a real-time
    intraday snapshot, the latest bar's close/high/volume are updated in memory
    so intraday breakouts are reflected immediately.
    """
    if not bars:
        return TechnicalReport()

    closes = [float(b.close) for b in bars]
    highs = [float(b.high) for b in bars]
    volumes = [float(b.volume) for b in bars]

    if current_price is not None and current_price > 0:
        closes[-1] = float(current_price)
        highs[-1] = max(highs[-1], float(current_price))
    if current_volume is not None and current_volume > 0:
        volumes[-1] = max(volumes[-1], float(current_volume))

    n = len(closes)
    last_idx = n - 1
    last_close = closes[-1]
    last_high = highs[-1]

    s5 = sma_series(closes, 5)
    s20 = sma_series(closes, 20)
    s60 = sma_series(closes, 60)

    # 1. Moving average alignment (정배열 / 정배열 전환)
    ma_aligned = _is_aligned_at(s5, s20, s60, last_idx)
    ma_turning_aligned = False
    if ma_aligned and n >= 2:
        has_s60 = s60[last_idx] is not None
        start_check = max(0, last_idx - max(1, turn_lookback))
        for i in range(start_check, last_idx):
            if s5[i] is None or s20[i] is None:
                continue
            if has_s60 and s60[i] is None:
                if s5[i] <= s20[i]:
                    ma_turning_aligned = True
                    break
                continue
            if not _is_aligned_at(s5, s20, s60, i):
                ma_turning_aligned = True
                break

    # 2. Short-term Golden Cross (5일선 > 20일선 돌파)
    golden_cross = False
    if s5[last_idx] is not None and s20[last_idx] is not None and s5[last_idx] > s20[last_idx]:
        start_gc = max(1, last_idx - max(1, turn_lookback) + 1)
        for i in range(start_gc, n):
            if (
                s5[i - 1] is not None
                and s20[i - 1] is not None
                and s5[i] is not None
                and s20[i] is not None
                and s5[i - 1] <= s20[i - 1]
                and s5[i] > s20[i]
            ):
                golden_cross = True
                break

    # 3. New high breakouts (20일 / 60일 / 52주 신고가)
    is_new_high_20d = False
    is_new_high_60d = False
    is_new_high_52w = False
    high_60d: Optional[float] = None
    high_proximity_pct: Optional[float] = None

    if n >= 21:
        prior_20 = max(highs[-21:-1])
        if prior_20 > 0 and max(last_close, last_high) >= prior_20 * new_high_tolerance:
            is_new_high_20d = True

    if n >= 61:
        prior_60 = max(highs[-61:-1])
        high_60d = max(prior_60, last_high)
        if prior_60 > 0:
            high_proximity_pct = (last_close / high_60d) * 100.0
            if max(last_close, last_high) >= prior_60 * new_high_tolerance:
                is_new_high_60d = True
    elif n >= 2:
        period_high = max(highs)
        high_60d = period_high
        if period_high > 0:
            high_proximity_pct = (last_close / period_high) * 100.0

    if n >= 120:
        lookback_52w = min(250, n - 1)
        prior_52w = max(highs[-(lookback_52w + 1) : -1])
        if prior_52w > 0 and max(last_close, last_high) >= prior_52w * new_high_tolerance:
            is_new_high_52w = True

    # 4. Volume surge vs 20-day average
    volume_ratio_20d: Optional[float] = None
    if n >= 6:
        vol_window = volumes[max(0, last_idx - 20) : last_idx]
        avg_vol = sum(vol_window) / len(vol_window) if vol_window else 0.0
        if avg_vol > 0:
            volume_ratio_20d = volumes[-1] / avg_vol

    # 5. RSI(14), MACD(12, 26, 9), Bollinger Band(20, 2σ)
    rsi_14 = compute_rsi(closes, 14)
    macd, macd_sig, macd_hist, macd_prev_hist = compute_macd(closes)
    macd_bullish = bool(
        macd is not None
        and macd_sig is not None
        and macd_hist is not None
        and (
            macd > macd_sig
            or (macd_prev_hist is not None and macd_hist > macd_prev_hist and macd_hist > 0)
        )
    )
    _, bb_upper, _ = compute_bollinger(closes, 20, 2.0)
    bb_breakout = bool(bb_upper is not None and bb_upper > 0 and last_close >= bb_upper * 0.995)

    # 6. Composite technical score (0.0 ~ 1.0) & Korean signal badges
    score = 0.0
    signals: List[str] = []

    if ma_turning_aligned:
        score += 0.30
        signals.append("정배열 전환")
    elif ma_aligned:
        score += 0.20
        signals.append("이평선 정배열")
    elif golden_cross:
        score += 0.15
        signals.append("5·20 골든크로스")

    if is_new_high_52w:
        score += 0.30
        signals.append("52주 신고가")
    elif is_new_high_60d:
        score += 0.28
        signals.append("60일 신고가")
    elif is_new_high_20d:
        score += 0.20
        signals.append("20일 신고가")

    if volume_ratio_20d is not None and volume_ratio_20d >= 2.0:
        score += 0.15
        signals.append(f"거래량 {volume_ratio_20d:.1f}배")

    if macd_bullish:
        score += 0.10
        signals.append("MACD 강세")

    if rsi_14 is not None:
        if 55.0 <= rsi_14 <= 80.0:
            score += 0.10
            signals.append(f"RSI {rsi_14:.0f}")
        elif rsi_14 > 85.0:
            score -= 0.05
            signals.append(f"RSI 과열({rsi_14:.0f})")

    if bb_breakout:
        score += 0.05
        signals.append("볼린저 돌파")

    score = max(0.0, min(1.0, score))

    return TechnicalReport(
        bars_count=n,
        sma5=s5[-1],
        sma20=s20[-1],
        sma60=s60[-1],
        ma_aligned=ma_aligned,
        ma_turning_aligned=ma_turning_aligned,
        golden_cross=golden_cross,
        is_new_high_20d=is_new_high_20d,
        is_new_high_60d=is_new_high_60d,
        is_new_high_52w=is_new_high_52w,
        high_60d=high_60d,
        high_proximity_pct=high_proximity_pct,
        volume_ratio_20d=volume_ratio_20d,
        rsi_14=rsi_14,
        macd=macd,
        macd_signal=macd_sig,
        macd_hist=macd_hist,
        macd_bullish=macd_bullish,
        bb_upper=bb_upper,
        bb_breakout=bb_breakout,
        score=score,
        signals=signals,
    )


@dataclass
class StopLossAnalysis:
    """Intraday trend-breakdown evaluation used in the soft stop-loss zone."""

    bars_count: int = 0
    data_available: bool = False
    should_sell: bool = True
    breakdown_count: int = 0
    min_signals: int = 2
    vwap: Optional[float] = None
    ma5: Optional[float] = None
    ma15: Optional[float] = None
    recent_low: Optional[float] = None
    volume_ratio: Optional[float] = None
    rsi_14: Optional[float] = None
    below_vwap: bool = False
    ma_bearish: bool = False
    volume_selloff: bool = False
    heavy_selling: bool = False
    support_broken: bool = False
    signals: List[str] = field(default_factory=list)
    support_signals: List[str] = field(default_factory=list)
    summary: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "bars_count": self.bars_count,
            "data_available": self.data_available,
            "should_sell": self.should_sell,
            "breakdown_count": self.breakdown_count,
            "min_signals": self.min_signals,
            "vwap": round(self.vwap, 2) if self.vwap is not None else None,
            "ma5": round(self.ma5, 2) if self.ma5 is not None else None,
            "ma15": round(self.ma15, 2) if self.ma15 is not None else None,
            "recent_low": round(self.recent_low, 2) if self.recent_low is not None else None,
            "volume_ratio": round(self.volume_ratio, 2) if self.volume_ratio is not None else None,
            "rsi_14": round(self.rsi_14, 2) if self.rsi_14 is not None else None,
            "below_vwap": self.below_vwap,
            "ma_bearish": self.ma_bearish,
            "volume_selloff": self.volume_selloff,
            "heavy_selling": self.heavy_selling,
            "support_broken": self.support_broken,
            "signals": list(self.signals),
            "support_signals": list(self.support_signals),
            "summary": self.summary,
        }


def analyze_intraday_stop_loss(
    bars: Sequence[Bar],
    current_price: float,
    min_signals: int = 2,
    vwap_tolerance: float = 0.002,
    require_volume_selloff: bool = True,
) -> StopLossAnalysis:
    """Evaluate intraday 1-minute bars to decide soft stop-loss vs pullback hold.

    Checks 4 intraday breakdown conditions:
      1. **VWAP 이탈**: ``current_price`` breaks below intraday VWAP.
      2. **단기이평 이탈**: ``current_price`` < 5-bar MA with bearish alignment/slope.
      3. **매도거래량 급증**: high-volume red candle (>= 1.5x prior avg volume, or
         >= 1.8x on previous completed bar without bounce).
      4. **단기저점 붕괴**: ``current_price`` breaks below recent 15-bar swing low.

    When ``require_volume_selloff=True`` (default), soft stop-loss only triggers
    when high-volume selling (투매) accompanies the trend breakdown (preventing
    shakeouts on low-volume pullbacks, while the 2nd-tier hard stop-loss still
    caps maximum loss unconditionally).

    If fewer than 3 intraday bars are available (``data_available=False``),
    returns ``should_sell=True`` as a fail-safe so risk protection never silently
    disables on API outages.
    """
    req_signals = max(1, int(min_signals))
    n = len(bars)
    if n < 3 or current_price <= 0:
        return StopLossAnalysis(
            bars_count=n,
            data_available=False,
            should_sell=True,
            breakdown_count=0,
            min_signals=req_signals,
            summary="분봉 데이터 부족 -> 기본 손절",
        )

    opens = [float(b.open) for b in bars]
    highs = [float(b.high) for b in bars]
    lows = [float(b.low) for b in bars]
    closes = [float(b.close) for b in bars]
    volumes = [max(0.0, float(b.volume)) for b in bars]

    cur = float(current_price)
    closes[-1] = cur
    highs[-1] = max(highs[-1], cur)
    lows[-1] = min(lows[-1], cur)

    signals: List[str] = []
    support_signals: List[str] = []

    # 1. Intraday VWAP breakdown
    total_vol = sum(volumes)
    if total_vol > 0:
        vwap = sum(((h + l + c) / 3.0) * v for h, l, c, v in zip(highs, lows, closes, volumes)) / total_vol
    else:
        vwap = sum(closes) / n
    below_vwap = cur < vwap * (1.0 - max(0.0, vwap_tolerance))
    if below_vwap:
        signals.append("VWAP 이탈")
    else:
        support_signals.append("VWAP 지지")

    # 2. Short-term minute MA breakdown (MA5 vs MA15 / falling slope)
    short_win = min(5, n)
    ma_short_series = sma_series(closes, short_win)
    ma5 = ma_short_series[-1]
    ma15: Optional[float] = None
    if n >= 8:
        long_win = min(15, n)
        ma15 = sma_series(closes, long_win)[-1]

    ma_falling = bool(
        n >= short_win + 2
        and ma_short_series[-1] is not None
        and ma_short_series[-2] is not None
        and ma_short_series[-3] is not None
        and ma_short_series[-1] < ma_short_series[-2] < ma_short_series[-3]
    )
    ma_bearish = bool(
        ma5 is not None
        and cur < ma5
        and (
            (ma15 is not None and ma5 < ma15)
            or ma_falling
            or (ma15 is None and cur < ma5 * 0.995)
        )
    )
    if ma_bearish:
        signals.append("단기이평 이탈")
    else:
        support_signals.append("단기이평 유지")

    # 3. Heavy bearish volume or 3 consecutive declining red candles
    prior_vols = volumes[:-1]
    avg_vol = (sum(prior_vols) / len(prior_vols)) if prior_vols else 0.0
    volume_ratio: Optional[float] = (volumes[-1] / avg_vol) if avg_vol > 0 else None

    last_bearish = closes[-1] < opens[-1]
    vol_selloff = bool(last_bearish and volume_ratio is not None and volume_ratio >= 1.5)
    if not vol_selloff and n >= 4:
        prev_vols = volumes[:-2]
        prev_avg = (sum(prev_vols) / len(prev_vols)) if prev_vols else 0.0
        if (
            prev_avg > 0
            and closes[-2] < opens[-2]
            and (volumes[-2] / prev_avg) >= 1.8
            and closes[-1] <= closes[-2]
        ):
            vol_selloff = True
            volume_ratio = volumes[-2] / prev_avg

    three_red = bool(
        n >= 3
        and closes[-1] < opens[-1]
        and closes[-2] < opens[-2]
        and closes[-3] < opens[-3]
        and closes[-1] < closes[-2] < closes[-3]
    )
    heavy_selling = vol_selloff or three_red
    if vol_selloff:
        tag = f"매도거래량 급증({volume_ratio:.1f}배)" if volume_ratio is not None else "매도거래량 급증"
        signals.append(tag)
    elif three_red:
        signals.append("연속 음봉 하락")
    else:
        support_signals.append("투매 없음")

    # 4. Recent intraday swing-low support breakdown
    prior_lows = lows[max(0, n - 16) : n - 1]
    recent_low: Optional[float] = min(prior_lows) if prior_lows else None
    support_broken = bool(recent_low is not None and recent_low > 0 and cur < recent_low)
    if support_broken:
        signals.append("단기저점 붕괴")
    else:
        support_signals.append("단기저점 지지")

    rsi_14 = compute_rsi(closes, 14)
    breakdown_count = len(signals)
    if require_volume_selloff:
        should_sell = bool(vol_selloff and breakdown_count >= req_signals)
    else:
        should_sell = breakdown_count >= req_signals

    if should_sell:
        summary = f"투매 동반 추세 이탈({breakdown_count}/4: {', '.join(signals)})" if vol_selloff else f"추세 이탈({breakdown_count}/4: {', '.join(signals)})"
    elif require_volume_selloff and not vol_selloff and breakdown_count >= req_signals:
        summary = f"무거래량 눌림목 보류(투매 없음 | 이탈 {breakdown_count}/4: {', '.join(signals)})"
    else:
        sup_text = ", ".join(support_signals[:2]) if support_signals else "지지 확인"
        sig_text = f" | 주의: {', '.join(signals)}" if signals else ""
        summary = f"추세 유지({breakdown_count}/{req_signals} 미만 | {sup_text}{sig_text})"

    return StopLossAnalysis(
        bars_count=n,
        data_available=True,
        should_sell=should_sell,
        breakdown_count=breakdown_count,
        min_signals=req_signals,
        vwap=vwap,
        ma5=ma5,
        ma15=ma15,
        recent_low=recent_low,
        volume_ratio=volume_ratio,
        rsi_14=rsi_14,
        below_vwap=below_vwap,
        ma_bearish=ma_bearish,
        volume_selloff=vol_selloff,
        heavy_selling=heavy_selling,
        support_broken=support_broken,
        signals=signals,
        support_signals=support_signals,
        summary=summary,
    )


@dataclass
class AddOnBuyAnalysis:
    """Intraday evaluation for triggering the 2nd 50% split-buy tranche."""

    should_add: bool = False
    trigger_type: str = ""  # "MOMENTUM_ADDON" | "PULLBACK_ADDON" | ""
    return_pct: float = 0.0
    vwap: Optional[float] = None
    ma5: Optional[float] = None
    volume_selloff: bool = False
    summary: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "should_add": self.should_add,
            "trigger_type": self.trigger_type,
            "return_pct": round(self.return_pct, 2),
            "vwap": round(self.vwap, 2) if self.vwap is not None else None,
            "ma5": round(self.ma5, 2) if self.ma5 is not None else None,
            "volume_selloff": self.volume_selloff,
            "summary": self.summary,
        }


def analyze_intraday_addon_buy(
    bars: Sequence[Bar],
    current_price: float,
    entry_price: float,
    momentum_min_pct: float = 0.015,
    momentum_max_pct: float = 0.038,
    pullback_min_pct: float = -0.025,
    pullback_max_pct: float = -0.012,
) -> AddOnBuyAnalysis:
    """Decide whether to execute the 2nd split-buy tranche (50% add-on).

    Supports BOTH user-selected triggers (whichever confirms first, max once):
      1. **상승 확인 (MOMENTUM_ADDON)**: ``+1.5% ~ +3.8%`` above 1st entry
         with intraday VWAP support (and no panic volume selloff).
      2. **눌림목 반등 (PULLBACK_ADDON)**: ``-1.2% ~ -2.5%`` pullback from 1st
         entry with NO panic selloff, VWAP/MA5 support, and bullish bounce candle.
         Never averages down inside the ``-3%`` stop-loss zone.
    """
    if entry_price <= 0 or current_price <= 0:
        return AddOnBuyAnalysis(summary="기준가 오류")

    cur = float(current_price)
    ret_ratio = (cur - float(entry_price)) / float(entry_price)
    ret_pct = ret_ratio * 100.0

    vwap: Optional[float] = None
    ma5: Optional[float] = None
    vol_selloff = False
    bouncing = False
    has_intraday = len(bars) >= 3

    if has_intraday:
        opens = [float(b.open) for b in bars]
        highs = [float(b.high) for b in bars]
        lows = [float(b.low) for b in bars]
        closes = [float(b.close) for b in bars]
        volumes = [max(0.0, float(b.volume)) for b in bars]
        closes[-1] = cur
        highs[-1] = max(highs[-1], cur)
        lows[-1] = min(lows[-1], cur)

        total_vol = sum(volumes)
        if total_vol > 0:
            vwap = sum(((h + l + c) / 3.0) * v for h, l, c, v in zip(highs, lows, closes, volumes)) / total_vol
        else:
            vwap = sum(closes) / len(closes)

        short_win = min(5, len(closes))
        ma5 = sma_series(closes, short_win)[-1]

        prior_vols = volumes[:-1]
        avg_vol = (sum(prior_vols) / len(prior_vols)) if prior_vols else 0.0
        vol_selloff = bool(
            closes[-1] < opens[-1] and avg_vol > 0 and (volumes[-1] / avg_vol) >= 1.5
        )
        # Bullish bar or meaningful rebound off bar low
        bouncing = bool(
            closes[-1] >= opens[-1]
            or (lows[-1] > 0 and cur >= lows[-1] * 1.004)
            or (len(closes) >= 2 and cur > closes[-2])
        )

    # 1) Momentum confirmation add-on (+1.5% ~ +3.8% & VWAP support)
    if momentum_min_pct <= ret_ratio <= momentum_max_pct:
        if not has_intraday:
            return AddOnBuyAnalysis(
                should_add=True,
                trigger_type="MOMENTUM_ADDON",
                return_pct=ret_pct,
                summary=f"상승 추세 확인 추가매수 ({ret_pct:+.2f}%)",
            )
        if not vol_selloff and (vwap is None or cur >= vwap * 0.998):
            return AddOnBuyAnalysis(
                should_add=True,
                trigger_type="MOMENTUM_ADDON",
                return_pct=ret_pct,
                vwap=vwap,
                ma5=ma5,
                volume_selloff=vol_selloff,
                summary=f"상승 추세 확인 추가매수 ({ret_pct:+.2f}%, VWAP 지지)",
            )

    # 2) Pullback support bounce add-on (-2.5% ~ -1.2%, no panic selloff, support + bounce)
    if pullback_min_pct <= ret_ratio <= pullback_max_pct and has_intraday and not vol_selloff:
        supported = bool(
            (vwap is not None and cur >= vwap * 0.995)
            or (ma5 is not None and cur >= ma5 * 0.997)
        )
        if supported and bouncing:
            return AddOnBuyAnalysis(
                should_add=True,
                trigger_type="PULLBACK_ADDON",
                return_pct=ret_pct,
                vwap=vwap,
                ma5=ma5,
                volume_selloff=vol_selloff,
                summary=f"눌림목 지지 반등 추가매수 ({ret_pct:+.2f}%, 투매 없음)",
            )

    return AddOnBuyAnalysis(
        should_add=False,
        trigger_type="",
        return_pct=ret_pct,
        vwap=vwap,
        ma5=ma5,
        volume_selloff=vol_selloff,
        summary=f"추가매수 조건 대기 ({ret_pct:+.2f}%)",
    )


@dataclass
class EntryQualityAnalysis:
    """Intraday anti-fakeout verification evaluated right before entering a BUY."""

    bars_count: int = 0
    data_available: bool = False
    passed: bool = True
    above_open: bool = True
    above_vwap: bool = True
    not_rejected_from_high: bool = True
    short_trend_ok: bool = True
    pullback_from_high_pct: float = 0.0
    vwap_stretch_pct: float = 0.0
    recent_spike_pct: float = 0.0
    vwap: Optional[float] = None
    ma5: Optional[float] = None
    day_open: Optional[float] = None
    day_high: Optional[float] = None
    prev_close: Optional[float] = None
    gap_pct: Optional[float] = None
    intraday_from_open_pct: Optional[float] = None
    reject_reasons: List[str] = field(default_factory=list)
    summary: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "bars_count": self.bars_count,
            "data_available": self.data_available,
            "passed": self.passed,
            "above_open": self.above_open,
            "above_vwap": self.above_vwap,
            "not_rejected_from_high": self.not_rejected_from_high,
            "short_trend_ok": self.short_trend_ok,
            "pullback_from_high_pct": round(self.pullback_from_high_pct, 2),
            "vwap_stretch_pct": round(self.vwap_stretch_pct, 2),
            "recent_spike_pct": round(self.recent_spike_pct, 2),
            "vwap": round(self.vwap, 2) if self.vwap is not None else None,
            "ma5": round(self.ma5, 2) if self.ma5 is not None else None,
            "day_open": round(self.day_open, 2) if self.day_open is not None else None,
            "day_high": round(self.day_high, 2) if self.day_high is not None else None,
            "prev_close": round(self.prev_close, 2) if self.prev_close is not None else None,
            "gap_pct": round(self.gap_pct, 2) if self.gap_pct is not None else None,
            "intraday_from_open_pct": (
                round(self.intraday_from_open_pct, 2)
                if self.intraday_from_open_pct is not None
                else None
            ),
            "reject_reasons": list(self.reject_reasons),
            "summary": self.summary,
        }


def analyze_intraday_entry_quality(
    bars: Sequence[Bar],
    current_price: float,
    day_open: Optional[float] = None,
    day_high: Optional[float] = None,
    prev_close: Optional[float] = None,
    max_pullback_from_high_pct: float = 2.5,
    min_pullback_from_high_pct: float = 0.0,
    max_recent_spike_pct: float = 0.0,
    max_vwap_stretch_pct: float = 0.0,
    max_zero_vol_ratio: float = 0.0,
    gap_exhaustion_min_gap_pct: float = 0.0,
    gap_exhaustion_max_intraday_pct: float = 2.0,
    stale_high_window_bars: int = 0,
) -> EntryQualityAnalysis:
    """Reject morning/intraday fakeout spikes right before submitting a BUY order.

    Verifies 4 anti-fakeout criteria on 1-minute intraday bars:
      1. **시가 위 유지**: ``current_price >= day_open`` (no intraday red reversal).
      2. **VWAP 위 유지**: ``current_price >= vwap * 0.998`` (above intraday volume-weighted avg).
      3. **고점 대비 과도한 윗꼬리/밀림 없음**: pullback from intraday high <= ``max_pullback_from_high_pct``.
      4. **최근 5분 단기 추세 양호**: ``current_price >= ma5 * 0.995``, no high-volume red dump candle,
         and not 2 consecutive declining red candles immediately before entry.

    If fewer than 3 intraday bars are available (``data_available=False``),
    returns ``passed=True`` so callers without minute data still function.
    """
    n = len(bars)
    if n < 3 or current_price <= 0:
        return EntryQualityAnalysis(
            bars_count=n,
            data_available=False,
            passed=True,
            summary="분봉 부족 -> 기본 통과",
        )

    opens = [float(b.open) for b in bars]
    highs = [float(b.high) for b in bars]
    lows = [float(b.low) for b in bars]
    closes = [float(b.close) for b in bars]
    volumes = [max(0.0, float(b.volume)) for b in bars]

    cur = float(current_price)
    closes[-1] = cur
    highs[-1] = max(highs[-1], cur)
    lows[-1] = min(lows[-1], cur)

    eff_open = float(day_open) if (day_open is not None and day_open > 0) else opens[0]
    eff_high = max(highs + ([float(day_high)] if (day_high is not None and day_high > 0) else []))
    eff_prev = float(prev_close) if (prev_close is not None and prev_close > 0) else None
    gap_pct = ((eff_open - eff_prev) / eff_prev * 100.0) if (eff_prev and eff_open > 0) else None
    intraday_from_open_pct = ((cur - eff_open) / eff_open * 100.0) if eff_open > 0 else None

    total_vol = sum(volumes)
    if total_vol > 0:
        vwap = sum(((h + l + c) / 3.0) * v for h, l, c, v in zip(highs, lows, closes, volumes)) / total_vol
    else:
        vwap = sum(closes) / n

    short_win = min(5, n)
    ma5 = sma_series(closes, short_win)[-1]

    prior_vols = volumes[:-1]
    avg_vol = (sum(prior_vols) / len(prior_vols)) if prior_vols else 0.0
    vol_selloff = bool(
        closes[-1] < opens[-1] and avg_vol > 0 and (volumes[-1] / avg_vol) >= 1.5
    )
    two_red_falling = bool(
        n >= 2
        and closes[-1] < opens[-1]
        and closes[-2] < opens[-2]
        and closes[-1] < closes[-2]
    )

    pullback_pct = ((eff_high - cur) / eff_high * 100.0) if eff_high > 0 else 0.0
    vwap_stretch_pct = ((cur - vwap) / vwap * 100.0) if vwap > 0 else 0.0
    # Recent 1~2 minute vertical spike % (to avoid chasing a fresh big green candle peak)
    spike_ref_open = opens[-2] if n >= 2 and opens[-2] > 0 else opens[-1]
    recent_2m_spike = ((cur - spike_ref_open) / spike_ref_open * 100.0) if spike_ref_open > 0 else 0.0
    recent_1m_spike = ((cur - opens[-1]) / opens[-1] * 100.0) if opens[-1] > 0 else 0.0
    recent_spike_pct = max(recent_1m_spike, recent_2m_spike)

    max_pb = max(0.5, float(max_pullback_from_high_pct))
    min_pb = max(0.0, float(min_pullback_from_high_pct or 0.0))
    max_spike = max(0.0, float(max_recent_spike_pct or 0.0))
    max_vwap_ext = max(0.0, float(max_vwap_stretch_pct or 0.0))

    reasons: List[str] = []
    above_open = cur >= eff_open if eff_open > 0 else True
    if not above_open:
        reasons.append(f"시가({eff_open:,.0f}) 이탈")

    above_vwap = cur >= vwap * 0.998 if vwap > 0 else True
    if not above_vwap:
        reasons.append(f"VWAP({vwap:,.0f}) 이탈")
    elif max_vwap_ext > 0 and vwap_stretch_pct > max_vwap_ext:
        reasons.append(f"VWAP 과이격(+{vwap_stretch_pct:.1f}% > +{max_vwap_ext:.1f}%)")

    not_rejected = pullback_pct <= max_pb
    if not not_rejected:
        reasons.append(f"고점대비 -{pullback_pct:.1f}% 밀림")
    elif min_pb > 0 and pullback_pct < min_pb:
        reasons.append(f"꼭지 추격 금지(고점대비 -{pullback_pct:.2f}% < -{min_pb:.1f}% 눌림 대기)")

    if max_spike > 0 and recent_spike_pct >= max_spike:
        reasons.append(f"직전 급등 양봉 추격 금지(최근 +{recent_spike_pct:.1f}% 급등)")

    above_ma5 = (ma5 is None) or (cur >= ma5 * 0.995)
    short_trend_ok = bool(above_ma5 and not vol_selloff and not two_red_falling)
    if not above_ma5:
        reasons.append("5분선 이탈")
    elif vol_selloff:
        reasons.append("매도거래량 급증")
    elif two_red_falling:
        reasons.append("연속 음봉 하락")

    max_zv = max(0.0, min(1.0, float(max_zero_vol_ratio or 0.0)))
    if max_zv > 0 and n >= 5:
        recent_completed = volumes[max(0, n - 11) : n - 1]
        if recent_completed:
            zero_bars = sum(1 for v in recent_completed if v <= 0)
            if (zero_bars / len(recent_completed)) >= max_zv:
                reasons.append(
                    f"거래절벽(최근 {len(recent_completed)}분 중 {zero_bars}분 거래량 0)"
                )

    min_gap_exh = max(0.0, float(gap_exhaustion_min_gap_pct or 0.0))
    max_intra_exh = max(0.0, float(gap_exhaustion_max_intraday_pct or 0.0))
    if (
        min_gap_exh > 0
        and gap_pct is not None
        and intraday_from_open_pct is not None
        and gap_pct >= min_gap_exh
        and intraday_from_open_pct <= max_intra_exh
    ):
        reasons.append(
            f"갭상승 소진(장전 갭 {gap_pct:+.1f}%, 시가대비 {intraday_from_open_pct:+.1f}% 횡보)"
        )

    stale_win = max(0, int(stale_high_window_bars or 0))
    if (
        stale_win > 0
        and day_high is not None
        and float(day_high) > 0
        and n >= min(stale_win, 15)
    ):
        recent_highs = highs[-stale_win:]
        recent_max = max(recent_highs) if recent_highs else 0.0
        if recent_max < float(day_high) * 0.997:
            reasons.append(
                f"고점 노후화(최근 {len(recent_highs)}분 내 당일고가 {float(day_high):,.0f} 미근접, 최근최고 {recent_max:,.0f})"
            )

    passed = len(reasons) == 0
    summary = (
        f"눌림 지지 진입 통과 (VWAP {vwap:,.0f} +{vwap_stretch_pct:.1f}%, 고점대비 -{pullback_pct:.1f}%)"
        if passed
        else f"뻥카/추격 필터 차단 ({', '.join(reasons)})"
    )
    return EntryQualityAnalysis(
        bars_count=n,
        data_available=True,
        passed=passed,
        above_open=above_open,
        above_vwap=above_vwap,
        not_rejected_from_high=not_rejected,
        short_trend_ok=short_trend_ok,
        pullback_from_high_pct=pullback_pct,
        vwap_stretch_pct=vwap_stretch_pct,
        recent_spike_pct=recent_spike_pct,
        vwap=vwap,
        ma5=ma5,
        day_open=eff_open,
        day_high=eff_high,
        prev_close=eff_prev,
        gap_pct=gap_pct,
        intraday_from_open_pct=intraday_from_open_pct,
        reject_reasons=reasons,
        summary=summary,
    )


@dataclass
class ProfitExitAnalysis:
    """Intraday dynamic take-profit & trailing-stop evaluation on 1-minute bars."""

    bars_count: int = 0
    data_available: bool = False
    activated: bool = False
    trailing_triggered: bool = False
    should_sell: bool = False
    return_pct: float = 0.0
    peak_return_pct: float = 0.0
    drawdown_from_peak_pct: float = 0.0
    vwap: Optional[float] = None
    ma5: Optional[float] = None
    upper_wick_rejection: bool = False
    below_ma5: bool = False
    volume_selloff: bool = False
    exhaustion_signals: List[str] = field(default_factory=list)
    summary: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "bars_count": self.bars_count,
            "data_available": self.data_available,
            "activated": self.activated,
            "trailing_triggered": self.trailing_triggered,
            "should_sell": self.should_sell,
            "return_pct": round(self.return_pct, 2),
            "peak_return_pct": round(self.peak_return_pct, 2),
            "drawdown_from_peak_pct": round(self.drawdown_from_peak_pct, 2),
            "vwap": round(self.vwap, 2) if self.vwap is not None else None,
            "ma5": round(self.ma5, 2) if self.ma5 is not None else None,
            "upper_wick_rejection": self.upper_wick_rejection,
            "below_ma5": self.below_ma5,
            "volume_selloff": self.volume_selloff,
            "exhaustion_signals": list(self.exhaustion_signals),
            "summary": self.summary,
        }


def analyze_intraday_profit_exit(
    bars: Sequence[Bar],
    current_price: float,
    avg_price: float,
    peak_price: float,
    activate_pct: float = 0.03,
    trailing_drop_pct: float = 0.015,
) -> ProfitExitAnalysis:
    """Evaluate dynamic profit exit once a position reaches *activate_pct* (e.g. +3%).

    - **Hard trailing stop**: once peak return >= ``activate_pct``, if price
      drops >= ``trailing_drop_pct`` (e.g. -1.5%) from ``peak_price``,
      ``trailing_triggered=True`` and ``should_sell=True`` unconditionally.
    - **Exhaustion cues (for AI & quantitative fallback)**: detects long upper
      wick rejection, 5-min MA break, VWAP loss, or heavy red volume bar at peak.
    """
    if avg_price <= 0 or current_price <= 0:
        return ProfitExitAnalysis(summary="기준가 오류")

    cur = float(current_price)
    avg = float(avg_price)
    peak = max(float(peak_price or 0.0), cur, avg)
    ret_ratio = (cur - avg) / avg
    peak_ratio = (peak - avg) / avg
    dd_ratio = ((peak - cur) / peak) if peak > 0 else 0.0

    act_thr = max(0.005, float(activate_pct))
    trail_thr = max(0.003, float(trailing_drop_pct))
    activated = peak_ratio >= act_thr
    trailing_triggered = bool(activated and dd_ratio >= trail_thr)

    n = len(bars)
    vwap: Optional[float] = None
    ma5: Optional[float] = None
    upper_wick_rej = False
    below_ma5 = False
    vol_selloff = False
    signals: List[str] = []

    if n >= 3:
        opens = [float(b.open) for b in bars]
        highs = [float(b.high) for b in bars]
        lows = [float(b.low) for b in bars]
        closes = [float(b.close) for b in bars]
        volumes = [max(0.0, float(b.volume)) for b in bars]
        closes[-1] = cur
        highs[-1] = max(highs[-1], cur)
        lows[-1] = min(lows[-1], cur)

        total_vol = sum(volumes)
        if total_vol > 0:
            vwap = sum(((h + l + c) / 3.0) * v for h, l, c, v in zip(highs, lows, closes, volumes)) / total_vol
        else:
            vwap = sum(closes) / n

        ma5 = sma_series(closes, min(5, n))[-1]
        if ma5 is not None and cur < ma5 * 0.997:
            below_ma5 = True
            signals.append("5분선 이탈")

        bar_range = highs[-1] - lows[-1]
        upper_wick = highs[-1] - max(opens[-1], closes[-1])
        if bar_range > 0 and (upper_wick / bar_range) >= 0.55 and (upper_wick / highs[-1]) >= 0.008:
            upper_wick_rej = True
            signals.append("고점 윗꼬리 저항")

        prior_vols = volumes[:-1]
        avg_vol = (sum(prior_vols) / len(prior_vols)) if prior_vols else 0.0
        if closes[-1] < opens[-1] and avg_vol > 0 and (volumes[-1] / avg_vol) >= 1.5:
            vol_selloff = True
            signals.append(f"고점 매도거래량 급증({volumes[-1] / avg_vol:.1f}배)")

        if vwap is not None and cur < vwap:
            signals.append("VWAP 이탈")

    # Quantitative fallback sell trigger: trailing stop OR 2+ exhaustion signals while in profit
    should_sell = bool(trailing_triggered or (activated and ret_ratio > 0 and len(signals) >= 2))
    if trailing_triggered:
        summary = (
            f"트레일링 익절 도달 (고점 {peak_ratio * 100:+.2f}% → 현재 {ret_ratio * 100:+.2f}%, "
            f"고점대비 -{dd_ratio * 100:.2f}%)"
        )
    elif activated and signals:
        summary = f"수익 구간 모멘텀 둔화 주의 ({ret_ratio * 100:+.2f}% | {', '.join(signals)})"
    elif activated:
        summary = f"수익 구간 강세 유지 ({ret_ratio * 100:+.2f}%, 고점대비 -{dd_ratio * 100:.2f}%)"
    else:
        summary = f"동적 익절 대기 ({ret_ratio * 100:+.2f}% < +{act_thr * 100:.1f}%)"

    return ProfitExitAnalysis(
        bars_count=n,
        data_available=n >= 3,
        activated=activated,
        trailing_triggered=trailing_triggered,
        should_sell=should_sell,
        return_pct=ret_ratio * 100.0,
        peak_return_pct=peak_ratio * 100.0,
        drawdown_from_peak_pct=dd_ratio * 100.0,
        vwap=vwap,
        ma5=ma5,
        upper_wick_rejection=upper_wick_rej,
        below_ma5=below_ma5,
        volume_selloff=vol_selloff,
        exhaustion_signals=signals,
        summary=summary,
    )
