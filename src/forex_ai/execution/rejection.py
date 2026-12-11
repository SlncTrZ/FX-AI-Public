"""Atomic compensation for a provably unsent entry, never uncertain broker exposure."""
from __future__ import annotations

from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path

from forex_ai.execution.claims import ensure_claims_schema
from forex_ai.execution.recovery import _has_send_proof
from forex_ai.execution.state import ExecutionState, OrderIntent
from forex_ai.journal.db import session
from forex_ai.journal.integration_repository import SQLiteIntentRepository, _json


class UnsentRejectionBlocked(ValueError):
    """The stored state cannot prove that this caller owns unused capacity."""


def reject_unsent_entry(db_path: Path, *, intent_id: str, account_fingerprint: str | None,
                        reason: str, now_utc: datetime) -> OrderIntent:
    """Caller holds the shared dispatch lock; all durable changes commit together.

    Re-read under BEGIN IMMEDIATE, inspect claim/mutation/transition evidence and
    preserve other workers' reservations. A crash or failed write cannot publish
    half a rejection. Repeating a completed rejection is idempotent.
    """
    if now_utc.tzinfo is None:
        raise ValueError("REJECTION_TIMEZONE_REQUIRED")
    ensure_claims_schema(db_path)
    stamp=now_utc.astimezone(timezone.utc).isoformat(timespec="microseconds")
    with session(db_path) as con:
        con.execute("BEGIN IMMEDIATE")
        row=con.execute("SELECT * FROM order_intents_v1 WHERE intent_id=?",(intent_id,)).fetchone()
        if row is None:
            raise KeyError(intent_id)
        current=SQLiteIntentRepository._from_row(row)
        allowed={ExecutionState.INTENT_CREATED,ExecutionState.RISK_APPROVED,
                 ExecutionState.PREFLIGHT_PASSED,ExecutionState.REJECTED}
        if (current.state not in allowed or current.broker_order_ticket is not None
                or current.broker_position_ticket is not None or current.filled_volume != 0
                or _has_send_proof(con,claim=None,intent=current)):
            raise UnsentRejectionBlocked("UNSENT_REJECTION_SEND_EVIDENCE")
        if con.execute("SELECT 1 FROM execution_broker_events_v1 WHERE intent_id=? AND phase='SEND' LIMIT 1",
                       (intent_id,)).fetchone():
            raise UnsentRejectionBlocked("UNSENT_REJECTION_SEND_EVIDENCE")
        tables={r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        reservations=[]
        if "risk_reservations_v1" in tables:
            query="SELECT * FROM risk_reservations_v1 WHERE candidate_id=? AND state IN ('PENDING','INFLIGHT','OPEN')"
            args=[current.candidate_id]
            if account_fingerprint is not None:
                query+=" AND account_fingerprint=?";args.append(account_fingerprint)
            reservations=con.execute(query,args).fetchall()
            if (account_fingerprint is not None and not reservations and con.execute(
                    "SELECT 1 FROM risk_reservations_v1 WHERE candidate_id=? AND account_fingerprint<>? "
                    "AND state IN ('PENDING','INFLIGHT','OPEN') LIMIT 1",
                    (current.candidate_id,account_fingerprint)).fetchone()):
                raise UnsentRejectionBlocked("UNSENT_REJECTION_ACCOUNT_MISMATCH")
        if len(reservations)>1:
            raise UnsentRejectionBlocked("RESERVATION_ACCOUNT_IDENTITY_AMBIGUOUS")
        account=account_fingerprint or (str(reservations[0]["account_fingerprint"]) if reservations else None)
        claims=con.execute("SELECT * FROM execution_claims_v1 WHERE candidate_id=?",(current.candidate_id,)).fetchall()
        claims=[c for c in claims if account is None or str(c["account_fingerprint"])==account]
        if any(c["intent_id"]!=intent_id or c["state"] not in ("CLAIMED","RELEASED","REJECTED") for c in claims):
            raise UnsentRejectionBlocked("UNSENT_REJECTION_CLAIM_NOT_OWNED")
        if con.execute("SELECT 1 FROM execution_claims_v1 WHERE intent_id=? AND account_fingerprint<>?",
                       (intent_id,account or "")).fetchone():
            raise UnsentRejectionBlocked("UNSENT_REJECTION_ACCOUNT_MISMATCH")
        if con.execute("SELECT 1 FROM execution_mutations_v1 WHERE intent_id=? AND account_fingerprint<>? LIMIT 1",
                       (intent_id,account or "")).fetchone():
            raise UnsentRejectionBlocked("UNSENT_REJECTION_ACCOUNT_MISMATCH")
        if con.execute("SELECT 1 FROM order_intents_v1 WHERE candidate_id=? AND intent_id<>? "
                       "AND state NOT IN ('REJECTED','CANCELLED','CLOSED') LIMIT 1",
                       (current.candidate_id,intent_id)).fetchone():
            raise UnsentRejectionBlocked("UNSENT_REJECTION_OTHER_INTENT_ACTIVE")
        if reservations:
            reservation=reservations[0]
            if (reservation["broker_order_ticket"] is not None or reservation["broker_position_ticket"] is not None
                    or reservation["state"]=="OPEN"
                    or (reservation["state"]=="INFLIGHT" and not any(c["state"]=="CLAIMED" for c in claims))):
                raise UnsentRejectionBlocked("UNSENT_REJECTION_EXPOSURE_UNPROVEN")
        rejected=current if current.state is ExecutionState.REJECTED else current.transition(ExecutionState.REJECTED,reason=reason)
        if current.state is not ExecutionState.REJECTED:
            con.execute("UPDATE order_intents_v1 SET state='REJECTED',last_reason=?,updated_at_utc=? "
                        "WHERE intent_id=?",(reason,stamp,intent_id))
            con.execute("INSERT INTO execution_transitions_v1(intent_id,timestamp_utc,from_state,to_state,reason,payload_json) "
                        "VALUES(?,?,?,'REJECTED',?,?)",(intent_id,stamp,current.state.value,reason,_json(asdict(rejected))))
        for reservation in reservations:
            con.execute("UPDATE risk_reservations_v1 SET state='RELEASED',updated_at_utc=?,released_at_utc=?,release_reason=? "
                        "WHERE reservation_id=? AND account_fingerprint=? AND state IN ('PENDING','INFLIGHT')",
                        (stamp,stamp,reason,reservation["reservation_id"],account))
        con.execute("UPDATE execution_claims_v1 SET state='RELEASED',updated_at_utc=?,last_reason=? "
                    "WHERE intent_id=? AND account_fingerprint=? AND state='CLAIMED'",(stamp,reason,intent_id,account))
        con.execute("UPDATE execution_mutations_v1 SET state='REJECTED',updated_at_utc=?,last_reason=? "
                    "WHERE intent_id=? AND operation_type='ENTRY' AND state IN ('CREATED','PREFLIGHT_PASSED')",
                    (stamp,reason,intent_id))
        if current.state is not ExecutionState.REJECTED and account:
            # Write the affirmative, immutable zero-send proof in the SAME
            # transaction as the guarded rejection and reservation release.
            # Never retroactively mint this proof for legacy REJECTED rows.
            con.execute(
                "INSERT INTO execution_unsent_rejection_proofs_v1("
                "account_fingerprint,intent_id,candidate_id,idempotency_key,rejected_at_utc)"
                " VALUES(?,?,?,?,?)",
                (account,intent_id,current.candidate_id,current.idempotency_key,stamp),
            )
        return rejected
