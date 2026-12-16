"""Offline durable archive staging, paired rollback and crash-recovery tests."""
from __future__ import annotations

import json
from datetime import UTC, datetime
from hashlib import sha256

import pytest
import yaml
from test_p0_package_registry import package, sealed_release

from forex_ai.dashboard import strategy_controls as controls
from forex_ai.journal.db import initialize, session
from forex_ai.mt5.contracts import canonical_fingerprint
from forex_ai.risk import account_guard
from forex_ai.strategy import config
from forex_ai.strategy import package_transition as transition
from forex_ai.strategy.archive_transaction import (
    apply_staged_archive,
    archive_marker_path,
    load_archive_stage,
    recover_archive_transaction,
    rollback_staged_archive,
    stage_archive,
)
from forex_ai.strategy.config_transaction import durable_config_update, marker_path
from forex_ai.strategy.package_release import PACKAGE_ROOT, PackageReleaseError
from forex_ai.strategy.v3 import registry


@pytest.fixture
def archive_env(tmp_path, monkeypatch):
    prior, target = tmp_path / "prior", tmp_path / "target"
    rel, _ = package(prior / PACKAGE_ROOT, "M30_Example")
    folder = prior / PACKAGE_ROOT / rel
    preset = folder / "config.yaml"
    preset.write_bytes(preset.read_bytes().replace(b"M15", b"M30"))
    manifest = folder / "manifest.yaml"
    data = yaml.safe_load(manifest.read_bytes())
    data["decision_timeframe"] = "M30"
    data["files"]["config.yaml"] = sha256(preset.read_bytes()).hexdigest()
    manifest.write_text(yaml.safe_dump(data))
    pin = sha256(manifest.read_bytes()).hexdigest()
    for root, pins in ((prior, {rel: pin}), (target, {})):
        (root / "deploy").mkdir(parents=True, exist_ok=True)
        (root / transition.RUNTIME_PROTOCOL).write_text(json.dumps(transition.PROTOCOL))
        sealed_release(root, pins)
    spec = {
        "strategy_type": "example_package", "version": "1.0.0",
        "package_fingerprint": pin, "run_mode": "trade", "symbols": ["XAUUSD"],
        "parameters": {"decision_timeframe": "M30", "risk": 2.0},
    }
    active = tmp_path / "strategy.yaml"
    active.write_text(yaml.safe_dump({
        "schema_version": 4, "strategies": {},
        "lifecycle": {
            "inactive_instances": {"former": {"state": "RETIRED", "spec": spec}},
            "retired_packages": {"example_package": pin},
        },
    }))
    backup = tmp_path / "strategy.last-good.yaml"
    backup.write_bytes(active.read_bytes())

    monkeypatch.setattr(config, "PROJECT_ROOT", prior)
    isolated = registry.StrategyRegistry()
    monkeypatch.setattr(registry, "REGISTRY", isolated)
    isolated.load_release_packages(prior)
    snap = config.load_strategy_snapshot(active, allow_last_good=False)

    db = tmp_path / "journal.db"
    initialize(db)
    controls.record_strategy_applied(db, snap, worker=controls.WORKERS[0])
    controls.record_strategy_applied(db, snap, worker=controls.WORKERS[1])
    identity = {"login": 123, "server": "fixture", "currency": "USD"}
    account_guard.DEFAULT_FINGERPRINT_PATH.write_text(account_guard.account_fingerprint(identity))
    now = datetime.now(UTC).isoformat()
    with session(db) as con:
        con.execute(
            "INSERT INTO accounts(timestamp,login,server,currency,balance,equity,raw_json) "
            "VALUES(?,123,'fixture','USD',100,100,'{}')", (now,),
        )
        payload = {
            "account_identity_fingerprint": canonical_fingerprint(identity),
            "account_currency": "USD", "account_captured_at_utc": now,
            "symbols": {"XAUUSD": "XAUUSDm"},
            "broker_exposure_inventory": {"positions": 0, "pending_orders": 0},
        }
        con.execute(
            "INSERT INTO runtime_heartbeats(timestamp_utc,health_state,reason,payload_json) "
            "VALUES(?,'HEALTHY','SYNC_COMPLETE',?)", (now, json.dumps(payload)),
        )
    args = {"active": active, "prior_root": prior, "target_root": target,
            "db": db, "pins": {"example_package": pin}}
    yield {**args, "backup": backup, "pin": pin, "stage_dir": tmp_path / "stage"}
    isolated.clear()


def _stage(env):
    return stage_archive(
        active=env["active"], prior_root=env["prior_root"],
        target_root=env["target_root"], db=env["db"], pins=env["pins"],
        stage_dir=env["stage_dir"],
    )


def _apply(stage_dir, env, *, apply=False):
    return apply_staged_archive(
        stage_dir, active=env["active"], prior_root=env["prior_root"],
        target_root=env["target_root"], db=env["db"], pins=env["pins"], apply=apply,
    )


def _rollback(stage_dir, env, *, apply=False):
    return rollback_staged_archive(
        stage_dir, active=env["active"], prior_root=env["prior_root"],
        target_root=env["target_root"], db=env["db"], pins=env["pins"], apply=apply,
    )


def test_stage_persists_immutable_pair_without_touching_live_files(archive_env):
    env = archive_env
    original = env["active"].read_bytes(), env["backup"].read_bytes()
    stage = _stage(env)
    assert env["active"].read_bytes() == original[0]
    assert env["backup"].read_bytes() == original[1]
    assert stage.removed_pins == {"example_package": env["pin"]}
    assert len(stage.stage_id) == 64
    assert stage.original == original
    assert b"example_package" not in stage.staged[0]
    assert stage.staged[0] == stage.staged[1]
    loaded = load_archive_stage(env["stage_dir"])
    assert loaded.stage_id == stage.stage_id
    assert loaded.staged == stage.staged

    # Stage is immutable evidence: tampering is detected before any apply.
    (env["stage_dir"] / "staged-active.yaml").write_bytes(b"changed")
    with pytest.raises(PackageReleaseError, match="ARCHIVE_STAGE_CHANGED"):
        load_archive_stage(env["stage_dir"])

    # Existing non-empty stage directories are never overwritten.
    other = env["active"].parent / "occupied"
    other.mkdir()
    (other / "existing.txt").write_text("keep")
    with pytest.raises(PackageReleaseError, match="ARCHIVE_STAGE_EXISTS"):
        stage_archive(
            active=env["active"], prior_root=env["prior_root"],
            target_root=env["target_root"], db=env["db"], pins=env["pins"],
            stage_dir=other,
        )


def test_apply_and_rollback_preserve_exact_pairs_and_receipts(archive_env):
    env = archive_env
    stage = _stage(env)
    active, backup = env["active"], env["backup"]

    preview = _apply(env["stage_dir"], env)
    assert preview["state"] == "ARCHIVE_STAGE_VALIDATED" and preview["applied"] is False
    assert active.read_bytes() == stage.original[0]

    applied = _apply(env["stage_dir"], env, apply=True)
    assert applied["applied"] is True
    assert active.read_bytes() == stage.staged[0]
    assert backup.read_bytes() == stage.staged[1]
    assert not archive_marker_path(active).exists()
    assert not marker_path(active).exists() and not marker_path(backup).exists()
    with session(env["db"]) as con:
        event = con.execute(
            "SELECT event_type, payload_json FROM audit_events "
            "WHERE event_type='RELEASE_PACKAGE_ARCHIVE' ORDER BY id DESC LIMIT 1",
        ).fetchone()
    assert event is not None
    payload = json.loads(event[1])
    assert payload["stage_id"] == stage.stage_id
    assert payload["removed_pins"] == stage.removed_pins

    # Applying again fails closed because the live pair no longer matches source.
    with pytest.raises(PackageReleaseError,
                       match="ARCHIVE_STAGE_NOT_REVALIDATED|ARCHIVE_SOURCE_CHANGED|ARCHIVE_RETIREMENT_REQUIRED"):
        _apply(env["stage_dir"], env, apply=True)

    rollback_preview = _rollback(env["stage_dir"], env)
    assert rollback_preview["state"] == "ARCHIVE_ROLLBACK_VALIDATED"
    assert rollback_preview["rolled_back"] is False
    rolled = _rollback(env["stage_dir"], env, apply=True)
    assert rolled["rolled_back"] is True
    assert active.read_bytes() == stage.original[0]
    assert backup.read_bytes() == stage.original[1]
    with session(env["db"]) as con:
        types = [row[0] for row in con.execute(
            "SELECT event_type FROM audit_events WHERE source='archive_transaction' ORDER BY id",
        ).fetchall()]
    assert types == ["RELEASE_PACKAGE_ARCHIVE", "RELEASE_PACKAGE_ARCHIVE_ROLLBACK"]

    # A changed live pair blocks rollback rather than overwriting external edits.
    active.write_bytes(stage.staged[0] + b"# external edit\n")
    with pytest.raises(PackageReleaseError, match="ARCHIVE_ROLLBACK_SOURCE_CHANGED"):
        _rollback(env["stage_dir"], env, apply=True)


def test_apply_failure_during_second_file_rolls_back_first_and_clears_markers(archive_env, monkeypatch):
    env = archive_env
    _stage(env)
    active, backup = env["active"], env["backup"]
    original = active.read_bytes(), backup.read_bytes()
    from forex_ai.strategy import archive_transaction as tx

    real_write = tx._atomic_write

    def fail_on_backup(path, data):
        if path == backup:
            raise OSError("injected disk failure")
        return real_write(path, data)

    monkeypatch.setattr(tx, "_atomic_write", fail_on_backup)
    with pytest.raises(OSError, match="injected disk failure"):
        _apply(env["stage_dir"], env, apply=True)
    assert (active.read_bytes(), backup.read_bytes()) == original
    assert not archive_marker_path(active).exists()
    assert not marker_path(active).exists() and not marker_path(backup).exists()


@pytest.mark.parametrize("side", ["active", "backup"])
def test_crash_recovery_restores_mixed_pair_and_keeps_unknown_content_closed(archive_env, side):
    env = archive_env
    stage = _stage(env)
    active, backup = env["active"], env["backup"]
    original = active.read_bytes(), backup.read_bytes()
    marker = archive_marker_path(active)
    payload = {
        "schema_version": 1, "action": "ARCHIVE", "stage_id": stage.stage_id,
        "revision": stage.stage_id, "phase": "PREPARED",
        "removed_pins": stage.removed_pins,
        "before": dict(stage.original_sha256), "after": dict(stage.staged_sha256),
    }
    marker.write_text(json.dumps(payload))

    if side == "active":
        # Simulate crash after active replacement while its durable barrier is
        # still pending and backup is untouched.
        with (
            pytest.raises(RuntimeError, match="injected crash"),
            durable_config_update(active, stage.staged[0], revision=stage.stage_id),
        ):
            active.write_bytes(stage.staged[0])
            raise RuntimeError("injected crash")
        # durable_config_update cleared only because content matched before on
        # exception; write the real crash marker manually.
        active.write_bytes(stage.staged[0])
        marker_path(active).write_text(json.dumps({
            "schema_version": 1, "before_sha256": stage.original_sha256["active"],
            "after_sha256": stage.staged_sha256["active"], "revision": stage.stage_id,
        }))
    else:
        backup.write_bytes(stage.staged[1])
        marker_path(backup).write_text(json.dumps({
            "schema_version": 1, "before_sha256": stage.original_sha256["last_good"],
            "after_sha256": stage.staged_sha256["last_good"], "revision": stage.stage_id,
        }))

    assert recover_archive_transaction(active, apply=False) == "MIXED_RESTORE_REQUIRED"
    assert marker.exists()
    assert recover_archive_transaction(
        active, stage_dir=env["stage_dir"], apply=True,
    ) == "MIXED_RESTORED_PREDECESSOR"
    assert (active.read_bytes(), backup.read_bytes()) == original
    assert not marker.exists()
    assert not marker_path(active).exists() and not marker_path(backup).exists()

    # Unknown bytes fail closed and preserve the barrier for review.
    marker.write_text(json.dumps(payload))
    active.write_bytes(b"unknown-private-content")
    with pytest.raises(PackageReleaseError, match="ARCHIVE_RECOVERY_CONTENT_UNKNOWN"):
        recover_archive_transaction(active, stage_dir=env["stage_dir"], apply=True)
    assert marker.exists()


def test_committed_pair_requires_matching_receipt_nonce_and_keeps_barriers_until_cleared(
    archive_env, monkeypatch,
):
    from forex_ai.strategy import archive_transaction as tx

    env = archive_env
    stage = _stage(env)
    active, backup = env["active"], env["backup"]

    def fail_clear(*args, **kwargs):
        raise OSError("barrier cleanup interrupted")

    monkeypatch.setattr(tx, "_clear_pair_barriers_after_receipt", fail_clear)
    with pytest.raises(RuntimeError, match="ARCHIVE_RECOVERY_REQUIRED"):
        _apply(env["stage_dir"], env, apply=True)

    marker = archive_marker_path(active)
    assert (active.read_bytes(), backup.read_bytes()) == stage.staged
    assert marker.exists()
    assert marker_path(active).exists() and marker_path(backup).exists()
    with pytest.raises(ValueError, match="STRATEGY_CONFIG_TRANSACTION_INCOMPLETE"):
        config.load_strategy_snapshot(active, allow_last_good=True)

    with session(env["db"]) as con:
        rows = con.execute(
            "SELECT payload_json FROM audit_events "
            "WHERE event_type='RELEASE_PACKAGE_ARCHIVE'",
        ).fetchall()
    assert len(rows) == 1
    receipt = json.loads(rows[0][0])
    marker_payload = json.loads(marker.read_text())
    assert marker_payload["phase"] == "CONFIG_APPLIED"
    assert receipt["revision"] == marker_payload["revision"]
    assert receipt["revision"] != stage.stage_id
    assert len(receipt["revision"]) == 64

    # Preview and apply both verify the durable receipt before clearing barriers.
    assert recover_archive_transaction(
        active, db=env["db"], apply=False,
    ) == "COMMITTED_SUCCESSOR_VERIFIED"
    assert marker.exists()
    assert marker_path(active).exists() and marker_path(backup).exists()
    assert recover_archive_transaction(
        active, db=env["db"], apply=True,
    ) == "COMMITTED_SUCCESSOR_VERIFIED"
    assert active.read_bytes() == stage.staged[0]
    assert backup.read_bytes() == stage.staged[1]
    assert not marker.exists() and not marker_path(active).exists()
    assert not marker_path(backup).exists()

    # A barrier not matching the pair record is never lifted.
    marker.write_text(json.dumps(marker_payload))
    marker_path(active).write_text(json.dumps({
        "schema_version": 1, "before_sha256": "0" * 64,
        "after_sha256": stage.staged_sha256["active"],
        "revision": marker_payload["revision"],
    }))
    with pytest.raises(PackageReleaseError, match="ARCHIVE_RECOVERY_MARKER_INVALID"):
        recover_archive_transaction(active, db=env["db"], apply=True)
    assert marker.exists()
    assert marker_path(active).exists()
    with pytest.raises(PackageReleaseError, match="ARCHIVE_RECOVERY_MARKER_UNAVAILABLE"):
        recover_archive_transaction(env["active"].parent / "other.yaml", apply=True)


def test_crash_recovery_rollback_transaction_is_hash_guarded(archive_env):
    env = archive_env
    stage = _stage(env)
    active, backup = env["active"], env["backup"]
    applied = _apply(env["stage_dir"], env, apply=True)
    assert applied["applied"] is True
    marker = archive_marker_path(active)
    marker.write_text(json.dumps({
        "schema_version": 1, "action": "ROLLBACK", "stage_id": stage.stage_id,
        "revision": stage.stage_id, "phase": "PREPARED",
        "removed_pins": stage.removed_pins,
        "before": dict(stage.staged_sha256), "after": dict(stage.original_sha256),
    }))
    # Simulate a rollback interrupted after active was restored but before
    # last-good; recovery returns to the pre-rollback (archived) pair.
    active.write_bytes(stage.original[0])
    marker_path(active).write_text(json.dumps({
        "schema_version": 1, "before_sha256": stage.staged_sha256["active"],
        "after_sha256": stage.original_sha256["active"], "revision": stage.stage_id,
    }))
    assert recover_archive_transaction(
        active, stage_dir=env["stage_dir"], apply=True,
    ) == "MIXED_RESTORED_PREDECESSOR"
    assert (active.read_bytes(), backup.read_bytes()) == stage.staged
    assert not marker.exists() and not marker_path(active).exists()


def test_receipt_failure_keeps_barriers_and_unproven_successor_closed(archive_env, monkeypatch):
    from forex_ai.strategy import archive_transaction as tx

    env = archive_env
    stage = _stage(env)
    active, backup = env["active"], env["backup"]
    calls: list[dict] = []

    def fail_receipt(*args, **kwargs):
        calls.append(kwargs)
        raise OSError("receipt write failed")

    monkeypatch.setattr(tx, "_log_receipt", fail_receipt)
    with pytest.raises(RuntimeError, match="ARCHIVE_RECOVERY_REQUIRED"):
        _apply(env["stage_dir"], env, apply=True)
    assert len(calls) == 1
    assert len(calls[0]["revision"]) == 64
    assert (active.read_bytes(), backup.read_bytes()) == stage.staged
    # The paired config barriers survive the receipt failure and keep readers blocked.
    assert marker_path(active).exists() and marker_path(backup).exists()
    with pytest.raises(ValueError, match="STRATEGY_CONFIG_TRANSACTION_INCOMPLETE"):
        config.load_strategy_snapshot(active, allow_last_good=False)
    assert archive_marker_path(active).exists()
    with session(env["db"]) as con:
        count = con.execute(
            "SELECT COUNT(*) FROM audit_events WHERE event_type='RELEASE_PACKAGE_ARCHIVE'",
        ).fetchone()[0]
    assert count == 0
    for apply in (False, True):
        with pytest.raises(PackageReleaseError, match="ARCHIVE_RECOVERY_COMMIT_UNPROVEN"):
            recover_archive_transaction(
                active, db=env["db"], stage_dir=env["stage_dir"], apply=apply,
            )
    assert archive_marker_path(active).exists()
    assert marker_path(active).exists() and marker_path(backup).exists()
    assert (active.read_bytes(), backup.read_bytes()) == stage.staged

    # Even a different syntactically valid marker/barrier nonce stays closed
    # without any durable receipt matching it.
    marker_payload = json.loads(archive_marker_path(active).read_text())
    assert marker_payload["revision"] == calls[0]["revision"]
    forged_revision = "c" * 64
    assert forged_revision != marker_payload["revision"]
    archive_marker_path(active).write_text(
        json.dumps({**marker_payload, "revision": forged_revision}),
    )
    for barrier in (marker_path(active), marker_path(backup)):
        data = json.loads(barrier.read_text())
        data["revision"] = forged_revision
        barrier.write_text(json.dumps(data))
    for apply in (False, True):
        with pytest.raises(PackageReleaseError, match="ARCHIVE_RECOVERY_COMMIT_UNPROVEN"):
            recover_archive_transaction(
                active, db=env["db"], stage_dir=env["stage_dir"], apply=apply,
            )
    assert archive_marker_path(active).exists()
    assert marker_path(active).exists() and marker_path(backup).exists()


@pytest.mark.parametrize("action", ["ARCHIVE", "ROLLBACK"])
def test_repeated_stage_attempts_use_fresh_nonce_and_reject_stale_receipt(
    archive_env, monkeypatch, action,
):
    from forex_ai.strategy import archive_transaction as tx

    env = archive_env
    stage = _stage(env)
    active, backup = env["active"], env["backup"]
    assert _apply(env["stage_dir"], env, apply=True)["applied"] is True
    assert _rollback(env["stage_dir"], env, apply=True)["rolled_back"] is True
    if action == "ARCHIVE":
        side_before, side_after = stage.original, stage.staged
    else:
        assert _apply(env["stage_dir"], env, apply=True)["applied"] is True
        side_before, side_after = stage.staged, stage.original
    with session(env["db"]) as con:
        receipts = [json.loads(row[0]) for row in con.execute(
            "SELECT payload_json FROM audit_events "
            "WHERE source='archive_transaction' ORDER BY id",
        ).fetchall()]
    assert [item["action"] for item in receipts] == (
        ["ARCHIVE", "ROLLBACK"] if action == "ARCHIVE"
        else ["ARCHIVE", "ROLLBACK", "ARCHIVE"]
    )
    assert any(item["action"] == action for item in receipts)
    assert len({item["revision"] for item in receipts}) == len(receipts)
    assert all(item["revision"] != stage.stage_id for item in receipts)

    def fail_receipt(*args, **kwargs):
        raise OSError("receipt write failed")

    monkeypatch.setattr(tx, "_log_receipt", fail_receipt)
    if action == "ARCHIVE":
        with pytest.raises(RuntimeError, match="ARCHIVE_RECOVERY_REQUIRED"):
            _apply(env["stage_dir"], env, apply=True)
    else:
        with pytest.raises(RuntimeError, match="ARCHIVE_RECOVERY_REQUIRED"):
            _rollback(env["stage_dir"], env, apply=True)
    marker = archive_marker_path(active)
    marker_payload = json.loads(marker.read_text())
    assert marker_payload["action"] == action
    assert marker_payload["revision"] not in {
        item["revision"] for item in receipts
    }
    assert marker_payload["revision"] != stage.stage_id
    assert (active.read_bytes(), backup.read_bytes()) == side_after
    assert marker_path(active).exists() and marker_path(backup).exists()
    with pytest.raises(ValueError, match="STRATEGY_CONFIG_TRANSACTION_INCOMPLETE"):
        config.load_strategy_snapshot(active, allow_last_good=True)
    # Older receipts for the exact same archive/rollback action and stage are
    # stale: only this attempt's nonce could prove the committed successor.
    for apply in (False, True):
        with pytest.raises(PackageReleaseError, match="ARCHIVE_RECOVERY_COMMIT_UNPROVEN"):
            recover_archive_transaction(
                active, db=env["db"], stage_dir=env["stage_dir"], apply=apply,
            )
    assert marker.exists()
    assert marker_path(active).exists() and marker_path(backup).exists()
    assert (active.read_bytes(), backup.read_bytes()) == side_after
    assert side_before != side_after


def test_recovery_rejects_untrusted_marker_without_writes_or_barrier_clears(archive_env):
    env = archive_env
    stage = _stage(env)
    active, backup = env["active"], env["backup"]
    marker = archive_marker_path(active)
    payload = {
        "schema_version": 1, "action": "ARCHIVE", "stage_id": stage.stage_id,
        "revision": stage.stage_id, "phase": "PREPARED",
        "removed_pins": stage.removed_pins,
        "before": dict(stage.original_sha256), "after": dict(stage.staged_sha256),
    }
    barrier = json.dumps({
        "schema_version": 1, "before_sha256": stage.original_sha256["active"],
        "after_sha256": stage.staged_sha256["active"], "revision": stage.stage_id,
    })
    marker.write_text(json.dumps(payload))
    active.write_bytes(stage.staged[0])
    marker_path(active).write_text(barrier)
    with pytest.raises(PackageReleaseError, match="ARCHIVE_RECOVERY_ANCHOR_REQUIRED"):
        recover_archive_transaction(active, apply=True)
    assert active.read_bytes() == stage.staged[0]
    assert backup.read_bytes() == stage.original[1]
    assert marker.exists() and marker_path(active).exists()

    # A missing or forged stage never authorizes recovery writes.
    forged_stage = active.parent / "forged-stage"
    with pytest.raises(PackageReleaseError, match="ARCHIVE_RECOVERY_ANCHOR_REQUIRED"):
        recover_archive_transaction(active, stage_dir=forged_stage, apply=True)
    forged_stage.mkdir()
    for name in (
        "original-active.yaml", "original-last-good.yaml",
        "staged-active.yaml", "staged-last-good.yaml",
    ):
        (forged_stage / name).write_bytes(b"attacker bytes")
    with pytest.raises(PackageReleaseError, match="ARCHIVE_RECOVERY_ANCHOR_REQUIRED"):
        recover_archive_transaction(active, stage_dir=forged_stage, apply=True)
    assert active.read_bytes() == stage.staged[0]
    assert backup.read_bytes() == stage.original[1]
    assert marker.exists() and marker_path(active).exists()

    # Even an at-before pair cannot clear barriers from an unanchored marker;
    # the real immutable stage remains the explicit trusted anchor.
    active.write_bytes(stage.original[0])
    backup.write_bytes(stage.original[1])
    with pytest.raises(PackageReleaseError, match="ARCHIVE_RECOVERY_ANCHOR_REQUIRED"):
        recover_archive_transaction(active, apply=True)
    assert marker.exists() and marker_path(active).exists()
    assert recover_archive_transaction(
        active, stage_dir=env["stage_dir"], apply=True,
    ) == "RESTORED_PREDECESSOR_VERIFIED"
    assert not marker.exists() and not marker_path(active).exists()


def test_apply_rejects_rehashed_stage_manifest_without_trusted_rehearsal(archive_env):
    env = archive_env
    stage = _stage(env)
    tampered = b"schema_version: 4\nstrategies: {}\nlifecycle:\n  inactive_instances: {}\n  retired_packages: {}\n"
    for name in ("staged-active.yaml", "staged-last-good.yaml"):
        (env["stage_dir"] / name).write_bytes(tampered)
    new_staged = {"active": sha256(tampered).hexdigest(), "last_good": sha256(tampered).hexdigest()}
    manifest = {
        "schema_version": 1, "stage_id": tx_stage_id(stage, new_staged),
        "removed_pins": stage.removed_pins,
        "original": dict(stage.original_sha256), "staged": new_staged,
    }
    (env["stage_dir"] / "archive-stage.json").write_text(json.dumps(manifest))
    assert load_archive_stage(env["stage_dir"]).staged == (tampered, tampered)
    with pytest.raises(PackageReleaseError, match="ARCHIVE_STAGE_NOT_REVALIDATED"):
        _apply(env["stage_dir"], env, apply=True)
    assert env["active"].read_bytes() == stage.original[0]
    assert env["backup"].read_bytes() == stage.original[1]
    assert not archive_marker_path(env["active"]).exists()


def tx_stage_id(stage, staged_hashes):
    from forex_ai.strategy.archive_transaction import _stage_id
    return _stage_id(stage.original_sha256, staged_hashes, stage.removed_pins)


@pytest.mark.parametrize("fault", ["stale_ack", "drain", "missing_db"])
def test_apply_requires_fresh_ack_drain_and_journal_db(archive_env, fault):
    env = archive_env
    stage = _stage(env)
    if fault == "stale_ack":
        with session(env["db"]) as con:
            con.execute(
                "UPDATE audit_events SET timestamp_utc='2000-01-01T00:00:00+00:00' "
                "WHERE event_type='STRATEGY_CONFIG_APPLIED'",
            )
        with pytest.raises(PackageReleaseError, match="ARCHIVE_ACK_REQUIRED"):
            _apply(env["stage_dir"], env, apply=True)
    elif fault == "drain":
        with session(env["db"]) as con:
            rows = con.execute(
                "SELECT id, payload_json FROM runtime_heartbeats ORDER BY id DESC LIMIT 1",
            ).fetchall()
            assert rows
            payload = json.loads(rows[0][1])
            payload["broker_exposure_inventory"]["positions"] = 1
            con.execute("UPDATE runtime_heartbeats SET payload_json=? WHERE id=?",
                        (json.dumps(payload), rows[0][0]))
        with pytest.raises(PackageReleaseError, match="ARCHIVE_DRAIN_REQUIRED"):
            _apply(env["stage_dir"], env, apply=True)
    else:
        with pytest.raises(PackageReleaseError, match="ARCHIVE_DATABASE_UNAVAILABLE"):
            apply_staged_archive(
                env["stage_dir"], active=env["active"], prior_root=env["prior_root"],
                target_root=env["target_root"], db=None, pins=env["pins"], apply=True,
            )
    assert env["active"].read_bytes() == stage.original[0]
    assert env["backup"].read_bytes() == stage.original[1]
    assert not archive_marker_path(env["active"]).exists()


def test_rollback_requires_external_journal_anchor_and_never_revives_access(archive_env):
    from forex_ai.journal.db import log_audit_event
    from forex_ai.strategy.archive_transaction import _stage_id

    env = archive_env
    stage = _stage(env)
    assert _apply(env["stage_dir"], env, apply=True)["applied"] is True
    with session(env["db"]) as con:
        anchor_row = con.execute(
            "SELECT payload_json FROM audit_events "
            "WHERE event_type='RELEASE_PACKAGE_ARCHIVE' ORDER BY id DESC LIMIT 1",
        ).fetchone()
        assert anchor_row is not None
        anchor_payload = json.loads(anchor_row[0])
        con.execute("DELETE FROM audit_events WHERE event_type='RELEASE_PACKAGE_ARCHIVE'")
    with pytest.raises(PackageReleaseError, match="ARCHIVE_ROLLBACK_ANCHOR_REQUIRED"):
        _rollback(env["stage_dir"], env, apply=True)
    assert env["active"].read_bytes() == stage.staged[0]

    # Restore the exact trusted journal anchor, then try a locally rehashed
    # stage whose predecessor bytes differ from the anchored apply receipt.
    log_audit_event(
        env["db"], event_type="RELEASE_PACKAGE_ARCHIVE", source="archive_transaction",
        entity_id="example_package", payload=anchor_payload,
    )
    forged = env["active"].parent / "forged"
    forged.mkdir()
    for name in ("original-active.yaml", "original-last-good.yaml",
                 "staged-active.yaml", "staged-last-good.yaml"):
        (forged / name).write_bytes((env["stage_dir"] / name).read_bytes())
    forged_old = b"schema_version: 4\nstrategies: {}\nlifecycle:\n  inactive_instances: {}\n  retired_packages: {}\n"
    for name in ("original-active.yaml", "original-last-good.yaml"):
        (forged / name).write_bytes(forged_old)
    old_hashes = {"active": sha256(forged_old).hexdigest(), "last_good": sha256(forged_old).hexdigest()}
    manifest = {
        "schema_version": 1,
        "stage_id": _stage_id(old_hashes, stage.staged_sha256, stage.removed_pins),
        "removed_pins": stage.removed_pins,
        "original": old_hashes, "staged": dict(stage.staged_sha256),
    }
    (forged / "archive-stage.json").write_text(json.dumps(manifest))
    with pytest.raises(PackageReleaseError, match="ARCHIVE_ROLLBACK_ANCHOR_REQUIRED"):
        rollback_staged_archive(
            forged, active=env["active"], prior_root=env["prior_root"],
            target_root=env["target_root"], db=env["db"], pins=env["pins"], apply=True,
        )
    assert env["active"].read_bytes() == stage.staged[0]

    # Anchored rollback restores only retired tombstones, never active access.
    rolled = _rollback(env["stage_dir"], env, apply=True)
    assert rolled["rolled_back"] is True
    raw = yaml.safe_load(env["active"].read_bytes())
    assert raw["strategies"] == {}
    assert raw["lifecycle"]["retired_packages"] == {"example_package": env["pin"]}
    assert raw["lifecycle"]["inactive_instances"]["former"]["state"] == "RETIRED"
    assert env["active"].read_bytes() == env["backup"].read_bytes() == stage.original[0]

    with pytest.raises(PackageReleaseError, match="ARCHIVE_DATABASE_UNAVAILABLE"):
        rollback_staged_archive(
            env["stage_dir"], active=env["active"], prior_root=env["prior_root"],
            target_root=env["target_root"], db=None, pins=env["pins"], apply=True,
        )
