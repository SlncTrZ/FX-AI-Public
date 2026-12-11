"""OrderIntent reconciliation and broker protection verification.

Wing: execution | Topic: reconcile | Updated: 2026-11-10 12:15
"""
from __future__ import annotations

from dataclasses import dataclass, replace
from decimal import Decimal

from forex_ai.execution.mt5 import intent_comment
from forex_ai.execution.state import (
    ExecutionState,
    OrderIntent,
    is_stronger_or_equal_stop,
)
from forex_ai.mt5.contracts import BrokerDeal, BrokerOrder, BrokerPosition, SymbolContract


@dataclass(frozen=True)
class ReconcileResult:
    intent: OrderIntent
    blocking_reasons: tuple[str, ...] = ()
    transition_path: tuple[OrderIntent, ...] = ()


def verify_protection_readback(
    position: BrokerPosition,
    *,
    side: str,
    expected_stop_loss: Decimal,
    expected_take_profit: Decimal,
    contract: SymbolContract | None = None,
    expected_symbol: str | None = None,
    allow_stronger_stop: bool = False,
) -> tuple[bool, tuple[str, ...]]:
    """Verify actual broker position SL/TP readback against expected protection.

    Updated: 2026-11-10 12:15
    """
    reasons: list[str] = []
    if position.sl <= 0 or position.tp <= 0:
        reasons.append("UNPROTECTED_POSITION")
        return False, tuple(reasons)
    target_symbol = expected_symbol or position.symbol
    if contract is not None and contract.symbol != target_symbol:
        reasons.append("PROTECTION_CONTRACT_MISMATCH")
        return False, tuple(reasons)

    tolerance = Decimal("0")
    if contract is not None and contract.symbol == target_symbol:
        tolerance = Decimal(str(contract.trade_tick_size or contract.point)) / Decimal("2")

    actual_sl = Decimal(str(position.sl))
    actual_tp = Decimal(str(position.tp))
    tp_ok = abs(actual_tp - expected_take_profit) <= tolerance

    if allow_stronger_stop:
        sl_ok = is_stronger_or_equal_stop(
            side,
            expected_sl=expected_stop_loss,
            actual_sl=actual_sl,
            tolerance=tolerance,
        )
        order_ok = (actual_sl < actual_tp) if side == "BUY" else (actual_sl > actual_tp)
        if not (sl_ok and tp_ok and order_ok):
            reasons.append("PROTECTION_MISMATCH")
    else:
        if abs(actual_sl - expected_stop_loss) > tolerance or not tp_ok:
            reasons.append("PROTECTION_MISMATCH")

    return (not reasons), tuple(reasons)


def reconcile_intent(
    intent: OrderIntent,
    *,
    orders: tuple[BrokerOrder, ...] = (),
    deals: tuple[BrokerDeal, ...] = (),
    positions: tuple[BrokerPosition, ...] = (),
    contract: SymbolContract | None = None,
    allow_stronger_stop: bool = False,
) -> ReconcileResult:
    tolerance = Decimal("0")
    if contract is not None and contract.symbol == intent.symbol:
        tolerance = Decimal(str(contract.trade_tick_size or contract.point)) / Decimal("2")
    expected_comment = intent_comment(intent.intent_id)
    awaiting_broker = intent.state in {ExecutionState.SEND_STARTED, ExecutionState.UNKNOWN}
    order = next((
        o for o in orders
        if o.symbol == intent.symbol and (
            o.ticket == intent.broker_order_ticket
            or (intent.broker_order_ticket is None and awaiting_broker and o.comment == expected_comment)
        )
    ), None)
    position = next((
        p for p in positions
        if p.symbol == intent.symbol and p.side == intent.side and (
            p.ticket == intent.broker_position_ticket
            or (intent.broker_position_ticket is None and awaiting_broker and p.comment == expected_comment)
        )
    ), None)
    matched_order_ticket = intent.broker_order_ticket or (order.ticket if order is not None else None)
    matched_position_ticket = intent.broker_position_ticket or (position.ticket if position is not None else None)
    entry_deals = {
        d.ticket: d for d in deals
        if d.symbol == intent.symbol and (
            (d.entry in (0, None) and matched_order_ticket and d.order == matched_order_ticket)
            or (d.entry == 0 and not matched_order_ticket
                and matched_position_ticket and d.position_id == matched_position_ticket)
        )
    }
    deal_positions = {d.position_id for d in entry_deals.values() if d.position_id}
    if matched_position_ticket is None and len(deal_positions) == 1:
        matched_position_ticket = next(iter(deal_positions))
        position = next((
            p for p in positions if p.ticket == matched_position_ticket
            and p.symbol == intent.symbol and p.side == intent.side
        ), None)
    deal_volume = sum((Decimal(str(d.volume)) for d in entry_deals.values()), Decimal("0"))
    position_volume = Decimal(str(position.volume)) if awaiting_broker and position is not None and not entry_deals else Decimal("0")
    filled = max(deal_volume, position_volume, intent.filled_volume)

    current = intent
    blocking: list[str] = []
    transitions: list[OrderIntent] = []

    def advance(next_intent: OrderIntent) -> OrderIntent:
        transitions.append(next_intent)
        return next_intent

    if awaiting_broker:
        if filled >= current.volume and current.volume > 0:
            current = advance(current.transition(
                ExecutionState.FILLED,
                filled_volume=filled,
                broker_order_ticket=matched_order_ticket,
                broker_position_ticket=matched_position_ticket,
                reason="BROKER_EVIDENCE_FILLED",
            ))
        elif filled > 0:
            current = advance(current.transition(
                ExecutionState.PARTIALLY_FILLED,
                filled_volume=filled,
                broker_order_ticket=matched_order_ticket,
                broker_position_ticket=matched_position_ticket,
                reason="BROKER_EVIDENCE_PARTIAL",
            ))
        elif order is not None:
            current = advance(current.transition(
                ExecutionState.ACCEPTED,
                broker_order_ticket=matched_order_ticket,
                reason="BROKER_EVIDENCE_ACCEPTED",
            ))
        else:
            blocking.append("UNRESOLVED_UNKNOWN")

    if current.state in {ExecutionState.ACCEPTED, ExecutionState.PARTIALLY_FILLED}:
        if filled >= current.volume and current.volume > 0:
            current = advance(current.transition(
                ExecutionState.FILLED, filled_volume=filled,
                broker_order_ticket=matched_order_ticket, broker_position_ticket=matched_position_ticket,
                reason="FILLED_BY_RECONCILIATION",
            ))
        elif current.state is ExecutionState.PARTIALLY_FILLED and filled > current.filled_volume:
            current = advance(replace(current, filled_volume=filled,
                broker_position_ticket=matched_position_ticket,
                last_reason="PARTIAL_PROGRESS_BY_RECONCILIATION"))
        elif filled > 0 and current.state is ExecutionState.ACCEPTED:
            current = advance(current.transition(
                ExecutionState.PARTIALLY_FILLED, filled_volume=filled,
                broker_position_ticket=matched_position_ticket, reason="PARTIAL_BY_RECONCILIATION",
            ))
        if current.state is ExecutionState.ACCEPTED and order is not None and order.state in {2, 5, 6}:
            current = advance(current.transition(ExecutionState.CANCELLED, reason="BROKER_ORDER_TERMINATED"))

    partial_remainder_terminated = (
        current.state is ExecutionState.PARTIALLY_FILLED
        and order is not None and order.state in {2, 5, 6}
    )
    if partial_remainder_terminated and position is None:
        blocking.append("PARTIAL_FILL_POSITION_UNVERIFIED")

    if position is not None:
        ok_protection, protection_reasons = verify_protection_readback(
            position,
            side=intent.side,
            expected_stop_loss=intent.stop_loss,
            expected_take_profit=intent.take_profit,
            contract=contract,
            expected_symbol=intent.symbol,
            allow_stronger_stop=allow_stronger_stop,
        )
        if not ok_protection:
            blocking.extend(protection_reasons)
        elif current.state is ExecutionState.FILLED or partial_remainder_terminated:
            current = advance(current.transition(
                ExecutionState.PROTECTION_VERIFIED, broker_position_ticket=position.ticket,
                filled_volume=filled,
                reason="PARTIAL_REMAINDER_TERMINATED" if partial_remainder_terminated else "PROTECTION_PRESENT",
            ))

    if current.state is ExecutionState.PROTECTION_VERIFIED and not blocking:
        current = advance(current.transition(ExecutionState.RECONCILED, reason="BROKER_STATE_RECONCILED"))

    return ReconcileResult(
        intent=current,
        blocking_reasons=tuple(dict.fromkeys(blocking)),
        transition_path=tuple(transitions),
    )


def find_orphan_positions(intents: tuple[OrderIntent, ...], positions: tuple[BrokerPosition, ...]) -> tuple[BrokerPosition, ...]:
    known_tickets = {i.broker_position_ticket for i in intents if i.broker_position_ticket is not None}
    known_comments = {
        intent_comment(i.intent_id)
        for i in intents
        if i.state not in {ExecutionState.REJECTED, ExecutionState.CANCELLED, ExecutionState.CLOSED}
    }
    return tuple(
        p for p in positions
        if p.ticket not in known_tickets and (not p.comment or p.comment not in known_comments)
    )


def reconciliation_blockers(
    intents: tuple[OrderIntent, ...],
    positions: tuple[BrokerPosition, ...],
    results: tuple[ReconcileResult, ...] = (),
) -> tuple[str, ...]:
    reasons: list[str] = []
    if find_orphan_positions(intents, positions):
        reasons.append("ORPHAN_BROKER_POSITION")
    if any(intent.state in {ExecutionState.UNKNOWN, ExecutionState.SEND_STARTED} for intent in intents):
        reasons.append("UNRESOLVED_UNKNOWN")
    if any(position.sl <= 0 or position.tp <= 0 for position in positions):
        reasons.append("UNPROTECTED_POSITION")
    for result in results:
        reasons.extend(result.blocking_reasons)
    return tuple(dict.fromkeys(reasons))
