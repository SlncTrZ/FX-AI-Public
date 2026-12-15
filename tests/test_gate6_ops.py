from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from forex_ai.journal.db import SCHEMA_VERSION, initialize
from forex_ai.runtime import ops

UTC = timezone.utc
NOW = datetime(2026, 9, 3, 12, 0, tzinfo=UTC)


def _db(tmp_path: Path) -> Path:
    path = tmp_path / "forex.db"
    initialize(path)
    return path


def _heartbeat(path: Path, *, state: str = "HEALTHY", when: datetime = NOW) -> None:
    with sqlite3.connect(path) as con:
        con.execute(
            "INSERT INTO runtime_heartbeats(timestamp_utc,health_state,reason,payload_json) VALUES(?,?,?,?)",
            (when.isoformat(), state, "test", "{}"),
        )


def test_health_passes_with_fresh_heartbeat_and_integrity(tmp_path, monkeypatch):
    path = _db(tmp_path)
    _heartbeat(path)
    monkeypatch.setattr(ops.shutil, "disk_usage", lambda _: SimpleNamespace(free=10**12))
    report = ops.assess_runtime_health(path, now_utc=NOW)
    assert report.healthy
    assert report.db_integrity == "ok"
    assert report.latest_heartbeat_state == "HEALTHY"
    assert report.unresolved_execution_intents == 0


def test_health_fails_closed_on_stale_heartbeat_low_disk_and_unknown_intent(tmp_path, monkeypatch):
    path = _db(tmp_path)
    _heartbeat(path, when=NOW - timedelta(minutes=10))
    with sqlite3.connect(path) as con:
        con.execute(
            """INSERT INTO order_intents_v1(
                intent_id,candidate_id,idempotency_key,symbol,side,volume,entry,stop_loss,take_profit,
                state,created_at_utc,filled_volume,updated_at_utc
            ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            ("i1","c1","k1","EURUSD","BUY","0.01","1","0.9","1.1","UNKNOWN",NOW.isoformat(),"0",NOW.isoformat()),
        )
    monkeypatch.setattr(ops.shutil, "disk_usage", lambda _: SimpleNamespace(free=1))
    report = ops.assess_runtime_health(path, now_utc=NOW, min_free_bytes=100)
    assert not report.healthy
    assert set(report.reasons) >= {"LOW_DISK_SPACE", "HEARTBEAT_STALE", "UNRESOLVED_EXECUTION_INTENTS"}


def test_health_rejects_future_heartbeat_and_recovers_on_current_sample(tmp_path, monkeypatch):
    path = _db(tmp_path)
    monkeypatch.setattr(ops.shutil, "disk_usage", lambda _: SimpleNamespace(free=10**12))
    _heartbeat(path, when=NOW + timedelta(hours=6))

    report = ops.assess_runtime_health(path, now_utc=NOW, include_integrity_check=False)
    assert not report.healthy and not report.trading_ready
    assert report.latest_heartbeat_age_seconds is None
    assert "HEARTBEAT_IN_FUTURE" in report.reasons

    _heartbeat(path, when=NOW + timedelta(seconds=5))
    report = ops.assess_runtime_health(path, now_utc=NOW, include_integrity_check=False)
    assert report.trading_ready
    assert report.latest_heartbeat_age_seconds == 0


def test_health_reports_unprotected_external_position_ticket(tmp_path, monkeypatch):
    path = _db(tmp_path)
    _heartbeat(path)
    with sqlite3.connect(path) as con:
        con.execute(
            """INSERT INTO external_position_state_v1(
                ticket,symbol,side,volume,sl,tp,magic,comment,ownership,
                first_seen_at_utc,last_seen_at_utc,active,payload_json
            ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (77,"XAUUSDc","BUY","0.05","0","0",0,"","EXTERNAL_OR_MANUAL",NOW.isoformat(),NOW.isoformat(),1,"{}"),
        )
    monkeypatch.setattr(ops.shutil, "disk_usage", lambda _: SimpleNamespace(free=10**12))
    report = ops.assess_runtime_health(path, now_utc=NOW)
    assert not report.healthy
    assert "UNPROTECTED_POSITION:77" in report.reasons


def test_disk_headroom_raises_before_runtime_writes(tmp_path, monkeypatch):
    path = tmp_path / "forex.db"
    monkeypatch.setattr(ops.shutil, "disk_usage", lambda _: SimpleNamespace(free=99))
    with pytest.raises(RuntimeError, match="LOW_DISK_SPACE"):
        ops.ensure_disk_headroom(path, min_free_bytes=100)


def test_backup_is_transactional_and_restore_integrity_passes(tmp_path, monkeypatch):
    source = _db(tmp_path)
    from forex_ai.risk import account_guard

    binding = tmp_path / "binding"
    monkeypatch.setattr(account_guard, "DEFAULT_FINGERPRINT_PATH", binding)
    binding.write_text(account_guard.account_fingerprint({"login": 42, "server": "fixture", "currency": "USD"}))
    with sqlite3.connect(source) as con:
        con.execute("""INSERT INTO accounts(timestamp,login,server,currency,raw_json)
                       VALUES('2026-01-01',42,'fixture','USD','{}')""")
        con.execute("""INSERT INTO risk_decisions_v1 VALUES
                       ('test','2026-01-01',1,'risk','safety','2026-02-01','[]','{}')""")
    _heartbeat(source)
    destination = tmp_path / "backups" / "copy.db"
    ops.backup_database(source, destination)
    assert destination.exists()
    assert ops.verify_database(destination) == "ok"
    with sqlite3.connect(destination) as restored:
        restored.row_factory = sqlite3.Row
        ops._validate_backup(restored)
        assert restored.execute("SELECT candidate_id FROM risk_decisions_v1").fetchone()[0] == "test"
        assert restored.execute("select count(*) from runtime_heartbeats").fetchone()[0] == 1


def test_backup_refuses_source_as_destination(tmp_path):
    source = _db(tmp_path)
    with pytest.raises(ValueError):
        ops.backup_database(source, source)


def test_prune_database_records_removes_aged_records(tmp_path):
    path = _db(tmp_path)
    old_time = (NOW - timedelta(days=10)).isoformat()
    fresh_time = NOW.isoformat()

    with sqlite3.connect(path) as con:
        # market_snapshots
        con.execute(
            "INSERT INTO market_snapshots(timestamp,symbol,bid,ask,spread,payload_json) VALUES(?,?,?,?,?,?)",
            (old_time, "EURUSD", 1.1, 1.1001, 0.0001, "{}"),
        )
        con.execute(
            "INSERT INTO market_snapshots(timestamp,symbol,bid,ask,spread,payload_json) VALUES(?,?,?,?,?,?)",
            (fresh_time, "EURUSD", 1.1, 1.1001, 0.0001, "{}"),
        )
        # runtime_heartbeats
        con.execute(
            "INSERT INTO runtime_heartbeats(timestamp_utc,health_state,reason,payload_json) VALUES(?,?,?,?)",
            (old_time, "HEALTHY", "test", "{}"),
        )
        con.execute(
            "INSERT INTO runtime_heartbeats(timestamp_utc,health_state,reason,payload_json) VALUES(?,?,?,?)",
            (fresh_time, "HEALTHY", "test", "{}"),
        )
        # system_events
        con.execute(
            "INSERT INTO system_events(timestamp,severity,component,event_type,payload_json) VALUES(?,?,?,?,?)",
            (old_time, "INFO", "test", "test_event", "{}"),
        )
        con.execute(
            "INSERT INTO system_events(timestamp,severity,component,event_type,payload_json) VALUES(?,?,?,?,?)",
            (fresh_time, "INFO", "test", "test_event", "{}"),
        )

    pruned = ops.prune_database_records(path, now_utc=NOW, vacuum=True)

    assert pruned.get("market_snapshots") == 1
    assert pruned.get("runtime_heartbeats") == 1
    assert pruned.get("system_events") == 1

    with sqlite3.connect(path) as con:
        assert con.execute("SELECT count(*) FROM market_snapshots").fetchone()[0] == 1
        assert con.execute("SELECT count(*) FROM runtime_heartbeats").fetchone()[0] == 1
        assert con.execute("SELECT count(*) FROM system_events").fetchone()[0] == 1


def test_prune_database_records_missing_directory_is_noop(tmp_path):
    assert ops.prune_database_records(tmp_path / "absent.db") == {}


def test_legacy_journal_adds_safe_column_and_preserves_rows(tmp_path):
    path = tmp_path / "legacy.db"
    initialize(path)
    with sqlite3.connect(path) as con:
        con.execute("ALTER TABLE accounts DROP COLUMN margin_level")
        con.execute("UPDATE schema_meta SET value='14' WHERE key='schema_version'")
        con.execute("INSERT INTO accounts(timestamp,login,balance,equity,raw_json) VALUES(?,?,?,?,?)",
                    (NOW.isoformat(), 123, 100, 100, "{}"))
    initialize(path)
    with sqlite3.connect(path) as con:
        assert con.execute("SELECT login,balance,margin_level FROM accounts").fetchone() == (123, 100, None)
        assert con.execute("SELECT value FROM schema_meta WHERE key='schema_version'").fetchone() == (str(SCHEMA_VERSION),)


def test_unsupported_journal_migration_rolls_back_changes(tmp_path):
    path = tmp_path / "legacy.db"
    with sqlite3.connect(path) as con:
        con.execute("CREATE TABLE schema_meta(key TEXT PRIMARY KEY,value TEXT NOT NULL)")
        con.execute("INSERT INTO schema_meta VALUES ('schema_version','14')")
        con.execute("CREATE TABLE accounts(snapshot_id INTEGER PRIMARY KEY, timestamp TEXT NOT NULL)")
        con.execute("INSERT INTO accounts VALUES(1,?)", (NOW.isoformat(),))
        con.execute("CREATE TABLE signals(id INTEGER PRIMARY KEY)")
    with pytest.raises(RuntimeError, match="JOURNAL_MIGRATION_REQUIRES_BACKFILL"):
        initialize(path)
    with sqlite3.connect(path) as con:
        assert con.execute("SELECT value FROM schema_meta").fetchone() == ("14",)
        assert con.execute("SELECT * FROM accounts").fetchall() == [(1, NOW.isoformat())]
        assert [row[1] for row in con.execute("PRAGMA table_info(accounts)")] == ["snapshot_id", "timestamp"]
