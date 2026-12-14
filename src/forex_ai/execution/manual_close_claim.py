"""At-most-once manual close claim; uncertain sends require separate reconciliation.
Wing: code | Topic: manual-watchdog | Updated: 2026-11-21 15:29
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from sqlite3 import Connection
from typing import Any

from forex_ai.execution.manual_close_evidence import assess_close_evidence
from forex_ai.journal.db import session


class DefinitelyNotSent(RuntimeError):
    """Raised ONLY before a broker send has been invoked, with a known reason."""


def claim_close(
    db_path: Path, account_fingerprint: str, ticket: int, symbol: str,
    volume: str, now_utc: datetime, *, position_identifier: int | None = None,
) -> str:
    """Reserve (account,ticket) durably before a broker call, never auto-expire.

    A globally unique ticket prevents an old claim from silently migrating to
    another account. An ACK, partial result or exception cannot release it.
    """
    if not account_fingerprint or not symbol or ticket <= 0 or now_utc.tzinfo is None:
        return "INVALID"
    try:
        quantity = Decimal(volume)
        if not quantity.is_finite() or quantity <= 0:
            return "INVALID"
    except (InvalidOperation, TypeError, ValueError):
        return "INVALID"
    with session(db_path) as con:
        con.execute("""CREATE TABLE IF NOT EXISTS manual_close_claim_v1 (
            ticket INTEGER PRIMARY KEY, account_fingerprint TEXT NOT NULL,
            symbol TEXT NOT NULL, volume TEXT NOT NULL,
            state TEXT NOT NULL, claimed_at_utc TEXT NOT NULL,
            close_order_ticket INTEGER
        )""")
        con.execute("""CREATE TABLE IF NOT EXISTS manual_close_unsent_proofs_v1 (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ticket INTEGER NOT NULL, account_fingerprint TEXT NOT NULL,
            symbol TEXT NOT NULL, volume TEXT NOT NULL,
            claimed_at_utc TEXT NOT NULL, reason TEXT NOT NULL
        )""")
        con.execute("BEGIN IMMEDIATE")
        if _owner_claim_pending_for_lineage(con, position_identifier):
            return "RECONCILE_REQUIRED"
        if position_identifier is not None:
            con.execute("""CREATE TABLE IF NOT EXISTS owner_close_lineage_v1 (
                ticket INTEGER PRIMARY KEY, position_identifier INTEGER NOT NULL
            )""")
            if position_identifier <= 0:
                return "INVALID"
            if con.execute("""SELECT 1 FROM owner_close_lineage_v1 l
                JOIN manual_close_claim_v1 c ON c.ticket=l.ticket
                WHERE c.account_fingerprint=? AND l.position_identifier=?""",
                (account_fingerprint, position_identifier)).fetchone():
                return "RECONCILE_REQUIRED"
        row = con.execute("""SELECT account_fingerprint,symbol,volume FROM manual_close_claim_v1
            WHERE ticket=?""", (ticket,)).fetchone()
        if row is not None:
            if row[0] != account_fingerprint or row[1] != symbol or Decimal(row[2]) != quantity:
                return "IDENTITY_CONFLICT"
            return "RECONCILE_REQUIRED"
        con.execute("""INSERT INTO manual_close_claim_v1
            (ticket,account_fingerprint,symbol,volume,state,claimed_at_utc)
            VALUES(?,?,?,?,?,?)""", (ticket, account_fingerprint, symbol, str(quantity),
                                         "SEND_STARTED", now_utc.isoformat()))
        if position_identifier is not None:
            con.execute("INSERT INTO owner_close_lineage_v1 VALUES (?,?)", (ticket, position_identifier))
    return "CLAIMED"


def record_definitely_unsent_close(
    db_path: Path, account_fingerprint: str, ticket: int, reason: str,
) -> str:
    """Atomically retain positive pre-send proof and free only its unsent claim.

    Must only be called for a DefinitelyNotSent raised *before* calling the
    external broker close method. A timeout, None response or broker exception
    is UNKNOWN and must never take this branch.
    """
    allowed = {
        "PREFLIGHT_MISMATCH", "POSITION_UNAVAILABLE", "POSITION_CHANGED",
        "QUOTE_CHANGED", "QUOTE_UNAVAILABLE", "QUOTE_RECHECK_REJECTED",
        "PREFLIGHT_REJECTED",
    }
    if reason not in allowed or not account_fingerprint or ticket <= 0:
        return "UNVERIFIED"
    with session(db_path) as con:
        con.execute("BEGIN IMMEDIATE")
        row = con.execute("""SELECT account_fingerprint,symbol,volume,state,claimed_at_utc
            FROM manual_close_claim_v1 WHERE ticket=?""", (ticket,)).fetchone()
        if row is None or row[0] != account_fingerprint or row[3] != "SEND_STARTED":
            return "UNVERIFIED"
        con.execute("""INSERT INTO manual_close_unsent_proofs_v1
            (ticket,account_fingerprint,symbol,volume,claimed_at_utc,reason)
            VALUES(?,?,?,?,?,?)""", (ticket, *row[:3], row[4], reason))
        removed = con.execute("""DELETE FROM manual_close_claim_v1
            WHERE ticket=? AND account_fingerprint=? AND state='SEND_STARTED'""",
            (ticket, account_fingerprint))
        if removed.rowcount != 1:
            raise RuntimeError("MANUAL_UNSENT_CLAIM_CHANGED")
        if _owner_position_identifier(con, ticket) is not None:
            con.execute("DELETE FROM owner_close_lineage_v1 WHERE ticket=?", (ticket,))
    return "UNSENT_RECORDED"


def _owner_position_identifier(con: Connection, ticket: int) -> int | None:
    if not con.execute("SELECT 1 FROM sqlite_master WHERE name='owner_close_lineage_v1'").fetchone():
        return None
    row = con.execute("SELECT position_identifier FROM owner_close_lineage_v1 WHERE ticket=?", (ticket,)).fetchone()
    return int(row[0]) if row else None


def close_claim_pending(db_path: Path, ticket: int, position_identifier: int | None = None) -> bool:
    """Fence another automated close while that broker ticket has an unresolved claim."""
    with session(db_path) as con:
        if not con.execute("SELECT 1 FROM sqlite_master WHERE name='manual_close_claim_v1'").fetchone():
            return False
        if con.execute("""SELECT 1 FROM manual_close_claim_v1 WHERE ticket=?
            AND state IN ('SEND_STARTED','ACK')""", (ticket,)).fetchone():
            return True
        return _owner_claim_pending_for_lineage(con, position_identifier)


def _owner_claim_pending_for_lineage(con: Connection, position_identifier: int | None) -> bool:
    if position_identifier is None or not con.execute(
        "SELECT 1 FROM sqlite_master WHERE name='owner_close_lineage_v1'"
    ).fetchone():
        return False
    return con.execute("""SELECT 1 FROM owner_close_lineage_v1 l
        JOIN manual_close_claim_v1 c ON c.ticket=l.ticket
        WHERE l.position_identifier=? AND c.state IN ('SEND_STARTED','ACK')""",
        (position_identifier,)).fetchone() is not None


def owner_close_pending(con: Connection) -> bool:
    """A drain or journal reset cannot discard an unresolved Owner close."""
    if not con.execute("SELECT 1 FROM sqlite_master WHERE name='owner_close_lineage_v1'").fetchone():
        return False
    return con.execute("""SELECT 1 FROM owner_close_lineage_v1 l
        JOIN manual_close_claim_v1 c ON c.ticket=l.ticket
        WHERE c.state IN ('SEND_STARTED','ACK') LIMIT 1""").fetchone() is not None


def record_close_ack(
    db_path: Path, account_fingerprint: str, ticket: int,
    response: Mapping[str, Any] | None,
) -> str:
    """Persist only a complete, broker-accepted ACK for an existing claim.

    No ACK can certify CLOSED; unknown/partial stays SEND_STARTED and quarantined.
    This function must be called only by the worker owning the broker response.
    """
    with session(db_path) as con:
        con.execute("BEGIN IMMEDIATE")
        row = con.execute("SELECT account_fingerprint,volume,state,close_order_ticket FROM manual_close_claim_v1 WHERE ticket=?", (ticket,)).fetchone()
        if row is None:
            return "UNVERIFIED"
        if row[0] != account_fingerprint:
            return "IDENTITY_CONFLICT"
        try:
            if not isinstance(response, Mapping) or int(response["retcode"]) != 10009:
                return "UNVERIFIED"
            order = int(response["order"])
            filled = Decimal(str(response["volume"]))
            if order <= 0 or not filled.is_finite() or filled != Decimal(row[1]):
                return "UNVERIFIED"
        except (KeyError, TypeError, ValueError, InvalidOperation, OverflowError):
            return "UNVERIFIED"
        if row[2] == "ACK":
            return "ACK_RECORDED" if row[3] == order else "UNVERIFIED"
        if row[2] != "SEND_STARTED":
            return "UNVERIFIED"
        con.execute("""UPDATE manual_close_claim_v1 SET state='ACK',close_order_ticket=?
            WHERE ticket=? AND account_fingerprint=? AND state='SEND_STARTED'""",
            (order, ticket, account_fingerprint))
        return "ACK_RECORDED"


def claim_state(
    db_path: Path, account_fingerprint: str, ticket: int,
) -> tuple[str, str, str] | None:
    """Read-only claim lookup so a poll loop skips preflight for a claimed ticket.

    Returns ``(state, symbol, volume)`` or ``None`` when the ticket is unclaimed
    or the claim table does not exist yet (nothing claimed in this journal).
    """
    if ticket <= 0 or not account_fingerprint:
        return None
    with session(db_path) as con:
        row = con.execute(
            """SELECT state,symbol,volume FROM manual_close_claim_v1
               WHERE ticket=? AND account_fingerprint=?""",
            (ticket, account_fingerprint),
        ).fetchone() if con.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='manual_close_claim_v1'"
        ).fetchone() else None
    if row is None:
        return None
    return str(row[0]), str(row[1]), str(row[2])


def pending_close_claims(
    db_path: Path, account_fingerprint: str,
) -> tuple[dict[str, Any], ...]:
    """Read outstanding broker-effect claims for account-bound reconciliation.

    A pending send never expires or becomes eligible for blind retry.
    No claim table exists until the first attempted manual close.
    """
    if not account_fingerprint:
        return ()
    with session(db_path) as con:
        exists = con.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='manual_close_claim_v1'"
        ).fetchone()
        if exists is None:
            return ()
        rows = con.execute(
            """SELECT ticket,symbol,volume,state,claimed_at_utc,close_order_ticket
               FROM manual_close_claim_v1
               WHERE account_fingerprint=?
                 AND state IN ('SEND_STARTED','ACK')
               ORDER BY claimed_at_utc,ticket LIMIT 100""",
            (account_fingerprint,),
        ).fetchall()
    return tuple(dict(row) for row in rows)


def reconcile_close(
    db_path: Path, observed_account_fingerprint: str, ticket: int,
    positions: Sequence[Mapping[str, Any]], deals: Sequence[Mapping[str, Any]],
    history_complete: bool, now_utc: datetime,
) -> str:
    """Project a verified full exit from the persisted ACK and broker readback.

    The caller must prove history completeness and account identity; UNKNOWN
    without a persisted order ID stays quarantined and can never be retried.
    """
    if now_utc.tzinfo is None or ticket <= 0 or not observed_account_fingerprint:
        return "UNVERIFIED"
    with session(db_path) as con:
        con.execute("BEGIN IMMEDIATE")
        row = con.execute(
            """SELECT account_fingerprint,symbol,volume,state,claimed_at_utc,close_order_ticket
               FROM manual_close_claim_v1 WHERE ticket=?""", (ticket,)
        ).fetchone()
        if row is None:
            return "UNVERIFIED"
        if row[0] != observed_account_fingerprint:
            return "IDENTITY_CONFLICT"
        if row[3] == "CLOSED_VERIFIED":
            return "CLOSED_VERIFIED"
        if row[3] != "ACK" or row[5] is None:
            return "UNVERIFIED"
        verdict = assess_close_evidence(
            account_fingerprint=row[0],
            observed_account_fingerprint=observed_account_fingerprint,
            ticket=ticket, symbol=row[1], volume=row[2],
            close_order_ticket=row[5], positions=positions, deals=deals,
            history_complete=history_complete,
            claim_time_utc=datetime.fromisoformat(row[4]),
            position_identifier=_owner_position_identifier(con, ticket),
        )
        if verdict == "CLOSED_VERIFIED":
            con.execute(
                """UPDATE manual_close_claim_v1 SET state='CLOSED_VERIFIED'
                   WHERE ticket=? AND account_fingerprint=? AND state='ACK'""",
                (ticket, observed_account_fingerprint),
            )
        return verdict

def reconcile_unknown_close(
    db_path: Path, observed_account_fingerprint: str, ticket: int,
    positions: Sequence[Mapping[str, Any]],
    deals: Sequence[Mapping[str, Any]], orders: Sequence[Mapping[str, Any]],
    history_complete: bool, now_utc: datetime,
) -> str:
    """Resolve a lost ACK only with one attributable broker order + full exit.

    The close order must carry the claim's exact comment and position lineage,
    symbol, volume and creation time. Missing/multiple orders, partial exits
    or ambiguous history leave the claim SEND_STARTED, never retried.
    """
    if (not history_complete or now_utc.tzinfo is None or ticket <= 0
            or not observed_account_fingerprint):
        return "UNVERIFIED"
    with session(db_path) as con:
        con.execute("BEGIN IMMEDIATE")
        row = con.execute(
            """SELECT account_fingerprint,symbol,volume,state,claimed_at_utc
               FROM manual_close_claim_v1 WHERE ticket=?""", (ticket,),
        ).fetchone()
        if row is None:
            return "UNVERIFIED"
        if row[0] != observed_account_fingerprint:
            return "IDENTITY_CONFLICT"
        if row[3] != "SEND_STARTED":
            return "UNVERIFIED"
        identifier = _owner_position_identifier(con, ticket)
        comment = f"{'OWNER' if identifier is not None else 'WATCHDOG'}:close:{ticket}"
        try:
            claim_time = datetime.fromisoformat(row[4])
            if claim_time.tzinfo is None:
                return "UNVERIFIED"
            expected = Decimal(row[2])
            if not expected.is_finite() or expected <= 0:
                return "UNVERIFIED"
            for position in positions:
                if (int(position["ticket"]) == ticket or (identifier is not None
                        and int(position["identifier"]) == identifier)):
                    return "PARTIAL_OR_OPEN"
            matched_orders: set[int] = set()
            for order in orders:
                if int(order["position_id"]) != (identifier or ticket):
                    continue
                # A broker can truncate arbitrary comments; we never infer
                # identity from an unknown order's price or volume alone.
                if str(order.get("comment") or "") != comment:
                    continue
                placed_ms = int(order["time_setup_msc"])
                if (int(order["magic"]) != 0 or str(order["symbol"]) != row[1]
                        or placed_ms < int(claim_time.timestamp() * 1000)
                        or Decimal(str(order["volume_initial"])) != expected):
                    return "UNVERIFIED"
                order_id = int(order["ticket"])
                if order_id <= 0:
                    return "UNVERIFIED"
                matched_orders.add(order_id)
            if len(matched_orders) != 1:
                return "UNVERIFIED"
            order_id = matched_orders.pop()
        except (KeyError, TypeError, ValueError, OverflowError, InvalidOperation):
            return "UNVERIFIED"
        verdict = assess_close_evidence(
            account_fingerprint=row[0],
            observed_account_fingerprint=observed_account_fingerprint,
            ticket=ticket, symbol=row[1], volume=row[2],
            close_order_ticket=order_id, positions=positions, deals=deals,
            history_complete=history_complete, claim_time_utc=claim_time,
            position_identifier=identifier,
        )
        if verdict == "CLOSED_VERIFIED":
            con.execute(
                """UPDATE manual_close_claim_v1 SET state='CLOSED_VERIFIED',
                       close_order_ticket=?
                   WHERE ticket=? AND account_fingerprint=? AND state='SEND_STARTED'""",
                (order_id, ticket, observed_account_fingerprint),
            )
        return verdict
