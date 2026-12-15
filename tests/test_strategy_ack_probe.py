"""Offline exact dual-worker ACK, never invoke a daemon or broker."""
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from forex_ai.config import PROJECT_ROOT
from forex_ai.dashboard import strategy_controls as controls
from forex_ai.journal.db import initialize, session
from forex_ai.strategy.config import load_strategy_snapshot


class Clock:
    now = 0.0

    def monotonic(self):
        return self.now

    def sleep(self, duration):
        self.now += duration


@pytest.fixture
def case(tmp_path: Path, monkeypatch):
    db = tmp_path / "journal.sqlite"
    initialize(db)
    active = tmp_path / "config.yaml"
    active.write_bytes((PROJECT_ROOT / "config/strategy.yaml").read_bytes())
    snapshot = load_strategy_snapshot(active, allow_last_good=False)
    full = controls.read_strategy_controls
    reads = []

    def traced(**kwargs):
        reads.append(True)
        return full(**kwargs)

    monkeypatch.setattr(controls, "read_strategy_controls", traced)
    return db, active, snapshot, reads


def wait(case, timeout=.2):
    db, active, snapshot, _ = case
    return controls._wait_for_strategy_ack(db=db, active=active, previous="old",
                                           target=snapshot.fingerprint, timeout_s=timeout, clock=Clock())


def test_missing_ack_skips_projections_but_always_checks_deadline(case):
    db, _, snapshot, reads = case
    controls.record_strategy_applied(db, snapshot, worker="candidate_scanner")
    assert controls._worker_ack_pending(db, "old", snapshot.fingerprint)
    ok, details = wait(case)
    assert not ok and details and details["reason"] == "ACK_TIMEOUT_OR_MISMATCH"
    assert len(reads) == 1


def test_two_matching_receipts_require_full_verification(case):
    db, _, snapshot, reads = case
    for worker in controls.WORKERS:
        controls.record_strategy_applied(db, snapshot, worker=worker)
    assert wait(case) == (True, None)
    assert len(reads) == 1


@pytest.mark.parametrize("invalid", ["stale", "modes", "catalog"])
def test_matching_revision_alone_never_passes(case, invalid):
    db, _, snapshot, reads = case
    for worker in controls.WORKERS:
        controls.record_strategy_applied(db, snapshot, worker=worker)
    with session(db) as con:
        row = con.execute("SELECT id,payload_json FROM audit_events ORDER BY id DESC LIMIT 1").fetchone()
        payload = json.loads(row["payload_json"])
        stamp = datetime.now(timezone.utc)
        if invalid == "stale":
            stamp -= timedelta(hours=2)
        elif invalid == "modes":
            payload["modes"] = {}
        else:
            payload["package_catalog_fingerprint"] = "foreign"
        con.execute("UPDATE audit_events SET timestamp_utc=?, payload_json=? WHERE id=?",
                    (stamp.isoformat(), json.dumps(payload), row["id"]))
    assert not wait(case, .05)[0]
    assert reads


def test_missing_first_does_not_mask_newer_foreign_second(case):
    db, _, snapshot, reads = case
    controls.record_strategy_applied(db, snapshot, worker="execution_worker")
    for revision in ("old", "foreign"):
        controls.log_audit_event(db, event_type="STRATEGY_CONFIG_APPLIED",
                                 source="execution_worker", payload={"revision": revision})
        assert controls._worker_ack_pending(db, "old", snapshot.fingerprint) == (revision == "old")
    ok, details = wait(case)
    assert not ok and details and details["mismatched_workers"] == ["execution_worker"]
    assert len(reads) == 1


def test_authority_read_error_cannot_bypass_rollback_decision(case, monkeypatch):
    db, _, snapshot, _ = case
    for worker in controls.WORKERS:
        controls.record_strategy_applied(db, snapshot, worker=worker)

    def unavailable(**kwargs):
        raise controls.ControlDenied("STRATEGY_CONTROL_UNAVAILABLE", 503)

    monkeypatch.setattr(controls, "read_strategy_controls", unavailable)
    assert wait(case, .05) == (False, {"reason": "ACK_READ_UNAVAILABLE", "read_error": "ControlDenied"})
