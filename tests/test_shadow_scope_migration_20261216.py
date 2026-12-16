"""Operator-only offline migration tests for obsolete OPEN SHADOW rows."""
from __future__ import annotations

import json
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
import yaml

from forex_ai.execution.locking import LockTimeoutError, file_lock
from forex_ai.journal.db import initialize, session
from forex_ai.strategy.config import bundled_strategy_snapshot, load_strategy_snapshot
from forex_ai.strategy.contracts import CandidateEnvelope
from forex_ai.strategy.v3.shadow_scope_migration import (
    MIGRATION_EVENT,
    MIGRATION_REASON,
    MIGRATION_TERMINAL_STATUS,
    apply_shadow_scope_migration,
    preview_shadow_scope_migration,
)
from forex_ai.strategy.v3.simulator import (
    ShadowSimulator,
    inventory_stale_shadow_scopes,
    scope_id_for,
)

T = datetime(2026, 12, 16, 12, tzinfo=UTC)
OLD_PIN = "old-pin"


@pytest.fixture
def fixture(tmp_path):
    db = tmp_path / "shadow.db"
    initialize(db)
    active = tmp_path / "strategy.yaml"
    raw = yaml.safe_load(
        bundled_strategy_snapshot().source_path.read_text(encoding="utf-8")
    )
    active.write_text(yaml.safe_dump(raw, sort_keys=False), encoding="utf-8")
    snapshot = load_strategy_snapshot(active, allow_last_good=False)
    spec = next(iter(snapshot.strategies.values()))
    config = spec.config
    timeframe = str(config.parameters.get("decision_timeframe", "M15"))
    return db, active, config, timeframe


def _candidate(
    config, timeframe, candidate_id, *,
    config_fingerprint=OLD_PIN, instance_id=None,
):
    symbol = config.symbols[0] if config.symbols else "XAUUSD"
    return CandidateEnvelope(
        candidate_id=candidate_id,
        correlation_id=candidate_id,
        strategy_id=config.version.strategy_id,
        strategy_version=config.version.version,
        symbol=symbol,
        side="BUY",
        reference_entry=100,
        stop_loss=90,
        take_profit=110,
        generated_at_utc=T,
        market_time_msc=1,
        expires_at_utc=T + timedelta(hours=2),
        evidence_hash="e",
        market_snapshot_fingerprint="m",
        strategy_config_fingerprint=config_fingerprint,
        instance_id=instance_id or config.resolved_instance_id,
        decision_timeframe=timeframe,
    )


def _sim(
    db, config, timeframe, *,
    account="acct", instance_id=None, config_fingerprint=OLD_PIN,
):
    return ShadowSimulator(
        db,
        account_fingerprint=account,
        instance_id=instance_id or config.resolved_instance_id,
        config_fingerprint=config_fingerprint,
        decision_timeframe=timeframe,
        strategy_id=config.version.strategy_id,
    )


def _open(sim, config, timeframe, candidate_id, *, config_fingerprint=OLD_PIN):
    assert sim.open_virtual_trade(
        _candidate(
            config, timeframe, candidate_id,
            config_fingerprint=config_fingerprint,
        ),
        volume=.2,
    )


def _kwargs(active, config, **overrides):
    values = {
        "config_path": active,
        "account_fingerprint": "acct",
        "instance_id": config.resolved_instance_id,
        "config_fingerprint": OLD_PIN,
    }
    values.update(overrides)
    return values


def test_preview_read_only_and_apply_migrates_only_reviewed_obsolete_rows(fixture):
    db, active, config, timeframe = fixture
    instance = config.resolved_instance_id
    old_scope = scope_id_for("acct", instance, OLD_PIN, timeframe)
    other_scope = scope_id_for("other", instance, OLD_PIN, timeframe)
    current_scope = scope_id_for("acct", instance, config.fingerprint, timeframe)
    old_sim = _sim(db, config, timeframe)
    for candidate_id in ("stale-a", "stale-b", "stale-keep"):
        _open(old_sim, config, timeframe, candidate_id)
    other_sim = _sim(db, config, timeframe, account="other")
    _open(other_sim, config, timeframe, "stale-a")

    preview = preview_shadow_scope_migration(
        db, reviewed_row_ids=["stale-a"], **_kwargs(active, config),
    )
    assert preview["read_only"] is True and preview["can_apply"] is True
    assert preview["count"] == 1
    assert [row["candidate_id"] for row in preview["rows"]] == ["stale-a"]
    assert preview["rows"][0]["status"] == "OPEN"
    assert preview["terminal_status"] == MIGRATION_TERMINAL_STATUS
    assert len(preview["plan_fingerprint"]) == 64
    with session(db) as con:
        status = con.execute(
            "SELECT status FROM shadow_simulated_trades_v1 "
            "WHERE scope_id=? AND candidate_id='stale-a'", (old_scope,),
        ).fetchone()[0]
        assert status == "OPEN"
        assert con.execute(
            "SELECT COUNT(*) FROM audit_events WHERE event_type=?",
            (MIGRATION_EVENT,),
        ).fetchone()[0] == 0

    applied_at = T + timedelta(minutes=5)
    result = apply_shadow_scope_migration(
        db, reviewed_row_ids=["stale-a"],
        preview_fingerprint=preview["plan_fingerprint"],
        now_utc=applied_at, **_kwargs(active, config),
    )
    assert result["mode"] == "APPLIED" and result["applied_count"] == 1
    assert result["read_only"] is False and result["can_apply"] is False
    expected_closed_at = applied_at.isoformat(timespec="seconds")
    with session(db) as con:
        migrated = con.execute(
            "SELECT status, closed_at_utc, close_price, pnl_gross, pnl_net "
            "FROM shadow_simulated_trades_v1 "
            "WHERE scope_id=? AND candidate_id='stale-a'", (old_scope,),
        ).fetchone()
        assert tuple(migrated) == (
            MIGRATION_TERMINAL_STATUS, expected_closed_at, None, None, None,
        )
        for candidate_id in ("stale-b", "stale-keep"):
            status = con.execute(
                "SELECT status FROM shadow_simulated_trades_v1 "
                "WHERE scope_id=? AND candidate_id=?", (old_scope, candidate_id),
            ).fetchone()[0]
            assert status == "OPEN"
        assert con.execute(
            "SELECT status FROM shadow_simulated_trades_v1 "
            "WHERE scope_id=? AND candidate_id='stale-a'", (other_scope,),
        ).fetchone()[0] == "OPEN"
        assert con.execute(
            "SELECT COUNT(*) FROM shadow_simulated_trades_v1 "
            "WHERE scope_id=? AND candidate_id='stale-a'", (current_scope,),
        ).fetchone()[0] == 0
        audits = con.execute(
            "SELECT payload_json FROM audit_events WHERE event_type=?",
            (MIGRATION_EVENT,),
        ).fetchall()
        assert len(audits) == 1
        payload = json.loads(audits[0]["payload_json"])
        assert payload["migrated_count"] == 1
        assert payload["reason"] == MIGRATION_REASON
        assert payload["terminal_status"] == MIGRATION_TERMINAL_STATUS
        assert payload["reviewed_row_ids"] == ["stale-a"]
        assert payload["scope_ids"] == [old_scope]
        assert payload["no_pnl"] is True and payload["no_reassignment"] is True
        assert payload["pnl_fields"] == "NULL"

    stats = old_sim.get_shadow_performance()
    assert stats["closed_trades"] == 1
    assert stats["pin_changed"] == 1
    assert stats["wins"] == 0 and stats["losses"] == 0
    assert stats["directional_trades"] == 0 and stats["win_rate"] is None
    assert stats["total_net_pnl"] is None
    assert stats["financial_state"] == "UNAVAILABLE"
    inventory = inventory_stale_shadow_scopes(
        db, account_fingerprint="acct",
        known_scopes=[(instance, config.fingerprint, timeframe)],
    )
    assert {item["candidate_id"] for item in inventory} == {"stale-b", "stale-keep"}

    with pytest.raises(ValueError, match="SHADOW_SCOPE_MIGRATION_PLAN_STALE"):
        apply_shadow_scope_migration(
            db, reviewed_row_ids=["stale-a"],
            preview_fingerprint=preview["plan_fingerprint"],
            now_utc=applied_at + timedelta(minutes=1), **_kwargs(active, config),
        )
    with session(db) as con:
        assert con.execute(
            "SELECT COUNT(*) FROM audit_events WHERE event_type=?",
            (MIGRATION_EVENT,),
        ).fetchone()[0] == 1


def test_preview_rejects_wrong_identity_unreviewed_and_non_superseded(fixture):
    db, active, config, timeframe = fixture
    instance = config.resolved_instance_id
    old_scope = scope_id_for("acct", instance, OLD_PIN, timeframe)
    old_sim = _sim(db, config, timeframe)
    _open(old_sim, config, timeframe, "stale-a")
    _open(old_sim, config, timeframe, "stale-closed")
    current_sim = _sim(
        db, config, timeframe, config_fingerprint=config.fingerprint)
    _open(
        current_sim, config, timeframe, "current-open",
        config_fingerprint=config.fingerprint,
    )
    with session(db) as con:
        con.execute(
            "UPDATE shadow_simulated_trades_v1 SET status='CLOSED_TP', "
            "closed_at_utc=?, close_price=?, pnl_gross=? "
            "WHERE scope_id=? AND candidate_id='stale-closed'",
            (T.isoformat(), 110.0, 10.0, old_scope),
        )

    def preview(**overrides):
        values = _kwargs(active, config, reviewed_row_ids=["stale-a"])
        values.update(overrides)
        return preview_shadow_scope_migration(db, **values)

    with pytest.raises(ValueError, match="SHADOW_SCOPE_MIGRATION_ROWS_NOT_FOUND"):
        preview(account_fingerprint="other-account")
    with pytest.raises(ValueError, match="SHADOW_SCOPE_MIGRATION_ROWS_NOT_FOUND"):
        preview(instance_id="another-instance")
    with pytest.raises(ValueError, match="SHADOW_SCOPE_MIGRATION_ROWS_NOT_FOUND"):
        preview(config_fingerprint=config.fingerprint)
    with pytest.raises(ValueError, match="SHADOW_SCOPE_MIGRATION_ROWS_NOT_FOUND"):
        preview(reviewed_row_ids=["not-reviewed"])
    with pytest.raises(ValueError, match="SHADOW_SCOPE_MIGRATION_REVIEWED_ROWS_INVALID"):
        preview(reviewed_row_ids=["stale-a", "stale-a"])
    with pytest.raises(ValueError, match="SHADOW_SCOPE_MIGRATION_REVIEWED_ROWS_INVALID"):
        preview(reviewed_row_ids=[])
    with pytest.raises(ValueError, match="SHADOW_SCOPE_MIGRATION_ROW_NOT_OPEN"):
        preview(reviewed_row_ids=["stale-closed"])
    with pytest.raises(ValueError, match="SHADOW_SCOPE_MIGRATION_NOT_SUPERSEDED"):
        preview(
            config_fingerprint=config.fingerprint,
            reviewed_row_ids=["current-open"],
        )
    with session(db) as con:
        assert con.execute(
            "SELECT status FROM shadow_simulated_trades_v1 "
            "WHERE scope_id=? AND candidate_id='stale-a'", (old_scope,),
        ).fetchone()[0] == "OPEN"
        assert con.execute(
            "SELECT COUNT(*) FROM audit_events WHERE event_type=?",
            (MIGRATION_EVENT,),
        ).fetchone()[0] == 0


def test_apply_rejects_stale_plans_after_row_and_config_drift(fixture):
    db, active, config, timeframe = fixture
    instance = config.resolved_instance_id
    old_scope = scope_id_for("acct", instance, OLD_PIN, timeframe)
    old_sim = _sim(db, config, timeframe)
    _open(old_sim, config, timeframe, "stale-a")
    _open(old_sim, config, timeframe, "stale-b")

    row_preview = preview_shadow_scope_migration(
        db, reviewed_row_ids=["stale-a"], **_kwargs(active, config),
    )
    with session(db) as con:
        con.execute(
            "UPDATE shadow_simulated_trades_v1 SET status='CLOSED_TP', "
            "closed_at_utc=?, close_price=?, pnl_gross=? "
            "WHERE scope_id=? AND candidate_id='stale-a'",
            (T.isoformat(), 110.0, 10.0, old_scope),
        )
    with pytest.raises(ValueError, match="SHADOW_SCOPE_MIGRATION_PLAN_STALE"):
        apply_shadow_scope_migration(
            db, reviewed_row_ids=["stale-a"],
            preview_fingerprint=row_preview["plan_fingerprint"],
            now_utc=T + timedelta(minutes=5), **_kwargs(active, config),
        )

    config_preview = preview_shadow_scope_migration(
        db, reviewed_row_ids=["stale-b"], **_kwargs(active, config),
    )
    raw = yaml.safe_load(active.read_text(encoding="utf-8"))
    next(iter(raw["strategies"].values()))["run_mode"] = "trade"
    active.write_text(yaml.safe_dump(raw, sort_keys=False), encoding="utf-8")
    with pytest.raises(ValueError, match="SHADOW_SCOPE_MIGRATION_PLAN_STALE"):
        apply_shadow_scope_migration(
            db, reviewed_row_ids=["stale-b"],
            preview_fingerprint=config_preview["plan_fingerprint"],
            now_utc=T + timedelta(minutes=5), **_kwargs(active, config),
        )
    with session(db) as con:
        assert con.execute(
            "SELECT status FROM shadow_simulated_trades_v1 "
            "WHERE scope_id=? AND candidate_id='stale-b'", (old_scope,),
        ).fetchone()[0] == "OPEN"
        assert con.execute(
            "SELECT COUNT(*) FROM shadow_simulated_trades_v1 "
            "WHERE status=?", (MIGRATION_TERMINAL_STATUS,),
        ).fetchone()[0] == 0
        assert con.execute(
            "SELECT COUNT(*) FROM audit_events WHERE event_type=?",
            (MIGRATION_EVENT,),
        ).fetchone()[0] == 0


def test_apply_rolls_back_rows_when_audit_insert_fails(fixture):
    db, active, config, timeframe = fixture
    instance = config.resolved_instance_id
    old_scope = scope_id_for("acct", instance, OLD_PIN, timeframe)
    old_sim = _sim(db, config, timeframe)
    _open(old_sim, config, timeframe, "stale-a")
    preview = preview_shadow_scope_migration(
        db, reviewed_row_ids=["stale-a"], **_kwargs(active, config),
    )
    with session(db) as con:
        con.execute(
            "CREATE TRIGGER fail_migration_audit "
            "BEFORE INSERT ON audit_events "
            f"WHEN NEW.event_type='{MIGRATION_EVENT}' "
            "BEGIN SELECT RAISE(ABORT, 'AUDIT_FAIL'); END"
        )
    with pytest.raises(sqlite3.IntegrityError):
        apply_shadow_scope_migration(
            db, reviewed_row_ids=["stale-a"],
            preview_fingerprint=preview["plan_fingerprint"],
            now_utc=T + timedelta(minutes=5), **_kwargs(active, config),
        )
    with session(db) as con:
        row = con.execute(
            "SELECT status, closed_at_utc, close_price, pnl_gross, pnl_net "
            "FROM shadow_simulated_trades_v1 "
            "WHERE scope_id=? AND candidate_id='stale-a'", (old_scope,),
        ).fetchone()
        assert tuple(row) == ("OPEN", None, None, None, None)
        assert con.execute(
            "SELECT COUNT(*) FROM audit_events WHERE event_type=?",
            (MIGRATION_EVENT,),
        ).fetchone()[0] == 0


def test_apply_holds_control_lock_while_waiting_on_db(fixture, monkeypatch):
    from forex_ai.strategy.v3 import shadow_scope_migration as migration

    db, active, config, timeframe = fixture
    old_sim = _sim(db, config, timeframe)
    _open(old_sim, config, timeframe, "stale-a")
    preview = preview_shadow_scope_migration(
        db, reviewed_row_ids=["stale-a"], **_kwargs(active, config),
    )
    lock_path = active.with_name(active.name + ".control.lock")
    entered = threading.Event()
    release = threading.Event()
    original_write_session = migration.write_session
    before_config = active.read_bytes()

    @contextmanager
    def gated_write_session(path):
        entered.set()
        assert release.wait(10)
        with original_write_session(path) as con:
            yield con

    monkeypatch.setattr(migration, "write_session", gated_write_session)
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(
            apply_shadow_scope_migration,
            db,
            reviewed_row_ids=["stale-a"],
            preview_fingerprint=preview["plan_fingerprint"],
            now_utc=T + timedelta(minutes=5),
            **_kwargs(active, config),
        )
        try:
            assert entered.wait(10)
            # The config reload happened before this wait; a concurrent config
            # writer (e.g. restoring the superseded config) must be locked out
            # until the journal commit completes.
            with pytest.raises(LockTimeoutError), file_lock(
                lock_path, exclusive=True, blocking=False
            ):
                raise AssertionError("Control lock available during DB wait")
            assert active.read_bytes() == before_config
        finally:
            release.set()
        result = future.result(timeout=15)
    assert result["mode"] == "APPLIED" and result["applied_count"] == 1
    with session(db) as con:
        assert con.execute(
            "SELECT status FROM shadow_simulated_trades_v1 WHERE candidate_id='stale-a'"
        ).fetchone()[0] == MIGRATION_TERMINAL_STATUS
        assert con.execute(
            "SELECT COUNT(*) FROM audit_events WHERE event_type=?",
            (MIGRATION_EVENT,),
        ).fetchone()[0] == 1
    with file_lock(lock_path, exclusive=True, blocking=False):
        pass


def test_apply_waits_for_control_lock_and_rejects_plan_when_config_restored(fixture, monkeypatch):
    from forex_ai.strategy.v3 import shadow_scope_migration as migration

    db, active, config, timeframe = fixture
    old_fingerprint = config.fingerprint
    base_text = active.read_text(encoding="utf-8")
    old_sim = _sim(db, config, timeframe, config_fingerprint=old_fingerprint)
    _open(
        old_sim, config, timeframe, "restored-a",
        config_fingerprint=old_fingerprint,
    )
    raw = yaml.safe_load(base_text)
    raw["strategies"].pop(next(iter(raw["strategies"])))
    active.write_text(yaml.safe_dump(raw, sort_keys=False), encoding="utf-8")
    kwargs = _kwargs(active, config, config_fingerprint=old_fingerprint)
    preview = preview_shadow_scope_migration(
        db, reviewed_row_ids=["restored-a"], **kwargs,
    )
    assert preview["count"] == 1

    lock_path = active.with_name(active.name + ".control.lock")
    attempted = threading.Event()
    original_file_lock = migration.file_lock

    @contextmanager
    def observed_file_lock(path, **lock_kwargs):
        if Path(path) == lock_path and lock_kwargs.get("exclusive"):
            attempted.set()
        with original_file_lock(path, **lock_kwargs) as lock:
            yield lock

    monkeypatch.setattr(migration, "file_lock", observed_file_lock)
    with ThreadPoolExecutor(max_workers=1) as pool:
        with file_lock(lock_path, exclusive=True):
            future = pool.submit(
                apply_shadow_scope_migration,
                db,
                reviewed_row_ids=["restored-a"],
                preview_fingerprint=preview["plan_fingerprint"],
                now_utc=T + timedelta(minutes=5),
                **kwargs,
            )
            assert attempted.wait(10)
            assert not future.done()
            # Restore the superseded config under the control lock while apply
            # is waiting to acquire the same lock.
            active.write_text(base_text, encoding="utf-8")
        with pytest.raises(ValueError, match="SHADOW_SCOPE_MIGRATION_PLAN_STALE"):
            future.result(timeout=15)
    with session(db) as con:
        assert con.execute(
            "SELECT status FROM shadow_simulated_trades_v1 WHERE candidate_id='restored-a'"
        ).fetchone()[0] == "OPEN"
        assert con.execute(
            "SELECT COUNT(*) FROM audit_events WHERE event_type=?",
            (MIGRATION_EVENT,),
        ).fetchone()[0] == 0


def test_operator_cli_preview_requires_fingerprint_and_applies(fixture, capsys):
    from scripts import migrate_shadow_scopes

    db, active, config, timeframe = fixture
    instance = config.resolved_instance_id
    old_scope = scope_id_for("acct", instance, OLD_PIN, timeframe)
    old_sim = _sim(db, config, timeframe)
    _open(old_sim, config, timeframe, "stale-a")
    args = [
        "--db", str(db), "--config", str(active),
        "--account-fingerprint", "acct", "--instance-id", instance,
        "--config-fingerprint", OLD_PIN, "--row-id", "stale-a",
    ]
    assert migrate_shadow_scopes.main(args) == 0
    preview = json.loads(capsys.readouterr().out)
    assert preview["mode"] == "PREVIEW" and preview["count"] == 1
    with session(db) as con:
        assert con.execute(
            "SELECT status FROM shadow_simulated_trades_v1 "
            "WHERE scope_id=? AND candidate_id='stale-a'", (old_scope,),
        ).fetchone()[0] == "OPEN"
    assert migrate_shadow_scopes.main([*args, "--apply"]) == 2
    assert (
        "SHADOW_SCOPE_MIGRATION_PLAN_FINGERPRINT_REQUIRED"
        in capsys.readouterr().out
    )
    assert migrate_shadow_scopes.main([
        *args, "--apply", "--plan-fingerprint", preview["plan_fingerprint"],
    ]) == 0
    applied = json.loads(capsys.readouterr().out)
    assert applied["mode"] == "APPLIED" and applied["applied_count"] == 1
    with session(db) as con:
        assert con.execute(
            "SELECT status FROM shadow_simulated_trades_v1 "
            "WHERE scope_id=? AND candidate_id='stale-a'", (old_scope,),
        ).fetchone()[0] == MIGRATION_TERMINAL_STATUS
