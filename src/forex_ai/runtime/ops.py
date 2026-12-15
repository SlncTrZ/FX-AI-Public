from __future__ import annotations

from contextlib import closing
import os
import shutil
import sqlite3
import tempfile
from dataclasses import dataclass
from datetime import datetime, timezone, timedelta
from pathlib import Path

UTC = timezone.utc
_HEARTBEAT_FUTURE_TOLERANCE_SECONDS = 5
# W6/G7(b) (2026-11-21): only genuinely unresolved states block the entry
# gate. ACCEPTED / PARTIALLY_FILLED / FILLED / PROTECTION_VERIFIED are
# broker-confirmed positions whose exposure is already counted by the
# portfolio cap; blocking on them fenced the whole account after every fill.
BROKER_UNRESOLVED_STATES = {
    "SEND_STARTED",
    "UNKNOWN",
}


@dataclass(frozen=True)
class OpsHealth:
    healthy: bool
    reasons: tuple[str, ...]
    latest_heartbeat_state: str | None
    latest_heartbeat_age_seconds: float | None
    db_integrity: str
    free_bytes: int
    unresolved_execution_intents: int
    trading_ready: bool = False


def _connect_readonly(path: Path) -> sqlite3.Connection:
    con = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=5)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA busy_timeout=5000")
    return con


def ensure_runtime_indexes(db_path: Path) -> None:
    indexes = (
        ('candidate_decisions', 'idx_candidate_expiry', 'expires_at_utc'),
        ('candidate_decisions', 'idx_candidate_gen_id', 'generated_at_utc DESC, candidate_id'),
        ('risk_decisions_v1', 'idx_risk_cand_time', 'candidate_id, created_at_utc'),
        ('admissibility_decisions_v1', 'idx_admissibility_cand_time', 'candidate_id, decision_time_utc'),
        ('order_intents_v1', 'idx_intents_created_id', 'created_at_utc, intent_id'),
        ('accounts', 'idx_accounts_ts_id', 'timestamp, snapshot_id'),
    )
    if not db_path.exists():
        return
    with sqlite3.connect(db_path, timeout=30) as con:
        tables = {row[0] for row in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        for table, index, columns in indexes:
            if table in tables:
                con.execute(f'CREATE INDEX IF NOT EXISTS {index} ON {table}({columns})')


def disk_usage(directory: Path):
    directory = directory.resolve()
    while not directory.is_dir() and directory != directory.parent:
        directory = directory.parent
    return shutil.disk_usage(directory)


def assess_runtime_health(
    db_path: Path,
    *,
    now_utc: datetime | None = None,
    heartbeat_max_age_seconds: int = 180,
    include_integrity_check: bool = True,
    min_free_bytes: int = 512 * 1024 * 1024,
) -> OpsHealth:
    now = (now_utc or datetime.now(UTC)).astimezone(UTC)
    free_bytes = disk_usage(db_path.parent).free
    reasons: list[str] = []
    if free_bytes < min_free_bytes:
        reasons.append("LOW_DISK_SPACE")

    integrity = "missing"
    latest_state: str | None = None
    latest_age: float | None = None
    unresolved = 0
    if not db_path.exists():
        reasons.append("DB_MISSING")
    else:
        try:
            with closing(_connect_readonly(db_path)) as con:
                integrity = str(con.execute("PRAGMA quick_check(1)").fetchone()[0]) if include_integrity_check else "not_checked"
                if include_integrity_check and integrity != "ok":
                    reasons.append("DB_INTEGRITY_FAILED")
                row = con.execute(
                    "SELECT health_state,timestamp_utc,reason,payload_json FROM runtime_heartbeats ORDER BY id DESC LIMIT 1"
                ).fetchone()
                if row is None:
                    reasons.append("HEARTBEAT_MISSING")
                else:
                    latest_state = str(row["health_state"])
                    try:
                        ts = datetime.fromisoformat(str(row["timestamp_utc"]))
                        if ts.tzinfo is None:
                            raise ValueError("Heartbeat timestamp requires a timezone")
                    except ValueError:
                        reasons.append("HEARTBEAT_TIMESTAMP_INVALID")
                    else:
                        age_seconds = (now - ts).total_seconds()
                        if age_seconds < -_HEARTBEAT_FUTURE_TOLERANCE_SECONDS:
                            reasons.append("HEARTBEAT_IN_FUTURE")
                        else:
                            latest_age = max(0.0, age_seconds)
                            if latest_age > heartbeat_max_age_seconds:
                                reasons.append("HEARTBEAT_STALE")
                    if latest_state not in {"HEALTHY", "SYNCING"}:
                        reasons.append(f"RUNTIME_STATE_{latest_state}")
                        try:
                            import json
                            payload = json.loads(str(row["payload_json"]))
                            for blocker in payload.get("blocking_reasons") or ():
                                reasons.append(str(blocker))
                        except Exception:
                            heartbeat_reason = str(row["reason"] or "")
                            if heartbeat_reason.startswith("SYNC_BLOCKED:"):
                                reasons.extend(part for part in heartbeat_reason.removeprefix("SYNC_BLOCKED:").split(",") if part)
                # External/manual broker exposure is an independent execution
                # blocker and must remain explainable even when market-data sync
                # is degraded for an unrelated symbol.
                try:
                    rows = con.execute(
                        "SELECT ticket FROM external_position_state_v1 WHERE active=1 AND (CAST(sl AS REAL)<=0 OR CAST(tp AS REAL)<=0)"
                    ).fetchall()
                    for position_row in rows:
                        reasons.append(f"UNPROTECTED_POSITION:{int(position_row['ticket'])}")
                except sqlite3.OperationalError:
                    pass

                placeholders = ",".join("?" for _ in BROKER_UNRESOLVED_STATES)
                unresolved = int(con.execute(
                    f"SELECT COUNT(*) FROM order_intents_v1 WHERE state IN ({placeholders})",
                    tuple(sorted(BROKER_UNRESOLVED_STATES)),
                ).fetchone()[0])
                if unresolved:
                    reasons.append("UNRESOLVED_EXECUTION_INTENTS")
        except sqlite3.Error:
            integrity = "unreadable"
            reasons.append("DB_UNREADABLE")

    return OpsHealth(
        healthy=not reasons,
        reasons=tuple(dict.fromkeys(reasons)),
        latest_heartbeat_state=latest_state,
        latest_heartbeat_age_seconds=latest_age,
        db_integrity=integrity,
        free_bytes=free_bytes,
        unresolved_execution_intents=unresolved,
        trading_ready=(not reasons and latest_state == "HEALTHY"),
    )


def ensure_disk_headroom(db_path: Path, *, min_free_bytes: int = 512 * 1024 * 1024) -> None:
    free = disk_usage(db_path.parent).free
    if free < min_free_bytes:
        raise RuntimeError(f"LOW_DISK_SPACE:{free}:{min_free_bytes}")


def _discard_sqlite_files(base: Path) -> None:
    """Xoá base và mọi sidecar WAL của nó để không bỏ lại rác khi backup thất bại."""
    for suffix in ("", "-shm", "-wal", "-journal"):
        base.with_name(base.name + suffix).unlink(missing_ok=True)


def _validate_backup(con: sqlite3.Connection) -> None:
    from forex_ai.journal.db import SCHEMA_VERSION
    from forex_ai.journal.migrations import assert_connection_compatible
    from forex_ai.risk.account_guard import assert_account_matches

    assert_connection_compatible(con, expected_version=SCHEMA_VERSION, allow_uninitialized=False)
    snapshot = con.execute(
        "SELECT login,server,currency FROM accounts ORDER BY snapshot_id DESC LIMIT 1"
    ).fetchone()
    if snapshot is None:
        raise RuntimeError("BACKUP_ACCOUNT_SNAPSHOT_MISSING")
    assert_account_matches(dict(snapshot), require_binding=True)


def backup_database(source: Path, destination: Path) -> Path:
    if source.resolve() == destination.resolve():
        raise ValueError("backup destination must differ from source")
    destination.parent.mkdir(parents=True, exist_ok=True)
    if not source.is_file():
        raise FileNotFoundError("BACKUP_SOURCE_MISSING")
    if any(destination.with_name(destination.name + suffix).exists() for suffix in ("-wal", "-shm", "-journal")):
        raise RuntimeError("BACKUP_DESTINATION_IN_USE")
    # Each writer owns its staging file; keep the legacy forex-*.db.tmp
    # suffix so crash leftovers are still covered by the stale-file sweeper.
    with tempfile.NamedTemporaryFile(
        dir=destination.parent, prefix=destination.stem + ".",
        suffix=destination.suffix + ".tmp", delete=False,
    ) as staging:
        tmp = Path(staging.name)
    try:
        with closing(_connect_readonly(source)) as src:
            _validate_backup(src)
            with closing(sqlite3.connect(tmp)) as dst:
                dst.row_factory = sqlite3.Row
                src.backup(dst)
                dst.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                result = str(dst.execute("PRAGMA integrity_check").fetchone()[0])
                if result != "ok":
                    raise RuntimeError(f"BACKUP_INTEGRITY_FAILED:{result}")
                _validate_backup(dst)
        os.replace(tmp, destination)
    except BaseException:
        _discard_sqlite_files(tmp)
        raise
    return destination


def verify_database(path: Path) -> str:
    with closing(_connect_readonly(path)) as con:
        return str(con.execute("PRAGMA integrity_check").fetchone()[0])


def prune_database_records(
    db_path: Path,
    *,
    keep_market_days: int = 1,
    keep_heartbeat_days: int = 7,
    keep_event_days: int = 7,
    vacuum: bool = False,
    now_utc: datetime | None = None,
) -> dict[str, int]:
    """Cắt tỉa bản ghi cũ trong database SQLite để chặn tràn đĩa và giảm tải I/O."""
    if not db_path.exists():
        return {}
    now = (now_utc or datetime.now(UTC)).astimezone(UTC)
    market_cutoff = (now - timedelta(days=keep_market_days)).isoformat()
    heartbeat_cutoff = (now - timedelta(days=keep_heartbeat_days)).isoformat()
    event_cutoff = (now - timedelta(days=keep_event_days)).isoformat()

    results: dict[str, int] = {}
    with sqlite3.connect(db_path, timeout=30) as con:
        con.execute("PRAGMA busy_timeout=30000")

        for table, col, cutoff in (
            ("market_snapshots", "timestamp", market_cutoff),
            ("runtime_heartbeats", "timestamp_utc", heartbeat_cutoff),
            ("system_events", "timestamp", event_cutoff),
            ("safety_snapshots_v1", "captured_at_utc", event_cutoff),
            ("position_snapshots", "timestamp", event_cutoff),
        ):
            try:
                cur = con.execute(f"DELETE FROM {table} WHERE {col} < ?", (cutoff,))
                results[table] = cur.rowcount
            except sqlite3.OperationalError:
                pass

        con.commit()
        if vacuum:
            con.execute("VACUUM")
    return results
