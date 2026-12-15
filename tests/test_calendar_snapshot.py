from datetime import UTC, datetime, timedelta

import pytest

from forex_ai.macro import calendar_snapshot as snapshot
from forex_ai.macro.economic_calendar import CalendarUnavailable

NOW = datetime(2026, 12, 10, 12, tzinfo=UTC)
FEED = [{"date": "2026-12-10T07:05:00-05:00", "title": "CPI", "country": "USD", "impact": "High"}]


@pytest.mark.parametrize("pre_override,post_override,pre,post", [
    (None, None, 5, 5), ("12", None, 12, 5), (None, "3", 5, 3), ("12", "3", 12, 3),
])
def test_entry_guard_uses_snapshot_window(tmp_path, monkeypatch, pre_override, post_override, pre, post):
    for side, override in (("PRE", pre_override), ("POST", post_override)):
        if override is not None:
            monkeypatch.setenv(f"FOREX_AI_CALENDAR_BLACKOUT_{side}_MINUTES", override)
    store = tmp_path / "calendar.json"
    event_time = datetime.fromisoformat(FEED[0]["date"]).astimezone(UTC)
    snapshot.refresh(store, event_time - timedelta(minutes=20), FEED)

    state = snapshot.status(event_time, path=store)
    assert (state["pre_minutes"], state["post_minutes"]) == (pre, post)
    start = event_time - timedelta(minutes=pre)
    end = event_time + timedelta(minutes=post)
    for boundary in (start, end):
        assert snapshot.entry_guard("XAUUSD", boundary, path=store)[0] == "MACRO_EVENT_BLACKOUT"
    for outside in (start - timedelta(seconds=1), end + timedelta(seconds=1)):
        assert snapshot.entry_guard("XAUUSD", outside, path=store) == (None, None)


def test_calendar_survives_account_journal_replacement(tmp_path):
    journal = tmp_path / "forex.db"
    journal.write_bytes(b"old account")
    store = tmp_path / "market" / "calendar.json"
    snapshot.refresh(store, NOW, FEED)
    journal.unlink()
    journal.write_bytes(b"new account")
    assert snapshot.entry_guard("XAUUSDm", NOW, path=store)[0] == "MACRO_EVENT_BLACKOUT"
    assert snapshot.entry_guard("EURUSD", NOW, path=store)[0] == "MACRO_EVENT_BLACKOUT"


def test_bad_response_preserves_old_schedule_and_expires_it(tmp_path):
    store = tmp_path / "calendar.json"
    snapshot.refresh(store, NOW, FEED)
    before = store.read_bytes()
    with pytest.raises(CalendarUnavailable):
        snapshot.refresh(store, NOW + timedelta(minutes=1), [])
    assert store.read_bytes() == before
    assert snapshot.entry_guard("XAUUSD", NOW + timedelta(minutes=46), path=store)[0] == "ECONOMIC_CALENDAR_STALE"
    assert snapshot.entry_guard("XAUUSD", NOW, path=tmp_path / "missing.json")[0] == "ECONOMIC_CALENDAR_MISSING"


def test_verified_empty_day_and_rescheduled_event(tmp_path):
    store = tmp_path / "calendar.json"
    snapshot.refresh(store, NOW, FEED)
    changed = [dict(FEED[0], date="2026-12-11T10:00:00-05:00")]
    snapshot.refresh(store, NOW + timedelta(minutes=1), changed)
    assert snapshot.entry_guard("XAUUSD", NOW + timedelta(minutes=1), path=store) == (None, None)
    state = snapshot.status(NOW + timedelta(minutes=1), path=store)
    assert state["state"] == "FRESH"
    assert state["upcoming"][0]["starts_at_utc"] == "2026-12-11T15:00:00+00:00"


def test_next_week_without_evidence_is_not_treated_as_empty(tmp_path):
    store = tmp_path / "calendar.json"
    now = datetime(2026, 12, 13, 4, 55, tzinfo=UTC)
    snapshot.refresh(store, now, FEED)
    assert snapshot.entry_guard("BTCUSD", now, path=store)[0] == "ECONOMIC_CALENDAR_COVERAGE_UNVERIFIED"
    with pytest.raises(CalendarUnavailable):
        snapshot.refresh(store, now + timedelta(minutes=10), FEED)
    assert snapshot.entry_guard("BTCUSD", now + timedelta(minutes=10), path=store)[0] == "ECONOMIC_CALENDAR_COVERAGE_UNVERIFIED"


def test_blackout_crosses_midnight_and_eur_does_not_block_gold(tmp_path):
    store = tmp_path / "calendar.json"
    now = datetime(2026, 12, 10, 23, 59, tzinfo=UTC)
    snapshot.refresh(store, now, [dict(FEED[0], date="2026-12-10T19:03:00-05:00", country="EUR")])
    assert snapshot.entry_guard("EURUSD", now, path=store)[0] == "MACRO_EVENT_BLACKOUT"
    assert snapshot.entry_guard("XAUUSD", now, path=store) == (None, None)


def test_early_next_week_rollover_merges_verified_current_week_and_bridges_boundary(tmp_path):
    store = tmp_path / "calendar.json"
    boundary_eve = datetime(2026, 12, 13, 4, 55, tzinfo=UTC)
    next_week_feed = [{"date": "2026-12-15T08:30:00-05:00", "title": "Retail Sales", "country": "USD", "impact": "High"}]

    # Without verified current-week evidence on disk, an early next-week-only feed is rejected.
    with pytest.raises(CalendarUnavailable):
        snapshot.refresh(store, boundary_eve, next_week_feed)

    # With verified current-week evidence on disk, early rollover merges both weeks seamlessly.
    snapshot.refresh(store, boundary_eve - timedelta(minutes=10), FEED)
    merged = snapshot.refresh(store, boundary_eve, next_week_feed)
    assert merged["coverage_end_utc"] == "2026-12-20T05:00:00+00:00"
    assert snapshot.entry_guard("BTCUSD", boundary_eve, path=store) == (None, None)


def test_early_rollover_cannot_renew_stale_current_week(tmp_path):
    store = tmp_path / "calendar.json"
    future = [{"date": "2026-12-15T08:30:00-05:00", "title": "CPI", "country": "USD", "impact": "High"}]
    snapshot.refresh(store, NOW, FEED)
    for minutes in (15, 30, 45):
        merged = snapshot.refresh(store, NOW + timedelta(minutes=minutes), future)
        assert merged["updated_at_utc"] == NOW.isoformat()
    before = store.read_bytes()
    stale = NOW + timedelta(minutes=46)
    with pytest.raises(CalendarUnavailable):
        snapshot.refresh(store, stale, future)
    assert store.read_bytes() == before
    assert snapshot.entry_guard("BTCUSD", stale, path=store)[0] is not None
