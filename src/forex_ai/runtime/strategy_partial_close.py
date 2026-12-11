"""Evaluate frozen strategy reductions and submit through GuardedCloseService.

Wing: execution | Topic: strategy_partial_close | Updated: 2026-12-03 17:25
"""
from __future__ import annotations

import json
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from forex_ai.config import load_execution_enabled, load_reduce_only_enabled
from forex_ai.execution.claims import load_lifecycle_record
from forex_ai.execution.close_service import (
    CloseDisarmed,
    GuardedCloseService,
    PartialStepAlreadyClaimed,
)
from forex_ai.execution.mt5 import (
    MT5MarketRequestPolicy,
    MT5RetcodeClassifier,
    build_close_request,
    order_check_passed,
)
from forex_ai.execution.readiness import broker_trade_permitted
from forex_ai.execution.state import ExecutionState, OrderIntent
from forex_ai.integration.adapters import (
    broker_position,
    symbol_contract,
    tick_snapshot,
)
from forex_ai.journal.integration_repository import load_partial_close_plan
from forex_ai.mt5.contracts import (
    BrokerPosition,
    BrokerState,
    SymbolContract,
    TickSnapshot,
)
from forex_ai.release_identity import cutover_marker
from forex_ai.risk.account_guard import assert_account_matches
from forex_ai.risk.reservations import derive_account_fingerprint
from forex_ai.strategy.partial_reduction import volume_on_grid

MAX_TICK_AGE_SECONDS = 5


def reduction_volume(
    *, trigger_r: Decimal, fraction: Decimal, original_entry: Decimal, original_r: Decimal,
    filled: Decimal, position: BrokerPosition, tick: TickSnapshot, contract: SymbolContract, now: datetime,
) -> Decimal | None:
    if not (position.symbol == tick.symbol == contract.symbol
            and 0 <= now.timestamp() - tick.time_msc / 1000 <= MAX_TICK_AGE_SECONDS):
        return None
    if not (trigger_r.is_finite() and trigger_r > 0 and fraction.is_finite() and 0 < fraction < 1
            and original_r > 0 and filled > 0):
        return None
    move = (Decimal(str(tick.bid)) - original_entry if position.side == 'BUY'
            else original_entry - Decimal(str(tick.ask)))
    if move < trigger_r * original_r:
        return None
    minimum, step, maximum = (Decimal(str(v)) for v in (contract.volume_min, contract.volume_step, contract.volume_max))
    return volume_on_grid(fraction=fraction, initial=filled, remaining=Decimal(str(position.volume)),
                          minimum=minimum, step=step, maximum=maximum)


def manage_strategy_partial_close(
    *, service: GuardedCloseService, intent: OrderIntent, client: Any,
    broker: BrokerState, constants: Mapping[str, int], policy: MT5MarketRequestPolicy,
    clock: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> None:
    if not service.execution_enabled or intent.state not in {ExecutionState.RECONCILED, ExecutionState.PROTECTION_VERIFIED}:
        return
    row = load_partial_close_plan(service.db_path, intent.candidate_id)
    if row is None or row['account_fingerprint'] != broker.account.identity_fingerprint:
        return
    anchor = load_lifecycle_record(service.db_path, intent.intent_id)
    if (anchor is None or not anchor.protection_verified or anchor.candidate_id != intent.candidate_id
            or anchor.account_fingerprint != broker.account.identity_fingerprint
            or anchor.config_fingerprint != row['config_fingerprint']
            or (anchor.symbol, anchor.side) != (intent.symbol, intent.side)
            or anchor.broker_position_ticket != intent.broker_position_ticket
            or not intent.broker_order_ticket):
        return

    def owned_position(positions: tuple[BrokerPosition, ...]) -> BrokerPosition | None:
        matches = [p for p in positions if intent.broker_position_ticket in (p.ticket, p.identifier)]
        if len(matches) != 1:
            return None
        p = matches[0]
        if (p.ticket == p.identifier == intent.broker_position_ticket
                and (p.symbol, p.side) == (intent.symbol, intent.side) and p.sl > 0 and p.tp > 0):
            return p
        return None

    position = owned_position(broker.positions)
    contract = next((c for c in broker.contracts if c.symbol == intent.symbol), None)
    if position is None or contract is None or any(o.ticket == intent.broker_order_ticket for o in broker.pending_orders):
        return
    if anchor.contract_fingerprint and anchor.contract_fingerprint != contract.contract_fingerprint:
        return
    # Positive entry evidence excludes a shared/reversed/reused position, even when its ticket matches.
    deals = {d.ticket: d for d in broker.recent_deals if d.position_id == position.identifier}
    entries = tuple(d for d in deals.values() if d.entry != 1)
    exits = tuple(d for d in deals.values() if d.entry == 1)
    if (not entries or any(d.symbol != intent.symbol for d in deals.values())
            or any(d.entry != 0 or d.order != intent.broker_order_ticket for d in entries)
            or sum((Decimal(str(d.volume)) for d in entries), Decimal(0)) != intent.filled_volume
            or sum((Decimal(str(d.volume)) for d in exits), Decimal(str(position.volume))) != intent.filled_volume
            or any(d.ticket in deals and deals[d.ticket] != d for d in broker.recent_deals)):
        return

    def checked_account() -> None:
        raw = client.account_info() or {}
        assert_account_matches(raw, require_binding=True)
        if (not (load_execution_enabled() or load_reduce_only_enabled()) or cutover_marker().exists()
                or not broker_trade_permitted(raw, client.terminal_info() or {})
                or derive_account_fingerprint(int(raw['login']), str(raw['server']), str(raw['currency']))
                != service.account_fingerprint):
            raise CloseDisarmed('STRATEGY_CLOSE_RUNTIME_FENCE')

    def fresh_inputs() -> tuple[BrokerPosition, TickSnapshot] | None:
        info = client.symbol_info(intent.symbol)
        if not info or (info.get('name') or intent.symbol) != intent.symbol:
            return None
        if symbol_contract(info, symbol=intent.symbol, trade_allowed=contract.trade_allowed,
                market_orders_allowed=contract.market_orders_allowed, session_open=contract.session_open
                ).contract_fingerprint != contract.contract_fingerprint:
            return None
        if any(int(o['ticket']) == intent.broker_order_ticket for o in client.active_orders()):
            return None
        positions = tuple(broker_position(p, buy_type=constants['POSITION_TYPE_BUY'],
                          sell_type=constants['POSITION_TYPE_SELL']) for p in client.positions()
                          if p.get('symbol') == intent.symbol)
        current = owned_position(positions)
        if current is None or (
                current.volume, current.price_open, current.sl, current.tp, current.magic, current.comment
        ) != (position.volume, position.price_open, position.sl, position.tp, position.magic, position.comment):
            return None
        raw_tick = client.tick(intent.symbol)
        return (current, tick_snapshot(raw_tick, symbol=intent.symbol, captured_at_utc=clock())) if raw_tick else None

    seen_tick = next((t for t in broker.ticks if t.symbol == intent.symbol), None)
    if seen_tick is None:
        return
    try:
        steps = json.loads(row['steps_json'])
    except ValueError as exc:
        raise ValueError('STRATEGY_CLOSE_PLAN_INVALID') from exc
    for step, trigger, fraction in steps:
        def volume_at(pos: BrokerPosition, tick: TickSnapshot, trigger_r=Decimal(trigger), close_fraction=Decimal(fraction)) -> Decimal | None:
            return reduction_volume(trigger_r=trigger_r, fraction=close_fraction,
                original_entry=anchor.original_entry, original_r=anchor.original_risk_distance,
                filled=intent.filled_volume, position=pos, tick=tick, contract=contract, now=clock())

        if volume_at(position, seen_tick) is None:
            continue
        try:
            checked_account()
            fresh = fresh_inputs()
            if fresh is None or (volume := volume_at(*fresh)) is None:
                return
            request = build_close_request(fresh[0], tick=fresh[1], contract=contract,
                                          constants=constants, policy=policy, volume=volume)

            def pre_send_guard() -> None:
                current = fresh_inputs()
                checked_account()
                if current is None or volume_at(*current) != volume:
                    raise CloseDisarmed('STRATEGY_CLOSE_POSITION_OR_TRIGGER_CHANGED')

            def send(payload: dict) -> dict | None:
                checked_account()
                return client.close_position(payload)

            service.submit_close_once(intent.intent_id, now_utc=clock(), exit_reason='STRATEGY_PARTIAL_CLOSE',
                request=request, final_check=client.order_check, is_final_check_passed=order_check_passed,
                send=send, classify=MT5RetcodeClassifier(constants).classify, partial_step=step,
                pre_send_guard=pre_send_guard,
                observed_position_volume=Decimal(str(fresh[0].volume)))
        except PartialStepAlreadyClaimed:
            continue
        except CloseDisarmed:
            return
        return
