"""Integration repository — ghi/đọc bản ghi journal SQLite cho candidate, safety, risk, advisory, execution, trading control.
Wing: journal | Topic: integration_repository | Updated: 2026-10-28 21:54
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
from contextlib import closing
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

from forex_ai.advisory.models import Advisory
from forex_ai.execution.state import ExecutionState, IntentRepository, OrderIntent
from forex_ai.mt5.contracts import SafetySnapshot
from forex_ai.risk.broker_engine import BrokerRiskResult
from forex_ai.strategy.contracts import CandidateEnvelope

from .db import session, utc_now


def _json(value) -> str:
    return json.dumps(value, ensure_ascii=False, default=str, sort_keys=True, separators=(",", ":"))


def payload_sha256(value) -> str:
    """Băm SHA-256 của giá trị sau khi chuẩn hoá bằng `_json`.

    Params:
        value: Giá trị cần băm.
    Returns:
        Chuỗi hex SHA-256.
    """
    return hashlib.sha256(_json(value).encode("utf-8")).hexdigest()


def persist_execution_broker_event(
    db_path: Path,
    *,
    intent_id: str,
    timestamp_utc: datetime,
    phase: str,
    request: dict,
    response: dict | None,
    outcome_class: str,
) -> int:
    """Ghi một sự kiện broker vào `execution_broker_events_v1`.

    Params:
        db_path: Đường dẫn SQLite.
        intent_id: Mã intent.
        timestamp_utc: Thời điểm sự kiện.
        phase: Giai đoạn thực thi.
        request: Payload request (dùng tính `request_sha256`).
        response: Payload response hoặc `None` (dùng tính `response_sha256`, trích `retcode`).
        outcome_class: Phân loại kết quả.
    Returns:
        `lastrowid` của dòng vừa chèn.
    """
    request_hash = payload_sha256(request)
    response_hash = payload_sha256(response) if response is not None else None
    retcode = None
    if response is not None and response.get("retcode") is not None:
        try:
            retcode = int(response["retcode"])
        except (TypeError, ValueError):
            retcode = None
    payload = {
        "response_present": response is not None,
        "retcode": retcode,
    }
    with session(db_path) as con:
        cur = con.execute(
            """INSERT INTO execution_broker_events_v1(
                intent_id,timestamp_utc,phase,request_sha256,response_sha256,retcode,outcome_class,payload_json
            ) VALUES(?,?,?,?,?,?,?,?)""",
            (
                intent_id,
                timestamp_utc.astimezone(timezone.utc).isoformat(),
                phase,
                request_hash,
                response_hash,
                retcode,
                outcome_class,
                _json(payload),
            ),
        )
        row_id = cur.lastrowid
        if row_id is None:
            raise RuntimeError("EXECUTION_BROKER_EVENT_ID_UNAVAILABLE")
        return row_id





def persist_fill_risk_dispatch_receipt(
    db_path: Path, *, account_fingerprint: str, intent_id: str,
    reservation_id: str, risk_result: BrokerRiskResult, timestamp_utc: datetime,
) -> Decimal:
    """Freeze the dispatched (fresh) approval before guarded entry sends.

    Call after final guarded fences and before SEND_STARTED, with the fresh
    risk result and canonical INFLIGHT reservation used by dispatch_claimed_entry.
    Identity (candidate / side / symbol / account / claim / reservation) is
    exact; prices are the fresh evaluation's, checked against the risk
    envelope (valid SL/TP ordering and live loss covered by the reservation).
    Exact replay is idempotent; no reconciliation
    input can amend this receipt.
    """
    if (not account_fingerprint or account_fingerprint != account_fingerprint.strip()
            or account_fingerprint == "__unscoped__"):
        raise ValueError("FILL_RISK_ACCOUNT_REQUIRED")
    if timestamp_utc.tzinfo is None or timestamp_utc.utcoffset() is None:
        raise ValueError("timestamp_utc must be timezone-aware")
    loss = risk_result.projected_loss_account_currency
    evidence = asdict(risk_result)
    # Preserve exact replay of receipts written before locked-lot repricing.
    if not risk_result.approved_volume_repriced:
        evidence.pop("approved_volume_repriced")
    payload = _json(evidence)
    stamp = timestamp_utc.astimezone(timezone.utc).isoformat(timespec="microseconds")
    values = (account_fingerprint, intent_id, reservation_id, stamp, str(loss), payload)
    with session(db_path) as con:
        con.execute("BEGIN IMMEDIATE")
        old = con.execute("SELECT * FROM execution_fill_risk_dispatch_v1 WHERE "
            "account_fingerprint=? AND intent_id=?", (account_fingerprint, intent_id)).fetchone()
        if old:
            if tuple(old) != values:
                raise ValueError("DISPATCH_RECEIPT_CONFLICT")
            return Decimal(old['approved_loss'])
        intent = con.execute("SELECT * FROM order_intents_v1 WHERE intent_id=?", (intent_id,)).fetchone()
        claim = con.execute("SELECT * FROM execution_claims_v1 WHERE intent_id=? "
            "AND account_fingerprint=? AND state='CLAIMED'", (intent_id, account_fingerprint)).fetchone()
        reservation = con.execute("SELECT * FROM risk_reservations_v1 WHERE reservation_id=?",
            (reservation_id,)).fetchone()
        failures: list[str] = []
        if intent is None:
            failures.append("INTENT_MISSING")
        else:
            if intent['state'] != 'PREFLIGHT_PASSED':
                failures.append("INTENT_NOT_PREFLIGHT_PASSED")
            if claim is None or claim['candidate_id'] != intent['candidate_id']:
                failures.append("CLAIM_MISMATCH")
            if reservation is not None and (
                    reservation['account_fingerprint'] != account_fingerprint
                    or reservation['candidate_id'] != intent['candidate_id']
                    or reservation['broker_symbol'] != intent['symbol']
                    or reservation['side'] != intent['side']):
                failures.append("RESERVATION_IDENTITY_MISMATCH")
            if risk_result.candidate_id != intent['candidate_id']:
                failures.append("CANDIDATE_MISMATCH")
            if risk_result.normalized_symbol != intent['symbol']:
                failures.append("SYMBOL_MISMATCH")
            if risk_result.side != intent['side']:
                failures.append("SIDE_MISMATCH")
        if reservation is None or reservation['state'] != 'INFLIGHT':
            failures.append("RESERVATION_NOT_INFLIGHT")
        if getattr(risk_result, 'conservative_fee_per_lot', None) is None:
            failures.append("FEE_UNAVAILABLE")
        if not loss.is_finite() or loss <= 0:
            failures.append("LOSS_INVALID")
        # Validate monetary capacity for every sizing mode, not just the
        # minimum-lot exception. The receipt cannot authorize an expansion
        # that was never allocated by the atomic reservation transaction.
        if reservation is not None:
            from forex_ai.risk.reservations import dispatch_envelope_reason
            reason = dispatch_envelope_reason(
                reserved_volume=Decimal(reservation['volume']),
                reserved_risk=Decimal(reservation['risk_amount']),
                reserved_margin=Decimal(reservation['margin_required']),
                volume=risk_result.normalized_volume, risk=loss, margin=risk_result.margin_required,
            )
            if reason:
                failures.append(reason)
        if intent is not None and Decimal(intent['volume']) != risk_result.normalized_volume:
            failures.append("FRESH_VOLUME_CHANGED")
        if not risk_result.approved:
            failures.append("RISK_NOT_APPROVED")
        if risk_result.expires_at_utc <= timestamp_utc:
            failures.append("RISK_EXPIRED")
        if risk_result.side == "BUY":
            if not (risk_result.stop_loss < risk_result.executable_entry < risk_result.take_profit):
                failures.append("INVALID_PRICE_ORDER")
        elif risk_result.side == "SELL":
            if not (risk_result.take_profit < risk_result.executable_entry < risk_result.stop_loss):
                failures.append("INVALID_PRICE_ORDER")
        else:
            failures.append("SIDE_MISMATCH")
        budget = getattr(risk_result, "risk_budget", None)
        if (budget is not None and loss > budget
                and not (risk_result.minimum_lot_applied or risk_result.approved_volume_repriced)):
            failures.append("LOSS_OVER_BUDGET")
        if failures:
            raise ValueError("DISPATCH_RECEIPT_GUARDED_ENTRY_MISMATCH:" + ",".join(failures))
        con.execute("INSERT INTO execution_fill_risk_dispatch_v1 VALUES(?,?,?,?,?,?)", values)
    return loss


def persist_fill_risk_reconciliation(
    db_path: Path, *, account_fingerprint: str, intent_id: str,
    approved_loss: Decimal | None, actual_loss: Decimal | None,
    timestamp_utc: datetime, evidence: dict,
) -> str | None:
    """Persist account-currency fill risk proof independently of protection fences.

    Caller must establish account/intent attribution and calculate actual loss
    from broker readback plus the same conservative fees used for approval.
    This function does not fetch evidence or authorize a broker mutation.
    """
    if (not account_fingerprint or account_fingerprint != account_fingerprint.strip()
            or account_fingerprint == "__unscoped__"):
        raise ValueError("FILL_RISK_ACCOUNT_REQUIRED")
    if timestamp_utc.tzinfo is None or timestamp_utc.utcoffset() is None:
        raise ValueError("timestamp_utc must be timezone-aware")
    if (approved_loss is None or not approved_loss.is_finite() or approved_loss <= 0
            or actual_loss is None or not actual_loss.is_finite() or actual_loss < 0):
        reason = "ACTUAL_FILL_RISK_UNAVAILABLE"
    else:
        reason = "ACTUAL_FILL_RISK_EXCEEDS_APPROVAL" if actual_loss > approved_loss else None
    with session(db_path) as con:
        con.execute("BEGIN IMMEDIATE")
        receipt = con.execute("SELECT approved_loss FROM execution_fill_risk_dispatch_v1 "
            "WHERE account_fingerprint=? AND intent_id=?", (account_fingerprint, intent_id)).fetchone()
        if receipt:
            approved_loss = Decimal(receipt['approved_loss'])
            reason = ("ACTUAL_FILL_RISK_UNAVAILABLE" if actual_loss is None
                      or not actual_loss.is_finite() or actual_loss < 0 else
                      "ACTUAL_FILL_RISK_EXCEEDS_APPROVAL" if actual_loss > approved_loss else None)
        elif reason is None:
            reason = "ACTUAL_FILL_RISK_APPROVAL_UNAVAILABLE"
        stamp = timestamp_utc.astimezone(timezone.utc).isoformat(timespec="microseconds")
        values = (account_fingerprint, intent_id, stamp,
                  str(approved_loss) if approved_loss is not None else None,
                  str(actual_loss) if actual_loss is not None else None, reason, _json(evidence))
        con.execute("""INSERT OR IGNORE INTO execution_fill_risk_evidence_v1
            VALUES(?,?,?,?,?,?,?,?)""", (account_fingerprint, intent_id,
                payload_sha256(values), *values[2:]))
        previous = con.execute("SELECT * FROM execution_fill_risk_v1 WHERE "
            "account_fingerprint=? AND intent_id=?", (account_fingerprint, intent_id)).fetchone()
        if previous and previous['reason'] != 'ACTUAL_FILL_RISK_EVIDENCE_CONFLICT':
            prior = tuple(previous)
            con.execute("INSERT OR IGNORE INTO execution_fill_risk_evidence_v1 VALUES(?,?,?,?,?,?,?,?)",
                (account_fingerprint, intent_id, payload_sha256(prior), *prior[2:]))
        if previous and datetime.fromisoformat(previous['timestamp_utc']) == timestamp_utc and tuple(previous) != values:
            reason = "ACTUAL_FILL_RISK_EVIDENCE_CONFLICT"
            con.execute("UPDATE execution_fill_risk_v1 SET reason=? WHERE "
                "account_fingerprint=? AND intent_id=?", (reason, account_fingerprint, intent_id))
        con.execute("""INSERT INTO execution_fill_risk_v1 VALUES(?,?,?,?,?,?,?)
            ON CONFLICT(account_fingerprint,intent_id) DO UPDATE SET
            timestamp_utc=excluded.timestamp_utc, approved_loss=excluded.approved_loss,
            actual_loss=excluded.actual_loss, reason=excluded.reason,
            evidence_json=excluded.evidence_json
            WHERE ?""",
            (account_fingerprint, intent_id, timestamp_utc.astimezone(timezone.utc).isoformat(timespec="microseconds"),
             str(approved_loss) if approved_loss is not None else None,
             str(actual_loss) if actual_loss is not None else None, reason, _json(evidence),
             previous is None or timestamp_utc > datetime.fromisoformat(previous['timestamp_utc'])))
        stored = con.execute("SELECT reason FROM execution_fill_risk_v1 "
                             "WHERE account_fingerprint=? AND intent_id=?",
                             (account_fingerprint, intent_id)).fetchone()
    return stored["reason"]


def _has_proven_unsent_rejection(
    con: sqlite3.Connection, *, account_fingerprint: str, intent_id: str,
) -> bool:
    """Only an atomic journal proof with zero contradictory SEND can clear a ghost fence.

    No SEND event alone is NOT sufficient proof. Missing tables fail closed.
    """
    tables = {row[0] for row in con.execute(
        "SELECT name FROM sqlite_master WHERE type='table'"
    )}
    required = {
        "execution_unsent_rejection_proofs_v1",
        "order_intents_v1", "execution_claims_v1", "execution_mutations_v1",
        "execution_transitions_v1", "execution_broker_events_v1",
        "execution_fill_risk_dispatch_v1", "risk_reservations_v1",
    }
    if not required <= tables:
        return False
    proof = con.execute(
        """SELECT i.candidate_id FROM execution_unsent_rejection_proofs_v1 p
        JOIN order_intents_v1 i ON i.intent_id=p.intent_id
        WHERE p.account_fingerprint=? AND p.intent_id=?
          AND i.candidate_id=p.candidate_id AND i.idempotency_key=p.idempotency_key
          AND i.state='REJECTED'
          AND i.broker_order_ticket IS NULL AND i.broker_position_ticket IS NULL
          AND CAST(i.filled_volume AS REAL)=0""",
        (account_fingerprint, intent_id),
    ).fetchone()
    if proof is None:
        return False
    if con.execute("SELECT 1 FROM execution_broker_events_v1 "
                   "WHERE intent_id=? AND phase='SEND' LIMIT 1", (intent_id,)).fetchone():
        return False
    if con.execute(
        """SELECT 1 FROM execution_transitions_v1 WHERE intent_id=?
           AND to_state NOT IN
           ('INTENT_CREATED','RISK_APPROVED','PREFLIGHT_PASSED','REJECTED','CANCELLED')
           LIMIT 1""", (intent_id,),
    ).fetchone():
        return False
    if con.execute(
        """SELECT 1 FROM execution_claims_v1 WHERE intent_id=?
           AND (account_fingerprint<>?
             OR state NOT IN ('RELEASED','REJECTED','CANCELLED')
             OR broker_order_ticket IS NOT NULL
             OR broker_position_ticket IS NOT NULL) LIMIT 1""",
        (intent_id, account_fingerprint),
    ).fetchone():
        return False
    if con.execute(
        """SELECT 1 FROM execution_mutations_v1 WHERE intent_id=?
           AND (account_fingerprint<>?
             OR (operation_type='ENTRY' AND state NOT IN
               ('CREATED','PREFLIGHT_PASSED','REJECTED','CANCELLED'))
             OR broker_order_ticket IS NOT NULL
             OR broker_position_ticket IS NOT NULL) LIMIT 1""",
        (intent_id, account_fingerprint),
    ).fetchone():
        return False
    # W6/G5 (2026-11-21): the reservation clause is dropped. After G3 a
    # re-reserve creates a NEW PENDING reservation for the same candidate,
    # so the clause would wrongly fail a proven-unsent retry. SEND /
    # ticket / claim / mutation proof above still proves the intent never left.
    return True


def has_proven_unsent_rejection(
    db_path: Path, *, account_fingerprint: str, intent_id: str,
) -> bool:
    """Account-scoped read-only proof; no database initialization or mutation."""
    if (not account_fingerprint or account_fingerprint != account_fingerprint.strip()
            or account_fingerprint == "__unscoped__" or not intent_id):
        return False
    with closing(sqlite3.connect(Path(db_path).resolve().as_uri() + "?mode=ro", uri=True)) as con:
        con.row_factory = sqlite3.Row
        return _has_proven_unsent_rejection(
            con, account_fingerprint=account_fingerprint, intent_id=intent_id,
        )


# States that prove the intent reached the broker (directly, or via a
# dispatch receipt written before SEND_STARTED). W6 gate downgrade: an
# intent that never dispatched has zero fill exposure, so its fill-risk
# row cannot veto new entries for the whole account.
_FILL_RISK_DISPATCHED_INTENT_STATES = frozenset({
    "SEND_STARTED", "UNKNOWN", "ACCEPTED", "PARTIALLY_FILLED", "FILLED",
    "PROTECTION_VERIFIED", "RECONCILED", "CLOSED",
})


def load_fill_risk_blockers(db_path: Path, *, account_fingerprint: str, downgrade_proven_overruns: bool = False) -> tuple[tuple[str, str], ...]:
    """Read durable fill-risk blockers for exactly one account, including closed intents.

    Only intents that were actually dispatched (a dispatch receipt exists,
    or the intent state is at/after SEND_STARTED) can block: an intent
    that never left PREFLIGHT_PASSED has zero fill exposure, so a missing
    fill-risk proof for it is not a veto on new entries. Post-fill
    reconciliation for dispatched intents is unchanged. A state transition
    alone is not proof that exposure has been eliminated.
    """
    if (not account_fingerprint or account_fingerprint != account_fingerprint.strip()
            or account_fingerprint == "__unscoped__"):
        raise ValueError("FILL_RISK_ACCOUNT_REQUIRED")
    # Do not bootstrap schema, create a missing database, or enable WAL on reads.
    with closing(sqlite3.connect(Path(db_path).resolve().as_uri() + "?mode=ro", uri=True)) as con:
        con.row_factory = sqlite3.Row
        tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if not {'execution_fill_risk_v1', 'execution_fill_risk_dispatch_v1', 'order_intents_v1'} <= tables:
            raise ValueError("FILL_RISK_SCHEMA_UNAVAILABLE")
        rows = con.execute("""SELECT f.intent_id, f.actual_loss,
            COALESCE(f.reason,'ACTUAL_FILL_RISK_APPROVAL_UNAVAILABLE') AS reason,
            d.intent_id AS dispatch_receipt, i.state AS intent_state
            FROM execution_fill_risk_v1 f LEFT JOIN execution_fill_risk_dispatch_v1 d
            ON d.account_fingerprint=f.account_fingerprint AND d.intent_id=f.intent_id
            LEFT JOIN order_intents_v1 i ON i.intent_id=f.intent_id
            WHERE f.account_fingerprint=? AND (f.reason IS NOT NULL OR d.intent_id IS NULL)
            ORDER BY f.intent_id""", (account_fingerprint,)).fetchall()
        return tuple(
            (row["intent_id"], row["reason"]) for row in rows
            if (
                # Dispatched: receipt exists, state proves dispatch, or the
                # intent row is missing entirely (fail closed on orphans).
                row["dispatch_receipt"] is not None
                or row["intent_state"] is None
                or row["intent_state"] in _FILL_RISK_DISPATCHED_INTENT_STATES
            )
            and not (downgrade_proven_overruns and row["dispatch_receipt"] is not None
                     and row["reason"] == "ACTUAL_FILL_RISK_EXCEEDS_APPROVAL")
            and not (
                row["reason"] == "ACTUAL_FILL_RISK_UNAVAILABLE"
                and row["actual_loss"] is None
                and _has_proven_unsent_rejection(
                    con, account_fingerprint=account_fingerprint, intent_id=row["intent_id"],
                )
            )
        )


class SQLiteIntentRepository(IntentRepository):
    """Persistent order-intent repository used by the execution controller."""

    def __init__(self, db_path: Path):
        """Khởi tạo repository với đường dẫn SQLite.

        Params:
            db_path: Đường dẫn SQLite.
        """
        self.db_path = db_path

    @staticmethod
    def _from_row(row) -> OrderIntent:
        return OrderIntent(
            intent_id=row["intent_id"], candidate_id=row["candidate_id"], idempotency_key=row["idempotency_key"],
            symbol=row["symbol"], side=row["side"], volume=Decimal(row["volume"]), entry=Decimal(row["entry"]),
            stop_loss=Decimal(row["stop_loss"]), take_profit=Decimal(row["take_profit"]),
            state=ExecutionState(row["state"]), created_at_utc=datetime.fromisoformat(row["created_at_utc"]),
            broker_order_ticket=row["broker_order_ticket"], broker_position_ticket=row["broker_position_ticket"],
            filled_volume=Decimal(row["filled_volume"]), last_reason=row["last_reason"],
        )

    def get(self, intent_id: str) -> OrderIntent | None:
        """Đọc intent theo `intent_id`.

        Params:
            intent_id: Mã intent.
        Returns:
            `OrderIntent` nếu tồn tại, ngược lại `None`.
        """
        with session(self.db_path) as con:
            row = con.execute("SELECT * FROM order_intents_v1 WHERE intent_id=?", (intent_id,)).fetchone()
        return self._from_row(row) if row else None

    def get_by_idempotency_key(self, key: str) -> OrderIntent | None:
        """Đọc intent theo `idempotency_key`.

        Params:
            key: Khóa idempotency.
        Returns:
            `OrderIntent` nếu tồn tại, ngược lại `None`.
        """
        with session(self.db_path) as con:
            row = con.execute("SELECT * FROM order_intents_v1 WHERE idempotency_key=?", (key,)).fetchone()
        return self._from_row(row) if row else None

    def save(self, intent: OrderIntent) -> None:
        """Upsert intent theo `intent_id`; ghi transition khi `state` đổi.

        Params:
            intent: Intent cần lưu.
        Returns:
            `None`. Ném `ValueError` khi `idempotency_key` trùng intent khác.
        """
        now = utc_now()
        with session(self.db_path) as con:
            previous = con.execute("SELECT state FROM order_intents_v1 WHERE intent_id=?", (intent.intent_id,)).fetchone()
            conflict = con.execute(
                "SELECT intent_id FROM order_intents_v1 WHERE idempotency_key=? AND intent_id<>?",
                (intent.idempotency_key, intent.intent_id),
            ).fetchone()
            if conflict:
                raise ValueError("duplicate idempotency key")
            con.execute(
                """INSERT INTO order_intents_v1(
                    intent_id,candidate_id,idempotency_key,symbol,side,volume,entry,stop_loss,take_profit,state,
                    created_at_utc,broker_order_ticket,broker_position_ticket,filled_volume,last_reason,updated_at_utc
                ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(intent_id) DO UPDATE SET
                    candidate_id=excluded.candidate_id,idempotency_key=excluded.idempotency_key,
                    symbol=excluded.symbol,side=excluded.side,volume=excluded.volume,entry=excluded.entry,
                    stop_loss=excluded.stop_loss,take_profit=excluded.take_profit,state=excluded.state,
                    broker_order_ticket=excluded.broker_order_ticket,broker_position_ticket=excluded.broker_position_ticket,
                    filled_volume=excluded.filled_volume,last_reason=excluded.last_reason,updated_at_utc=excluded.updated_at_utc""",
                (
                    intent.intent_id, intent.candidate_id, intent.idempotency_key, intent.symbol, intent.side,
                    str(intent.volume), str(intent.entry), str(intent.stop_loss), str(intent.take_profit), intent.state.value,
                    intent.created_at_utc.astimezone(timezone.utc).isoformat(), intent.broker_order_ticket,
                    intent.broker_position_ticket, str(intent.filled_volume), intent.last_reason, now,
                ),
            )
            previous_state = previous["state"] if previous else None
            if previous_state != intent.state.value:
                con.execute(
                    "INSERT INTO execution_transitions_v1(intent_id,timestamp_utc,from_state,to_state,reason,payload_json) VALUES(?,?,?,?,?,?)",
                    (intent.intent_id, now, previous_state, intent.state.value, intent.last_reason, _json(asdict(intent))),
                )

    def all(self) -> tuple[OrderIntent, ...]:
        """Liệt kê toàn bộ intent theo `created_at_utc`, `intent_id`.

        Returns:
            Tuple các `OrderIntent`.
        """
        with session(self.db_path) as con:
            rows = con.execute("SELECT * FROM order_intents_v1 ORDER BY created_at_utc,intent_id").fetchall()
        return tuple(self._from_row(row) for row in rows)


def load_partial_close_plan(db_path: Path, candidate_id: str) -> sqlite3.Row | None:
    """Read a frozen plan; journals with no plan-producing candidate need no table."""
    with session(db_path) as con:
        if con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='strategy_partial_close_plans_v1'").fetchone() is None:
            return None
        return con.execute("SELECT * FROM strategy_partial_close_plans_v1 WHERE candidate_id=?", (candidate_id,)).fetchone()


def persist_candidate(
    db_path: Path, candidate: CandidateEnvelope, *,
    partial_close_plan: tuple[str, str, tuple[tuple[str, str, str], ...]] | None = None,
) -> None:
    """Ghi quyết định candidate; bỏ qua khi `candidate_id` đã tồn tại.

    Params:
        db_path: Đường dẫn SQLite.
        candidate: Envelope candidate cần lưu.
    Returns:
        `None`. Ném `ValueError` khi `opportunity_key` đã gắn candidate khác.
    """
    with session(db_path) as con:
        inserted = con.execute(
            """INSERT INTO candidate_decisions(
                candidate_id,correlation_id,strategy_id,strategy_version,strategy_config_fingerprint,symbol,side,generated_at_utc,expires_at_utc,
                evidence_hash,market_snapshot_fingerprint,payload_json
            ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(candidate_id) DO NOTHING""",
            (
                candidate.candidate_id, candidate.correlation_id, candidate.strategy_id, candidate.strategy_version,
                candidate.strategy_config_fingerprint, candidate.symbol, candidate.side,
                candidate.generated_at_utc.isoformat(), candidate.expires_at_utc.isoformat(),
                candidate.evidence_hash, candidate.market_snapshot_fingerprint, _json(asdict(candidate)),
            ),
        )
        if inserted.rowcount == 1 and partial_close_plan is not None:
            account, package, steps = partial_close_plan
            con.execute("""CREATE TABLE IF NOT EXISTS strategy_partial_close_plans_v1 (
                candidate_id TEXT PRIMARY KEY REFERENCES candidate_decisions(candidate_id),
                account_fingerprint TEXT NOT NULL,
                package_fingerprint TEXT NOT NULL,
                config_fingerprint TEXT NOT NULL,
                steps_json TEXT NOT NULL
            )""")
            con.execute(
                "INSERT INTO strategy_partial_close_plans_v1 VALUES(?,?,?,?,?)",
                (candidate.candidate_id, account, package, candidate.strategy_config_fingerprint, _json(steps)),
            )
        if candidate.opportunity_key:
            existing = con.execute(
                "SELECT candidate_id FROM strategy_opportunities_v1 WHERE opportunity_key=?",
                (candidate.opportunity_key,),
            ).fetchone()
            if existing is not None and str(existing["candidate_id"]) != candidate.candidate_id:
                raise ValueError("duplicate opportunity_key maps to a different candidate")
            con.execute(
                """INSERT INTO strategy_opportunities_v1(
                    opportunity_key,candidate_id,strategy_id,strategy_version,symbol,created_at_utc
                ) VALUES(?,?,?,?,?,?) ON CONFLICT(opportunity_key) DO NOTHING""",
                (
                    candidate.opportunity_key, candidate.candidate_id, candidate.strategy_id,
                    candidate.strategy_version, candidate.symbol, utc_now(),
                ),
            )


def persist_safety_snapshot(db_path: Path, snapshot: SafetySnapshot) -> None:
    """Ghi snapshot an toàn; bỏ qua khi `fingerprint` đã tồn tại.

    Params:
        db_path: Đường dẫn SQLite.
        snapshot: Snapshot an toàn cần lưu.
    Returns:
        `None`.
    """
    with session(db_path) as con:
        con.execute(
            "INSERT INTO safety_snapshots_v1(fingerprint,captured_at_utc,reconciled,blocking_reasons_json,payload_json) VALUES(?,?,?,?,?) ON CONFLICT(fingerprint) DO NOTHING",
            (snapshot.fingerprint, snapshot.captured_at_utc.isoformat(), int(snapshot.reconciled), _json(snapshot.blocking_reasons), _json(snapshot.model_dump(mode="json"))),
        )


def persist_risk_result(db_path: Path, result: BrokerRiskResult, *, created_at_utc: datetime) -> BrokerRiskResult:
    """Upsert kết quả risk theo (`candidate_id`, `risk_profile_fingerprint`, `safety_snapshot_fingerprint`).

    Params:
        db_path: Đường dẫn SQLite.
        result: Kết quả risk cần lưu.
        created_at_utc: Thời điểm tạo bản ghi.
    Returns:
        Kết quả đã lưu, với hạn không vượt candidate gốc.
    """
    with session(db_path) as con:
        candidate = con.execute(
            "SELECT expires_at_utc FROM candidate_decisions WHERE candidate_id=?",
            (result.candidate_id,),
        ).fetchone()
        if candidate is None:
            raise ValueError("RISK_CANDIDATE_MISSING")
        candidate_expiry = datetime.fromisoformat(candidate["expires_at_utc"])
        expiry = min(result.expires_at_utc, candidate_expiry).astimezone(timezone.utc)
        result = replace(result, expires_at_utc=expiry)
        if result.approved and expiry <= created_at_utc:
            reason = "CANDIDATE_EXPIRED" if candidate_expiry <= created_at_utc else "APPROVAL_EXPIRED"
            result = replace(result, approved=False, reason_codes=(*result.reason_codes, reason))
        con.execute(
            """INSERT INTO risk_decisions_v1(
                candidate_id,created_at_utc,approved,risk_profile_fingerprint,safety_snapshot_fingerprint,
                expires_at_utc,reason_codes_json,payload_json
            ) VALUES(?,?,?,?,?,?,?,?)
            ON CONFLICT(candidate_id,risk_profile_fingerprint,safety_snapshot_fingerprint) DO UPDATE SET
                created_at_utc=excluded.created_at_utc,approved=excluded.approved,expires_at_utc=excluded.expires_at_utc,
                reason_codes_json=excluded.reason_codes_json,payload_json=excluded.payload_json""",
            (
                result.candidate_id, created_at_utc.astimezone(timezone.utc).isoformat(), int(result.approved),
                result.risk_profile_fingerprint, result.safety_snapshot_fingerprint, result.expires_at_utc.isoformat(),
                _json(result.reason_codes), _json(asdict(result)),
            ),
        )
    return result


def persist_advisory(db_path: Path, advisory: Advisory, *, created_at_utc: datetime) -> None:
    """Upsert advisory theo (`candidate_id`, `evidence_id`, `model_fingerprint`).

    Params:
        db_path: Đường dẫn SQLite.
        advisory: Advisory cần lưu.
        created_at_utc: Thời điểm tạo bản ghi.
    Returns:
        `None`.
    """
    with session(db_path) as con:
        con.execute(
            """INSERT INTO advisories_v1(
                candidate_id,evidence_id,created_at_utc,action,risk_multiplier,status,expires_at_utc,
                model_fingerprint,advisory_cost,payload_json
            ) VALUES(?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(candidate_id,evidence_id,model_fingerprint) DO UPDATE SET
                created_at_utc=excluded.created_at_utc,action=excluded.action,risk_multiplier=excluded.risk_multiplier,
                status=excluded.status,expires_at_utc=excluded.expires_at_utc,advisory_cost=excluded.advisory_cost,
                payload_json=excluded.payload_json""",
            (
                advisory.candidate_id, advisory.evidence_id, created_at_utc.astimezone(timezone.utc).isoformat(),
                advisory.action.value, advisory.risk_multiplier, advisory.status.value, advisory.expires_at_utc.isoformat(),
                advisory.model_fingerprint, advisory.advisory_cost, _json(asdict(advisory)),
            ),
        )


def pending_v1_candidates(db_path: Path, *, now_utc: datetime, limit: int = 3) -> tuple[CandidateEnvelope, ...]:
    """Lấy candidate chưa hết hạn và chưa có advisory, xếp theo `generated_at_utc`.

    Params:
        db_path: Đường dẫn SQLite.
        now_utc: Mốc thời gian hiện tại để lọc `expires_at_utc`.
        limit: Số lượng tối đa cần lấy.
    Returns:
        Tuple các `CandidateEnvelope`.
    """
    now = now_utc.astimezone(timezone.utc).isoformat()
    with session(db_path) as con:
        rows = con.execute(
            """SELECT c.payload_json FROM candidate_decisions c
               WHERE c.expires_at_utc>?
                 AND NOT EXISTS (SELECT 1 FROM advisories_v1 a WHERE a.candidate_id=c.candidate_id)
               ORDER BY c.generated_at_utc ASC LIMIT ?""",
            (now, int(limit)),
        ).fetchall()
    out: list[CandidateEnvelope] = []
    for row in rows:
        payload = json.loads(row[0])
        payload["generated_at_utc"] = datetime.fromisoformat(payload["generated_at_utc"])
        payload["expires_at_utc"] = datetime.fromisoformat(payload["expires_at_utc"])
        from forex_ai.strategy.common.sizing import extract_proposed_sizing

        payload.update(extract_proposed_sizing(payload))
        out.append(CandidateEnvelope(**payload))
    return tuple(out)


@dataclass(frozen=True)
class TradingControlState:
    """Trạng thái điều khiển giao dịch (arm/kill-switch/bảo trì)."""
    armed: bool = False
    arm_expires_at_utc: datetime | None = None
    kill_switch: bool = True
    maintenance_mode: bool = False
    reason: str = "UNINITIALIZED"

    def allows_new_entries(self, *, now_utc: datetime) -> bool:
        """Kiểm tra có cho mở lệnh mới tại `now_utc` hay không.

        Params:
            now_utc: Mốc thời gian cần kiểm tra.
        Returns:
            `False` khi kill-switch/bảo trì/chưa arm; ngược lại yêu cầu còn hạn arm.
        """
        if self.kill_switch or self.maintenance_mode or not self.armed:
            return False
        # Null expiry represents a new persistent operator ARM. Old dated
        # authorizations still expire, preventing automatic reactivation on upgrade.
        return self.arm_expires_at_utc is None or now_utc < self.arm_expires_at_utc


def load_trading_control(db_path: Path) -> TradingControlState:
    """Đọc trạng thái điều khiển giao dịch; trả mặc định khi chưa có dòng.

    Params:
        db_path: Đường dẫn SQLite.
    Returns:
        `TradingControlState` hiện tại hoặc mặc định.
    """
    with session(db_path) as con:
        row = con.execute("SELECT * FROM trading_control_state WHERE singleton=1").fetchone()
    if row is None:
        return TradingControlState()
    expiry = datetime.fromisoformat(row["arm_expires_at_utc"]) if row["arm_expires_at_utc"] else None
    return TradingControlState(bool(row["armed"]), expiry, bool(row["kill_switch"]), bool(row["maintenance_mode"]), row["reason"])


def save_trading_control(db_path: Path, state: TradingControlState) -> None:
    """Upsert trạng thái điều khiển giao dịch (dòng singleton).

    Params:
        db_path: Đường dẫn SQLite.
        state: Trạng thái cần lưu.
    Returns:
        `None`.
    """
    with session(db_path) as con:
        con.execute(
            """INSERT INTO trading_control_state(singleton,armed,arm_expires_at_utc,kill_switch,maintenance_mode,updated_at_utc,reason)
               VALUES(1,?,?,?,?,?,?)
               ON CONFLICT(singleton) DO UPDATE SET armed=excluded.armed,arm_expires_at_utc=excluded.arm_expires_at_utc,
               kill_switch=excluded.kill_switch,maintenance_mode=excluded.maintenance_mode,updated_at_utc=excluded.updated_at_utc,
               reason=excluded.reason""",
            (
                int(state.armed), state.arm_expires_at_utc.isoformat() if state.arm_expires_at_utc else None,
                int(state.kill_switch), int(state.maintenance_mode), utc_now(), state.reason,
            ),
        )


def persist_trade_closure(
    db_path: Path, *, intent_id: str, requested_at_utc: datetime, exit_reason: str, request: dict,
    response: dict | None, outcome_class: str,     closed_at_utc: datetime | None = None, final_pnl: Decimal | None = None,
) -> bool:
    """Upsert bản ghi đóng lệnh theo `intent_id`.

    Params:
        db_path: Đường dẫn SQLite.
        intent_id: Mã intent.
        requested_at_utc: Thời điểm yêu cầu đóng.
        exit_reason: Lý do thoát (bắt buộc khác rỗng).
        request: Payload request (dùng tính `request_sha256`).
        response: Payload response hoặc `None` (dùng tính `response_sha256`, trích `retcode`).
        outcome_class: Phân loại kết quả.
        closed_at_utc: Thời điểm đóng xong hoặc `None`.
        final_pnl: PnL cuối hoặc `None`.
    Returns:
        `None`. Ném `ValueError` khi `exit_reason` rỗng.
    """
    if not exit_reason.strip():
        raise ValueError("exit_reason is required")
    request_hash = payload_sha256(request)
    response_hash = payload_sha256(response) if response is not None else None
    retcode = None
    if response is not None and response.get("retcode") is not None:
        try:
            retcode = int(response["retcode"])
        except (TypeError, ValueError):
            retcode = None
    payload = {"response_present": response is not None, "exit_reason": exit_reason}
    with session(db_path) as con:
        cursor = con.execute(
            """INSERT INTO trade_closures_v1(intent_id,requested_at_utc,exit_reason,request_sha256,response_sha256,outcome_class,broker_retcode,closed_at_utc,final_pnl,payload_json)
               VALUES(?,?,?,?,?,?,?,?,?,?)
               ON CONFLICT(intent_id) DO UPDATE SET
                   exit_reason=CASE WHEN excluded.outcome_class IN ('SEND_STARTED','CLOSED_BROKER_RECONCILED') THEN excluded.exit_reason ELSE trade_closures_v1.exit_reason END,
                   requested_at_utc=CASE WHEN excluded.outcome_class='SEND_STARTED' THEN excluded.requested_at_utc ELSE trade_closures_v1.requested_at_utc END,
                   request_sha256=CASE WHEN excluded.outcome_class='SEND_STARTED' THEN excluded.request_sha256 ELSE trade_closures_v1.request_sha256 END,
                   response_sha256=excluded.response_sha256,outcome_class=excluded.outcome_class,broker_retcode=excluded.broker_retcode,closed_at_utc=COALESCE(excluded.closed_at_utc,trade_closures_v1.closed_at_utc),final_pnl=COALESCE(excluded.final_pnl,trade_closures_v1.final_pnl),payload_json=excluded.payload_json
               WHERE (excluded.outcome_class NOT IN ('SEND_STARTED','PREFLIGHT_EXCEPTION','PREFLIGHT_REJECTED')
                      OR trade_closures_v1.outcome_class NOT IN ('SEND_STARTED','ACCEPTED','PARTIAL','UNKNOWN','CLOSED_RECONCILED','CLOSED_BROKER_RECONCILED'))
                 AND trade_closures_v1.closed_at_utc IS NULL""",
            (intent_id, requested_at_utc.astimezone(timezone.utc).isoformat(), exit_reason, request_hash, response_hash, outcome_class, retcode, closed_at_utc.astimezone(timezone.utc).isoformat() if closed_at_utc else None, str(final_pnl) if final_pnl is not None else None, _json(payload)),
        )
        return cursor.rowcount == 1

def load_trade_closure(db_path: Path, intent_id: str):
    """Đọc dòng `trade_closures_v1` theo `intent_id`.

    Params:
        db_path: Đường dẫn SQLite.
        intent_id: Mã intent.
    Returns:
        Row bản ghi nếu tồn tại, ngược lại `None`.
    """
    with session(db_path) as con:
        return con.execute("SELECT * FROM trade_closures_v1 WHERE intent_id=?", (intent_id,)).fetchone()


def load_candidate(db_path: Path, candidate_id: str) -> CandidateEnvelope | None:
    """Đọc candidate theo `candidate_id`.

    Params:
        db_path: Đường dẫn SQLite.
        candidate_id: Mã candidate.
    Returns:
        `CandidateEnvelope` nếu tồn tại, ngược lại `None`.
    """
    with session(db_path) as con:
        row = con.execute("SELECT payload_json FROM candidate_decisions WHERE candidate_id=?", (candidate_id,)).fetchone()
    if row is None:
        return None
    payload = json.loads(row[0])
    payload["generated_at_utc"] = datetime.fromisoformat(payload["generated_at_utc"])
    payload["expires_at_utc"] = datetime.fromisoformat(payload["expires_at_utc"])
    from forex_ai.strategy.common.sizing import extract_proposed_sizing

    payload.update(extract_proposed_sizing(payload))
    return CandidateEnvelope(**payload)


def latest_approved_risk_result(
    db_path: Path, *, now_utc: datetime, symbol: str | None = None,
    unavailable_reasons: list[str] | None = None,
    certificate_filter=None,
) -> BrokerRiskResult | None:
    """Chọn theo điểm scanner từ kết quả risk mới nhất còn hiệu lực của mỗi candidate.

    Params:
        db_path: Đường dẫn SQLite.
        now_utc: Mốc thời gian hiện tại để lọc `expires_at_utc`.
        symbol: Mã symbol cần lọc hoặc `None` để lấy mọi symbol.
    Returns:
        `BrokerRiskResult` nếu có, ngược lại `None`.
    """
    now = now_utc.astimezone(timezone.utc).isoformat()
    symbol_filter = " AND c.symbol=?" if symbol is not None else ""
    symbol_params = (symbol,) if symbol is not None else ()
    where = (
        "r.approved=1 AND julianday(r.expires_at_utc)>julianday(?) "
        "AND julianday(c.expires_at_utc)>julianday(?) "
        """AND r.rowid=(
            SELECT latest.rowid FROM risk_decisions_v1 latest
            WHERE latest.candidate_id=r.candidate_id
            ORDER BY latest.created_at_utc DESC, latest.rowid DESC LIMIT 1
        )
        AND NOT EXISTS (
            SELECT 1 FROM admissibility_decisions_v1 a
            WHERE a.candidate_id=r.candidate_id
              AND a.rowid=(
                SELECT recent.rowid FROM admissibility_decisions_v1 recent
                WHERE recent.candidate_id=a.candidate_id
                ORDER BY recent.decision_time_utc DESC, recent.rowid DESC LIMIT 1
              )
              AND (a.admissible<>1 OR a.run_mode<>'trade')
        )
        AND NOT EXISTS (
            SELECT 1 FROM order_intents_v1 i WHERE i.candidate_id=r.candidate_id
            AND (i.state NOT IN ('INTENT_CREATED', 'RISK_APPROVED', 'PREFLIGHT_PASSED')
                 OR i.idempotency_key<>approval_key(r.candidate_id, r.risk_profile_fingerprint,
                                                   r.safety_snapshot_fingerprint))
        )"""
    )
    with session(db_path) as con:
        certificate_clause = ""
        if certificate_filter is not None:
            con.create_function("certificate_allows",3,certificate_filter,deterministic=True)
            certificate_clause = (
                " AND certificate_allows("
                "COALESCE(NULLIF(CASE WHEN json_valid(c.payload_json) "
                "AND json_type(c.payload_json, '$.instance_id')='text' "
                "THEN json_extract(c.payload_json, '$.instance_id') END, ''), c.strategy_id),"
                "c.strategy_config_fingerprint,c.generated_at_utc)=1"
            )
        con.create_function("approval_key", 3, OrderIntent.derive_idempotency_key, deterministic=True)
        row = con.execute(
            f"""SELECT r.payload_json, c.expires_at_utc AS candidate_expiry, r.expires_at_utc AS risk_expiry
                FROM risk_decisions_v1 r JOIN candidate_decisions c ON c.candidate_id=r.candidate_id
                WHERE {where}{symbol_filter}{certificate_clause}
                ORDER BY json_extract(r.payload_json,'$.composite_score') DESC,
                         json_extract(r.payload_json,'$.timeframe_priority') DESC,
                         CASE WHEN json_extract(r.payload_json,'$.composite_score') IS NULL
                              THEN r.created_at_utc END DESC,
                         c.candidate_id LIMIT 1""",
            (now, now, *symbol_params),
        ).fetchone()
        if row is None and unavailable_reasons is not None:
            blockers = con.execute(
                f"""SELECT DISTINCT CASE
                        WHEN julianday(c.expires_at_utc)<=julianday(?) THEN 'CANDIDATE_EXPIRED'
                        WHEN i.state IN ('REJECTED', 'CANCELLED', 'CLOSED') THEN 'INTENT_TERMINAL'
                        WHEN i.state NOT IN ('INTENT_CREATED', 'RISK_APPROVED', 'PREFLIGHT_PASSED')
                            THEN 'INTENT_ALREADY_DISPATCHED'
                        WHEN julianday(r.expires_at_utc)<=julianday(?) THEN 'APPROVAL_EXPIRED'
                        WHEN i.idempotency_key<>approval_key(r.candidate_id, r.risk_profile_fingerprint,
                                                            r.safety_snapshot_fingerprint)
                            THEN 'INTENT_APPROVAL_MISMATCH'
                    END AS reason
                    FROM risk_decisions_v1 r JOIN candidate_decisions c ON c.candidate_id=r.candidate_id
                    LEFT JOIN order_intents_v1 i ON i.candidate_id=r.candidate_id
                    WHERE r.approved=1 AND (julianday(c.expires_at_utc)>julianday(?)
                        OR julianday(r.expires_at_utc)>julianday(?)){symbol_filter}
                    ORDER BY reason""",
                (now, now, now, now, *symbol_params),
            ).fetchall()
            unavailable_reasons.extend(item["reason"] for item in blockers if item["reason"])
    if row is None:
        return None
    payload = json.loads(row[0])
    for key in ("normalized_volume", "executable_entry", "stop_loss", "take_profit", "projected_loss_account_currency", "margin_required", "conservative_fee_per_lot"):
        if key in payload:
            payload[key] = Decimal(str(payload[key]))
    payload["reason_codes"] = tuple(payload.get("reason_codes") or ())
    payload["expires_at_utc"] = min(
        datetime.fromisoformat(payload["expires_at_utc"]),
        datetime.fromisoformat(row["candidate_expiry"]),
        datetime.fromisoformat(row["risk_expiry"]),
    )
    if payload["expires_at_utc"] <= now_utc:
        if unavailable_reasons is not None:
            unavailable_reasons.append("APPROVAL_EXPIRED")
        return None
    payload["sizing_multiplier"] = Decimal(str(payload.get("sizing_multiplier", "1")))
    if payload.get("level_baseline") is not None:
        payload["level_baseline"] = Decimal(str(payload["level_baseline"]))
    if payload.get("risk_entry") is not None:
        payload["risk_entry"] = Decimal(str(payload["risk_entry"]))
    return BrokerRiskResult(**payload)
