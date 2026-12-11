"""Momentum Divergence Engine for Forex-AI.
Detects Regular & Hidden Divergences for RSI and MACD using Fractal Swing Pivots.
Wing: market | Topic: divergence | Updated: 2026-11-07
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Sequence

from forex_ai.strategy.contracts import Candle
from forex_ai.market.indicators import OHLCV, rsi, macd


@dataclass(frozen=True)
class PivotPoint:
    index: int
    price: float
    indicator_val: float


@dataclass(frozen=True)
class DivergenceResult:
    signal: str  # "REGULAR_BULLISH" | "REGULAR_BEARISH" | "HIDDEN_BULLISH" | "HIDDEN_BEARISH" | "NONE"
    score: float  # -1.0 to +1.0
    details: dict[str, float | str | int]


def find_swing_pivots(
    highs: Sequence[float],
    lows: Sequence[float],
    ind_values: Sequence[float],
    left: int = 3,
    right: int = 2,
    lookback: int = 40,
) -> tuple[list[PivotPoint], list[PivotPoint]]:
    """Tim cac dinh va day swing pivot trong khoang lookback."""
    n = len(highs)
    start_idx = max(left, n - lookback)
    end_idx = n - right

    high_pivots: list[PivotPoint] = []
    low_pivots: list[PivotPoint] = []

    for i in range(start_idx, end_idx):
        h = highs[i]
        l = lows[i]

        # Kiem tra dinh (Swing High)
        if all(highs[j] < h for j in range(i - left, i)) and all(highs[j] <= h for j in range(i + 1, i + right + 1)):
            high_pivots.append(PivotPoint(i, h, ind_values[i]))

        # Kiem tra day (Swing Low)
        if all(lows[j] > l for j in range(i - left, i)) and all(lows[j] >= l for j in range(i + 1, i + right + 1)):
            low_pivots.append(PivotPoint(i, l, ind_values[i]))

    return high_pivots, low_pivots


def detect_rsi_divergence(
    bars: Sequence[OHLCV],
    rsi_period: int = 14,
    lookback: int = 45,
    pivot_left: int = 3,
    pivot_right: int = 2,
) -> DivergenceResult:
    """Nhan dien phan ky RSI giua 2 swing pivots gan nhat."""
    if len(bars) < rsi_period + lookback:
        return DivergenceResult("NONE", 0.0, {"reason": "INSUFFICIENT_BARS"})

    closes = [float(b.close) for b in bars]
    highs = [float(b.high) for b in bars]
    lows = [float(b.low) for b in bars]

    # Tinh RSI day du cho cac nens
    rsi_series: list[float] = []
    for i in range(rsi_period + 1, len(closes) + 1):
        val = rsi(closes[:i], rsi_period)
        rsi_series.append(val if val is not None else 50.0)

    offset = len(closes) - len(rsi_series)
    high_pivots, low_pivots = find_swing_pivots(
        highs[offset:], lows[offset:], rsi_series, left=pivot_left, right=pivot_right, lookback=lookback
    )

    # 1. Kiem tra phan ky Day (Bullish Divergence)
    if len(low_pivots) >= 2:
        p1 = low_pivots[-2]  # Day cu
        p2 = low_pivots[-1]  # Day moi

        # Regular Bullish: Gia tao day thap hon, nhung RSI tao day cao hon
        if p2.price < p1.price and p2.indicator_val > p1.indicator_val:
            return DivergenceResult(
                "REGULAR_BULLISH",
                1.0,
                {
                    "type": "REGULAR_BULLISH",
                    "p1_price": p1.price,
                    "p2_price": p2.price,
                    "p1_rsi": p1.indicator_val,
                    "p2_rsi": p2.indicator_val,
                },
            )
        # Hidden Bullish: Gia tao day cao hon, nhung RSI tao day thap hon
        elif p2.price > p1.price and p2.indicator_val < p1.indicator_val:
            return DivergenceResult(
                "HIDDEN_BULLISH",
                0.6,
                {
                    "type": "HIDDEN_BULLISH",
                    "p1_price": p1.price,
                    "p2_price": p2.price,
                    "p1_rsi": p1.indicator_val,
                    "p2_rsi": p2.indicator_val,
                },
            )

    # 2. Kiem tra phan ky Dinh (Bearish Divergence)
    if len(high_pivots) >= 2:
        p1 = high_pivots[-2]  # Dinh cu
        p2 = high_pivots[-1]  # Dinh moi

        # Regular Bearish: Gia tao dinh cao hon, nhung RSI tao dinh thap hon
        if p2.price > p1.price and p2.indicator_val < p1.indicator_val:
            return DivergenceResult(
                "REGULAR_BEARISH",
                -1.0,
                {
                    "type": "REGULAR_BEARISH",
                    "p1_price": p1.price,
                    "p2_price": p2.price,
                    "p1_rsi": p1.indicator_val,
                    "p2_rsi": p2.indicator_val,
                },
            )
        # Hidden Bearish: Gia tao dinh thap hon, nhung RSI tao dinh cao hon
        elif p2.price < p1.price and p2.indicator_val > p1.indicator_val:
            return DivergenceResult(
                "HIDDEN_BEARISH",
                -0.6,
                {
                    "type": "HIDDEN_BEARISH",
                    "p1_price": p1.price,
                    "p2_price": p2.price,
                    "p1_rsi": p1.indicator_val,
                    "p2_rsi": p2.indicator_val,
                },
            )

    return DivergenceResult("NONE", 0.0, {"reason": "NO_DIVERGENCE"})


def detect_macd_divergence(
    bars: Sequence[OHLCV],
    fast: int = 12,
    slow: int = 26,
    signal: int = 9,
    lookback: int = 45,
    pivot_left: int = 3,
    pivot_right: int = 2,
) -> DivergenceResult:
    """Nhan dien phan ky MACD Histogram giua 2 swing pivots gan nhat."""
    needed = slow + signal + lookback
    if len(bars) < needed:
        return DivergenceResult("NONE", 0.0, {"reason": "INSUFFICIENT_BARS"})

    closes = [float(b.close) for b in bars]
    highs = [float(b.high) for b in bars]
    lows = [float(b.low) for b in bars]

    hist_series: list[float] = []
    min_len = slow + signal
    for i in range(min_len, len(closes) + 1):
        m = macd(closes[:i], fast=fast, slow=slow, signal=signal)
        hist_series.append(m.histogram if m is not None else 0.0)

    offset = len(closes) - len(hist_series)
    high_pivots, low_pivots = find_swing_pivots(
        highs[offset:], lows[offset:], hist_series, left=pivot_left, right=pivot_right, lookback=lookback
    )

    # Bullish Divergence on Histogram
    if len(low_pivots) >= 2:
        p1 = low_pivots[-2]
        p2 = low_pivots[-1]
        if p2.price < p1.price and p2.indicator_val > p1.indicator_val:
            return DivergenceResult(
                "REGULAR_BULLISH",
                1.0,
                {
                    "type": "REGULAR_BULLISH",
                    "p1_price": p1.price,
                    "p2_price": p2.price,
                    "p1_hist": p1.indicator_val,
                    "p2_hist": p2.indicator_val,
                },
            )

    # Bearish Divergence on Histogram
    if len(high_pivots) >= 2:
        p1 = high_pivots[-2]
        p2 = high_pivots[-1]
        if p2.price > p1.price and p2.indicator_val < p1.indicator_val:
            return DivergenceResult(
                "REGULAR_BEARISH",
                -1.0,
                {
                    "type": "REGULAR_BEARISH",
                    "p1_price": p1.price,
                    "p2_price": p2.price,
                    "p1_hist": p1.indicator_val,
                    "p2_hist": p2.indicator_val,
                },
            )

    return DivergenceResult("NONE", 0.0, {"reason": "NO_DIVERGENCE"})
