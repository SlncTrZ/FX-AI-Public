"""Tests for Indicator Parity, Wilder ATR, and MT5/MQL5 mathematical conventions."""
from __future__ import annotations

import math
from dataclasses import dataclass
import pytest

from forex_ai.market.indicators import (
    atr,
    atr_wilder,
    ema,
    rsi,
    stochastic,
    sma,
)


@dataclass
class Bar:
    open: float
    high: float
    low: float
    close: float
    volume: float = 1.0


def test_atr_legacy_default_remains_sma_tr():
    """Verify that atr(bars, period) defaults to legacy SMA True Range."""
    bars = [
        Bar(10, 12, 9, 11),
        Bar(11, 14, 10, 13),  # TR = max(14-10, 14-11, 11-10) = 4
        Bar(13, 15, 12, 14),  # TR = max(15-12, 15-13, 13-12) = 3
        Bar(14, 17, 13, 16),  # TR = max(17-13, 17-14, 14-13) = 4
    ]
    # TRs: [4, 3, 4]
    # Period 2 SMA: (3 + 4) / 2 = 3.5
    assert atr(bars, 2) == 3.5
    assert atr(bars, 2, smoothing="sma") == 3.5


def test_atr_wilder_rma_recursive_smoothing():
    """Verify that atr_wilder uses Wilder recursive smoothing: RMA_t = (RMA_{t-1} * (N-1) + TR_t) / N."""
    bars = [
        Bar(10, 12, 9, 11),
        Bar(11, 14, 10, 13),  # TR = 4
        Bar(13, 15, 12, 14),  # TR = 3
        Bar(14, 18, 13, 16),  # TR = 4
        Bar(16, 20, 15, 19),  # TR = 5
    ]
    # TRs: [4, 3, 5, 5]
    # Period = 2:
    # Seed RMA (first 2 TRs): (4 + 3) / 2 = 3.5
    # Step 3 (TR=5): (3.5 * 1 + 5) / 2 = 4.25
    # Step 4 (TR=5): (4.25 * 1 + 5) / 2 = 4.625
    val = atr_wilder(bars, 2)
    assert math.isclose(val, 4.625, rel_tol=1e-9)
    assert math.isclose(atr(bars, 2, smoothing="wilder"), 4.625, rel_tol=1e-9)


def test_atr_unsupported_smoothing_raises():
    bars = [Bar(10, 12, 9, 11), Bar(11, 14, 10, 13)]
    with pytest.raises(ValueError, match="unsupported atr smoothing mode"):
        atr(bars, 2, smoothing="invalid_mode")


def test_ema_multi_period_and_deep_warmup():
    """Verify EMA multi-period calculation on deep series (>200 bars)."""
    # Create 250 bars with linear ramp
    closes = [100.0 + i * 0.5 for i in range(250)]
    ema_20 = ema(closes, 20)
    ema_50 = ema(closes, 50)
    ema_200 = ema(closes, 200)

    # In an uptrend, fast EMA > mid EMA > slow EMA
    assert ema_20 > ema_50 > ema_200
    assert math.isfinite(ema_20)
    assert math.isfinite(ema_50)
    assert math.isfinite(ema_200)


def test_stochastic_oscillator_bounds():
    bars = [Bar(100 + i, 105 + i, 95 + i, 102 + i) for i in range(50)]
    res = stochastic(bars, k_period=14, d_period=3)
    assert res is not None
    assert 0.0 <= res.percent_k <= 100.0
    assert 0.0 <= res.percent_d <= 100.0


def test_rsi_wilder_smoothing():
    # 30 bars of strictly upward movement -> RSI should be high (>70)
    closes_up = [100.0 + i * 2.0 for i in range(30)]
    rsi_val = rsi(closes_up, 14)
    assert rsi_val is not None
    assert rsi_val > 90.0
