"""Isolated F10 close coordinator; no runtime or service caller.
Wing: code | Topic: manual-watchdog | Updated: 2026-11-21 15:35
"""
from __future__ import annotations

from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from math import isfinite
from pathlib import Path
from typing import Any, Protocol

from forex_ai.execution.locking import (
    LockAcquisitionError,
    dispatch_lock_path,
    file_lock,
)
from forex_ai.execution.manual_close_claim import (
    close_claim_pending,
    DefinitelyNotSent,
    record_definitely_unsent_close,
    claim_close,
    claim_state,
    record_close_ack,
)
from forex_ai.execution.manual_detection import observe_missing_protection
from forex_ai.execution.manual_grace import decide_manual_close
from forex_ai.execution.manual_trade_watchdog import (
    GRACE_SECONDS,
    CLOSE_DISPATCH_SLA_SECONDS,
)


class ManualCloseBroker(Protocol):
    def fingerprint(self) -> str: ...
    # Broker readback may be unavailable; every caller must isinstance-check it
    # and fail closed instead of assuming a list.
    def positions(self) -> list[dict[str, Any]] | None: ...
    def check(self, position: Mapping[str, Any]) -> bool: ...
    def send(self, position: Mapping[str, Any]) -> Mapping[str, Any] | None: ...


def process_manual_close(
    *, db_path: Path, broker: ManualCloseBroker,
    detected: Mapping[str, Any], account_fingerprint: str, now_utc: datetime,
    owned: Callable[[], tuple[set[int], set[str]]],
    clock: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> str:
    """One fake-broker-compatible pass; never signals CLOSED from send ACK.

    No polling, MT5 request building, account binding or runtime activation is
    provided here. Only a future reviewed adapter may supply those proofs.
    """
    try:
        ticket = int(detected["ticket"])
        symbol = str(detected["symbol"])
        magic = int(detected["magic"])
        sl, tp = float(detected["sl"]), float(detected["tp"])
        if ticket <= 0 or not symbol or magic != 0 or not all(isfinite(v) and v >= 0 for v in (sl, tp)):
            return "NOT_APPLICABLE"
        if sl > 0 and tp > 0:
            return "NOT_APPLICABLE"
        if broker.fingerprint() != account_fingerprint:
            return "ACCOUNT_DRIFT"
        owned_tickets, owned_comments = owned()
        comment = str(detected.get("comment") or "")
        if ticket in owned_tickets or (comment and comment in owned_comments):
            return "NOT_APPLICABLE"
        first = observe_missing_protection(db_path, account_fingerprint, ticket, symbol, clock())
        if first is None:
            return "UNVERIFIED"
        if (clock() - first).total_seconds() < GRACE_SECONDS:
            return "GRACE"
        # A tight poll loop must not repeat broker preflight for a ticket that
        # already has a durable claim; only reconciliation can clear it.
        existing = claim_state(db_path, account_fingerprint, ticket)
        if existing is not None:
            return "RECONCILE_REQUIRED"
        with file_lock(dispatch_lock_path(db_path, "controller"), blocking=False):
            if broker.fingerprint() != account_fingerprint:
                return "ACCOUNT_DRIFT"
            rows = broker.positions()
            if not isinstance(rows, list):
                return "UNVERIFIED"
            matches = [p for p in rows if int(p["ticket"]) == ticket]
            if len(matches) != 1:
                return "UNVERIFIED"
            fresh = matches[0]
            if close_claim_pending(db_path, ticket, int(fresh.get("identifier") or 0) or None):
                return "RECONCILE_REQUIRED"
            owned_tickets, owned_comments = owned()
            verdict = decide_manual_close(
                detected=detected, fresh=fresh, first_seen_utc=first,
                now_utc=clock(), owned_tickets=owned_tickets,
                owned_comments=owned_comments,
            )
            if verdict != "CLOSE_ELIGIBLE":
                return verdict
            attach = getattr(broker, "attach_missing", None)
            if callable(attach):
                result = attach(db_path, fresh, account_fingerprint, owned, clock)
                if result is not None:
                    return result
            if not broker.check(fresh):
                return "PREFLIGHT_REJECTED"
            # Owner protection can change during broker preflight; do not use
            # the earlier snapshot to authorize an irreversible CLOSE.
            rechecked_rows = broker.positions()
            if not isinstance(rechecked_rows, list):
                return "UNVERIFIED"
            rechecked = [p for p in rechecked_rows if int(p["ticket"]) == ticket]
            if len(rechecked) != 1:
                return "UNVERIFIED"
            if broker.fingerprint() != account_fingerprint:
                return "ACCOUNT_DRIFT"
            owned_tickets, owned_comments = owned()
            final = decide_manual_close(
                detected=detected, fresh=rechecked[0], first_seen_utc=first,
                now_utc=clock(), owned_tickets=owned_tickets,
                owned_comments=owned_comments,
            )
            if final != "CLOSE_ELIGIBLE":
                return final
            fresh = rechecked[0]
            # Claim is durable before send; any exception/unknown remains blocked.
            claim = claim_close(db_path, account_fingerprint, ticket, symbol,
                                str(fresh["volume"]), clock())
            if claim != "CLAIMED":
                return claim
            send_at = clock()
            try:
                response = broker.send(fresh)
            except DefinitelyNotSent as exc:
                # The adapter has NOT invoked the external close method.
                # Persist the positive proof atomically before allowing retry.
                recorded = record_definitely_unsent_close(
                    db_path, account_fingerprint, ticket, str(exc),
                )
                return "NOT_SENT_VERIFIED" if recorded == "UNSENT_RECORDED" else "UNKNOWN"
            except Exception:  # noqa: BLE001 - broker call may have executed
                return "UNKNOWN"
            ack = record_close_ack(db_path, account_fingerprint, ticket, response)
            if ack != "ACK_RECORDED":
                return "UNKNOWN"
            # SLA is separate from the 100 ms grace. Classify the
            # adapter dispatch attempt timestamp, not the broker ACK time.
            # This is not a measurement of MT5's eventual order_send/close.
            if (send_at - first).total_seconds() > CLOSE_DISPATCH_SLA_SECONDS:
                return "DEADLINE_MISSED"
            return "ACK_NOT_CLOSED"
    except LockAcquisitionError:
        return "CONTROLLER_BUSY"

