"""Revision-fenced ACS checkpoints in a caller-owned offline SQLite store.
Wing: risk | Topic: acs_checkpoint | Updated: 2026-12-17 21:23

Use a pseudonymous account fingerprint. The caller owns commit/rollback;
checksums detect corruption, not a malicious replacement of the database.
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from datetime import datetime
from hashlib import sha256
from typing import Any

from forex_ai.risk.acs_defense import DefenseState
from forex_ai.risk.acs_memory import CapitalMemory

_PAIR_TABLE = "acs_pair_v1"
_PAIR_SCHEMA_VERSION = 1
_PAIR_KEYS = frozenset(
    {"schema_version", "revision", "policy", "memory", "defense"}
)


def _encode(memory: CapitalMemory) -> tuple[str, str]:
    payload = json.dumps(memory.serialize(), sort_keys=True, separators=(",", ":"))
    if CapitalMemory.restore(payload) != memory:
        raise ValueError("ACS_CHECKPOINT_INVALID")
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


@dataclass(frozen=True, slots=True)
class DefenseCheckpoint:
    """One validated, scope-bound pair of capital memory and defense state."""

    memory: CapitalMemory
    defense: DefenseState
    policy: str
    revision: int

    def __post_init__(self) -> None:
        _encode_pair(
            self.memory,
            self.defense,
            policy=self.policy,
            revision=self.revision,
        )

    @property
    def account(self) -> str:
        return self.memory.account

    @property
    def currency(self) -> str:
        return self.memory.currency

    @property
    def at(self) -> datetime:
        return self.memory.at


def _check_drawdown(memory: CapitalMemory, defense: DefenseState) -> None:
    signature = defense._last_signature
    if signature is None:
        raise ValueError('ACS_CHECKPOINT_UNOBSERVED')
    if signature[0] != memory.drawdown:
        raise ValueError("ACS_CHECKPOINT_DRAWDOWN")


def _encode_pair(
    memory: object,
    defense: object,
    *,
    policy: object,
    revision: object,
) -> tuple[str, str]:
    if not isinstance(memory, CapitalMemory) or not isinstance(defense, DefenseState) or not memory.account.strip():
        raise ValueError("ACS_CHECKPOINT_INVALID")
    if type(revision) is not int or revision < 1:
        raise ValueError("ACS_CHECKPOINT_REVISION")
    if not isinstance(policy, str) or not policy.strip():
        raise ValueError("ACS_CHECKPOINT_INVALID")
    try:
        memory_payload = memory.serialize()
        if CapitalMemory.restore(memory_payload) != memory:
            raise ValueError("ACS_CHECKPOINT_INVALID")
    except (AttributeError, TypeError, ValueError):
        raise ValueError("ACS_CHECKPOINT_INVALID") from None
    defense_payload = defense.serialize(
        account=memory_payload["account"],
        currency=memory_payload["currency"],
        revision=revision,
        policy=policy,
        at=memory.at,
    )
    _check_drawdown(memory, defense)
    body = {
        "schema_version": _PAIR_SCHEMA_VERSION,
        "revision": revision,
        "policy": policy,
        "memory": memory_payload,
        "defense": defense_payload,
    }
    payload = json.dumps(body, sort_keys=True, separators=(",", ":"))
    return payload, sha256(payload.encode()).hexdigest()


def _decode_pair(
    payload: str,
    *,
    account: str,
    currency: str,
    policy: str,
) -> DefenseCheckpoint:
    try:
        body: Any = json.loads(payload)
    except (TypeError, ValueError):
        raise ValueError("ACS_CHECKPOINT_CORRUPT") from None
    if (
        not isinstance(body, dict)
        or frozenset(body) != _PAIR_KEYS
        or type(body.get("schema_version")) is not int
        or body["schema_version"] != _PAIR_SCHEMA_VERSION
        or type(body.get("revision")) is not int
        or body["revision"] < 1
        or not isinstance(body.get("policy"), str)
        or not isinstance(body.get("memory"), dict)
        or not isinstance(body.get("defense"), dict)
    ):
        raise ValueError("ACS_CHECKPOINT_CORRUPT")
    try:
        memory = CapitalMemory.restore(body["memory"])
    except (KeyError, TypeError, ValueError):
        raise ValueError("ACS_CHECKPOINT_CORRUPT") from None
    if (memory.account, memory.currency) != (account, currency) or body["policy"] != policy:
        raise ValueError("ACS_CHECKPOINT_SCOPE")
    try:
        defense = DefenseState.restore(
            body["defense"],
            account=memory.account,
            currency=memory.currency,
            revision=body["revision"],
            policy=body["policy"],
            at=memory.at,
        )
    except (KeyError, TypeError, ValueError):
        raise ValueError("ACS_CHECKPOINT_CORRUPT") from None
    _check_drawdown(memory, defense)
    return DefenseCheckpoint(
        memory=memory,
        defense=defense,
        policy=body["policy"],
        revision=body["revision"],
    )


def _stored_row(
    db: sqlite3.Connection, account: str, currency: str
) -> tuple[str, str] | None:
    if not db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
        (_PAIR_TABLE,),
    ).fetchone():
        return None
    row = db.execute(
        "SELECT payload,digest FROM acs_pair_v1 WHERE account=? AND currency=?",
        (account, currency),
    ).fetchone()
    if row is None:
        return None
    payload, digest = row
    if (
        not isinstance(payload, str)
        or not isinstance(digest, str)
        or sha256(payload.encode()).hexdigest() != digest
    ):
        raise ValueError("ACS_CHECKPOINT_CORRUPT")
    return payload, digest


def _decode_stored(
    db: sqlite3.Connection,
    key: tuple[str, str],
    *,
    policy: str,
) -> DefenseCheckpoint:
    row = _stored_row(db, key[0], key[1])
    if row is None:
        raise ValueError("ACS_STALE_CHECKPOINT")
    return _decode_pair(row[0], account=key[0], currency=key[1], policy=policy)


def load_defense_checkpoint(
    db: sqlite3.Connection,
    *,
    account: str,
    currency: str,
    policy: str,
    expected_revision: int | None = None,
) -> DefenseCheckpoint | None:
    """Load a bound pair; reject corruption, scope drift, and stale revisions."""
    if expected_revision is not None and (
        type(expected_revision) is not int or expected_revision < 1
    ):
        raise ValueError("ACS_CHECKPOINT_REVISION")
    row = _stored_row(db, account, currency)
    if row is None:
        if expected_revision is not None:
            raise ValueError("ACS_STALE_CHECKPOINT")
        return None
    checkpoint = _decode_pair(
        row[0], account=account, currency=currency, policy=policy
    )
    if expected_revision is not None and checkpoint.revision != expected_revision:
        raise ValueError("ACS_STALE_CHECKPOINT")
    return checkpoint


def save_defense_checkpoint(
    db: sqlite3.Connection,
    *,
    memory: CapitalMemory,
    defense: DefenseState,
    policy: str,
    revision: int,
    previous: DefenseCheckpoint | None,
) -> None:
    """Atomically CAS the paired memory+defense row in one SQLite statement."""
    if previous is not None and not isinstance(previous, DefenseCheckpoint):
        raise ValueError("ACS_CHECKPOINT_INVALID")
    payload, digest = _encode_pair(
        memory, defense, policy=policy, revision=revision
    )
    key = memory.account, memory.currency
    db.execute(
        """CREATE TABLE IF NOT EXISTS acs_pair_v1(
        account TEXT NOT NULL, currency TEXT NOT NULL, payload TEXT NOT NULL,
        digest TEXT NOT NULL, PRIMARY KEY(account,currency))"""
    )
    if previous is None:
        written = db.execute(
            "INSERT OR IGNORE INTO acs_pair_v1 VALUES(?,?,?,?)",
            (*key, payload, digest),
        )
        if not written.rowcount:
            _decode_stored(db, key, policy=policy)
            raise ValueError("ACS_STALE_CHECKPOINT")
        return

    if previous.policy != policy:
        raise ValueError("ACS_CHECKPOINT_POLICY")
    if revision != previous.revision + 1:
        raise ValueError("ACS_CHECKPOINT_REVISION")
    prev_ids = previous.defense._seen_event_ids
    cur_ids = defense._seen_event_ids
    if (
        (memory.account, memory.currency)
        != (previous.memory.account, previous.memory.currency)
        or not memory.extends(previous.memory)
        or memory.at <= previous.memory.at
        or defense._last_event_id is None
        or len(cur_ids) <= len(prev_ids)
        or cur_ids[: len(prev_ids)] != prev_ids
    ):
        raise ValueError("ACS_CHECKPOINT_NOT_APPEND_ONLY")
    # Replay one observation from the stored defense. A valid-looking factor
    # alone cannot establish a transition out of HOLD.
    signature = defense._last_signature
    if signature is None or previous.defense.advance(
        drawdown=memory.drawdown, defense_at=signature[1], recover_below=signature[2],
        confirmations=signature[3], evidence_ok=signature[4],
        event_id=defense._last_event_id, at=memory.at,
    ) != defense:
        raise ValueError('ACS_CHECKPOINT_TRANSITION')
    old_payload, old_digest = _encode_pair(
        previous.memory,
        previous.defense,
        policy=previous.policy,
        revision=previous.revision,
    )
    written = db.execute(
        """UPDATE acs_pair_v1 SET payload=?,digest=?
        WHERE account=? AND currency=? AND digest=? AND payload=?""",
        (payload, digest, *key, old_digest, old_payload),
    )
    if not written.rowcount:
        _decode_stored(db, key, policy=policy)
        raise ValueError("ACS_STALE_CHECKPOINT")
