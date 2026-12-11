from datetime import UTC, datetime, timedelta

import pytest

from forex_ai.journal.db import initialize, log_audit_event
from forex_ai.macro import economic_calendar as cal

NOW = datetime(2026, 11, 1, 23, 57, tzinfo=UTC)


@pytest.mark.parametrize("currency,impact,expected", [
    ("EUR", "Holiday", []), ("USD", "Non-Economic", []), ("AUD", "High", []),
    ("USD", "High", ["XAUUSD", "EURUSD", "BTCUSD"]), ("EUR", "High", ["EURUSD"]),
    ("XAU", None, ["XAUUSD"]), ("BTC", "", ["BTCUSD"]),
])
def test_source_classification(currency, impact, expected):
    decision = cal.evaluate_event("Announcement", currency, NOW, None, impact)
    assert decision["affected_assets"] == expected
    assert decision["is_critical"] == bool(expected)
    if not impact:
        assert decision["status"] == "FALLBACK_UNVERIFIED_BLACKOUT"


def test_blackout_across_midnight(tmp_path, monkeypatch):
    db = tmp_path / "calendar.db"
    read = cal.read_active_calendar_blackout
    assert read(db, "XAUUSD", NOW) is None
    initialize(db)
    assert read(db, "XAUUSD", NOW) is None
    monkeypatch.setattr(cal, "fetch_daily_calendar", lambda _: [{"name": "CPI", "currency": "USD",
                        "starts_at_utc": NOW.isoformat(), "reported_impact": "High"}])
    snapshot = cal.ingest_daily_calendar(db, NOW)
    for symbol in ("xauusdm", "EURUSD.raw", "BTCUSD"):
        for minutes in (-5, 5):
            assert read(db, symbol, NOW + timedelta(minutes=minutes))["event_name"] == "CPI"
        for minutes in (-6, 6):
            assert read(db, symbol, NOW + timedelta(minutes=minutes)) is None
    snapshot["active_blackouts"][0]["affected_assets"] = ["XAUUSDm"]
    for payload in (snapshot, {"date_utc": "2026-11-02", "active_blackouts": []}):
        log_audit_event(db, event_type=cal.EVENT_CALENDAR_AUDIT, source="test", payload=payload)
    assert read(db, "XAUUSD", NOW + timedelta(minutes=4))["affected_assets"] == ["XAUUSD"]
    assert read(db, "XAUUSD", NOW, enabled=False) is None
