"""AI-STW-01 phase ACK: owner validation and scanner ACK are one transaction.

Wing: learning | Topic: steward_atomic_ack | Updated: 2026-12-17 21:43
"""
from __future__ import annotations

import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from threading import Event

import pytest

from forex_ai.dashboard.control import ControlDenied
from forex_ai.journal.db import initialize, log_audit_event
from forex_ai.learning import steward_config as sc

NOW = datetime(2026, 12, 17, 10, 0, tzinfo=UTC)


@pytest.fixture
def runtime(tmp_path, monkeypatch):
    from forex_ai.runtime import strategy_worker

    db = tmp_path / "journal.db"
    initialize(db)
    active = tmp_path / "strategy.yaml"
    active.write_text("strategies: {}\n", encoding="utf-8")
    config = tmp_path / "steward-config.json"
    monkeypatch.setattr(
        strategy_worker,
        "notify_workers",
        lambda **kw: {"candidate_scanner": False, "execution_worker": False},
    )
    return db, active, config


def _apply_shadow(db, active, config, revision):
    plan = sc.apply_steward_config(
        {
            "operation": "steward_config",
            "preview": True,
            "mode": "SHADOW",
            "revision": revision,
        },
        db_path=db,
        active_path=active,
        config_path=config,
    )
    return sc.apply_steward_config(
        {
            "operation": "steward_config",
            "preview": False,
            "mode": "SHADOW",
            "revision": revision,
            "preview_fingerprint": plan["preview_fingerprint"],
        },
        db_path=db,
        active_path=active,
        config_path=config,
        verify_ack=False,
        ack_timeout_seconds=0.0,
    )["applied_revision"]


def _ack_revisions(db):
    with sqlite3.connect(db) as con:
        return [
            row[0]
            for row in con.execute(
                "SELECT entity_id FROM audit_events WHERE event_type=? AND source=? ORDER BY id",
                (sc.ACK_EVENT, sc.SCANNER_SOURCE),
            )
        ]


def _revoke(db, revision):
    log_audit_event(
        db,
        event_type=sc.OWNER_ROLLBACK_EVENT,
        source=sc.OWNER_SOURCE,
        entity_id="steward",
        payload={"reason": "OWNER_REVOKE", "rejected_revision": revision},
    )


def _seed_active_config(db, config):
    body = sc._canonical_revision_body(
        requested_mode="ACTIVE",
        updated_at_utc=NOW.isoformat(),
        previous_revision=None,
        actor="owner",
    )
    revision = sc._revision_for(body)
    config.write_text(json.dumps({**body, "revision": revision}), encoding="utf-8")
    log_audit_event(
        db,
        event_type=sc.OWNER_EVENT,
        source=sc.OWNER_SOURCE,
        entity_id="steward",
        payload={
            "revision": revision,
            "requested_mode": "ACTIVE",
            "internal_mode": sc.RANKING_ACTIVE,
            "previous_revision": None,
            "actor": "owner",
            "updated_at_utc": NOW.isoformat(),
        },
    )
    return revision


def test_stale_shadow_ack_after_newer_revision_rejected_and_current_ack_once(runtime):
    db, active, config = runtime
    first = _apply_shadow(db, active, config, sc.DEFAULT_REVISION)
    stale = sc.read_steward_config(config, db_path=db)
    second = _apply_shadow(db, active, config, first)
    assert second != first

    assert sc.record_steward_config_applied(db, stale) is False
    assert _ack_revisions(db) == []
    pending = sc.read_steward_projection(db, config_path=config, now_utc=NOW)
    assert pending["scanner_ack"]["state"] == "PENDING"
    assert pending["effective_mode"] == "SHADOW_ONLY"

    current = sc.read_steward_config(config, db_path=db)
    assert sc.record_steward_config_applied(db, current) is True
    assert sc.record_steward_config_applied(db, current) is False
    assert _ack_revisions(db) == [second]
    acknowledged = sc.read_steward_projection(db, config_path=config, now_utc=NOW)
    assert acknowledged["scanner_ack"]["state"] == "ACKNOWLEDGED"
    assert acknowledged["effective_mode"] == "SHADOW_ONLY"


def test_stale_shadow_ack_after_owner_revoke_rejected(runtime):
    db, active, config = runtime
    revision = _apply_shadow(db, active, config, sc.DEFAULT_REVISION)
    stale = sc.read_steward_config(config, db_path=db)
    _revoke(db, revision)

    assert sc.record_steward_config_applied(db, stale) is False
    assert _ack_revisions(db) == []
    projection = sc.read_steward_projection(db, config_path=config, now_utc=NOW)
    assert projection["effective_mode"] == "SHADOW_ONLY"


def test_active_ack_rejects_newer_owner_event_without_existing_ack(runtime):
    db, _active, config = runtime
    revision = _seed_active_config(db, config)
    stale = sc.read_steward_config(config, db_path=db)
    assert stale["requested_mode"] == "ACTIVE" and stale["owner_verified"] is True
    log_audit_event(
        db,
        event_type=sc.OWNER_EVENT,
        source=sc.OWNER_SOURCE,
        entity_id="steward",
        payload={
            "revision": "f" * 64,
            "requested_mode": "SHADOW",
            "internal_mode": sc.SHADOW_ONLY,
            "previous_revision": revision,
            "actor": "owner",
            "updated_at_utc": NOW.isoformat(),
        },
    )

    assert sc.record_steward_config_applied(db, stale) is False
    assert _ack_revisions(db) == []


def test_concurrent_owner_revoke_blocks_ack_then_rejects_it(runtime):
    db, active, config = runtime
    revision = _apply_shadow(db, active, config, sc.DEFAULT_REVISION)
    stale = sc.read_steward_config(config, db_path=db)
    owner = sqlite3.connect(db, isolation_level=None, timeout=3)
    try:
        owner.execute("BEGIN IMMEDIATE")
        owner.execute(
            "INSERT INTO audit_events("
            "timestamp_utc,epoch_ms,event_type,source,entity_id,payload_json"
            ") VALUES(?,?,?,?,?,?)",
            (
                NOW.isoformat(),
                0,
                sc.OWNER_ROLLBACK_EVENT,
                sc.OWNER_SOURCE,
                "steward",
                json.dumps({"reason": "OWNER_REVOKE", "rejected_revision": revision}),
            ),
        )
        started = Event()

        def ack():
            started.set()
            return sc.record_steward_config_applied(db, stale)

        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(ack)
            assert started.wait(2)
            # The ACK waits on the Owner write transaction; it does not have a
            # read snapshot that could let it slip in alongside the revoke.
            assert not future.done()
            owner.execute("COMMIT")
            assert future.result(3) is False
    finally:
        owner.close()

    assert _ack_revisions(db) == []
    projection = sc.read_steward_projection(db, config_path=config, now_utc=NOW)
    assert projection["effective_mode"] == "SHADOW_ONLY"


def test_forged_config_mapping_never_records_ack(runtime):
    db, _active, _config = runtime
    forged = {
        "present": True,
        "valid": True,
        "revision": "a" * 64,
        "requested_mode": "SHADOW",
        "mode": "SHADOW_ONLY",
    }
    assert sc.record_steward_config_applied(db, forged) is False
    assert _ack_revisions(db) == []


def _last_owner_payload(db, event_type):
    with sqlite3.connect(db) as con:
        row = con.execute(
            "SELECT payload_json FROM audit_events WHERE event_type=? AND source=? ORDER BY id DESC LIMIT 1",
            (event_type, sc.OWNER_SOURCE),
        ).fetchone()
    assert row is not None
    return json.loads(row[0])


def _real_rollback_to_shadow(db, active, config, monkeypatch, revision):
    monkeypatch.setenv("FOREX_AI_STEWARD_MODE", "RANKING_ACTIVE")
    monkeypatch.setattr(
        sc,
        "evaluate_activation_evidence",
        lambda *args, **kwargs: {"state": "VALID_SCOPED_REAL_EVIDENCE"},
    )
    plan = sc.apply_steward_config(
        {
            "operation": "steward_config",
            "preview": True,
            "mode": "ACTIVE",
            "revision": revision,
        },
        db_path=db,
        active_path=active,
        config_path=config,
    )
    with pytest.raises(ControlDenied, match="WORKER_ACK_MISMATCH_ROLLED_BACK"):
        sc.apply_steward_config(
            {
                "operation": "steward_config",
                "preview": False,
                "mode": "ACTIVE",
                "revision": revision,
                "preview_fingerprint": plan["preview_fingerprint"],
            },
            db_path=db,
            active_path=active,
            config_path=config,
            verify_ack=True,
            ack_timeout_seconds=0.0,
        )


def _delete_owner_apply(db, revision):
    with sqlite3.connect(db) as con:
        rows = con.execute(
            "SELECT id, payload_json FROM audit_events WHERE event_type=? AND source=? ORDER BY id",
            (sc.OWNER_EVENT, sc.OWNER_SOURCE),
        ).fetchall()
        targets = [
            row_id
            for row_id, raw in rows
            if json.loads(raw).get("revision") == revision
        ]
        for row_id in targets:
            con.execute("DELETE FROM audit_events WHERE id=?", (row_id,))


def test_real_rollback_restores_shadow_and_allows_current_revision_ack(runtime, monkeypatch):
    db, active, config = runtime
    revision = _apply_shadow(db, active, config, sc.DEFAULT_REVISION)
    before_bytes = config.read_bytes()
    shadow_cfg = sc.read_steward_config(config, db_path=db)

    _real_rollback_to_shadow(db, active, config, monkeypatch, revision)

    assert config.read_bytes() == before_bytes
    rollback = _last_owner_payload(db, sc.OWNER_ROLLBACK_EVENT)
    assert rollback["reason"] == "SCANNER_ACK_MISMATCH"
    assert rollback["restored_revision"] == revision
    assert rollback["rejected_revision"] != revision
    assert rollback["actor"] == shadow_cfg["actor"]
    restored = sc.read_steward_config(config, db_path=db)
    assert restored["revision"] == revision
    assert restored["requested_mode"] == "SHADOW"
    assert restored["mode"] == sc.SHADOW_ONLY

    assert sc.record_steward_config_applied(db, restored) is True
    assert sc.record_steward_config_applied(db, restored) is False
    assert _ack_revisions(db) == [revision]
    projection = sc.read_steward_projection(db, config_path=config, now_utc=NOW)
    assert projection["scanner_ack"]["state"] == "ACKNOWLEDGED"
    assert projection["scanner_ack"]["revision"] == revision
    assert projection["effective_mode"] == "SHADOW_ONLY"


def test_replayed_rollback_cannot_override_a_new_owner_apply(runtime, monkeypatch):
    db, active, config = runtime
    revision = _apply_shadow(db, active, config, sc.DEFAULT_REVISION)
    cfg = sc.read_steward_config(config, db_path=db)
    _real_rollback_to_shadow(db, active, config, monkeypatch, revision)
    rollback = _last_owner_payload(db, sc.OWNER_ROLLBACK_EVENT)
    _apply_shadow(db, active, config, revision)
    log_audit_event(db, event_type=sc.OWNER_ROLLBACK_EVENT, source=sc.OWNER_SOURCE,
                    entity_id='steward', payload=rollback)
    assert sc.record_steward_config_applied(db, cfg) is False


def test_forged_rollback_without_rejected_apply_history_cannot_ack_shadow(runtime):
    db, active, config = runtime
    revision = _apply_shadow(db, active, config, sc.DEFAULT_REVISION)
    cfg = sc.read_steward_config(config, db_path=db)
    log_audit_event(
        db,
        event_type=sc.OWNER_ROLLBACK_EVENT,
        source=sc.OWNER_SOURCE,
        entity_id="steward",
        payload={
            "reason": "SCANNER_ACK_MISMATCH",
            "rejected_revision": "f" * 64,
            "restored_revision": revision,
            "details": None,
            "actor": cfg["actor"],
        },
    )

    assert sc.record_steward_config_applied(db, cfg) is False
    assert _ack_revisions(db) == []


def test_rollback_with_wrong_reason_or_mismatched_history_cannot_ack_shadow(runtime):
    db, active, config = runtime
    revision = _apply_shadow(db, active, config, sc.DEFAULT_REVISION)
    cfg = sc.read_steward_config(config, db_path=db)
    log_audit_event(
        db,
        event_type=sc.OWNER_ROLLBACK_EVENT,
        source=sc.OWNER_SOURCE,
        entity_id="steward",
        payload={
            "reason": "OWNER_REVOKE",
            "rejected_revision": "e" * 64,
            "restored_revision": revision,
            "details": None,
            "actor": cfg["actor"],
        },
    )
    assert sc.record_steward_config_applied(db, cfg) is False

    # A structurally plausible rollback still needs the exact rejected ACTIVE
    # apply whose previous_revision is the restored SHADOW revision.
    log_audit_event(
        db,
        event_type=sc.OWNER_EVENT,
        source=sc.OWNER_SOURCE,
        entity_id="steward",
        payload={
            "revision": "e" * 64,
            "requested_mode": "ACTIVE",
            "internal_mode": sc.RANKING_ACTIVE,
            "previous_revision": "d" * 64,
            "actor": cfg["actor"],
            "updated_at_utc": NOW.isoformat(),
        },
    )
    log_audit_event(
        db,
        event_type=sc.OWNER_ROLLBACK_EVENT,
        source=sc.OWNER_SOURCE,
        entity_id="steward",
        payload={
            "reason": "SCANNER_ACK_MISMATCH",
            "rejected_revision": "e" * 64,
            "restored_revision": revision,
            "details": None,
            "actor": cfg["actor"],
        },
    )
    assert sc.record_steward_config_applied(db, cfg) is False
    assert _ack_revisions(db) == []


def test_rollback_requires_original_owner_apply_of_restored_shadow(runtime, monkeypatch):
    db, active, config = runtime
    revision = _apply_shadow(db, active, config, sc.DEFAULT_REVISION)
    _real_rollback_to_shadow(db, active, config, monkeypatch, revision)
    _delete_owner_apply(db, revision)
    restored = sc.read_steward_config(config, db_path=db)

    assert sc.record_steward_config_applied(db, restored) is False
    assert _ack_revisions(db) == []


def test_rollback_cannot_ack_active_config(runtime, monkeypatch):
    db, _active, config = runtime
    monkeypatch.setenv("FOREX_AI_STEWARD_MODE", "RANKING_ACTIVE")
    revision = _seed_active_config(db, config)
    # A rollback that restored an ACTIVE revision (rather than rejecting it)
    # must never be treated as Owner apply evidence for ACTIVE ACK.
    log_audit_event(
        db,
        event_type=sc.OWNER_ROLLBACK_EVENT,
        source=sc.OWNER_SOURCE,
        entity_id="steward",
        payload={
            "reason": "SCANNER_ACK_MISMATCH",
            "rejected_revision": "f" * 64,
            "restored_revision": revision,
            "details": None,
            "actor": "owner",
        },
    )
    parsed = sc.read_steward_config(config, db_path=db)
    assert parsed["valid"] is True and parsed["requested_mode"] == "ACTIVE"
    assert parsed["owner_verified"] is True
    assert sc.record_steward_config_applied(db, parsed) is False
    assert _ack_revisions(db) == []

    # A rollback rejecting the ACTIVE revision keeps ACTIVE fail-closed.
    body = sc._canonical_revision_body(
        requested_mode="ACTIVE",
        updated_at_utc=NOW.isoformat(),
        previous_revision=None,
        actor="owner",
    )
    active_rev = sc._revision_for(body)
    config.write_text(json.dumps({**body, "revision": active_rev}), encoding="utf-8")
    log_audit_event(
        db,
        event_type=sc.OWNER_EVENT,
        source=sc.OWNER_SOURCE,
        entity_id="steward",
        payload={
            "revision": active_rev,
            "requested_mode": "ACTIVE",
            "internal_mode": sc.RANKING_ACTIVE,
            "previous_revision": None,
            "actor": "owner",
            "updated_at_utc": NOW.isoformat(),
        },
    )
    log_audit_event(
        db,
        event_type=sc.OWNER_ROLLBACK_EVENT,
        source=sc.OWNER_SOURCE,
        entity_id="steward",
        payload={
            "reason": "SCANNER_ACK_MISMATCH",
            "rejected_revision": active_rev,
            "restored_revision": sc.DEFAULT_REVISION,
            "details": None,
            "actor": "owner",
        },
    )
    rejected = sc.read_steward_config(config, db_path=db)
    assert rejected["valid"] is False
    assert rejected["reason"] == "STEWARD_ACTIVE_OWNER_APPROVAL_MISSING"
    assert sc.record_steward_config_applied(db, rejected) is False
    assert _ack_revisions(db) == []


def test_rollback_cannot_ack_self_rejected_config(runtime):
    db, active, config = runtime
    shadow_rev = _apply_shadow(db, active, config, sc.DEFAULT_REVISION)
    shadow_cfg = sc.read_steward_config(config, db_path=db)
    log_audit_event(
        db,
        event_type=sc.OWNER_ROLLBACK_EVENT,
        source=sc.OWNER_SOURCE,
        entity_id="steward",
        payload={
            "reason": "SCANNER_ACK_MISMATCH",
            "rejected_revision": shadow_rev,
            "restored_revision": shadow_rev,
            "details": None,
            "actor": shadow_cfg["actor"],
        },
    )
    assert sc.record_steward_config_applied(db, shadow_cfg) is False
    assert _ack_revisions(db) == []


def test_readers_never_hold_the_ack_write_lock(runtime):
    db, active, config = runtime
    revision = _apply_shadow(db, active, config, sc.DEFAULT_REVISION)
    # A reader must not acquire a write lock or block on an Owner transaction.
    reader = sqlite3.connect(db, isolation_level=None, timeout=3)
    try:
        reader.execute("BEGIN")
        assert sc.read_steward_projection(db, config_path=config, now_utc=NOW)[
            "requested_mode"
        ] == "SHADOW"
        assert sc.steward_generation_current(
            db,
            {
                "effective_mode": "SHADOW_ONLY",
                "generated_at_utc": NOW.isoformat(),
                "expires_at_utc": "2026-12-17T16:00:00+00:00",
                "steward_config_revision": revision,
            },
            now_utc=NOW,
            config_path=config,
        ) is False
    finally:
        reader.execute("ROLLBACK")
        reader.close()
