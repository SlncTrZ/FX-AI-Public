"""Mandatory regressions for WP-02 Dataset Quality & Causal Common Clock.
Tests:
1. H1 12:00 unavailable at 12:15 and available after 13:00 (bar OPEN semantics).
2. Future data perturbation does not alter earlier decisions.
3. Forming, stale, duplicate, out-of-order, and gaps have explicit classification reasons.
"""
from datetime import datetime, timedelta, timezone

import pytest

from forex_ai.market.data_clock import (
    timeframe_to_timedelta,
    bar_close_time,
    is_bar_closed,
    filter_closed_bars,
    classify_data_gap,
    audit_bar_sequence,
)
from forex_ai.strategy.contracts import Candle, TimeframeSnapshot, MarketSnapshot


def _candle(open_time: datetime, open_p: float = 100.0, close_p: float = 100.0) -> Candle:
    high_p = max(open_p, close_p) * 1.01
    low_p = max(0.01, min(open_p, close_p) * 0.99)
    return Candle(open_time, open_p, high_p, low_p, close_p, 1000)


def test_h1_bar_open_at_noon_unavailable_at_1215_and_available_after_1300():
    # H1 bar opened at 12:00 UTC
    noon_h1 = datetime(2026, 1, 5, 12, 0, tzinfo=timezone.utc)
    bar = _candle(noon_h1, 100.0, 101.0)

    # In MT5 conventions, bar_close_time is 13:00:00 UTC
    assert bar_close_time(noon_h1, "H1") == datetime(2026, 1, 5, 13, 0, tzinfo=timezone.utc)

    # At 12:15:00 UTC, the bar is still forming: NOT closed, NOT available
    at_1215 = datetime(2026, 1, 5, 12, 15, tzinfo=timezone.utc)
    assert not is_bar_closed(noon_h1, "H1", at_1215)
    assert filter_closed_bars([bar], "H1", at_1215) == ()

    # At 12:59:59 UTC, still forming: NOT closed
    at_1259 = datetime(2026, 1, 5, 12, 59, 59, tzinfo=timezone.utc)
    assert not is_bar_closed(noon_h1, "H1", at_1259)
    assert filter_closed_bars([bar], "H1", at_1259) == ()

    # At 13:00:00 UTC, the bar is closed and available
    at_1300 = datetime(2026, 1, 5, 13, 0, 0, tzinfo=timezone.utc)
    assert is_bar_closed(noon_h1, "H1", at_1300)
    assert filter_closed_bars([bar], "H1", at_1300) == (bar,)

    # At 13:15:00 UTC, the bar remains closed and available
    at_1315 = datetime(2026, 1, 5, 13, 15, tzinfo=timezone.utc)
    assert is_bar_closed(noon_h1, "H1", at_1315)
    assert filter_closed_bars([bar], "H1", at_1315) == (bar,)


def test_future_data_perturbation_does_not_leak_into_earlier_decisions():
    from forex_ai.market.scoring_matrix import evaluate_scoring_matrix
    start = datetime(2026, 1, 5, 0, 0, tzinfo=timezone.utc)
    base_bars = [_candle(start + timedelta(minutes=15 * i), 100.0 + i * 0.1, 100.0 + i * 0.1) for i in range(80)]

    # Decision at bar 75 (15-min bars, clock = 75 * 15 min = 18:45)
    decision_time = start + timedelta(minutes=15 * 76)  # after bar 75 closes
    available_base = filter_closed_bars(base_bars, "M15", decision_time)
    result_base = evaluate_scoring_matrix(available_base, "BUY", 100.0, 1.5)

    # Now perturb bar 78 and 79 with extreme values
    perturbed_bars = list(base_bars)
    perturbed_bars[78] = _candle(start + timedelta(minutes=15 * 78), 99999.0, 99999.0)
    perturbed_bars[79] = _candle(start + timedelta(minutes=15 * 79), 1.0, 1.0)

    # When evaluated causally with decision_time, future bars must not leak
    available_perturbed = filter_closed_bars(perturbed_bars, "M15", decision_time)
    result_perturbed = evaluate_scoring_matrix(available_perturbed, "BUY", 100.0, 1.5)

    assert result_base.total_score == result_perturbed.total_score
    assert result_base.action == result_perturbed.action
    assert result_base.regime == result_perturbed.regime
    assert result_base.details == result_perturbed.details


def test_gap_classification_distinguishes_weekend_closure_vs_intraday_gap():
    # Friday 21:00 UTC to Sunday 21:00 UTC (48 hours)
    friday_close = datetime(2026, 1, 9, 21, 0, tzinfo=timezone.utc)  # Friday
    sunday_open = datetime(2026, 1, 11, 21, 0, tzinfo=timezone.utc)  # Sunday
    assert classify_data_gap(friday_close, sunday_open, "H1") == "WEEKEND_SCHEDULED_CLOSURE"

    # Monday 10:00 UTC to Monday 12:00 UTC on H1: missing 1 bar (intraday gap)
    mon_10 = datetime(2026, 1, 12, 10, 0, tzinfo=timezone.utc)
    mon_12 = datetime(2026, 1, 12, 12, 0, tzinfo=timezone.utc)
    assert classify_data_gap(mon_10, mon_12, "H1") == "INTRADAY_DATA_GAP"

    # Strictly consecutive bars
    mon_11 = datetime(2026, 1, 12, 11, 0, tzinfo=timezone.utc)
    assert classify_data_gap(mon_10, mon_11, "H1") == "NORMAL"

    # Out of order
    assert classify_data_gap(mon_11, mon_10, "H1") == "INVALID_OUT_OF_ORDER"


def test_audit_bar_sequence_reports_explicit_reasons():
    t0 = datetime(2026, 1, 12, 0, 0, tzinfo=timezone.utc)
    bars = [
        _candle(t0),
        _candle(t0 + timedelta(hours=1)),
        _candle(t0 + timedelta(hours=3)),  # 1 hour missing gap
        _candle(t0 + timedelta(hours=3)),  # duplicate
    ]
    report = audit_bar_sequence(bars, "H1")
    assert not report["is_valid"]
    assert report["duplicates"] == 1
    assert report["intraday_gaps"] >= 1
    assert any(g["reason"] == "INTRADAY_DATA_GAP" for g in report["gap_reasons"])
