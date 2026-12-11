"""F10 first-detection ledger must survive restart without resetting the grace.
Wing: code | Topic: manual-watchdog | Updated: 2026-11-21 15:35
"""
from datetime import UTC, datetime, timedelta

from forex_ai.execution.manual_detection import observe_missing_protection
from forex_ai.journal.db import initialize

FIRST = datetime(2026, 11, 21, 8, tzinfo=UTC)


def test_first_seen_is_durable_and_not_renewed_by_next_poll(tmp_path):
    db = tmp_path / "journal.db"
    initialize(db)
    assert observe_missing_protection(db, "account-a", 17, "XAUUSDc", FIRST) == FIRST
    later = FIRST + timedelta(seconds=0.49)
    assert observe_missing_protection(db, "account-a", 17, "XAUUSDc", later) == FIRST
    # A fresh worker with the same journal cannot extend the Owner's grace.
    assert observe_missing_protection(db, "account-a", 17, "XAUUSDc", FIRST + timedelta(seconds=5)) == FIRST


def test_account_or_symbol_drift_never_inherits_or_resets_grace(tmp_path):
    db = tmp_path / "journal.db"
    initialize(db)
    assert observe_missing_protection(db, "account-a", 17, "XAUUSDc", FIRST) == FIRST
    assert observe_missing_protection(db, "account-b", 17, "XAUUSDc", FIRST) is None
    assert observe_missing_protection(db, "account-a", 17, "EURUSD", FIRST) is None


def test_invalid_identity_or_clock_never_creates_detection(tmp_path):
    db = tmp_path / "journal.db"
    initialize(db)
    assert observe_missing_protection(db, "", 17, "XAUUSDc", FIRST) is None
    assert observe_missing_protection(db, "account-a", 0, "XAUUSDc", FIRST) is None
    assert observe_missing_protection(db, "account-a", 17, "", FIRST) is None
    assert observe_missing_protection(db, "account-a", 17, "XAUUSDc", FIRST.replace(tzinfo=None)) is None
    assert observe_missing_protection(db, "account-a", 17, "XAUUSDc", FIRST) == FIRST
