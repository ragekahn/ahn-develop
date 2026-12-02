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
