"""Unit tests for Daily Economic Calendar Intake & D3 Filter.
Wing: macro | Topic: test_economic_calendar | Updated: 2026-12-10 14:32
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from forex_ai.journal.db import initialize, session
from forex_ai.macro.economic_calendar import (
    EVENT_CALENDAR_AUDIT,
    canonical_calendar_symbol,
    read_active_calendar_blackout,
    evaluate_event_d3,
    ingest_daily_calendar,
)

UTC = timezone.utc


def test_cross_midnight_blackout_after_repeated_snapshots(tmp_path):
    db = tmp_path / "calendar.db"
    initialize(db)
    assert canonical_calendar_symbol("BTCUSD.rawm") == "BTCUSD"
    window = {"affected_assets": ["BTCUSD"], "start_utc": "2026-11-01T23:50:00+00:00",
              "end_utc": "2026-11-02T00:10:00+00:00"}
    snapshots = [("2026-11-01", [window])] + [("2026-11-02", [])] * 3
    with session(db) as con:
        con.executemany("INSERT INTO audit_events(timestamp_utc,epoch_ms,event_type,source,payload_json) "
                        "VALUES (?,0,?,'test',?)", [(day, EVENT_CALENDAR_AUDIT, json.dumps(
                            {"date_utc": day, "active_blackouts": windows})) for day, windows in snapshots])
    blackout = read_active_calendar_blackout(db, "BTCUSD.rawm", datetime(2026, 11, 2, 0, 5, tzinfo=UTC))
    assert blackout is not None and blackout["end_utc"] == window["end_utc"]


def test_evaluate_event_fallback_heuristic():
    dt = datetime(2026, 11, 1, 13, 30, tzinfo=UTC)
    res_cpi = evaluate_event_d3("Core CPI MoM", "USD", dt, provider=None)
    assert res_cpi["is_critical"] is True
    assert "XAUUSD" in res_cpi["affected_assets"]
    assert res_cpi["blackout_pre_minutes"] == 5
    assert res_cpi["blackout_post_minutes"] == 5

    res_minor = evaluate_event_d3("Treasury Currency Operations", "USD", dt, provider=None, reported_impact="Low")
    assert res_minor["is_critical"] is False
    assert res_minor["affected_assets"] == []


def test_evaluate_event_accepts_independent_window_overrides(monkeypatch):
    monkeypatch.setenv("FOREX_AI_CALENDAR_BLACKOUT_PRE_MINUTES", "12")
    monkeypatch.setenv("FOREX_AI_CALENDAR_BLACKOUT_POST_MINUTES", "0")
    dt = datetime(2026, 11, 1, 13, 30, tzinfo=UTC)
    event = evaluate_event_d3("Core CPI MoM", "USD", dt, provider=None)
    assert (event["blackout_pre_minutes"], event["blackout_post_minutes"]) == (12, 0)


@pytest.mark.parametrize("currency", ["USD", "ALL"])
@pytest.mark.parametrize("choice,expected", [
    ("GOLD_AND_BTC", {"XAUUSD", "EURUSD", "BTCUSD"}),
    ("GOLD_ONLY", {"XAUUSD", "EURUSD"}),
    ("BTC_ONLY", {"BTCUSD", "EURUSD"}),
])
def test_evaluate_event_with_d3_provider(currency, choice, expected):
    provider = MagicMock()
    provider.fingerprint = "mock_model_fp"
    provider.decide_questions.return_value = {
        "answers": {
            "is_critical": {"type": "choice", "choice": "YES"},
            "affected_assets": {"type": "choice", "choice": choice},
        }
    }

    dt = datetime(2026, 11, 1, 18, 0, tzinfo=UTC)
    res = evaluate_event_d3("FOMC Rate Decision", currency, dt, provider, reported_impact="High")
    assert res["is_critical"] is True
    assert set(res["affected_assets"]) == expected
    assert res["model_fingerprint"] == "mock_model_fp"
    assert res["status"] == "REVIEWED_D3"


def test_ingest_daily_calendar_persists_blackouts(tmp_path, monkeypatch):
    db_path = tmp_path / "test_calendar.db"
    initialize(db_path)

    # Mock fetch_daily_calendar
    test_events = [
        {
            "name": "US Non-Farm Payrolls",
            "currency": "USD",
            "starts_at_utc": "2026-11-01T13:30:00+00:00",
            "reported_impact": "High",
        },
        {
            "name": "German Buba Balz Speech",
            "currency": "EUR",
            "starts_at_utc": "2026-11-01T10:00:00+00:00",
            "reported_impact": "Low",
        },
    ]
    monkeypatch.setattr("forex_ai.macro.economic_calendar.fetch_daily_calendar", lambda _: test_events)

    today = datetime(2026, 11, 1, 6, 0, tzinfo=UTC)
    result = ingest_daily_calendar(db_path, today, provider=None)

    assert result["total_events"] == 2
    assert result["critical_events_count"] == 1
    assert len(result["active_blackouts"]) == 1
    assert result["active_blackouts"][0]["event_name"] == "US Non-Farm Payrolls"

    # Verify audit_events
    with session(db_path) as con:
        rows = con.execute("SELECT payload_json FROM audit_events WHERE event_type=?", (EVENT_CALENDAR_AUDIT,)).fetchall()
    assert len(rows) == 1
    audit_data = json.loads(rows[0][0])
    assert audit_data["date_utc"] == "2026-11-01"
    assert audit_data["critical_events_count"] == 1
