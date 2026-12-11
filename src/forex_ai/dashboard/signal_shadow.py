"""Read-only quote-replay and advisory-worker health evidence for Execution Workflow.

Signal-shadow projection was removed 2026-11-19 by owner order; this module
now only reports worker liveness, never execution success.
"""
from __future__ import annotations

from datetime import datetime, timezone
import sqlite3


def _instant(raw, now: datetime) -> str | None:
    if not isinstance(raw, str):
        return None
    try:
        value = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    if value.tzinfo is None or value > now:
        return None
    return value.astimezone(timezone.utc).isoformat()


def read_shadow_replay_health(con: sqlite3.Connection, now: datetime) -> dict:
    """Read-only liveness and progress; never claims an active worker from counts."""
    present = {
        row[0] for row in con.execute("SELECT name FROM sqlite_master WHERE type='table'")
    }
    heartbeat = None
    if "observation_worker_health_v1" in present:
        row = con.execute(
            "SELECT updated_at_utc FROM observation_worker_health_v1 WHERE worker='missed'"
        ).fetchone()
        if row:
            heartbeat = _instant(row[0], now)
    state = "NO_HEARTBEAT"
    if heartbeat:
        age = (now - datetime.fromisoformat(heartbeat)).total_seconds()
        state = "RECENT" if 0 <= age <= 30 else "STALE"
    cursor_symbols = 0
    if "missed_broker_cursors_v1" in present:
        cursor_symbols = int(con.execute(
            "SELECT COUNT(*) FROM missed_broker_cursors_v1"
        ).fetchone()[0])
    return {
        "worker": state,
        "heartbeat_utc": heartbeat,
        "cursor_symbols": cursor_symbols,
        "evidence": "READ_ONLY_JOURNAL",
    }



def read_candidate_advisory_worker_health(con: sqlite3.Connection, now: datetime) -> dict:
    """Read-only proof of the D3 Candidate Advisory worker's liveness.

    Status describes observation telemetry only. It never asserts whether
    a Candidate is profitable or grants permission to execute trades.
    """
    exists = con.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='observation_worker_health_v1'"
    ).fetchone()
    hb = None
    if exists:
        row = con.execute(
            "SELECT updated_at_utc FROM observation_worker_health_v1 WHERE worker='d3'"
        ).fetchone()
        if row:
            hb = _instant(row[0], now)
    status = "NO_HEARTBEAT"
    if hb:
        age = (now - datetime.fromisoformat(hb)).total_seconds()
        status = "RECENT" if 0 <= age <= 30 else "STALE"
    return {"worker": status, "heartbeat_utc": hb, "evidence": "READ_ONLY_JOURNAL"}
