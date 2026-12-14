"""SQLite BEGIN IMMEDIATE CAS claims, risk reservations, and mutation ledger.

Wing: execution | Topic: claims | Updated: 2026-11-10 12:00
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
import uuid
from contextlib import closing, contextmanager
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from enum import StrEnum
from pathlib import Path
from typing import Any, Collection, Iterator

UTC = timezone.utc


class ClaimState(StrEnum):
    """States for atomic dispatch claim records."""

    CLAIMED = "CLAIMED"
    SEND_STARTED = "SEND_STARTED"
    ACCEPTED = "ACCEPTED"
    PARTIALLY_FILLED = "PARTIALLY_FILLED"
    FILLED = "FILLED"
    PROTECTION_VERIFIED = "PROTECTION_VERIFIED"
    RECONCILED = "RECONCILED"
    REJECTED = "REJECTED"
    CANCELLED = "CANCELLED"
    CLOSED = "CLOSED"
    UNKNOWN = "UNKNOWN"
    RELEASED = "RELEASED"


class MutationOperation(StrEnum):
    """Unified broker mutation types."""

    ENTRY = "ENTRY"
    CLOSE = "CLOSE"
    MODIFY = "MODIFY"
    CANCEL = "CANCEL"


class MutationState(StrEnum):
    """Durable state machine states for ENTRY/CLOSE/MODIFY/CANCEL mutations."""

    CREATED = "CREATED"
    PREFLIGHT_PASSED = "PREFLIGHT_PASSED"
    SEND_STARTED = "SEND_STARTED"
    ACK_ACCEPTED = "ACK_ACCEPTED"
    ACK_PARTIAL = "ACK_PARTIAL"
    REJECTED = "REJECTED"
    UNKNOWN = "UNKNOWN"
    READBACK_VERIFIED = "READBACK_VERIFIED"
    RECONCILED = "RECONCILED"
    FAILED_READBACK = "FAILED_READBACK"
    CANCELLED = "CANCELLED"


class ReservationStatus(StrEnum):
    """States for atomic pre-trade risk reservations."""

    RESERVED = "RESERVED"
    ACTIVE = "ACTIVE"
    RELEASED = "RELEASED"
    EXPIRED = "EXPIRED"


UNRESOLVED_CLAIM_STATES: frozenset[str] = frozenset({
    ClaimState.CLAIMED.value,
    ClaimState.SEND_STARTED.value,
    ClaimState.UNKNOWN.value,
})

IN_FLIGHT_MUTATION_STATES: frozenset[str] = frozenset({
    MutationState.CREATED.value,
    MutationState.PREFLIGHT_PASSED.value,
    MutationState.SEND_STARTED.value,
    MutationState.ACK_ACCEPTED.value,
    MutationState.ACK_PARTIAL.value,
    MutationState.UNKNOWN.value,
})


class ClaimConflictError(RuntimeError):
    """Raised when an atomic CAS transition on an execution claim fails."""


class MutationConflictError(RuntimeError):
    """Raised when an execution mutation violates concurrency or CAS invariants."""


class RiskReservationError(RuntimeError):
    """Raised when risk reservation cannot be acquired or violates risk limits."""


class ImmutableRiskAnchorError(ValueError):
    """Raised when code attempts to mutate an immutable original R anchor."""


from dataclasses import dataclass


@dataclass(frozen=True)
class ExecutionClaim:
    """Persistent dispatch claim keyed by UNIQUE(account_fingerprint, candidate_id).

    Updated: 2026-11-10 12:00
    """

    claim_id: str
    account_fingerprint: str
    candidate_id: str
    intent_id: str
    idempotency_key: str
    worker_id: str
    fence_digest: str
    state: ClaimState
    lease_expires_at_utc: datetime
    claimed_at_utc: datetime
    updated_at_utc: datetime
    broker_order_ticket: int | None = None
    broker_position_ticket: int | None = None
    last_reason: str | None = None
    payload: dict[str, Any] | None = None


@dataclass(frozen=True)
class ClaimOutcome:
    """Result of an atomic BEGIN IMMEDIATE claim attempt.

    Updated: 2026-11-10 12:00
    """

    acquired: bool
    claim: ExecutionClaim | None
    reason: str | None = None


@dataclass(frozen=True)
class ExecutionMutation:
    """Durable record of an ENTRY/CLOSE/MODIFY/CANCEL broker operation.

    Updated: 2026-11-10 12:00
    """

    mutation_id: str
    intent_id: str
    account_fingerprint: str
    operation_type: MutationOperation
    idempotency_key: str
    state: MutationState
    request_sha256: str
    request_json: str
    response_sha256: str | None
    response_json: str | None
    retcode: int | None
    broker_order_ticket: int | None
    broker_position_ticket: int | None
    expected_sl: Decimal | None
    expected_tp: Decimal | None
    expected_volume: Decimal | None
    attempt_seq: int
    last_reason: str | None
    created_at_utc: datetime
    updated_at_utc: datetime
    verified_at_utc: datetime | None = None


@dataclass(frozen=True)
class RiskReservation:
    """Durable pre-send risk/slot reservation row.

    Updated: 2026-11-10 12:00
    """

    reservation_id: str
    account_fingerprint: str
    candidate_id: str
    intent_id: str
    symbol: str
    side: str
    reserved_volume: Decimal
    reserved_risk_amount: Decimal
    reserved_margin: Decimal
    correlation_group: str | None
    status: ReservationStatus
    expires_at_utc: datetime
    created_at_utc: datetime
    updated_at_utc: datetime


@dataclass(frozen=True)
class LifecycleRecord:
    """Durable lifecycle state + immutable original R anchor per intent.

    Updated: 2026-11-10 12:00
    """

    intent_id: str
    account_fingerprint: str
    candidate_id: str
    symbol: str
    side: str
    original_entry: Decimal
    original_stop_loss: Decimal
    original_take_profit: Decimal
    original_risk_distance: Decimal
    current_stop_loss: Decimal
    current_take_profit: Decimal
    expected_volume: Decimal
    filled_volume: Decimal
    broker_order_ticket: int | None
    broker_position_ticket: int | None
    protection_verified: bool
    protection_verified_at_utc: datetime | None
    protection_repair_attempts: int
    lifecycle_state: str
    config_fingerprint: str | None
    contract_fingerprint: str | None
    mapping_fingerprint: str | None
    snapshot_fingerprint: str | None
    release_id: str | None
    last_reason: str | None
    created_at_utc: datetime
    updated_at_utc: datetime


from forex_ai.journal.execution_schema import _CLAIMS_SCHEMA_SQL


def _canonical_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)


def _sha256_json(value: Any) -> str:
    return hashlib.sha256(_canonical_json(value).encode("utf-8")).hexdigest()


def _utc_iso(dt: datetime) -> str:
    if dt.tzinfo is None:
        raise ValueError("timezone-aware datetime required")
    return dt.astimezone(UTC).isoformat(timespec="microseconds")


def _connect(db_path: Path) -> sqlite3.Connection:
    path = Path(db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(path, timeout=15.0, isolation_level=None)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA busy_timeout=10000")
    con.execute("PRAGMA foreign_keys=ON")
    return con


@contextmanager
def _immediate_tx(db_path: Path) -> Iterator[sqlite3.Connection]:
    with closing(_connect(db_path)) as con:
        con.execute("BEGIN IMMEDIATE")
        try:
            yield con
            con.execute("COMMIT")
        except BaseException:
            try:
                con.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise


def ensure_claims_schema(db_path: Path) -> None:
    """Create P7 claims, mutations, reservations, and lifecycle tables if missing.

    Updated: 2026-11-10 12:00
    """
    with closing(_connect(db_path)) as con:
        try:
            con.execute("PRAGMA journal_mode=WAL")
            con.execute("PRAGMA synchronous=NORMAL")
        except sqlite3.OperationalError:
            pass
        con.executescript(_CLAIMS_SCHEMA_SQL)


def _table_exists(con: sqlite3.Connection, table_name: str) -> bool:
    row = con.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
        (table_name,),
    ).fetchone()
    return row is not None


def _row_to_claim(row: sqlite3.Row) -> ExecutionClaim:
    payload_raw = row["payload_json"]
    payload = json.loads(payload_raw) if payload_raw else {}
    return ExecutionClaim(
        claim_id=str(row["claim_id"]),
        account_fingerprint=str(row["account_fingerprint"]),
        candidate_id=str(row["candidate_id"]),
        intent_id=str(row["intent_id"]),
        idempotency_key=str(row["idempotency_key"]),
        worker_id=str(row["worker_id"]),
        fence_digest=str(row["fence_digest"]),
        state=ClaimState(str(row["state"])),
        lease_expires_at_utc=datetime.fromisoformat(str(row["lease_expires_at_utc"])),
        claimed_at_utc=datetime.fromisoformat(str(row["claimed_at_utc"])),
        updated_at_utc=datetime.fromisoformat(str(row["updated_at_utc"])),
        broker_order_ticket=int(row["broker_order_ticket"]) if row["broker_order_ticket"] is not None else None,
        broker_position_ticket=int(row["broker_position_ticket"]) if row["broker_position_ticket"] is not None else None,
        last_reason=row["last_reason"],
        payload=payload if isinstance(payload, dict) else {},
    )


def _row_to_mutation(row: sqlite3.Row) -> ExecutionMutation:
    return ExecutionMutation(
        mutation_id=str(row["mutation_id"]),
        intent_id=str(row["intent_id"]),
        account_fingerprint=str(row["account_fingerprint"]),
        operation_type=MutationOperation(str(row["operation_type"])),
        idempotency_key=str(row["idempotency_key"]),
        state=MutationState(str(row["state"])),
        request_sha256=str(row["request_sha256"]),
        request_json=str(row["request_json"]),
        response_sha256=row["response_sha256"],
        response_json=row["response_json"],
        retcode=int(row["retcode"]) if row["retcode"] is not None else None,
        broker_order_ticket=int(row["broker_order_ticket"]) if row["broker_order_ticket"] is not None else None,
        broker_position_ticket=int(row["broker_position_ticket"]) if row["broker_position_ticket"] is not None else None,
        expected_sl=Decimal(str(row["expected_sl"])) if row["expected_sl"] is not None else None,
        expected_tp=Decimal(str(row["expected_tp"])) if row["expected_tp"] is not None else None,
        expected_volume=Decimal(str(row["expected_volume"])) if row["expected_volume"] is not None else None,
        attempt_seq=int(row["attempt_seq"]),
        last_reason=row["last_reason"],
        created_at_utc=datetime.fromisoformat(str(row["created_at_utc"])),
        updated_at_utc=datetime.fromisoformat(str(row["updated_at_utc"])),
        verified_at_utc=datetime.fromisoformat(str(row["verified_at_utc"])) if row["verified_at_utc"] else None,
    )


def _row_to_reservation(row: sqlite3.Row) -> RiskReservation:
    return RiskReservation(
        reservation_id=str(row["reservation_id"]),
        account_fingerprint=str(row["account_fingerprint"]),
        candidate_id=str(row["candidate_id"]),
        intent_id=str(row["intent_id"]),
        symbol=str(row["symbol"]),
        side=str(row["side"]),
        reserved_volume=Decimal(str(row["reserved_volume"])),
        reserved_risk_amount=Decimal(str(row["reserved_risk_amount"])),
        reserved_margin=Decimal(str(row["reserved_margin"])),
        correlation_group=row["correlation_group"],
        status=ReservationStatus(str(row["status"])),
        expires_at_utc=datetime.fromisoformat(str(row["expires_at_utc"])),
        created_at_utc=datetime.fromisoformat(str(row["created_at_utc"])),
        updated_at_utc=datetime.fromisoformat(str(row["updated_at_utc"])),
    )


def _row_to_lifecycle(row: sqlite3.Row) -> LifecycleRecord:
    return LifecycleRecord(
        intent_id=str(row["intent_id"]),
        account_fingerprint=str(row["account_fingerprint"]),
        candidate_id=str(row["candidate_id"]),
        symbol=str(row["symbol"]),
        side=str(row["side"]),
        original_entry=Decimal(str(row["original_entry"])),
        original_stop_loss=Decimal(str(row["original_stop_loss"])),
        original_take_profit=Decimal(str(row["original_take_profit"])),
        original_risk_distance=Decimal(str(row["original_risk_distance"])),
        current_stop_loss=Decimal(str(row["current_stop_loss"])),
        current_take_profit=Decimal(str(row["current_take_profit"])),
        expected_volume=Decimal(str(row["expected_volume"])),
        filled_volume=Decimal(str(row["filled_volume"])),
        broker_order_ticket=int(row["broker_order_ticket"]) if row["broker_order_ticket"] is not None else None,
        broker_position_ticket=int(row["broker_position_ticket"]) if row["broker_position_ticket"] is not None else None,
        protection_verified=bool(int(row["protection_verified"])),
        protection_verified_at_utc=(
            datetime.fromisoformat(str(row["protection_verified_at_utc"]))
            if row["protection_verified_at_utc"]
            else None
        ),
        protection_repair_attempts=int(row["protection_repair_attempts"]),
        lifecycle_state=str(row["lifecycle_state"]),
        config_fingerprint=row["config_fingerprint"],
        contract_fingerprint=row["contract_fingerprint"],
        mapping_fingerprint=row["mapping_fingerprint"],
        snapshot_fingerprint=row["snapshot_fingerprint"],
        release_id=row["release_id"],
        last_reason=row["last_reason"],
        created_at_utc=datetime.fromisoformat(str(row["created_at_utc"])),
        updated_at_utc=datetime.fromisoformat(str(row["updated_at_utc"])),
    )


def claim_dispatch(
    db_path: Path,
    *,
    account_fingerprint: str,
    candidate_id: str,
    intent_id: str,
    idempotency_key: str,
    worker_id: str,
    fence_digest: str,
    now_utc: datetime,
    lease_seconds: int = 60,
    claim_id: str | None = None,
    payload: dict[str, Any] | None = None,
    block_on_unresolved: bool = True,
    allow_reclaim_released: bool = True,
) -> ClaimOutcome:
    """Atomically acquire a dispatch claim via SQLite BEGIN IMMEDIATE + UNIQUE(account_fingerprint, candidate_id).

    Updated: 2026-11-10 12:00
    """
    if not account_fingerprint or not candidate_id or not intent_id or not idempotency_key or not worker_id:
        raise ValueError("CLAIM_IDENTITY_REQUIRED")
    if lease_seconds <= 0:
        raise ValueError("LEASE_SECONDS_MUST_BE_POSITIVE")
    ensure_claims_schema(db_path)
    now_iso = _utc_iso(now_utc)
    lease_iso = _utc_iso(now_utc + timedelta(seconds=lease_seconds))
    cid = claim_id or f"claim-{uuid.uuid4().hex}"
    encoded_payload = _canonical_json(payload or {})

    with _immediate_tx(db_path) as con:
        if block_on_unresolved:
            unresolved_claim = con.execute(
                "SELECT intent_id FROM execution_claims_v1 "
                "WHERE account_fingerprint=? AND state IN ('SEND_STARTED', 'UNKNOWN') AND intent_id<>? LIMIT 1",
                (account_fingerprint, intent_id),
            ).fetchone()
            if unresolved_claim is not None:
                return ClaimOutcome(acquired=False, claim=None, reason="UNRESOLVED_UNKNOWN_CLAIM")
            if _table_exists(con, "order_intents_v1"):
                unresolved_intent = con.execute(
                    "SELECT i.intent_id FROM order_intents_v1 i "
                    "LEFT JOIN execution_claims_v1 c ON c.intent_id=i.intent_id "
                    "WHERE i.state IN ('SEND_STARTED', 'UNKNOWN') AND i.intent_id<>? "
                    "AND (c.account_fingerprint IS NULL OR c.account_fingerprint=?) LIMIT 1",
                    (intent_id, account_fingerprint),
                ).fetchone()
                if unresolved_intent is not None:
                    return ClaimOutcome(acquired=False, claim=None, reason="UNRESOLVED_UNKNOWN_INTENT")

        existing_row = con.execute(
            "SELECT * FROM execution_claims_v1 WHERE account_fingerprint=? AND candidate_id=?",
            (account_fingerprint, candidate_id),
        ).fetchone()
        if existing_row is not None:
            existing = _row_to_claim(existing_row)
            if allow_reclaim_released and existing.state is ClaimState.RELEASED:
                cur = con.execute(
                    "UPDATE execution_claims_v1 "
                    "SET intent_id=?, idempotency_key=?, worker_id=?, fence_digest=?, state='CLAIMED', "
                    "lease_expires_at_utc=?, updated_at_utc=?, last_reason='RECLAIMED_AFTER_RELEASE', payload_json=? "
                    "WHERE claim_id=? AND state='RELEASED'",
                    (intent_id, idempotency_key, worker_id, fence_digest, lease_iso, now_iso, encoded_payload, existing.claim_id),
                )
                if cur.rowcount == 1:
                    row = con.execute("SELECT * FROM execution_claims_v1 WHERE claim_id=?", (existing.claim_id,)).fetchone()
                    assert row is not None
                    return ClaimOutcome(acquired=True, claim=_row_to_claim(row), reason=None)
            return ClaimOutcome(acquired=False, claim=existing, reason="CLAIM_ALREADY_EXISTS")

        try:
            con.execute(
                """INSERT INTO execution_claims_v1(
                    claim_id, account_fingerprint, candidate_id, intent_id, idempotency_key,
                    worker_id, fence_digest, state, lease_expires_at_utc, claimed_at_utc,
                    updated_at_utc, last_reason, payload_json
                ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    cid, account_fingerprint, candidate_id, intent_id, idempotency_key,
                    worker_id, fence_digest, ClaimState.CLAIMED.value, lease_iso, now_iso,
                    now_iso, "CLAIMED", encoded_payload,
                ),
            )
        except sqlite3.IntegrityError:
            conflict = con.execute(
                "SELECT * FROM execution_claims_v1 WHERE account_fingerprint=? AND candidate_id=?",
                (account_fingerprint, candidate_id),
            ).fetchone()
            return ClaimOutcome(
                acquired=False,
                claim=_row_to_claim(conflict) if conflict is not None else None,
                reason="CLAIM_ALREADY_EXISTS",
            )

        inserted = con.execute("SELECT * FROM execution_claims_v1 WHERE claim_id=?", (cid,)).fetchone()
        assert inserted is not None
        return ClaimOutcome(acquired=True, claim=_row_to_claim(inserted), reason=None)


def cas_transition_claim(
    db_path: Path,
    claim_id: str,
    *,
    expected_states: Collection[ClaimState | str],
    target_state: ClaimState | str,
    now_utc: datetime,
    reason: str | None = None,
    broker_order_ticket: int | None = None,
    broker_position_ticket: int | None = None,
    fence_digest: str | None = None,
) -> ExecutionClaim:
    """Atomically transition a dispatch claim only if current state matches expected_states.

    Updated: 2026-11-10 12:00
    """
    expected = tuple(ClaimState(s).value for s in expected_states)
    if not expected:
        raise ValueError("expected_states must not be empty")
    target = ClaimState(target_state).value
    now_iso = _utc_iso(now_utc)
    placeholders = ",".join("?" for _ in expected)

    with _immediate_tx(db_path) as con:
        cur = con.execute(
            f"""UPDATE execution_claims_v1
                SET state=?,
                    updated_at_utc=?,
                    last_reason=COALESCE(?, last_reason),
                    broker_order_ticket=COALESCE(?, broker_order_ticket),
                    broker_position_ticket=COALESCE(?, broker_position_ticket),
                    fence_digest=COALESCE(?, fence_digest)
                WHERE claim_id=? AND state IN ({placeholders})""",
            (
                target,
                now_iso,
                reason,
                broker_order_ticket,
                broker_position_ticket,
                fence_digest,
                claim_id,
                *expected,
            ),
        )
        if cur.rowcount != 1:
            row = con.execute("SELECT state FROM execution_claims_v1 WHERE claim_id=?", (claim_id,)).fetchone()
            actual = row["state"] if row is not None else "MISSING"
            raise ClaimConflictError(f"CLAIM_CAS_FAILED:{claim_id}:actual={actual}:expected={expected}->target={target}")
        updated = con.execute("SELECT * FROM execution_claims_v1 WHERE claim_id=?", (claim_id,)).fetchone()
        assert updated is not None
        return _row_to_claim(updated)


def recover_expired_unsent_claim(db_path: Path, claim_id: str, *, now_utc: datetime, controller_locked: bool = False) -> bool:
    """Release only expired claims with durable never-sent proof, 2026-11-11 10:00.

    Serialize with the controller send boundary; lease expiry alone is not proof.
    Missing intent/history fails closed, including legacy CLAIMED-after-send rows.
    """
    from forex_ai.execution.locking import dispatch_lock_path, file_lock
    from contextlib import nullcontext
    guard = nullcontext() if controller_locked else file_lock(dispatch_lock_path(Path(db_path), "controller"), exclusive=True, timeout_seconds=5.0)
    with guard:
        with _immediate_tx(db_path) as con:
            row = con.execute("SELECT * FROM execution_claims_v1 WHERE claim_id=?", (claim_id,)).fetchone()
            if row is None or row['state'] != 'CLAIMED':
                return False
            if datetime.fromisoformat(row['lease_expires_at_utc']) > now_utc:
                return False
            if not _table_exists(con, 'order_intents_v1') or not _table_exists(con, 'execution_transitions_v1'):
                return False
            intent = con.execute("SELECT state FROM order_intents_v1 WHERE intent_id=?", (row['intent_id'],)).fetchone()
            if intent is None or intent['state'] not in ('INTENT_CREATED', 'RISK_APPROVED', 'PREFLIGHT_PASSED'):
                return False
            sent = con.execute("SELECT 1 FROM execution_transitions_v1 WHERE intent_id=? AND to_state NOT IN ('INTENT_CREATED','RISK_APPROVED','PREFLIGHT_PASSED') LIMIT 1", (row['intent_id'],)).fetchone()
            mutation = con.execute("SELECT 1 FROM execution_mutations_v1 WHERE intent_id=? AND operation_type='ENTRY' AND state NOT IN ('CREATED','PREFLIGHT_PASSED') LIMIT 1", (row['intent_id'],)).fetchone()
            if sent is not None or mutation is not None:
                return False
            con.execute("UPDATE execution_claims_v1 SET state='RELEASED',updated_at_utc=?,last_reason='RECOVERED_EXPIRED_UNSENT' WHERE claim_id=? AND state='CLAIMED'", (_utc_iso(now_utc), claim_id))
            return True


def release_unsent_claim(
    db_path: Path,
    claim_id: str,
    *,
    now_utc: datetime,
    reason: str = "FENCE_BLOCKED_BEFORE_SEND",
) -> ExecutionClaim:
    """Release a claim ONLY if it is still in CLAIMED state (never reached SEND_STARTED).

    Updated: 2026-11-10 12:00
    """
    return cas_transition_claim(
        db_path,
        claim_id,
        expected_states=(ClaimState.CLAIMED,),
        target_state=ClaimState.RELEASED,
        now_utc=now_utc,
        reason=reason,
    )


def load_claim(db_path: Path, claim_id: str) -> ExecutionClaim | None:
    """Load an ExecutionClaim by claim_id."""
    if not Path(db_path).exists():
        return None
    ensure_claims_schema(db_path)
    with closing(_connect(db_path)) as con:
        row = con.execute("SELECT * FROM execution_claims_v1 WHERE claim_id=?", (claim_id,)).fetchone()
    return _row_to_claim(row) if row is not None else None


def load_claim_by_candidate(db_path: Path, account_fingerprint: str, candidate_id: str) -> ExecutionClaim | None:
    """Load an ExecutionClaim by (account_fingerprint, candidate_id)."""
    if not Path(db_path).exists():
        return None
    ensure_claims_schema(db_path)
    with closing(_connect(db_path)) as con:
        row = con.execute(
            "SELECT * FROM execution_claims_v1 WHERE account_fingerprint=? AND candidate_id=?",
            (account_fingerprint, candidate_id),
        ).fetchone()
    return _row_to_claim(row) if row is not None else None


def load_claim_by_intent(db_path: Path, intent_id: str) -> ExecutionClaim | None:
    """Load an ExecutionClaim by intent_id."""
    if not Path(db_path).exists():
        return None
    ensure_claims_schema(db_path)
    with closing(_connect(db_path)) as con:
        row = con.execute("SELECT * FROM execution_claims_v1 WHERE intent_id=?", (intent_id,)).fetchone()
    return _row_to_claim(row) if row is not None else None


def list_unresolved_claims(
    db_path: Path,
    *,
    account_fingerprint: str | None = None,
    include_claimed: bool = True,
) -> tuple[ExecutionClaim, ...]:
    """Return unresolved claims (SEND_STARTED, UNKNOWN, and optionally CLAIMED)."""
    if not Path(db_path).exists():
        return ()
    ensure_claims_schema(db_path)
    states = ("CLAIMED", "SEND_STARTED", "UNKNOWN") if include_claimed else ("SEND_STARTED", "UNKNOWN")
    placeholders = ",".join("?" for _ in states)
    with closing(_connect(db_path)) as con:
        if account_fingerprint:
            rows = con.execute(
                f"SELECT * FROM execution_claims_v1 WHERE account_fingerprint=? AND state IN ({placeholders}) ORDER BY claimed_at_utc",
                (account_fingerprint, *states),
            ).fetchall()
        else:
            rows = con.execute(
                f"SELECT * FROM execution_claims_v1 WHERE state IN ({placeholders}) ORDER BY claimed_at_utc",
                states,
            ).fetchall()
    return tuple(_row_to_claim(row) for row in rows)


def reserve_risk(
    db_path: Path,
    *,
    reservation_id: str | None = None,
    account_fingerprint: str,
    candidate_id: str,
    intent_id: str,
    symbol: str,
    side: str,
    reserved_volume: Decimal,
    reserved_risk_amount: Decimal,
    reserved_margin: Decimal,
    expires_at_utc: datetime,
    now_utc: datetime,
    correlation_group: str | None = None,
    max_active_orders: int | None = None,
    max_total_risk: Decimal | None = None,
    max_correlated_risk: Decimal | None = None,
) -> RiskReservation:
    """Atomically reserve risk budget and active-order slot under BEGIN IMMEDIATE.

    Updated: 2026-11-10 12:00
    """
    if side not in {"BUY", "SELL"}:
        raise RiskReservationError("INVALID_SIDE")
    if not all(v.is_finite() for v in (reserved_volume, reserved_risk_amount, reserved_margin)):
        raise RiskReservationError("NON_FINITE_RESERVATION")
    if reserved_volume <= 0 or reserved_risk_amount < 0 or reserved_margin < 0:
        raise RiskReservationError("INVALID_RESERVATION_AMOUNTS")
    if expires_at_utc.astimezone(UTC) <= now_utc.astimezone(UTC):
        raise RiskReservationError("RESERVATION_EXPIRED")

    ensure_claims_schema(db_path)
    now_iso = _utc_iso(now_utc)
    exp_iso = _utc_iso(expires_at_utc)
    rid = reservation_id or f"rsv-{uuid.uuid4().hex}"

    with _immediate_tx(db_path) as con:
        # Expire stale RESERVED rows before evaluating capacity
        con.execute(
            "UPDATE execution_risk_reservations_v1 SET status='EXPIRED', updated_at_utc=? "
            "WHERE account_fingerprint=? AND status='RESERVED' AND julianday(expires_at_utc)<=julianday(?)",
            (now_iso, account_fingerprint, now_iso),
        )
        existing = con.execute(
            "SELECT * FROM execution_risk_reservations_v1 WHERE account_fingerprint=? AND candidate_id=?",
            (account_fingerprint, candidate_id),
        ).fetchone()
        if existing is not None:
            res = _row_to_reservation(existing)
            if res.intent_id == intent_id and res.status in {ReservationStatus.RESERVED, ReservationStatus.ACTIVE}:
                return res
            if res.status in {ReservationStatus.RELEASED, ReservationStatus.EXPIRED}:
                pass  # allow clean replacement only after evaluating capacity below
            else:
                raise RiskReservationError("DUPLICATE_RISK_RESERVATION")

        active_rows = con.execute(
            "SELECT * FROM execution_risk_reservations_v1 "
            "WHERE account_fingerprint=? AND status IN ('RESERVED', 'ACTIVE') AND intent_id<>?",
            (account_fingerprint, intent_id),
        ).fetchall()
        active_reservations = tuple(_row_to_reservation(row) for row in active_rows)

        if max_active_orders is not None and len(active_reservations) >= max_active_orders:
            raise RiskReservationError("MAX_ACTIVE_ORDERS_RESERVED")
        if max_total_risk is not None:
            total = sum((r.reserved_risk_amount for r in active_reservations), Decimal("0"))
            if total + reserved_risk_amount > max_total_risk:
                raise RiskReservationError("TOTAL_RESERVED_RISK_EXCEEDED")
        if max_correlated_risk is not None and correlation_group is not None:
            corr_total = sum(
                (r.reserved_risk_amount for r in active_reservations if r.correlation_group == correlation_group),
                Decimal("0"),
            )
            if corr_total + reserved_risk_amount > max_correlated_risk:
                raise RiskReservationError("CORRELATED_RESERVED_RISK_EXCEEDED")

        if existing is not None:
            con.execute(
                """UPDATE execution_risk_reservations_v1
                   SET reservation_id=?, intent_id=?, symbol=?, side=?, reserved_volume=?,
                       reserved_risk_amount=?, reserved_margin=?, correlation_group=?,
                       status='RESERVED', expires_at_utc=?, updated_at_utc=?
                   WHERE account_fingerprint=? AND candidate_id=?""",
                (
                    rid, intent_id, symbol, side, str(reserved_volume),
                    str(reserved_risk_amount), str(reserved_margin), correlation_group,
                    exp_iso, now_iso, account_fingerprint, candidate_id,
                ),
            )
        else:
            con.execute(
                """INSERT INTO execution_risk_reservations_v1(
                    reservation_id, account_fingerprint, candidate_id, intent_id, symbol, side,
                    reserved_volume, reserved_risk_amount, reserved_margin, correlation_group,
                    status, expires_at_utc, created_at_utc, updated_at_utc
                ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    rid, account_fingerprint, candidate_id, intent_id, symbol, side,
                    str(reserved_volume), str(reserved_risk_amount), str(reserved_margin),
                    correlation_group, ReservationStatus.RESERVED.value, exp_iso, now_iso, now_iso,
                ),
            )
        saved = con.execute("SELECT * FROM execution_risk_reservations_v1 WHERE intent_id=?", (intent_id,)).fetchone()
        assert saved is not None
        return _row_to_reservation(saved)


def activate_risk_reservation(db_path: Path, intent_id: str, *, now_utc: datetime) -> RiskReservation | None:
    """Transition a RESERVED risk reservation to ACTIVE once position is opened."""
    if not Path(db_path).exists():
        return None
    ensure_claims_schema(db_path)
    now_iso = _utc_iso(now_utc)
    with _immediate_tx(db_path) as con:
        con.execute(
            "UPDATE execution_risk_reservations_v1 SET status='ACTIVE', updated_at_utc=? "
            "WHERE intent_id=? AND status='RESERVED'",
            (now_iso, intent_id),
        )
        row = con.execute("SELECT * FROM execution_risk_reservations_v1 WHERE intent_id=?", (intent_id,)).fetchone()
    return _row_to_reservation(row) if row is not None else None


def release_risk_reservation(
    db_path: Path,
    intent_id: str,
    *,
    now_utc: datetime,
    status: ReservationStatus = ReservationStatus.RELEASED,
) -> RiskReservation | None:
    """Release an existing risk reservation on terminal rejection, cancel, or close."""
    if status not in {ReservationStatus.RELEASED, ReservationStatus.EXPIRED}:
        raise ValueError("release status must be RELEASED or EXPIRED")
    if not Path(db_path).exists():
        return None
    ensure_claims_schema(db_path)
    now_iso = _utc_iso(now_utc)
    with _immediate_tx(db_path) as con:
        con.execute(
            "UPDATE execution_risk_reservations_v1 SET status=?, updated_at_utc=? "
            "WHERE intent_id=? AND status IN ('RESERVED', 'ACTIVE')",
            (status.value, now_iso, intent_id),
        )
        row = con.execute("SELECT * FROM execution_risk_reservations_v1 WHERE intent_id=?", (intent_id,)).fetchone()
    # Synchronize terminal release to risk_reservations_v1 to prevent orphan reservations
    from forex_ai.risk.reservations import RiskReservationStore
    with closing(_connect(db_path)) as c_read:
        if _table_exists(c_read, "order_intents_v1") and _table_exists(c_read, "risk_reservations_v1"):
            intent_row = c_read.execute(
                "SELECT candidate_id FROM order_intents_v1 WHERE intent_id=?", (intent_id,)
            ).fetchone()
            cand_id = intent_row["candidate_id"] if intent_row else None
            if not cand_id and row is not None:
                cand_id = row["candidate_id"]
            acct_fp = row["account_fingerprint"] if row is not None else None
            if not acct_fp and _table_exists(c_read, "execution_claims_v1"):
                claim_row = c_read.execute(
                    "SELECT account_fingerprint FROM execution_claims_v1 WHERE intent_id=? LIMIT 1",
                    (intent_id,),
                ).fetchone()
                if claim_row is not None:
                    acct_fp = claim_row["account_fingerprint"]
            if cand_id:
                if acct_fp:
                    res_rows = c_read.execute(
                        "SELECT reservation_id, account_fingerprint FROM risk_reservations_v1 "
                        "WHERE account_fingerprint=? AND candidate_id=? AND state IN ('PENDING', 'INFLIGHT', 'OPEN')",
                        (acct_fp, cand_id),
                    ).fetchall()
                else:
                    candidate_rows = c_read.execute(
                        "SELECT reservation_id, account_fingerprint FROM risk_reservations_v1 "
                        "WHERE candidate_id=? AND state IN ('PENDING', 'INFLIGHT', 'OPEN')",
                        (cand_id,),
                    ).fetchall()
                    distinct_accts = {str(r["account_fingerprint"]) for r in candidate_rows}
                    res_rows = candidate_rows if len(distinct_accts) == 1 else []
                if res_rows:
                    store = RiskReservationStore(db_path)
                    for r_row in res_rows:
                        store.release(
                            str(r_row["reservation_id"]),
                            account_fingerprint=str(r_row["account_fingerprint"]),
                            now_utc=now_utc,
                            reason="INTENT_CLOSED",
                        )
    return _row_to_reservation(row) if row is not None else None


def load_risk_reservation(db_path: Path, intent_id: str) -> RiskReservation | None:
    """Load RiskReservation by intent_id."""
    if not Path(db_path).exists():
        return None
    ensure_claims_schema(db_path)
    with closing(_connect(db_path)) as con:
        row = con.execute("SELECT * FROM execution_risk_reservations_v1 WHERE intent_id=?", (intent_id,)).fetchone()
    return _row_to_reservation(row) if row is not None else None


def create_mutation(
    db_path: Path,
    *,
    mutation_id: str | None = None,
    intent_id: str,
    account_fingerprint: str,
    operation_type: MutationOperation | str,
    idempotency_key: str,
    request_payload: dict[str, Any],
    expected_sl: Decimal | None = None,
    expected_tp: Decimal | None = None,
    expected_volume: Decimal | None = None,
    broker_order_ticket: int | None = None,
    broker_position_ticket: int | None = None,
    now_utc: datetime,
) -> ExecutionMutation:
    """Create a durable mutation record under BEGIN IMMEDIATE, blocking concurrent in-flight operations.

    Updated: 2026-11-10 12:00
    """
    op = MutationOperation(operation_type)
    if not intent_id or not account_fingerprint or not idempotency_key:
        raise ValueError("MUTATION_IDENTITY_REQUIRED")
    ensure_claims_schema(db_path)
    mid = mutation_id or f"mut-{uuid.uuid4().hex}"
    now_iso = _utc_iso(now_utc)
    req_json = _canonical_json(request_payload)
    req_sha = hashlib.sha256(req_json.encode("utf-8")).hexdigest()

    with _immediate_tx(db_path) as con:
        existing_key = con.execute(
            "SELECT * FROM execution_mutations_v1 WHERE idempotency_key=?",
            (idempotency_key,),
        ).fetchone()
        if existing_key is not None:
            existing = _row_to_mutation(existing_key)
            if (
                existing.intent_id != intent_id or existing.operation_type != op
                or existing.account_fingerprint != account_fingerprint
                or existing.request_sha256 != req_sha
                or (broker_order_ticket is not None and existing.broker_order_ticket != broker_order_ticket)
                or (broker_position_ticket is not None and existing.broker_position_ticket != broker_position_ticket)
                or existing.expected_sl != expected_sl
                or existing.expected_tp != expected_tp
                or existing.expected_volume != expected_volume
            ):
                raise MutationConflictError("IDEMPOTENCY_KEY_MISMATCH")
            return existing

        inflight = con.execute(
            "SELECT mutation_id, state FROM execution_mutations_v1 "
            "WHERE intent_id=? AND operation_type=? "
            "AND state IN ('CREATED','PREFLIGHT_PASSED','SEND_STARTED','ACK_ACCEPTED','ACK_PARTIAL','UNKNOWN')",
            (intent_id, op.value),
        ).fetchone()
        if inflight is not None:
            raise MutationConflictError(
                f"IN_FLIGHT_MUTATION_EXISTS:{intent_id}:{op.value}:{inflight['state']}"
            )

        seq_row = con.execute(
            "SELECT COALESCE(MAX(attempt_seq), 0) AS max_seq FROM execution_mutations_v1 WHERE intent_id=? AND operation_type=?",
            (intent_id, op.value),
        ).fetchone()
        attempt_seq = int(seq_row["max_seq"]) + 1 if seq_row is not None else 1

        try:
            con.execute(
                """INSERT INTO execution_mutations_v1(
                    mutation_id, intent_id, account_fingerprint, operation_type, idempotency_key,
                    state, request_sha256, request_json, broker_order_ticket, broker_position_ticket,
                    expected_sl, expected_tp, expected_volume, attempt_seq, last_reason,
                    created_at_utc, updated_at_utc
                ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    mid, intent_id, account_fingerprint, op.value, idempotency_key,
                    MutationState.CREATED.value, req_sha, req_json, broker_order_ticket, broker_position_ticket,
                    str(expected_sl) if expected_sl is not None else None,
                    str(expected_tp) if expected_tp is not None else None,
                    str(expected_volume) if expected_volume is not None else None,
                    attempt_seq, "CREATED", now_iso, now_iso,
                ),
            )
        except sqlite3.IntegrityError as exc:
            raise MutationConflictError(f"IN_FLIGHT_MUTATION_EXISTS:{intent_id}:{op.value}") from exc

        row = con.execute("SELECT * FROM execution_mutations_v1 WHERE mutation_id=?", (mid,)).fetchone()
        assert row is not None
        return _row_to_mutation(row)


def cas_transition_mutation(
    db_path: Path,
    mutation_id: str,
    *,
    expected_states: Collection[MutationState | str],
    target_state: MutationState | str,
    now_utc: datetime,
    reason: str | None = None,
    response_payload: dict[str, Any] | None = None,
    retcode: int | None = None,
    broker_order_ticket: int | None = None,
    broker_position_ticket: int | None = None,
    verified_at_utc: datetime | None = None,
) -> ExecutionMutation:
    """Atomically advance an ExecutionMutation state via BEGIN IMMEDIATE CAS.

    Updated: 2026-11-10 12:00
    """
    expected = tuple(MutationState(s).value for s in expected_states)
    if not expected:
        raise ValueError("expected_states must not be empty")
    target = MutationState(target_state).value
    now_iso = _utc_iso(now_utc)
    resp_json = _canonical_json(response_payload) if response_payload is not None else None
    resp_sha = hashlib.sha256(resp_json.encode("utf-8")).hexdigest() if resp_json is not None else None
    verified_iso = _utc_iso(verified_at_utc) if verified_at_utc is not None else None
    if retcode is None and response_payload is not None and response_payload.get("retcode") is not None:
        try:
            retcode = int(response_payload["retcode"])
        except (TypeError, ValueError):
            retcode = None
    placeholders = ",".join("?" for _ in expected)

    with _immediate_tx(db_path) as con:
        cur = con.execute(
            f"""UPDATE execution_mutations_v1
                SET state=?,
                    updated_at_utc=?,
                    last_reason=COALESCE(?, last_reason),
                    response_sha256=COALESCE(?, response_sha256),
                    response_json=COALESCE(?, response_json),
                    retcode=COALESCE(?, retcode),
                    broker_order_ticket=COALESCE(?, broker_order_ticket),
                    broker_position_ticket=COALESCE(?, broker_position_ticket),
                    verified_at_utc=COALESCE(?, verified_at_utc)
                WHERE mutation_id=? AND state IN ({placeholders})""",
            (
                target,
                now_iso,
                reason,
                resp_sha,
                resp_json,
                retcode,
                broker_order_ticket,
                broker_position_ticket,
                verified_iso,
                mutation_id,
                *expected,
            ),
        )
        if cur.rowcount != 1:
            row = con.execute("SELECT state FROM execution_mutations_v1 WHERE mutation_id=?", (mutation_id,)).fetchone()
            actual = row["state"] if row is not None else "MISSING"
            raise MutationConflictError(
                f"MUTATION_CAS_FAILED:{mutation_id}:actual={actual}:expected={expected}->target={target}"
            )
        updated = con.execute("SELECT * FROM execution_mutations_v1 WHERE mutation_id=?", (mutation_id,)).fetchone()
        assert updated is not None
        return _row_to_mutation(updated)


def load_mutation(db_path: Path, mutation_id: str) -> ExecutionMutation | None:
    """Load an ExecutionMutation by mutation_id."""
    if not Path(db_path).exists():
        return None
    ensure_claims_schema(db_path)
    with closing(_connect(db_path)) as con:
        row = con.execute("SELECT * FROM execution_mutations_v1 WHERE mutation_id=?", (mutation_id,)).fetchone()
    return _row_to_mutation(row) if row is not None else None


def list_mutations_for_intent(db_path: Path, intent_id: str) -> tuple[ExecutionMutation, ...]:
    """List all mutations recorded for an intent_id in chronological order."""
    if not Path(db_path).exists():
        return ()
    ensure_claims_schema(db_path)
    with closing(_connect(db_path)) as con:
        rows = con.execute(
            "SELECT * FROM execution_mutations_v1 WHERE intent_id=? ORDER BY created_at_utc, attempt_seq",
            (intent_id,),
        ).fetchall()
    return tuple(_row_to_mutation(row) for row in rows)


def list_unresolved_mutations(
    db_path: Path,
    *,
    account_fingerprint: str | None = None,
    intent_id: str | None = None,
    include_acknowledged_close: bool = False,
) -> tuple[ExecutionMutation, ...]:
    """List mutations stuck in SEND_STARTED or UNKNOWN (or unverified ACK states)."""
    if not Path(db_path).exists():
        return ()
    ensure_claims_schema(db_path)
    states = "state IN ('SEND_STARTED', 'UNKNOWN')"
    if include_acknowledged_close:
        states += " OR (operation_type='CLOSE' AND state IN ('ACK_ACCEPTED','ACK_PARTIAL'))"
    query = f"SELECT * FROM execution_mutations_v1 WHERE ({states})"
    params: list[Any] = []
    if account_fingerprint:
        query += " AND account_fingerprint=?"
        params.append(account_fingerprint)
    if intent_id:
        query += " AND intent_id=?"
        params.append(intent_id)
    query += " ORDER BY created_at_utc, attempt_seq"
    with closing(_connect(db_path)) as con:
        rows = con.execute(query, tuple(params)).fetchall()
    return tuple(_row_to_mutation(row) for row in rows)


def upsert_lifecycle_anchor(
    db_path: Path,
    *,
    intent_id: str,
    account_fingerprint: str,
    candidate_id: str,
    symbol: str,
    side: str,
    original_entry: Decimal,
    original_stop_loss: Decimal,
    original_take_profit: Decimal,
    expected_volume: Decimal,
    lifecycle_state: str,
    now_utc: datetime,
    config_fingerprint: str | None = None,
    contract_fingerprint: str | None = None,
    mapping_fingerprint: str | None = None,
    snapshot_fingerprint: str | None = None,
    release_id: str | None = None,
    last_reason: str | None = None,
) -> LifecycleRecord:
    """Create or return lifecycle record; original R fields are strictly immutable once stored.

    Updated: 2026-11-10 12:00
    """
    if side not in {"BUY", "SELL"}:
        raise ValueError("INVALID_SIDE")
    if not all(v.is_finite() and v > 0 for v in (original_entry, original_stop_loss, original_take_profit, expected_volume)):
        raise ValueError("INVALID_LIFECYCLE_NUMERIC")
    if side == "BUY" and not (original_stop_loss < original_entry < original_take_profit):
        raise ValueError("BUY_REQUIRES_SL_LT_ENTRY_LT_TP")
    if side == "SELL" and not (original_take_profit < original_entry < original_stop_loss):
        raise ValueError("SELL_REQUIRES_TP_LT_ENTRY_LT_SL")
    risk_distance = abs(original_entry - original_stop_loss)
    if risk_distance <= 0:
        raise ValueError("ZERO_RISK_DISTANCE")

    ensure_claims_schema(db_path)
    now_iso = _utc_iso(now_utc)
    with _immediate_tx(db_path) as con:
        existing_row = con.execute("SELECT * FROM execution_lifecycle_v1 WHERE intent_id=?", (intent_id,)).fetchone()
        if existing_row is not None:
            existing = _row_to_lifecycle(existing_row)
            if (
                existing.original_entry != original_entry
                or existing.original_stop_loss != original_stop_loss
                or existing.original_risk_distance != risk_distance
            ):
                raise ImmutableRiskAnchorError("ORIGINAL_R_IS_IMMUTABLE")
            return existing
        con.execute(
            """INSERT INTO execution_lifecycle_v1(
                intent_id, account_fingerprint, candidate_id, symbol, side,
                original_entry, original_stop_loss, original_take_profit, original_risk_distance,
                current_stop_loss, current_take_profit, expected_volume, filled_volume,
                protection_verified, protection_repair_attempts, lifecycle_state,
                config_fingerprint, contract_fingerprint, mapping_fingerprint,
                snapshot_fingerprint, release_id, last_reason, created_at_utc, updated_at_utc
            ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                intent_id, account_fingerprint, candidate_id, symbol, side,
                str(original_entry), str(original_stop_loss), str(original_take_profit), str(risk_distance),
                str(original_stop_loss), str(original_take_profit), str(expected_volume), "0",
                0, 0, lifecycle_state,
                config_fingerprint, contract_fingerprint, mapping_fingerprint,
                snapshot_fingerprint, release_id, last_reason, now_iso, now_iso,
            ),
        )
        row = con.execute("SELECT * FROM execution_lifecycle_v1 WHERE intent_id=?", (intent_id,)).fetchone()
        assert row is not None
        return _row_to_lifecycle(row)


def update_lifecycle_record(
    db_path: Path,
    intent_id: str,
    *,
    now_utc: datetime,
    lifecycle_state: str | None = None,
    current_stop_loss: Decimal | None = None,
    current_take_profit: Decimal | None = None,
    filled_volume: Decimal | None = None,
    broker_order_ticket: int | None = None,
    broker_position_ticket: int | None = None,
    protection_verified: bool | None = None,
    protection_verified_at_utc: datetime | None = None,
    protection_repair_attempts: int | None = None,
    last_reason: str | None = None,
) -> LifecycleRecord:
    """Update mutable runtime protection/state fields while leaving original R untouched.

    Updated: 2026-11-10 12:00
    """
    ensure_claims_schema(db_path)
    now_iso = _utc_iso(now_utc)
    pv = None if protection_verified is None else (1 if protection_verified else 0)
    pv_at = _utc_iso(protection_verified_at_utc) if protection_verified_at_utc is not None else None
    with _immediate_tx(db_path) as con:
        cur = con.execute(
            """UPDATE execution_lifecycle_v1
               SET lifecycle_state=COALESCE(?, lifecycle_state),
                   current_stop_loss=COALESCE(?, current_stop_loss),
                   current_take_profit=COALESCE(?, current_take_profit),
                   filled_volume=COALESCE(?, filled_volume),
                   broker_order_ticket=COALESCE(?, broker_order_ticket),
                   broker_position_ticket=COALESCE(?, broker_position_ticket),
                   protection_verified=COALESCE(?, protection_verified),
                   protection_verified_at_utc=CASE
                       WHEN ?=0 THEN NULL
                       ELSE COALESCE(?, protection_verified_at_utc)
                   END,
                   protection_repair_attempts=COALESCE(?, protection_repair_attempts),
                   last_reason=COALESCE(?, last_reason),
                   updated_at_utc=?
               WHERE intent_id=?""",
            (
                lifecycle_state,
                str(current_stop_loss) if current_stop_loss is not None else None,
                str(current_take_profit) if current_take_profit is not None else None,
                str(filled_volume) if filled_volume is not None else None,
                broker_order_ticket,
                broker_position_ticket,
                pv,
                pv,
                pv_at,
                protection_repair_attempts,
                last_reason,
                now_iso,
                intent_id,
            ),
        )
        if cur.rowcount != 1:
            raise KeyError(intent_id)
        row = con.execute("SELECT * FROM execution_lifecycle_v1 WHERE intent_id=?", (intent_id,)).fetchone()
        assert row is not None
        return _row_to_lifecycle(row)


def load_lifecycle_record(db_path: Path, intent_id: str) -> LifecycleRecord | None:
    """Load LifecycleRecord by intent_id."""
    if not Path(db_path).exists():
        return None
    ensure_claims_schema(db_path)
    with closing(_connect(db_path)) as con:
        row = con.execute("SELECT * FROM execution_lifecycle_v1 WHERE intent_id=?", (intent_id,)).fetchone()
    return _row_to_lifecycle(row) if row is not None else None
