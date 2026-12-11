"""W10: bind_account hardening — explicit path, confirmed overwrite, audit + backup.

Regression tests for the 2026-11-19 incident: a debug script called
``bind_account({...})`` with no path and silently overwrote the live
``~/.config/forex-ai/account_fingerprint``, producing 368
POSITION_TRACE_ERROR / AccountBindingError events.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from forex_ai.journal.db import initialize, session
from forex_ai.risk import account_guard
from forex_ai.risk.account_guard import (
    AccountBindingError,
    account_fingerprint,
    bind_account,
    load_bound_fingerprint,
)

A = {"login": 42, "server": "TestServer", "currency": "USC"}
B = {"login": 43, "server": "TestServer", "currency": "USC"}


def _audit_events(db):
    with session(db) as con:
        rows = con.execute(
            "SELECT event_type, payload_json FROM audit_events "
            "WHERE event_type='ACCOUNT_BOUND' ORDER BY id"
        ).fetchall()
    return [(row[0], json.loads(row[1])) for row in rows]


def _live_binding_state():
    live = Path.home() / ".config" / "forex-ai" / "account_fingerprint"
    if not live.exists():
        return None
    return live.read_bytes(), live.stat().st_mtime_ns


def test_bind_without_path_raises_and_leaves_live_binding_untouched(tmp_path):
    before = _live_binding_state()
    with pytest.raises(AccountBindingError, match="ACCOUNT_BIND_PATH_REQUIRED"):
        bind_account(A)
    with pytest.raises(AccountBindingError, match="ACCOUNT_BIND_PATH_REQUIRED"):
        bind_account(A, path=None)
    # Same rule through the module attribute (conftest guard wrapper).
    with pytest.raises(AccountBindingError, match="ACCOUNT_BIND_PATH_REQUIRED"):
        account_guard.bind_account(A, path=None)
    assert _live_binding_state() == before


def test_overwrite_different_fingerprint_requires_confirmation(tmp_path):
    p = tmp_path / "account_fingerprint"
    assert bind_account(A, path=p) == account_fingerprint(A)
    with pytest.raises(
        AccountBindingError, match="ACCOUNT_BINDING_OVERWRITE_REQUIRES_CONFIRMATION"
    ):
        bind_account(B, path=p)
    assert load_bound_fingerprint(p) == account_fingerprint(A)
    assert list(tmp_path.glob("account_fingerprint.bak-*")) == []


def test_rebind_same_fingerprint_is_idempotent_without_backup(tmp_path):
    p = tmp_path / "account_fingerprint"
    assert bind_account(A, path=p) == account_fingerprint(A)
    assert bind_account(A, path=p) == account_fingerprint(A)
    assert list(tmp_path.glob("account_fingerprint.bak-*")) == []


def test_confirmed_overwrite_writes_audit_event_and_versioned_backup(tmp_path):
    db = tmp_path / "journal.db"
    initialize(db)
    p = tmp_path / "account_fingerprint"
    assert bind_account(A, path=p, audit_db_path=db) == account_fingerprint(A)
    assert list(tmp_path.glob("account_fingerprint.bak-*")) == []
    assert (
        bind_account(B, path=p, confirm_overwrite=True, audit_db_path=db)
        == account_fingerprint(B)
    )
    assert load_bound_fingerprint(p) == account_fingerprint(B)
    backups = list(tmp_path.glob("account_fingerprint.bak-*"))
    assert len(backups) == 1
    assert backups[0].read_text(encoding="utf-8").strip() == account_fingerprint(A)
    events = _audit_events(db)
    assert len(events) == 2
    assert events[0][0] == "ACCOUNT_BOUND"
    first, second = events[0][1], events[1][1]
    assert first["fingerprint"] == account_fingerprint(A)
    assert first["overwritten"] is False
    assert first["backup"] is None
    assert second["fingerprint"] == account_fingerprint(B)
    assert second["previous_fingerprint"] == account_fingerprint(A)
    assert second["overwritten"] is True
    assert second["backup"] == backups[0].name


def test_overwrite_corrupt_previous_binding_requires_confirmation(tmp_path):
    p = tmp_path / "account_fingerprint"
    p.write_text("not-a-fingerprint\n", encoding="utf-8")
    with pytest.raises(
        AccountBindingError, match="ACCOUNT_BINDING_OVERWRITE_REQUIRES_CONFIRMATION"
    ):
        bind_account(A, path=p)
    assert p.read_text(encoding="utf-8") == "not-a-fingerprint\n"
    assert bind_account(A, path=p, confirm_overwrite=True) == account_fingerprint(A)
    backups = list(tmp_path.glob("account_fingerprint.bak-*"))
    assert len(backups) == 1
    assert backups[0].read_text(encoding="utf-8") == "not-a-fingerprint\n"


def test_backup_pruning_keeps_newest_five(tmp_path):
    p = tmp_path / "account_fingerprint"
    accounts = [dict(A, login=100 + i) for i in range(7)]
    for i, acct in enumerate(accounts):
        bind_account(acct, path=p, confirm_overwrite=(i > 0))
    backups = sorted(tmp_path.glob("account_fingerprint.bak-*"))
    assert len(backups) == 5
    kept = {b.read_text(encoding="utf-8").strip() for b in backups}
    assert account_fingerprint(accounts[0]) not in kept  # Oldest pruned.
    assert account_fingerprint(accounts[-2]) in kept


def test_audit_failure_is_loud_and_file_already_holds_new_fingerprint(tmp_path):
    db = tmp_path / "uninitialized.db"  # Never initialize()d: no audit_events.
    p = tmp_path / "account_fingerprint"
    with pytest.raises(AccountBindingError, match="ACCOUNT_BIND_AUDIT_FAILED"):
        bind_account(A, path=p, audit_db_path=db)
    assert load_bound_fingerprint(p) == account_fingerprint(A)
    # Re-binding the same fingerprint is idempotent and retries the audit.
    with pytest.raises(AccountBindingError, match="ACCOUNT_BIND_AUDIT_FAILED"):
        bind_account(A, path=p, audit_db_path=db)
