"""Replay backlog guard: a stale cursor must never grind through old history."""

from datetime import UTC, datetime, timedelta

import pytest

from forex_ai.journal.db import initialize
from forex_ai.journal.missed_tracker import MissedSetupStatus, MissedSetupTracker
from forex_ai.runtime.quote_replay import (
    MAX_LOOKBACK_MS,
    bound_replay_start,
    replay_symbol,
)
from forex_ai.strategy.contracts import CandidateEnvelope

END = 1_796_300_000_000  # arbitrary wall-clock instant in ms
SIX_HOURS = 6 * 60 * 60 * 1000


def test_recent_cursor_is_unchanged():
    assert bound_replay_start(END, END - 60_000) == END - 60_000


def test_stale_cursor_is_clamped_to_the_lookback_floor():
    stale = END - 3 * 24 * 60 * 60 * 1000  # three days behind
    assert bound_replay_start(END, stale) == END - SIX_HOURS


def test_cursor_from_the_future_is_clamped_to_end():
    assert bound_replay_start(END, END + 60_000) == END


def test_lookback_is_bounded_and_positive():
    assert MAX_LOOKBACK_MS == SIX_HOURS
    with pytest.raises(ValueError):
        bound_replay_start(END, END, max_lookback_ms=0)
    with pytest.raises(ValueError):
        bound_replay_start(END, END, max_lookback_ms="6h")  # type: ignore[arg-type]


def test_initial_backlog_marks_missing_exit_coverage(tmp_path, monkeypatch):
    db = tmp_path / "replay.db"
    initialize(db)
    tracker = MissedSetupTracker(db)
    created = datetime.fromtimestamp(END / 1000, UTC) - timedelta(hours=8)
    candidate = CandidateEnvelope("old", "old", "fixture", "1", "XAUUSD", "BUY", 100, 98, 104,
                                  created, END - 8 * 3600 * 1000, created + timedelta(hours=1), "e", "m")
    tracker.register_missed_candidate(candidate, "FIXTURE")
    tracker.on_tick("XAUUSD", bid=99.9, ask=100, time_utc=created + timedelta(seconds=1))
    original_gap = tracker.on_gap
    observed = []

    def record_gap(*args, **kwargs):
        rows = original_gap(*args, **kwargs)
        observed.extend(rows)
        return rows

    monkeypatch.setattr(tracker, "on_gap", record_gap)
    monkeypatch.setattr("forex_ai.runtime.quote_replay.read_tick_history", lambda *args: {"total": 0, "ticks": []})
    replay_symbol(object(), tracker, "XAUUSD", END, max_windows=1)
    assert len(observed) == 1 and observed[0].status is MissedSetupStatus.AMBIGUOUS
    assert observed[0].pnl_net is None
    assert observed[0].ambiguity_details is not None
    assert observed[0].ambiguity_details["gap_reason"] == "REPLAY_LOOKBACK_CLAMP"
