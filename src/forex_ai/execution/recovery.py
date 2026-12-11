"""Account-bound crash recovery for INFLIGHT and OPEN risk reservations and dispatch claims.

Wing: execution | Topic: recovery | Updated: 2026-11-11 12:30

Never releases an INFLIGHT reservation purely on TTL expiry. Recovery requires
account identity binding and branches strictly on durable dispatch evidence plus
broker readback truth:
1. Matching live broker position/working order -> promote INFLIGHT -> OPEN and
   reconcile intent/claim idempotently.
2. Broker terminated order with zero fill -> mark cancelled and release.
3. Objective never-sent proof (crashed after mark_inflight, before SEND_STARTED)
   -> release unsent claim and release reservation.
4. Send started / unknown outcome with absent broker readback -> keep INFLIGHT
   quarantined and log INFLIGHT_RECOVERY_QUARANTINED (never free capacity blindly).
"""
from __future__ import annotations

import sqlite3
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any, Mapping, Sequence

from forex_ai.execution.claims import (
    ClaimConflictError,
    ClaimState,
    ExecutionClaim,
    cas_transition_claim,
    ensure_claims_schema,
    load_claim_by_candidate,
    release_unsent_claim,
)
from forex_ai.execution.locking import dispatch_lock_path, file_lock
from forex_ai.execution.mt5 import intent_comment
from forex_ai.execution.reconcile import reconcile_intent
from forex_ai.execution.state import ExecutionState, OrderIntent
from forex_ai.journal.db import log_audit_event
from forex_ai.journal.integration_repository import SQLiteIntentRepository
from forex_ai.mt5.contracts import BrokerDeal, BrokerOrder, BrokerPosition, SymbolContract
from forex_ai.risk.reservations import ReservationState, RiskReservation, RiskReservationStore

UTC = timezone.utc
# FILLED is historical, but is never zero-fill cancellation evidence.
_TERMINAL_ORDER_STATES = frozenset({2, 5, 6})
_NONWORKING_ORDER_STATES = _TERMINAL_ORDER_STATES | {4}
_PRE_SEND_INTENT_STATES = frozenset({
    ExecutionState.INTENT_CREATED.value,
    ExecutionState.RISK_APPROVED.value,
    ExecutionState.PREFLIGHT_PASSED.value,
})
_TERMINAL_INTENT_STATES = frozenset({
    ExecutionState.REJECTED.value,
    ExecutionState.CANCELLED.value,
    ExecutionState.CLOSED.value,
})


@dataclass(frozen=True)
class ReservationRecoveryReport:
    """Structured outcome of account-scoped reservation/claim crash recovery."""

    account_fingerprint: str
    expired_pending: int
    promoted_open: tuple[str, ...]
    released: tuple[str, ...]
    quarantined: tuple[str, ...]
    reconciled_intents: tuple[str, ...]

    @property
    def degraded(self) -> bool:
        return bool(self.quarantined)


def _table_exists(con: sqlite3.Connection, name: str) -> bool:
    row = con.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
        (name,),
    ).fetchone()
    return row is not None


def _has_send_proof(
    con: sqlite3.Connection,
    *,
    claim: ExecutionClaim | None,
    intent: OrderIntent | None,
) -> bool:
    if claim is not None and claim.state not in {ClaimState.CLAIMED, ClaimState.RELEASED, ClaimState.REJECTED, ClaimState.CANCELLED}:
        return True
    if intent is None:
        return False
    if intent.state.value not in _PRE_SEND_INTENT_STATES and intent.state.value not in _TERMINAL_INTENT_STATES:
        return True
    if _table_exists(con, "execution_transitions_v1"):
        row = con.execute(
            "SELECT 1 FROM execution_transitions_v1 "
            "WHERE intent_id=? AND to_state NOT IN ('INTENT_CREATED','RISK_APPROVED','PREFLIGHT_PASSED','REJECTED','CANCELLED') LIMIT 1",
            (intent.intent_id,),
        ).fetchone()
        if row is not None:
            return True
    if _table_exists(con, "execution_mutations_v1"):
        row = con.execute(
            "SELECT 1 FROM execution_mutations_v1 "
            "WHERE intent_id=? AND operation_type='ENTRY' AND state NOT IN ('CREATED','PREFLIGHT_PASSED','REJECTED','CANCELLED') LIMIT 1",
            (intent.intent_id,),
        ).fetchone()
        if row is not None:
            return True
    if _table_exists(con, "execution_broker_events_v1"):
        row = con.execute(
            "SELECT 1 FROM execution_broker_events_v1 "
            "WHERE intent_id=? AND phase='SEND' AND outcome_class <> 'REJECTED' LIMIT 1",
            (intent.intent_id,),
        ).fetchone()
        if row is not None:
            return True
    return False


def _match_broker_artifacts(
    res: RiskReservation,
    claim: ExecutionClaim | None,
    intent: OrderIntent | None,
    *,
    orders: Sequence[BrokerOrder],
    deals: Sequence[BrokerDeal],
    positions: Sequence[BrokerPosition],
) -> tuple[BrokerOrder | None, BrokerPosition | None, tuple[BrokerDeal, ...], tuple[BrokerDeal, ...]]:
    expected_comment = intent_comment(intent.intent_id) if intent is not None else None
    order_ticket = (
        res.broker_order_ticket
        or (claim.broker_order_ticket if claim else None)
        or (intent.broker_order_ticket if intent else None)
    )
    pos_ticket = (
        res.broker_position_ticket
        or (claim.broker_position_ticket if claim else None)
        or (intent.broker_position_ticket if intent else None)
    )

    matched_order = next(
        (
            o for o in orders
            if o.symbol == res.broker_symbol and (
                (order_ticket is not None and o.ticket == order_ticket)
                or (order_ticket is None and expected_comment is not None and o.comment == expected_comment)
            )
        ),
        None,
    )
    if order_ticket is None and matched_order is not None:
        order_ticket = matched_order.ticket

    matched_pos = next(
        (
            p for p in positions
            if p.symbol == res.broker_symbol and p.side == res.side and (
                (pos_ticket is not None and p.ticket == pos_ticket)
                or (expected_comment is not None and p.comment == expected_comment)
            )
        ),
        None,
    )
    entry_deals = tuple(
        d for d in deals
        if d.symbol == res.broker_symbol and (
            (d.entry in (0, None) and order_ticket is not None and d.order == order_ticket)
            or (d.entry == 0 and pos_ticket is not None and d.position_id == pos_ticket)
        )
    )
    deal_positions = {d.position_id for d in entry_deals if d.position_id}
    if pos_ticket is None and len(deal_positions) == 1:
        pos_ticket = next(iter(deal_positions))
    if matched_pos is None and pos_ticket is not None:
        matched_pos = next(
            (
                p for p in positions
                if p.ticket == pos_ticket and p.symbol == res.broker_symbol and p.side == res.side
            ),
            None,
        )
    exit_deals = tuple(
        d for d in deals
        if d.symbol == res.broker_symbol and d.entry == 1 and pos_ticket is not None and d.position_id == pos_ticket
    )
    return matched_order, matched_pos, entry_deals, exit_deals


def _find_intent_for_candidate(
    con: sqlite3.Connection,
    repo: SQLiteIntentRepository,
    *,
    claim: ExecutionClaim | None,
    candidate_id: str,
) -> OrderIntent | None:
    if claim is not None:
        found = repo.get(claim.intent_id)
        if found is not None:
            return found
    if not _table_exists(con, "order_intents_v1"):
        return None
    row = con.execute(
        "SELECT intent_id FROM order_intents_v1 WHERE candidate_id=? ORDER BY created_at_utc DESC LIMIT 1",
        (candidate_id,),
    ).fetchone()
    if row is None:
        return None
    return repo.get(str(row["intent_id"]))


def _position_fully_closed(
    res: RiskReservation, claim: ExecutionClaim | None, intent: OrderIntent | None,
    *, orders: Sequence[BrokerOrder], deals: Sequence[BrokerDeal],
    positions: Sequence[BrokerPosition],
) -> bool:
    """Require a complete, single-entry-order position lifecycle before releasing capacity."""
    anchors = tuple(anchor for anchor in (res, claim, intent) if anchor is not None)
    order_tickets = {anchor.broker_order_ticket for anchor in anchors if anchor.broker_order_ticket}
    position_tickets = {anchor.broker_position_ticket for anchor in anchors if anchor.broker_position_ticket}
    if len(order_tickets) != 1 or len(position_tickets) > 1:
        return False
    order_ticket = next(iter(order_tickets))
    entry_positions = {deal.position_id for deal in deals if deal.order == order_ticket and deal.entry == 0}
    if len(entry_positions) != 1 or (position_tickets and position_tickets != entry_positions):
        return False
    pos_ticket = next(iter(entry_positions))
    if not pos_ticket or any(pos.ticket == pos_ticket or pos.identifier == pos_ticket for pos in positions):
        return False
    order_rows = {order for order in orders if order.ticket == order_ticket}
    if len(order_rows) > 1 or any(order.symbol != res.broker_symbol or order.state not in _NONWORKING_ORDER_STATES
                                  for order in order_rows):
        return False

    tickets = {deal.ticket for deal in deals if deal.order == order_ticket or deal.position_id == pos_ticket}
    unique = {deal.ticket: deal for deal in deals if deal.ticket in tickets}
    if any(unique[deal.ticket] != deal for deal in deals if deal.ticket in tickets):
        return False
    entered = remaining = Decimal(0)
    for deal in sorted(unique.values(), key=lambda deal: (deal.time_msc, deal.ticket)):
        if deal.position_id != pos_ticket or deal.symbol != res.broker_symbol:
            return False
        volume = Decimal(str(deal.volume))
        if not volume.is_finite() or volume <= 0:
            return False
        if deal.entry == 0 and deal.order == order_ticket:
            if entered and not remaining:
                return False  # a new position lifecycle under the same identifier
            entered += volume
            remaining += volume
        elif deal.entry == 1 and deal.order > 0 and deal.order != order_ticket and volume <= remaining:
            remaining -= volume
        else:
            return False
    # A terminal order can still have partial fills: reconcile its executed
    # lots with deal history before relying on a smaller-than-approved total.
    terminal_partial = any(
        order.state in _TERMINAL_ORDER_STATES
        and Decimal(str(order.volume_initial)) == res.volume
        and Decimal(str(order.volume_current)) == res.volume - entered
        for order in order_rows
    )
    return (remaining == 0 and 0 < entered <= res.volume
            and (entered == res.volume or terminal_partial)
            and (intent is None or entered >= intent.filled_volume))


def _sync_claim_state(
    db_path: Path,
    claim: ExecutionClaim | None,
    *,
    target_state: ClaimState,
    now_utc: datetime,
    reason: str,
    broker_order_ticket: int | None = None,
    broker_position_ticket: int | None = None,
) -> None:
    if claim is None or claim.state is target_state:
        return
    if claim.state in {ClaimState.RELEASED, ClaimState.CLOSED, ClaimState.REJECTED, ClaimState.CANCELLED}:
        return
    try:
        cas_transition_claim(
            db_path,
            claim.claim_id,
            expected_states=(claim.state,),
            target_state=target_state,
            now_utc=now_utc,
            reason=reason,
            broker_order_ticket=broker_order_ticket,
            broker_position_ticket=broker_position_ticket,
        )
    except ClaimConflictError:
        pass


def reconcile_account_reservations_and_claims(
    db_path: Path,
    *,
    account_fingerprint: str,
    orders: Sequence[BrokerOrder] = (),
    deals: Sequence[BrokerDeal] = (),
    positions: Sequence[BrokerPosition] = (),
    contracts: Mapping[str, SymbolContract] | None = None,
    now_utc: datetime | None = None,
) -> ReservationRecoveryReport:
    """Reconcile PENDING, INFLIGHT, and OPEN reservations strictly for one bound account.

    Updated: 2026-11-11 12:30
    """
    if not account_fingerprint:
        raise ValueError("ACCOUNT_FINGERPRINT_REQUIRED")
    now = (now_utc or datetime.now(UTC)).astimezone(UTC)
    ensure_claims_schema(db_path)
    store = RiskReservationStore(db_path)
    repo = SQLiteIntentRepository(db_path)
    contract_map = dict(contracts or {})

    promoted_open: list[str] = []
    released: list[str] = []
    quarantined: list[str] = []
    reconciled_intents: list[str] = []

    with file_lock(dispatch_lock_path(Path(db_path), "controller"), exclusive=True, timeout_seconds=5.0):
        expired_pending = store.expire_stale_pending(now_utc=now, account_fingerprint=account_fingerprint)
        inflight_rows = store.list_active_reservations(
            account_fingerprint, states=(ReservationState.INFLIGHT.value,)
        )

        with closing(sqlite3.connect(str(db_path), timeout=10.0)) as con:
            con.row_factory = sqlite3.Row
            for res in inflight_rows:
                claim = load_claim_by_candidate(db_path, account_fingerprint, res.candidate_id)
                intent = _find_intent_for_candidate(con, repo, claim=claim, candidate_id=res.candidate_id)
                matched_order, matched_pos, entry_deals, exit_deals = _match_broker_artifacts(
                    res, claim, intent, orders=orders, deals=deals, positions=positions
                )

                # Reconcile intent against broker truth first if intent exists
                if intent is not None and intent.state not in {
                    ExecutionState.REJECTED,
                    ExecutionState.CANCELLED,
                    ExecutionState.CLOSED,
                }:
                    rec = reconcile_intent(
                        intent,
                        orders=tuple(orders),
                        deals=tuple(deals),
                        positions=tuple(positions),
                        contract=contract_map.get(intent.symbol),
                    )
                    for step in rec.transition_path:
                        repo.save(step)
                    if rec.transition_path:
                        reconciled_intents.append(intent.intent_id)
                    intent = rec.intent

                # Branch 1: Live broker position exists -> promote INFLIGHT -> OPEN
                if matched_pos is not None:
                    ord_tk = matched_order.ticket if matched_order else (intent.broker_order_ticket if intent else res.broker_order_ticket)
                    store.mark_open(
                        res.reservation_id,
                        account_fingerprint=account_fingerprint,
                        now_utc=now,
                        broker_order_ticket=ord_tk,
                        broker_position_ticket=matched_pos.ticket,
                    )
                    target_claim = ClaimState.FILLED
                    if intent is not None and intent.state in {
                        ExecutionState.FILLED,
                        ExecutionState.PROTECTION_VERIFIED,
                        ExecutionState.RECONCILED,
                    }:
                        target_claim = ClaimState(intent.state.value)
                    _sync_claim_state(
                        db_path,
                        claim,
                        target_state=target_claim,
                        now_utc=now,
                        reason="INFLIGHT_RECOVERED_TO_OPEN",
                        broker_order_ticket=ord_tk,
                        broker_position_ticket=matched_pos.ticket,
                    )
                    promoted_open.append(res.reservation_id)
                    log_audit_event(
                        db_path,
                        event_type="INFLIGHT_RECOVERED_TO_OPEN",
                        source="execution_reconciler",
                        symbol=res.broker_symbol,
                        entity_id=res.reservation_id,
                        payload={
                            "account_fingerprint": account_fingerprint,
                            "candidate_id": res.candidate_id,
                            "intent_id": intent.intent_id if intent else None,
                            "broker_position_ticket": matched_pos.ticket,
                            "broker_order_ticket": ord_tk,
                        },
                    )
                    continue

                # Branch 2: Entry fill + exit deal observed (opened & already closed before recovery)
                if exit_deals:
                    if not _position_fully_closed(res, claim, intent, orders=orders, deals=deals, positions=positions):
                        quarantined.append(res.reservation_id)
                        continue
                    if intent is not None and intent.state not in {ExecutionState.CLOSED, ExecutionState.CANCELLED, ExecutionState.REJECTED}:
                        closed = intent.transition(ExecutionState.CLOSED, reason="BROKER_CLOSED_ON_RECOVERY")
                        repo.save(closed)
                        reconciled_intents.append(intent.intent_id)
                    store.release(
                        res.reservation_id,
                        account_fingerprint=account_fingerprint,
                        now_utc=now,
                        reason="BROKER_FILLED_AND_CLOSED_ON_READBACK",
                    )
                    _sync_claim_state(
                        db_path,
                        claim,
                        target_state=ClaimState.CLOSED,
                        now_utc=now,
                        reason="BROKER_FILLED_AND_CLOSED_ON_READBACK",
                    )
                    released.append(res.reservation_id)
                    continue

                if matched_order is not None and matched_order.state == 4:
                    # Filled history without live position or complete closure proof
                    # cannot establish a working order or zero-fill cancellation.
                    quarantined.append(res.reservation_id)
                    continue

                # Branch 3: Working pending/accepted order still live on broker
                if matched_order is not None and matched_order.state not in _TERMINAL_ORDER_STATES:
                    store.mark_open(
                        res.reservation_id,
                        account_fingerprint=account_fingerprint,
                        now_utc=now,
                        broker_order_ticket=matched_order.ticket,
                        broker_position_ticket=None,
                    )
                    _sync_claim_state(
                        db_path,
                        claim,
                        target_state=ClaimState.ACCEPTED,
                        now_utc=now,
                        reason="BROKER_WORKING_ORDER_ON_READBACK",
                        broker_order_ticket=matched_order.ticket,
                    )
                    promoted_open.append(res.reservation_id)
                    continue

                # Branch 4: Broker order confirmed terminated with zero fills
                if (matched_order is not None and matched_order.state in _TERMINAL_ORDER_STATES
                        and not (entry_deals or res.broker_position_ticket or (claim and claim.broker_position_ticket)
                                 or (intent and (intent.filled_volume or intent.broker_position_ticket)))):
                    if intent is not None and intent.state not in _TERMINAL_INTENT_STATES:
                        if intent.state in {ExecutionState.SEND_STARTED, ExecutionState.UNKNOWN}:
                            acc = intent.transition(ExecutionState.ACCEPTED, broker_order_ticket=matched_order.ticket, reason="BROKER_ORDER_TERMINATED")
                            repo.save(acc)
                            intent = acc
                        if intent.state is ExecutionState.ACCEPTED:
                            canc = intent.transition(ExecutionState.CANCELLED, reason="BROKER_ORDER_TERMINATED")
                            repo.save(canc)
                            reconciled_intents.append(intent.intent_id)
                    store.release(
                        res.reservation_id,
                        account_fingerprint=account_fingerprint,
                        now_utc=now,
                        reason="BROKER_ORDER_TERMINATED_NO_FILL",
                    )
                    _sync_claim_state(
                        db_path,
                        claim,
                        target_state=ClaimState.CANCELLED,
                        now_utc=now,
                        reason="BROKER_ORDER_TERMINATED_NO_FILL",
                        broker_order_ticket=matched_order.ticket,
                    )
                    released.append(res.reservation_id)
                    continue

                # Branch 5: Intent already terminal with zero live position/order
                if (intent is not None and intent.state in {ExecutionState.CANCELLED, ExecutionState.REJECTED}
                        and not intent.filled_volume and not entry_deals
                        and not (res.broker_position_ticket or intent.broker_position_ticket
                                 or (claim and claim.broker_position_ticket))):
                    reason = intent.last_reason or f"INTENT_{intent.state.value}"
                    if claim is not None and claim.state is ClaimState.CLAIMED:
                        release_unsent_claim(db_path, claim.claim_id, now_utc=now, reason=reason)
                    else:
                        _sync_claim_state(
                            db_path,
                            claim,
                            target_state=ClaimState(intent.state.value),
                            now_utc=now,
                            reason=reason,
                        )
                    store.release(
                        res.reservation_id,
                        account_fingerprint=account_fingerprint,
                        now_utc=now,
                        reason=reason,
                    )
                    released.append(res.reservation_id)
                    continue

                # An entry fill or persisted position link survives missing readback.
                if (entry_deals or res.broker_position_ticket or (claim and claim.broker_position_ticket)
                        or (intent and (intent.filled_volume or intent.broker_position_ticket))):
                    quarantined.append(res.reservation_id)
                    continue

                # Branch 6: No live broker artifact found -> inspect send proof
                sent_proof = _has_send_proof(con, claim=claim, intent=intent)
                if not sent_proof:
                    if claim is not None and claim.state is ClaimState.CLAIMED:
                        try:
                            release_unsent_claim(
                                db_path,
                                claim.claim_id,
                                now_utc=now,
                                reason="RECOVERED_UNSENT_INFLIGHT",
                            )
                        except ClaimConflictError:
                            pass
                    store.release(
                        res.reservation_id,
                        account_fingerprint=account_fingerprint,
                        now_utc=now,
                        reason="RECOVERED_UNSENT_INFLIGHT",
                    )
                    released.append(res.reservation_id)
                    log_audit_event(
                        db_path,
                        event_type="INFLIGHT_RECOVERED_UNSENT_RELEASED",
                        source="execution_reconciler",
                        symbol=res.broker_symbol,
                        entity_id=res.reservation_id,
                        payload={
                            "account_fingerprint": account_fingerprint,
                            "candidate_id": res.candidate_id,
                            "intent_id": intent.intent_id if intent else None,
                        },
                    )
                else:
                    # Send was initiated or outcome unknown without broker evidence -> QUARANTINE!
                    quarantined.append(res.reservation_id)
                    log_audit_event(
                        db_path,
                        event_type="INFLIGHT_RECOVERY_QUARANTINED",
                        source="execution_reconciler",
                        symbol=res.broker_symbol,
                        entity_id=res.reservation_id,
                        payload={
                            "account_fingerprint": account_fingerprint,
                            "candidate_id": res.candidate_id,
                            "intent_id": intent.intent_id if intent else None,
                            "claim_state": claim.state.value if claim else None,
                            "intent_state": intent.state.value if intent else None,
                            "reason": "SEND_STARTED_OR_UNKNOWN_WITHOUT_BROKER_READBACK",
                        },
                    )

            # Account-scoped OPEN reservation cleanup
            open_rows = store.list_active_reservations(
                account_fingerprint, states=(ReservationState.OPEN.value,)
            )
            for res in open_rows:
                claim = load_claim_by_candidate(db_path, account_fingerprint, res.candidate_id)
                intent = _find_intent_for_candidate(con, repo, claim=claim, candidate_id=res.candidate_id)
                matched_order, matched_pos, entry_deals, exit_deals = _match_broker_artifacts(
                    res, claim, intent, orders=orders, deals=deals, positions=positions)
                if matched_pos is not None or (matched_order is not None and matched_order.state not in _NONWORKING_ORDER_STATES):
                    continue
                if _position_fully_closed(res, claim, intent, orders=orders, deals=deals, positions=positions):
                    reason = "BROKER_POSITION_CLOSED_ON_READBACK"
                elif (matched_order is not None and matched_order.state in _TERMINAL_ORDER_STATES
                      and not (entry_deals or exit_deals or res.broker_position_ticket
                               or (claim and claim.broker_position_ticket)
                               or (intent and (intent.broker_position_ticket or intent.filled_volume)))):
                    reason = "BROKER_ORDER_TERMINATED_NO_FILL"
                else:
                    quarantined.append(res.reservation_id)
                    continue
                store.release(res.reservation_id, account_fingerprint=account_fingerprint, now_utc=now, reason=reason)
                released.append(res.reservation_id)

    return ReservationRecoveryReport(
        account_fingerprint=account_fingerprint,
        expired_pending=expired_pending,
        promoted_open=tuple(dict.fromkeys(promoted_open)),
        released=tuple(dict.fromkeys(released)),
        quarantined=tuple(dict.fromkeys(quarantined)),
        reconciled_intents=tuple(dict.fromkeys(reconciled_intents)),
    )
