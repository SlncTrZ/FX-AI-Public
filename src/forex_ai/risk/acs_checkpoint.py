"""Revision-fenced ACS checkpoints in a caller-owned offline SQLite store.

Use a pseudonymous account fingerprint. The caller owns commit/rollback;
checksums detect corruption, not a malicious replacement of the database.
"""

import json
import sqlite3
from hashlib import sha256

from forex_ai.risk.acs_memory import CapitalMemory


def _encode(memory: CapitalMemory) -> tuple[str, str]:
    payload = json.dumps(memory.serialize(), sort_keys=True, separators=(",", ":"))
    return payload, sha256(payload.encode()).hexdigest()


def load_memory(
    db: sqlite3.Connection, *, account: str, currency: str
) -> CapitalMemory | None:
    if not db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='acs_memory_v1'"
    ).fetchone():
        return None
    row = db.execute(
        "SELECT payload,digest FROM acs_memory_v1 WHERE account=? AND currency=?",
        (account, currency),
    ).fetchone()
    if row is None:
        return None
    payload, digest = row
    if not isinstance(payload, str) or sha256(payload.encode()).hexdigest() != digest:
        raise ValueError("ACS_CHECKPOINT_CORRUPT")
    memory = CapitalMemory.restore(payload)
    if (memory.account, memory.currency) != (account, currency):
        raise ValueError("ACS_CHECKPOINT_SCOPE")
    return memory


def save_memory(
    db: sqlite3.Connection, memory: CapitalMemory, *, previous: CapitalMemory | None
) -> None:
    payload, digest = _encode(memory)
    if CapitalMemory.restore(payload) != memory:
        raise ValueError("ACS_CHECKPOINT_INVALID")
    key = memory.account, memory.currency
    db.execute("""CREATE TABLE IF NOT EXISTS acs_memory_v1(
        account TEXT NOT NULL, currency TEXT NOT NULL, payload TEXT NOT NULL,
        digest TEXT NOT NULL, PRIMARY KEY(account,currency))""")
    if previous is None:
        written = db.execute(
            "INSERT OR IGNORE INTO acs_memory_v1 VALUES(?,?,?,?)",
            (*key, payload, digest),
        )
    else:
        if (previous.account, previous.currency) != key or not memory.extends(previous):
            raise ValueError("ACS_CHECKPOINT_NOT_APPEND_ONLY")
        old_payload, old_digest = _encode(previous)
        written = db.execute(
            """UPDATE acs_memory_v1 SET payload=?,digest=?
            WHERE account=? AND currency=? AND digest=? AND payload=?""",
            (payload, digest, *key, old_digest, old_payload),
        )
    if (
        not written.rowcount
        and load_memory(db, account=key[0], currency=key[1]) != memory
    ):
        raise ValueError("ACS_STALE_CHECKPOINT")
