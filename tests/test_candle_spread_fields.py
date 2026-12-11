"""Closed-bar spread enrichment for microstructure strategies (NY Squeeze)."""
from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from forex_ai.integration.adapters import timeframe_snapshot
from forex_ai.strategy.contracts import Candle

START = datetime(2026, 1, 1, tzinfo=UTC)


def _raw(index: int, spread: int = 160) -> dict:
    price = 2600.0 + index
    stamp = int((START + timedelta(minutes=15 * index)).timestamp())
    return {
        "time": stamp,
        "open": price,
        "high": price + 1.0,
        "low": price - 1.0,
        "close": price + 0.5,
        "tick_volume": 100 + index,
        "spread": spread,
    }


def test_point_size_converts_spread_points_to_price_and_rolls_mean():
    rows = [_raw(index, 160 if index < 5 else 320) for index in range(12)]
    snapshot = timeframe_snapshot("M15", rows, point_size=0.001, spread_window=10)
    closed = snapshot.closed_bars
    assert closed[0].spread_close == pytest.approx(0.16)
    assert closed[0].tick_count == 100
    assert closed[5].spread_close == pytest.approx(0.32)
    expected_mean = (5 * 0.16 + 1 * 0.32) / 6
    assert closed[5].spread_mean == pytest.approx(expected_mean)
    assert closed[5].spread_max == pytest.approx(0.32)
    # Window rolls: at bar 10 the window (bars 1..10) holds four 0.16 and six 0.32.
    assert closed[10].spread_mean == pytest.approx((4 * 0.16 + 6 * 0.32) / 10)


def test_without_point_size_microstructure_fields_stay_empty():
    snapshot = timeframe_snapshot("M15", [_raw(index) for index in range(3)])
    assert all(bar.spread_close is None and bar.spread_mean is None for bar in snapshot.closed_bars)
    assert all(bar.tick_count is not None for bar in snapshot.closed_bars)


@pytest.mark.parametrize("kwargs", [
    {"spread_close": -0.01},
    {"spread_mean": float("nan")},
    {"tick_count": -1},
    {"tick_count": 1.5},
])
def test_candle_rejects_invalid_microstructure_values(kwargs):
    with pytest.raises(ValueError):
        Candle(START, 1.0, 1.1, 0.9, 1.05, 10.0, **kwargs)
