"""Group F10 CLOSE dispatch: one eligible-ticket snapshot, parallel broker requests.

MT5 Python has no atomic multi-position order_send(). This coordinates a
batch of independently attributable close requests, never a close-all GUI
operation which could also liquidate protected or strategy-owned positions.
"""
from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime
from math import isfinite
from pathlib import Path
from typing import Any

from forex_ai.execution.locking import (
    LockAcquisitionError, dispatch_lock_path, file_lock,
)
from forex_ai.execution.manual_close_claim import (
    claim_close, claim_state, record_close_ack, record_definitely_unsent_close,
    close_claim_pending,
)
from forex_ai.execution.manual_detection import observe_missing_protection
from forex_ai.execution.manual_grace import decide_manual_close
from forex_ai.execution.manual_trade_watchdog import GRACE_SECONDS, CLOSE_DISPATCH_SLA_SECONDS
from forex_ai.journal.db import session


def _candidate(
    row: Mapping[str, Any],
    owned_tickets: set[int],
    owned_comments: set[str],
) -> bool:
    """A manual, unprotected, valid current broker position."""
    try:
        ticket = int(row["ticket"])
        symbol = str(row["symbol"])
        side = int(row["type"])
        magic = int(row["magic"])
        volume = float(row["volume"])
        sl, tp = float(row["sl"]), float(row["tp"])
        comment = str(row.get("comment") or "")
        return (
            ticket > 0 and bool(symbol) and side in (0, 1)
            and magic == 0 and isfinite(volume) and volume > 0
            and isfinite(sl) and sl >= 0 and isfinite(tp) and tp >= 0
            and not (sl > 0 and tp > 0)
            and ticket not in owned_tickets
            and not (comment and comment in owned_comments)
        )
    except (KeyError, TypeError, ValueError, OverflowError):
        return False


def _bulk_anchor(
    db_path: Path, account_fingerprint: str,
    now_utc: datetime | None,
) -> datetime | None:
    """Durable FIRST batch detection, not last-ticket first_seen.

    A pending window survives the initiating ticket becoming protected,
    disappearing, or a watchdog restart. Never reset the original T0 by
    discovering another ticket.
    """
    with session(db_path) as con:
        con.execute("""CREATE TABLE IF NOT EXISTS manual_bulk_window_v1 (
            account_fingerprint TEXT PRIMARY KEY,
            first_seen_utc TEXT NOT NULL
        )""")
        con.execute("BEGIN IMMEDIATE")
        row = con.execute(
            "SELECT first_seen_utc FROM manual_bulk_window_v1 "
            "WHERE account_fingerprint=?",
            (account_fingerprint,),
        ).fetchone()
        if row is not None:
            return datetime.fromisoformat(row[0])
        if now_utc is None or now_utc.tzinfo is None:
            return None
        first = now_utc.astimezone(UTC)
        con.execute(
            "INSERT INTO manual_bulk_window_v1 "
            "(account_fingerprint, first_seen_utc) VALUES(?,?)",
            (account_fingerprint, first.isoformat()),
        )
        return first


def _clear_bulk_anchor(
    db_path: Path, account_fingerprint: str, first_seen_utc: datetime,
) -> None:
    """Clear only the exact completed window; claimed tickets stay reserved."""
    with session(db_path) as con:
        con.execute("BEGIN IMMEDIATE")
        con.execute(
            "DELETE FROM manual_bulk_window_v1 "
            "WHERE account_fingerprint=? AND first_seen_utc=?",
            (account_fingerprint, first_seen_utc.isoformat()),
        )


def process_manual_close_batch(
    *, db_path: Path, broker: Any,
    detected_rows: Sequence[Mapping[str, Any]],
    account_fingerprint: str,
    owned: Callable[[], tuple[set[int], set[str]]],
    clock: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> tuple[str, ...]:
    """T0 first missing SL/TP -> T0+100ms fresh scan -> protect before fallback close.

    The deadline is for the logical GROUP, never reset or delayed by a later
    ticket. A follower appearing only in the deadline readback is included
    immediately, without waiting for its own 100 ms grace.

    Each ticket is still claimed and checked independently before order_send;
    broker multi-ticket atomicity is not claimed.
    """
    results: list[str] = []
    if not account_fingerprint:
        return ("ACCOUNT_UNBOUND",)
    try:
        if broker.fingerprint() != account_fingerprint:
            return ("ACCOUNT_DRIFT",)
        owned_tickets, owned_comments = owned()
    except Exception:
        return ("OWNERSHIP_OR_ACCOUNT_UNAVAILABLE",)

    initial_by_ticket: dict[int, dict[str, Any]] = {}
    earliest_valid: datetime | None = None
    for raw in detected_rows:
        if not _candidate(raw, owned_tickets, owned_comments):
            continue
        ticket = int(raw["ticket"])
        if ticket in initial_by_ticket:
            continue
        initial_by_ticket[ticket] = dict(raw)
        try:
            if claim_state(db_path, account_fingerprint, ticket) is not None:
                results.append(f"BULK:{ticket}:RECONCILE_REQUIRED")
                continue
            detected_at = clock()
            observed = observe_missing_protection(
                db_path, account_fingerprint, ticket,
                str(raw["symbol"]), detected_at,
            )
            if observed is None:
                results.append(f"BULK:{ticket}:DETECTION_UNVERIFIED")
                continue
            if earliest_valid is None:
                # T0 is the FIRST qualifying detection, captured before
                # SQLite work. Later tickets do not move this deadline.
                earliest_valid = detected_at
        except Exception:
            results.append(f"BULK:{ticket}:DETECTION_ERROR")

    try:
        anchor = _bulk_anchor(db_path, account_fingerprint, earliest_valid)
    except Exception:
        return tuple(results + ["BULK:WINDOW_UNAVAILABLE"])
    if anchor is None:
        return tuple(results)
    try:
        elapsed = (clock() - anchor).total_seconds()
    except Exception:
        return tuple(results + ["BULK:CLOCK_UNVERIFIED"])
    if elapsed < GRACE_SECONDS:
        return tuple(results + ["GRACE"])

    # The timer has expired ONCE. Re-read ALL current positions under the
    # controller lock, rather than dispatching the T0 candidate list.
    try:
        with file_lock(dispatch_lock_path(db_path, "controller"), blocking=False):
            if broker.fingerprint() != account_fingerprint:
                return tuple(results + ["BULK:ACCOUNT_DRIFT"])
            live_rows = broker.positions()
            if not isinstance(live_rows, list):
                return tuple(results + ["BULK:POSITIONS_UNAVAILABLE"])
            latest_tickets, latest_comments = owned()
            live_by_ticket: dict[int, list[Mapping[str, Any]]] = {}
            for row in live_rows:
                try:
                    live_by_ticket.setdefault(int(row["ticket"]), []).append(row)
                except (KeyError, TypeError, ValueError, OverflowError):
                    continue
            batch: list[dict[str, Any]] = []
            eligible: list[dict[str, Any]] = []
            first_by_ticket: dict[int, datetime] = {}
            for ticket, matches in live_by_ticket.items():
                if len(matches) != 1:
                    results.append(f"BULK:{ticket}:AMBIGUOUS_TICKET")
                    continue
                fresh = matches[0]
                if not _candidate(fresh, latest_tickets, latest_comments):
                    continue
                # Initiators are compared to the initial observation; a newly
                # opened follower has only its fresh broker-verified identity.
                observed = initial_by_ticket.get(ticket, dict(fresh))
                verdict = decide_manual_close(
                    detected=observed, fresh=fresh, first_seen_utc=anchor,
                    now_utc=clock(), owned_tickets=latest_tickets,
                    owned_comments=latest_comments,
                )
                if verdict != "CLOSE_ELIGIBLE":
                    results.append(f"BULK:{ticket}:{verdict}")
                    continue
                if (claim_state(db_path, account_fingerprint, ticket) is not None
                        or close_claim_pending(db_path, ticket, int(fresh.get("identifier") or 0) or None)):
                    if f"BULK:{ticket}:RECONCILE_REQUIRED" not in results:
                        results.append(f"BULK:{ticket}:RECONCILE_REQUIRED")
                    continue
                recorded = observe_missing_protection(
                    db_path, account_fingerprint, ticket, str(fresh["symbol"]),
                    clock(),
                )
                if recorded is None:
                    results.append(f"BULK:{ticket}:DETECTION_UNVERIFIED")
                    continue
                eligible.append(dict(fresh))
            attach = getattr(broker, "attach_many", None)
            outcomes = (attach(db_path, eligible, account_fingerprint, owned, clock)
                        if callable(attach) else [None] * len(eligible))
            if len(outcomes) != len(eligible):
                return tuple(results + ["BULK:PROTECTION_UNVERIFIED"])
            for fresh, result in zip(eligible, outcomes, strict=True):
                ticket = int(fresh["ticket"])
                if result is not None:
                    results.append(f"BULK:{ticket}:{result}")
                    continue
                claimed = claim_close(
                    db_path, account_fingerprint, ticket, str(fresh["symbol"]),
                    str(fresh["volume"]), clock(),
                )
                if claimed != "CLAIMED":
                    results.append(f"BULK:{ticket}:{claimed}")
                    continue
                batch.append(dict(fresh))
                first_by_ticket[ticket] = anchor
            if not batch:
                _clear_bulk_anchor(db_path, account_fingerprint, anchor)
                return tuple(results)
            # send_many performs fresh per-ticket preflight and identity
            # confirmation on independent MT5 sessions, then fan-outs close
            # requests. There is NO single atomic broker operation.
            try:
                responses = broker.send_many(batch, account_fingerprint)
                response_by_ticket = {
                    int(item["ticket"]): item for item in responses
                } if isinstance(responses, (list, tuple)) else {}
            except Exception:
                response_by_ticket = {}

            for requested in batch:
                ticket = int(requested["ticket"])
                item = response_by_ticket.get(ticket)
                if not isinstance(item, dict):
                    results.append(f"BULK:{ticket}:UNKNOWN")
                    continue
                status = item.get("status")
                if status == "NOT_SENT":
                    proof = record_definitely_unsent_close(
                        db_path, account_fingerprint, ticket,
                        str(item.get("reason") or ""),
                    )
                    results.append(
                        f"BULK:{ticket}:NOT_SENT_VERIFIED"
                        if proof == "UNSENT_RECORDED"
                        else f"BULK:{ticket}:UNKNOWN"
                    )
                    continue
                if status != "ACK":
                    results.append(f"BULK:{ticket}:UNKNOWN")
                    continue
                ack = record_close_ack(
                    db_path, account_fingerprint, ticket, item.get("response"),
                )
                if ack != "ACK_RECORDED":
                    results.append(f"BULK:{ticket}:UNKNOWN")
                    continue
                try:
                    sent_at = datetime.fromisoformat(str(item["send_attempt_utc"]))
                    late = (
                        sent_at - first_by_ticket[ticket]
                    ).total_seconds() > CLOSE_DISPATCH_SLA_SECONDS
                except (KeyError, ValueError, TypeError):
                    late = True  # Missing timing is not proof of SLA success
                results.append(
                    f"BULK:{ticket}:DEADLINE_MISSED"
                    if late else f"BULK:{ticket}:ACK_NOT_CLOSED"
                )
            _clear_bulk_anchor(db_path, account_fingerprint, anchor)
            return tuple(results)
    except LockAcquisitionError:
        return tuple(results + ["BULK:CONTROLLER_BUSY"])
    except Exception:
        return tuple(results + ["BULK:INFRASTRUCTURE_ERROR"])
