"""Causal Market Data Clock, Timeframe Availability, and Gap Classification.
Created: 2026-11-07 18:25 UTC.
Integrates MT5 bar-open semantics with strict causal availability (available_at <= decision_time).
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Sequence, Any

from forex_ai.strategy.contracts import Candle

TIMEFRAME_MINUTES: dict[str, int] = {
    "M1": 1,
    "M5": 5,
    "M15": 15,
    "M30": 30,
    "H1": 60,
    "H4": 240,
    "D1": 1440,
}


def timeframe_to_timedelta(timeframe: str) -> timedelta:
    """Return the duration for a given timeframe identifier."""
    if timeframe not in TIMEFRAME_MINUTES:
        raise ValueError(f"Unsupported timeframe: {timeframe}. Must be one of {list(TIMEFRAME_MINUTES.keys())}")
    return timedelta(minutes=TIMEFRAME_MINUTES[timeframe])


def bar_close_time(bar_open_time: datetime, timeframe: str) -> datetime:
    """Calculate the exact close timestamp of a bar given its open timestamp and timeframe.

    In MT5 conventions, bar timestamps denote bar OPEN. A bar is not completed/closed
    until bar_open_time + timeframe_duration.
    """
    if bar_open_time.tzinfo is None:
        raise ValueError("bar_open_time must be timezone-aware")
    return bar_open_time + timeframe_to_timedelta(timeframe)


def is_bar_closed(bar_open_time: datetime, timeframe: str, as_of: datetime) -> bool:
    """Check if a bar is fully closed and available at the given observation timestamp."""
    if as_of.tzinfo is None:
        raise ValueError("as_of must be timezone-aware")
    return bar_close_time(bar_open_time, timeframe) <= as_of


def filter_closed_bars(
    bars: Sequence[Candle],
    timeframe: str,
    as_of: datetime,
) -> tuple[Candle, ...]:
    """Filter candidate bars strictly returning only those that closed on or before as_of.

    Prevents look-ahead leakage where forming or future bars are mistakenly treated as closed.
    """
    if as_of.tzinfo is None:
        raise ValueError("as_of must be timezone-aware")
    return tuple(b for b in bars if is_bar_closed(b.time_utc, timeframe, as_of))


def classify_data_gap(
    prev_bar_time: datetime,
    next_bar_time: datetime,
    timeframe: str,
) -> str:
    """Classify the relationship between two consecutive bars.

    Returns:
        - "NORMAL": exactly consecutive bars with expected stride.
        - "WEEKEND_SCHEDULED_CLOSURE": gap spanning Friday close to Sunday open.
        - "INTRADAY_DATA_GAP": unexpected missing bars during market open hours.
        - "INVALID_OUT_OF_ORDER": next bar is not strictly newer than previous bar.
    """
    if prev_bar_time.tzinfo is None or next_bar_time.tzinfo is None:
        raise ValueError("Timestamps must be timezone-aware")

    expected_delta = timeframe_to_timedelta(timeframe)
    actual_delta = next_bar_time - prev_bar_time

    if actual_delta <= timedelta(0):
        return "INVALID_OUT_OF_ORDER"

    if actual_delta == expected_delta:
        return "NORMAL"

    # Check for scheduled weekend market closure:
    # Forex markets typically close Friday 21:00-22:00 UTC and reopen Sunday 21:00-22:00 UTC.
    prev_weekday = prev_bar_time.weekday()  # 4 = Friday
    next_weekday = next_bar_time.weekday()  # 6 = Sunday, 0 = Monday

    if (prev_weekday == 4 and next_weekday in (6, 0)) or (prev_weekday == 5 and next_weekday in (6, 0)):
        # Delta covers roughly 48 hours
        if timedelta(hours=40) <= actual_delta <= timedelta(hours=60):
            return "WEEKEND_SCHEDULED_CLOSURE"

    return "INTRADAY_DATA_GAP"


def audit_bar_sequence(
    bars: Sequence[Candle],
    timeframe: str,
) -> dict[str, Any]:
    """Audit a sequence of bars for causal integrity, duplicates, order, and gaps."""
    if not bars:
        return {
            "total_bars": 0,
            "is_valid": True,
            "duplicates": 0,
            "out_of_order": 0,
            "weekend_closures": 0,
            "intraday_gaps": 0,
            "gap_reasons": [],
        }

    duplicates = 0
    out_of_order = 0
    weekend_closures = 0
    intraday_gaps = 0
    gap_reasons: list[dict[str, Any]] = []

    timestamps = [b.time_utc for b in bars]
    seen_times: set[datetime] = set()

    for t in timestamps:
        if t in seen_times:
            duplicates += 1
        seen_times.add(t)

    for i in range(len(bars) - 1):
        prev_t = bars[i].time_utc
        next_t = bars[i + 1].time_utc
        classification = classify_data_gap(prev_t, next_t, timeframe)
        if classification == "INVALID_OUT_OF_ORDER":
            out_of_order += 1
            gap_reasons.append({
                "index": i,
                "prev_time": prev_t.isoformat(),
                "next_time": next_t.isoformat(),
                "reason": "INVALID_OUT_OF_ORDER",
            })
        elif classification == "WEEKEND_SCHEDULED_CLOSURE":
            weekend_closures += 1
        elif classification == "INTRADAY_DATA_GAP":
            intraday_gaps += 1
            gap_reasons.append({
                "index": i,
                "prev_time": prev_t.isoformat(),
                "next_time": next_t.isoformat(),
                "reason": "INTRADAY_DATA_GAP",
                "missing_seconds": (next_t - prev_t).total_seconds(),
            })

    return {
        "total_bars": len(bars),
        "is_valid": (duplicates == 0 and out_of_order == 0),
        "duplicates": duplicates,
        "out_of_order": out_of_order,
        "weekend_closures": weekend_closures,
        "intraday_gaps": intraday_gaps,
        "gap_reasons": gap_reasons,
    }
