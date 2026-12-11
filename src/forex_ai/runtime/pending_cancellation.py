"""Account-bound expiry cancellation using the existing durable mutation lifecycle.

This adapter never releases risk on an ACK. All broker calls are supplied by the
caller; tests use an in-memory broker. No terminal connection is opened on import.
"""
from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping

from forex_ai.execution.claims import (
    MutationOperation, MutationState, list_mutations_for_intent, load_claim_by_intent,
    load_lifecycle_record, upsert_lifecycle_anchor,
)
from forex_ai.execution.fences import FenceContext
from forex_ai.execution.lifecycle import (
    BrokerReadbackSnapshot, DurableExecutionLifecycle, EmergencyReduceOnlyAuthority,
    LifecycleOperationResult,
)
from forex_ai.execution.mt5 import MT5RetcodeClassifier, intent_comment
from forex_ai.execution.state import ExecutionState, OrderIntent
from forex_ai.integration.adapters import broker_position
from forex_ai.journal.db import log_audit_event
from forex_ai.journal.integration_repository import load_candidate
from forex_ai.risk.account_guard import account_fingerprint, assert_account_matches
from forex_ai.risk.reservations import derive_account_fingerprint
from forex_ai.runtime.resilience import _deal, _order

UTC = timezone.utc
_UNRESOLVED_CANCEL = {
    MutationState.SEND_STARTED, MutationState.UNKNOWN, MutationState.ACK_ACCEPTED,
    MutationState.ACK_PARTIAL, MutationState.FAILED_READBACK,
}


def cancel_expired_pending(
    *, db_path: Path, intent: OrderIntent, client: Any, constants: Mapping[str, int],
    expected_account_fingerprint: str, execution_enabled: bool,
    reduce_only_enabled: bool = False,
    clock: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> LifecycleOperationResult | None:
    """Cancel only an expired, journal-owned, unfilled pending order.

    Unknown outcomes remain durable and are read back on the next invocation,
    never blindly re-sent. A separate explicit reduce-only permission may keep
    protection available when entry execution is disabled.
    """
    if not (execution_enabled or reduce_only_enabled):
        return None
    candidate = load_candidate(db_path, intent.candidate_id)
    if candidate is None:
        return None
    expired = candidate.expires_at_utc <= clock()
    if not expired:
        return None
    if intent.state is not ExecutionState.ACCEPTED or intent.filled_volume != 0:
        return None
    if not intent.broker_order_ticket:
        return None
    claim = load_claim_by_intent(db_path, intent.intent_id)
    if claim is None or claim.account_fingerprint != expected_account_fingerprint:
        raise ValueError("CANCEL_ACCOUNT_OWNERSHIP_UNPROVEN")
    ticket = int(intent.broker_order_ticket)

    def checked_account() -> dict:
        raw = client.account_info() or {}
        assert_account_matches(raw, require_binding=True)
        canonical = derive_account_fingerprint(int(raw["login"]), str(raw["server"]), str(raw["currency"]))
        if canonical != expected_account_fingerprint:
            raise ValueError("CANCEL_ACCOUNT_IDENTITY_MISMATCH")
        return raw

    original_account = checked_account()
    guard_fingerprint = account_fingerprint(original_account)
    # Adopt legacy GuardedExecutionService intents without changing their original risk.
    if load_lifecycle_record(db_path, intent.intent_id) is None:
        upsert_lifecycle_anchor(db_path, intent_id=intent.intent_id,
            account_fingerprint=expected_account_fingerprint, candidate_id=intent.candidate_id,
            symbol=intent.symbol, side=intent.side, original_entry=intent.entry,
            original_stop_loss=intent.stop_loss, original_take_profit=intent.take_profit,
            expected_volume=intent.volume, lifecycle_state=intent.state.value, now_utc=clock())
    lifecycle = DurableExecutionLifecycle(db_path=db_path,
        account_fingerprint=expected_account_fingerprint, worker_id="expiry_reconciler")

    def readback() -> BrokerReadbackSnapshot:
        checked_account()
        end = clock()
        start = min(intent.created_at_utc, candidate.generated_at_utc).timestamp() - 60
        # MT5Client raises on unavailable queries; None must never become [].
        history = client.history_orders(start, end.timestamp())
        deals_raw = client.history_deals(start, end.timestamp())
        positions_raw = client.positions()
        working = client.active_orders()
        if any(not isinstance(rows, (list, tuple)) for rows in (history, deals_raw, positions_raw, working)):
            raise ValueError("CANCEL_READBACK_INCOMPLETE")
        checked_account()
        # Working-order truth overrides a historical row if data disagree.
        by_ticket = {int(row["ticket"]): _order(row) for row in history}
        by_ticket.update({int(row["ticket"]): _order(row) for row in working})
        deals = tuple(_deal(row) for row in deals_raw if row.get("symbol") == intent.symbol)
        positions = tuple(broker_position(row, buy_type=constants["POSITION_TYPE_BUY"],
            sell_type=constants["POSITION_TYPE_SELL"]) for row in positions_raw if row.get("symbol") == intent.symbol)
        known = by_ticket.get(ticket)
        fill_seen = any(d.order == ticket and d.entry in (0, None) for d in deals)
        fill_seen = fill_seen or any(p.comment == intent_comment(intent.intent_id) for p in positions)
        if known is None and not fill_seen:
            # Absence is not positive cancellation evidence, even after an ACK.
            raise ValueError("CANCEL_READBACK_UNCONFIRMED")
        if known is not None and known.symbol != intent.symbol:
            raise ValueError("CANCEL_READBACK_SYMBOL_MISMATCH")
        return BrokerReadbackSnapshot(orders=tuple(by_ticket.values()), deals=deals, positions=positions)

    unresolved = [m for m in list_mutations_for_intent(db_path, intent.intent_id)
                  if m.operation_type is MutationOperation.CANCEL and m.state in _UNRESOLVED_CANCEL]
    if unresolved:
        result = lifecycle.reconcile_cancel(unresolved[-1].mutation_id, readback=readback(), now_utc=clock())
    else:
        active = client.active_orders()
        checked_account()
        orders = [row for row in active if int(row.get("ticket", 0)) == ticket]
        if len(orders) != 1 or orders[0].get("symbol") != intent.symbol:
            return None  # Normal reconciliation, not cancellation, owns already-filled/absent orders.
        order = _order(orders[0])
        if order.volume_current <= 0 or order.volume_current < order.volume_initial:
            # Reconcile already-filled exposure before canceling a remainder.
            raise ValueError("CANCEL_PARTIAL_FILL_RECONCILIATION_REQUIRED")
        if order.comment and order.comment != intent_comment(intent.intent_id):
            raise ValueError("CANCEL_ORDER_OWNERSHIP_MISMATCH")

        def fence(current: OrderIntent) -> FenceContext:
            raw = checked_account()
            return FenceContext(db_path=db_path, operation=MutationOperation.CANCEL,
                intent_id=current.intent_id, candidate_id=current.candidate_id, symbol=current.symbol,
                side=current.side, volume=current.volume, now_utc=clock(),
                execution_enabled=execution_enabled or reduce_only_enabled,
                account_info=raw, terminal_info=client.terminal_info() or {},
                expected_account_fingerprint=guard_fingerprint,
                bound_account_fingerprint=guard_fingerprint,
                require_contract_and_mapping=False, require_risk_reservation=False,
                require_macro_check=False, require_immutable_snapshot=False)

        def guarded_send(request: dict) -> dict | None:
            checked_account()  # Final identity check immediately before the broker mutation.
            return client.cancel_order(request)

        result = lifecycle.submit_cancel(intent_id=intent.intent_id, order=order,
            constants=constants, fence_context=fence, order_check=client.order_check,
            order_send=guarded_send, classify=MT5RetcodeClassifier(constants).classify,
            now_utc=clock(), emergency_authority=EmergencyReduceOnlyAuthority(),
            readback_provider=readback)
    log_audit_event(db_path, event_type="EXPIRED_PENDING_CANCEL_RECONCILIATION", source="expiry_reconciler",
        entity_id=intent.intent_id, symbol=intent.symbol,
        payload={"reconciled": result.reconciled, "state": result.intent.state.value,
                 "blocking_reasons": list(result.blocking_reasons),
                 "broker_send_attempted": result.broker_send_attempted})
    return result
