"""Evaluate frozen strategy reductions and submit through GuardedCloseService.

Wing: execution | Topic: strategy_partial_close | Updated: 2026-12-16 18:20
"""
from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

from forex_ai.config import (
    PROJECT_ROOT,
    load_execution_enabled,
    load_reduce_only_enabled,
)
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
    quote_prices_valid,
    symbol_contract,
    tick_snapshot,
)
from forex_ai.journal.db import log_audit_event
from forex_ai.journal.integration_repository import (
    load_candidate,
    load_partial_close_plan,
)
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
STRATEGY_PARTIAL_CLOSE_SOURCE = "strategy_partial_close"
_RELEASE_DEPENDENCY_ROOT = PROJECT_ROOT


def partial_close_pin_status(
    package_fingerprint: str, *,
    strategy_id: str | None,
    instance_id: str | None,
    config_fingerprint: str | None,
    strategy_version: str | None = None,
    release_root: Path | None = None,
    config_path: Path | None = None,
) -> tuple[bool, str]:
    """Bind the frozen plan origin to active config lifecycle and reviewed index key.

    A fingerprint appearing anywhere in the pin index is never sufficient:
    the exact registered package key, active instance/lifecycle state and
    origin strategy/config identity must all agree and verify fail-closed.
    """
    if not isinstance(package_fingerprint, str) or not package_fingerprint:
        return False, "PACKAGE_FINGERPRINT_INVALID"
    if not (isinstance(strategy_id, str) and strategy_id
            and isinstance(instance_id, str) and instance_id
            and isinstance(config_fingerprint, str) and config_fingerprint):
        return False, "ORIGIN_IDENTITY_INCOMPLETE"
    try:
        from forex_ai.strategy.config import load_strategy_snapshot

        snapshot = (load_strategy_snapshot(config_path, allow_last_good=False)
                    if config_path is not None else load_strategy_snapshot(allow_last_good=False))
    except Exception:  # noqa: BLE001 - active config must be readable/trusted.
        return False, "ACTIVE_CONFIG_UNAVAILABLE"
    if strategy_id in snapshot.retired_packages:
        return False, "PACKAGE_RETIRED"
    inactive = snapshot.inactive_instances.get(instance_id)
    if inactive is not None:
        return False, f"INSTANCE_{inactive.state}"
    spec = snapshot.strategies.get(instance_id)
    if spec is None:
        return False, "INSTANCE_NOT_ACTIVE"
    active = spec.config
    if (active.resolved_instance_id != instance_id
            or active.version.strategy_id != strategy_id):
        return False, "ORIGIN_STRATEGY_MISMATCH"
    if strategy_version is not None and active.version.version != strategy_version:
        return False, "ORIGIN_VERSION_MISMATCH"
    if active.package_fingerprint != package_fingerprint:
        return False, "PACKAGE_PIN_MISMATCH"
    if active.fingerprint != config_fingerprint:
        return False, "CONFIG_FINGERPRINT_MISMATCH"
    try:
        from forex_ai.strategy.package_manifest import verify_package
        from forex_ai.strategy.package_release import read_reviewed_pin_index
        from forex_ai.strategy.v3.registry import REGISTRY

        package = REGISTRY.registered_package(strategy_id)
        if package is None:
            return False, "PACKAGE_NOT_REGISTERED"
        desc = package.descriptor
        if (desc.strategy_id != strategy_id
                or desc.version != active.version.version
                or desc.fingerprint != active.package_fingerprint
                or desc.preset_fingerprint != active.preset_fingerprint
                or active.symbols != (desc.instrument,)
                or str(active.parameters.get("decision_timeframe")) != desc.decision_timeframe):
            return False, "PACKAGE_BINDING_MISMATCH"
        package_root = desc.directory.resolve().parents[1]
        key = desc.directory.resolve().relative_to(package_root).as_posix()
    except Exception:  # noqa: BLE001 - unverifiable registry identity fails closed.
        return False, "PACKAGE_KEY_UNRESOLVED"
    try:
        index = read_reviewed_pin_index(release_root or PROJECT_ROOT)
    except Exception:  # noqa: BLE001 - any pin read/parse failure must fail closed.
        return False, "PIN_INDEX_UNAVAILABLE"
    if index is None:
        return False, "PIN_INDEX_MISSING"
    if key not in index.pins:
        return False, "PACKAGE_KEY_NOT_REVIEWED"
    pin = index.pins[key]
    if pin != package_fingerprint:
        return False, "PACKAGE_KEY_PIN_MISMATCH"
    try:
        verified = verify_package(
            index.root, index.root / key, approved_fingerprints=(pin,),
            dependency_root=_RELEASE_DEPENDENCY_ROOT,
        )
    except Exception:  # noqa: BLE001 - byte verification failure fails closed.
        return False, "PACKAGE_VERIFY_FAILED"
    verified_desc = verified.descriptor
    if not verified_desc.approved or verified_desc.fingerprint != package_fingerprint:
        return False, "PACKAGE_PIN_NOT_APPROVED"
    if (verified_desc.strategy_id != strategy_id
            or verified_desc.version != active.version.version
            or verified_desc.instrument != desc.instrument
            or verified_desc.decision_timeframe != desc.decision_timeframe
            or verified_desc.preset_fingerprint != desc.preset_fingerprint):
        return False, "PACKAGE_IDENTITY_MISMATCH"
    return True, "OK"


def package_pin_is_current(
    package_fingerprint: str, *, strategy_id: str | None = None,
    instance_id: str | None = None, config_fingerprint: str | None = None,
    strategy_version: str | None = None, release_root: Path | None = None,
    config_path: Path | None = None,
) -> bool:
    """Compatibility boolean wrapper for the origin-bound pin resolver."""
    return partial_close_pin_status(
        package_fingerprint, strategy_id=strategy_id, instance_id=instance_id,
        config_fingerprint=config_fingerprint, strategy_version=strategy_version,
        release_root=release_root, config_path=config_path,
    )[0]


def _fresh_tick_at(tick: TickSnapshot, now: datetime) -> bool:
    try:
        age = now.timestamp() - tick.time_msc / 1000
    except (OverflowError, TypeError, ValueError):
        return False
    return 0 <= age <= MAX_TICK_AGE_SECONDS


def reduction_volume(
    *, trigger_r: Decimal, fraction: Decimal, original_entry: Decimal, original_r: Decimal,
    filled: Decimal, position: BrokerPosition, tick: TickSnapshot, contract: SymbolContract, now: datetime,
) -> Decimal | None:
    if not (position.symbol == tick.symbol == contract.symbol
            and _fresh_tick_at(tick, now)
            and quote_prices_valid(tick.bid, tick.ask)):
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
    package_pin = str(row['package_fingerprint'])

    def audit_disarmed(reason: str, **extra: Any) -> None:
        try:
            log_audit_event(
                service.db_path,
                event_type='STRATEGY_PARTIAL_CLOSE_DISARMED',
                source=STRATEGY_PARTIAL_CLOSE_SOURCE,
                entity_id=intent.intent_id,
                symbol=intent.symbol,
                payload={'reason': reason, 'package_fingerprint': package_pin, **extra},
            )
        except (OSError, ValueError, sqlite3.Error):
            pass

    candidate = load_candidate(service.db_path, intent.candidate_id)
    if candidate is None:
        audit_disarmed('STRATEGY_PARTIAL_CLOSE_ORIGIN_MISSING')
        return
    if candidate.strategy_config_fingerprint != str(row['config_fingerprint']):
        audit_disarmed('STRATEGY_PARTIAL_CLOSE_CONFIG_MISMATCH')
        return
    origin_instance = candidate.instance_id or candidate.strategy_id
    pin_detail = {'detail': 'UNCHECKED'}

    def pin_gate() -> bool:
        ok, detail = partial_close_pin_status(
            package_pin, strategy_id=candidate.strategy_id,
            instance_id=origin_instance,
            config_fingerprint=str(row['config_fingerprint']),
            strategy_version=candidate.strategy_version,
        )
        pin_detail['detail'] = detail
        return ok

    if not pin_gate():
        audit_disarmed('STRATEGY_PARTIAL_PACKAGE_PIN_NOT_CURRENT', detail=pin_detail['detail'])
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
        if not pin_gate():
            raise CloseDisarmed('STRATEGY_PARTIAL_PACKAGE_PIN_CHANGED')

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
        if not raw_tick:
            return None
        try:
            tick = tick_snapshot(raw_tick, symbol=intent.symbol, captured_at_utc=clock(),
                                 account_fingerprint=service.account_fingerprint)
        except (KeyError, OverflowError, TypeError, ValueError):
            return None
        if not quote_prices_valid(tick.bid, tick.ask):
            return None
        return current, tick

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
            request_price = Decimal(str(request.get('price')))

            def pre_send_guard(request_price: Decimal = request_price) -> None:
                current = fresh_inputs()
                checked_account()
                if current is None:
                    raise CloseDisarmed('STRATEGY_CLOSE_POSITION_CHANGED')
                current_pos, current_tick = current
                if volume_at(current_pos, current_tick) != volume:
                    raise CloseDisarmed('STRATEGY_CLOSE_TRIGGER_OR_QUOTE_CHANGED')
                expected_price = Decimal(str(current_tick.bid if current_pos.side == 'BUY' else current_tick.ask))
                if request_price != expected_price:
                    raise CloseDisarmed('STRATEGY_CLOSE_QUOTE_CHANGED')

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
        except CloseDisarmed as exc:
            audit_disarmed(str(exc), detail=pin_detail['detail'])
            return
        return
