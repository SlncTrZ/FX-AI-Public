"""Durable first observation of an unprotected manual position.
Wing: code | Topic: manual-watchdog | Updated: 2026-11-21 15:35
"""
from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

from forex_ai.journal.db import session


def observe_missing_protection(
    db_path: Path, account_fingerprint: str, ticket: int,
    symbol: str, now_utc: datetime,
) -> datetime | None:
    """Never reset first-seen on a later poll or reuse a ticket across accounts."""
    if (not account_fingerprint or ticket <= 0 or not symbol
            or now_utc.tzinfo is None):
        return None
    instant = now_utc.astimezone(UTC)
    with session(db_path) as con:
        con.execute("""CREATE TABLE IF NOT EXISTS manual_detection_v1 (
            ticket INTEGER PRIMARY KEY, account_fingerprint TEXT NOT NULL,
            symbol TEXT NOT NULL, first_seen_utc TEXT NOT NULL
        )""")
        con.execute("BEGIN IMMEDIATE")
        con.execute("""INSERT OR IGNORE INTO manual_detection_v1
            (ticket,account_fingerprint,symbol,first_seen_utc) VALUES(?,?,?,?)""",
            (ticket, account_fingerprint, symbol, instant.isoformat()))
        row = con.execute("""SELECT account_fingerprint,symbol,first_seen_utc
            FROM manual_detection_v1 WHERE ticket=?""", (ticket,)).fetchone()
        if row[0] != account_fingerprint or row[1] != symbol:
            return None
        return datetime.fromisoformat(row[2])
