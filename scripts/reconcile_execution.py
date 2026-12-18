#!/usr/bin/env python3
from __future__ import annotations

import json
import logging
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

RELEASE_SRC = Path(__file__).resolve().parent.parent / "src"
sys.path.insert(0, str(RELEASE_SRC))

from forex_ai.config import load_execution_enabled, load_reduce_only_enabled, load_runtime_config
from forex_ai.execution.close_service import GuardedCloseService
from forex_ai.execution.reconcile import find_orphan_positions
from forex_ai.integration.adapters import broker_position
from forex_ai.integration.execution import GuardedExecutionService
from forex_ai.journal.db import log_audit_event
from forex_ai.journal.worker_boot import initialize
from forex_ai.journal.external_positions import trace_external_positions
from forex_ai.journal.integration_repository import SQLiteIntentRepository, load_fill_risk_blockers
from forex_ai.journal.repository import insert_position_snapshots
from forex_ai.mt5.client import MT5Client
from forex_ai.risk.account_guard import assert_account_matches
from forex_ai.runtime.resilience import MT5ResyncCoordinator
from forex_ai.runtime.strategy_worker import serial_invocation
from forex_ai.strategy.config import load_strategy_snapshot

UTC = timezone.utc


def _reconcile_intents(db_path, intents, reconcile_intent) -> list[str]:
    failed = []
    for intent in intents:
        try:
            reconcile_intent(intent)
        except Exception as exc:
            failed.append(intent.intent_id)
            try:
                log_audit_event(db_path, event_type="RECONCILE_INTENT_FAILED", source="execution_reconciler",
                                entity_id=intent.intent_id, symbol=intent.symbol,
                                payload={"error_type": type(exc).__name__})
            except Exception as audit_error:
                logging.warning("RECONCILE_INTENT_FAILED audit unavailable: %s", type(audit_error).__name__)
    return failed


def _trace_position_truth(cfg) -> tuple[tuple[dict, ...], str]:
    """Capture broker positions independently of market-data readiness after account identity guard."""
    from forex_ai.risk.reservations import derive_account_fingerprint

    client = MT5Client(cfg)
    if not client.connect():
        raise RuntimeError("POSITION_TRACE_MT5_CONNECT_FAILED")
    try:
        raw_account = client.account_info() or {}
        assert_account_matches(raw_account, require_binding=True)
        account_fp = derive_account_fingerprint(
            int(raw_account["login"]),
            str(raw_account["server"]),
            str(raw_account["currency"]),
        )
        positions = tuple(client.positions())
        now = datetime.now(UTC)
        from forex_ai.execution.manual_mt5_adapter import ManualMT5Adapter
        from forex_ai.execution.manual_runner import reconcile_pending_claims
        from forex_ai.risk.account_guard import account_fingerprint
        reconcile_pending_claims(db_path=cfg.db_path, broker=ManualMT5Adapter(client),
                                 account_fingerprint=account_fingerprint(raw_account),
                                 clock=lambda: datetime.now(UTC))
        insert_position_snapshots(cfg.db_path, list(positions))
        trace_external_positions(cfg.db_path, list(positions), observed_at_utc=now)
        return positions, account_fp
    finally:
        client.close()


def _intent_belongs_to_other_account(db_path, intent, account_fingerprint: str) -> bool:
    import sqlite3
    with sqlite3.connect(str(db_path), timeout=5.0) as con:
        for table in ("execution_claims_v1", "risk_reservations_v1"):
            exists = con.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                (table,),
            ).fetchone()
            if exists is None:
                continue
            if table == "execution_claims_v1":
                row = con.execute(
                    "SELECT account_fingerprint FROM execution_claims_v1 WHERE intent_id=? LIMIT 1",
                    (intent.intent_id,),
                ).fetchone()
            else:
                row = con.execute(
                    "SELECT account_fingerprint FROM risk_reservations_v1 WHERE candidate_id=? "
                    "ORDER BY created_at_utc DESC LIMIT 1",
                    (intent.candidate_id,),
                ).fetchone()
            if row is not None and str(row[0]) != account_fingerprint:
                return True
    return False


def _unprotected_orphans(intents, positions):
    return [p.ticket for p in find_orphan_positions(intents, positions) if not (p.sl > 0 and p.tp > 0)]


@serial_invocation("execution_reconciler")
def main() -> int:
    from forex_ai.execution.recovery import reconcile_account_reservations_and_claims
    from forex_ai.risk.reservations import RiskReservationStore

    cfg = load_runtime_config()
    initialize(cfg.db_path)

    try:
        raw_positions, bound_account_fp = _trace_position_truth(cfg)
    except Exception as exc:
        log_audit_event(
            cfg.db_path,
            event_type="POSITION_TRACE_ERROR",
            source="execution_reconciler",
            payload={"error": f"{type(exc).__name__}: {exc}"},
        )
        print(json.dumps({"status": "blocked", "reason": f"POSITION_TRACE_ERROR:{type(exc).__name__}"}))
        return 2

    repo = SQLiteIntentRepository(cfg.db_path)
    all_active_intents = tuple(
        intent
        for intent in repo.all()
        if intent.state.value not in {"REJECTED", "CANCELLED", "CLOSED"}
    )
    intents = tuple(
        intent
        for intent in all_active_intents
        if not _intent_belongs_to_other_account(cfg.db_path, intent, bound_account_fp)
    )
    risk_store = RiskReservationStore(cfg.db_path)
    active_reservations = risk_store.list_active_reservations(bound_account_fp)
    from forex_ai.execution.claims import ensure_claims_schema
    from forex_ai.journal.db import session
    ensure_claims_schema(cfg.db_path)
    with session(cfg.db_path) as con:
        grid_pending = con.execute("SELECT 1 FROM grid_baskets_v1 b LEFT JOIN grid_basket_lifecycle_v1 l "
            "ON l.basket_id=b.basket_id WHERE b.cohort=? AND COALESCE(l.state,'OPEN')!='CLOSED' LIMIT 1",
            (bound_account_fp,)).fetchone() is not None
    if not intents and not active_reservations and not grid_pending:
        blockers = load_fill_risk_blockers(cfg.db_path, account_fingerprint=bound_account_fp, downgrade_proven_overruns=True)
        orphans = _unprotected_orphans(intents, tuple(broker_position(p, buy_type=0, sell_type=1) for p in raw_positions))
        if blockers or orphans:
            print(json.dumps({
                "status": "degraded", "reason": ("UNPROTECTED_ORPHAN_POSITION" if orphans else "ACTUAL_FILL_RISK_RECONCILIATION_REQUIRED"),
                "unprotected_orphan_tickets": orphans,
                "reconciled": 0,
                "fill_risk_blockers": [{"intent_id": iid, "reason": reason} for iid, reason in blockers],
            }))
            return 6
        print(json.dumps({
            "status": "ok",
            "reconciled": 0,
            "external_position_count": len(raw_positions),
            "reason": "NO_ACTIVE_INTENTS",
        }))
        return 0

    now_reconcile = datetime.now(UTC)
    oldest_created = min((intent.created_at_utc for intent in intents), default=None)
    lookback_seconds = 2 * 86400
    if oldest_created is not None:
        age_seconds = int((now_reconcile - oldest_created).total_seconds()) + 3600
        lookback_seconds = min(90 * 86400, max(2 * 86400, age_seconds))

    client = MT5Client(cfg)
    coordinator = MT5ResyncCoordinator(
        client=client,
        symbols=cfg.symbols,
        db_path=cfg.db_path,
        bars_count=52,
        load_history=True,
        history_lookback_seconds=lookback_seconds,
        history_refresh_seconds=0,
        require_market_data=False,
    )
    try:
        outcome = coordinator.sync_once(now_utc=datetime.now(UTC))
        if outcome.broker_state is None:
            print(json.dumps({"status": "blocked", "reason": outcome.reason or "BROKER_STATE_UNAVAILABLE"}))
            return 3

        broker = outcome.broker_state
        if broker.account.identity_fingerprint != bound_account_fp:
            print(json.dumps({"status": "blocked", "reason": "RECONCILE_ACCOUNT_CHANGED"}))
            return 3
        from forex_ai.runtime.grid_monitor import assess_baskets
        assess_baskets(cfg.db_path, outcome, now_utc=datetime.now(UTC))
        constants = client.execution_constants()

        def calc_profit(side, symbol, volume, open_price, close_price):
            from decimal import Decimal
            value = client.order_calc_profit(
                constants['ORDER_TYPE_BUY' if side == 'BUY' else 'ORDER_TYPE_SELL'],
                symbol, float(volume), float(open_price), float(close_price))
            if value is None:
                raise RuntimeError('BROKER_PROFIT_UNAVAILABLE')
            return Decimal(str(value))

        def identity_guard() -> None:
            raw = client.account_info() or {}
            assert_account_matches(raw, require_binding=True)

        entry_service = GuardedExecutionService(
            db_path=cfg.db_path,
            bound_account_fingerprint=bound_account_fp,
            execution_enabled=load_execution_enabled(),
            identity_guard=identity_guard,
            strategy_snapshot=lambda: load_strategy_snapshot(allow_last_good=False),
        )
        close_service = GuardedCloseService(
            account_fingerprint=bound_account_fp,
            db_path=cfg.db_path,
            execution_enabled=load_execution_enabled() or load_reduce_only_enabled(),
            identity_guard=identity_guard,
        )

        from forex_ai.execution.mt5 import MT5MarketRequestPolicy, MT5RetcodeClassifier, build_close_request, order_check_passed
        from forex_ai.execution.readiness import broker_trade_permitted
        from forex_ai.runtime.strategy_partial_close import manage_strategy_partial_close

        def close_request_policy():
            return MT5MarketRequestPolicy(
                deviation_points=int(os.getenv('FOREX_AI_DEVIATION_POINTS', '20')),
                magic=int(os.getenv('FOREX_AI_MAGIC', '260904')),
            )

        exec_enabled = load_execution_enabled()
        results: list[dict] = []
        reconciled_intents = []
        cancellation_errors: list[str] = []
        def reconcile_intent(intent):
            reconciled = entry_service.reconcile(
                intent.intent_id,
                orders=broker.recent_orders,
                deals=broker.recent_deals,
                positions=broker.positions,
                contract=next((c for c in broker.contracts if c.symbol == intent.symbol), None),
                pending_orders=broker.pending_orders,
                calc_profit=calc_profit,
                observed_account_fingerprint=broker.account.identity_fingerprint,
                observed_at_utc=min(broker.reconciled_at_utc, broker.account.captured_at_utc),
                now_utc=datetime.now(UTC),
            ).intent
            reconciled = close_service.reconcile_broker_exit(
                reconciled.intent_id,
                now_utc=datetime.now(UTC),
                positions=broker.positions,
                deals=broker.recent_deals,
                pending_orders=broker.pending_orders,
                deal_reason_sl=constants.get("DEAL_REASON_SL"),
                deal_reason_tp=constants.get("DEAL_REASON_TP"),
            )
            reconciled = close_service.reconcile_close(
                reconciled.intent_id, now_utc=datetime.now(UTC),
                positions=broker.positions, deals=broker.recent_deals, pending_orders=broker.pending_orders)
            try:
                manage_strategy_partial_close(service=close_service, intent=reconciled, client=client,
                    broker=broker, constants=constants, policy=close_request_policy())
            except Exception as exc:
                log_audit_event(cfg.db_path, event_type="STRATEGY_PARTIAL_CLOSE_ERROR", source="execution_reconciler",
                    entity_id=reconciled.intent_id, symbol=reconciled.symbol, payload={"error_type": type(exc).__name__})
            # A cancellation error must not skip account-scoped crash recovery.
            try:
                from forex_ai.runtime.pending_cancellation import cancel_expired_pending
                cancelled = cancel_expired_pending(
                    db_path=cfg.db_path, intent=reconciled, client=client, constants=constants,
                    expected_account_fingerprint=bound_account_fp,
                    execution_enabled=exec_enabled, reduce_only_enabled=load_reduce_only_enabled(),
                )
                if cancelled is not None:
                    reconciled = cancelled.intent
                    if not cancelled.reconciled:
                        cancellation_errors.extend(cancelled.blocking_reasons or ("CANCEL_PENDING_READBACK",))
            except Exception as exc:
                cancellation_errors.append(type(exc).__name__)
                log_audit_event(cfg.db_path, event_type="EXPIRED_PENDING_ORDER_CANCEL_ERROR",
                    source="execution_reconciler", entity_id=reconciled.intent_id,
                    symbol=reconciled.symbol, payload={"error_type": type(exc).__name__,
                    "reason": "CANCEL_RECONCILIATION_REQUIRED"})
            reconciled_intents.append(reconciled)
            results.append({
                "intent_id": reconciled.intent_id,
                "state": reconciled.state.value,
                "reason": reconciled.last_reason,
            })

        from forex_ai.runtime.grid_monitor import close_requested_baskets
        from forex_ai.execution.close_service import CloseDisarmed

        def close_grid_intent(intent):
            position = next((p for p in broker.positions if p.ticket == intent.broker_position_ticket), None)
            tick = next((t for t in broker.ticks if t.symbol == intent.symbol), None)
            contract = next((c for c in broker.contracts if c.symbol == intent.symbol), None)
            if position is None or tick is None or contract is None:
                return
            now = datetime.now(UTC)
            if not 0 <= now.timestamp() - tick.time_msc / 1000 <= 5:
                return
            if position.symbol != intent.symbol or position.side != intent.side:
                return
            if not broker_trade_permitted(client.account_info() or {}, client.terminal_info() or {}):
                return
            request = build_close_request(position, tick=tick, contract=contract, constants=constants,
                                          policy=close_request_policy())
            try:
                close_service.submit_close_once(
                    intent.intent_id, now_utc=now, exit_reason='GRID_BASKET_LOSS_CAP', request=request,
                    final_check=client.order_check, is_final_check_passed=order_check_passed,
                    send=client.close_position, classify=MT5RetcodeClassifier(constants).classify)
            except CloseDisarmed:
                # Persisted uncertain/accepted close must reconcile, never blind retry.
                return

        def reconcile_grid():
            close_requested_baskets(cfg.db_path, cohort=broker.account.identity_fingerprint,
                                close_intent=close_grid_intent)
            from forex_ai.journal.grid_baskets import GridBasketLedger
            ledger = GridBasketLedger(cfg.db_path)
            for basket_id, status in assess_baskets(cfg.db_path, outcome, now_utc=datetime.now(UTC)).items():
                ledger.reconcile_reservations(basket_id)
                if status in ('OPEN', 'UNKNOWN', 'CLOSING'):
                    try:
                        ledger.mark_closed(basket_id)
                    except ValueError as exc:
                        if "BASKET_EXPOSURE_UNRESOLVED" not in str(exc):
                            raise

        # Account-bound crash recovery for PENDING/INFLIGHT/OPEN reservations and claims (FX-AUD-05/06/08)
        contracts_by_symbol = {c.symbol: c for c in broker.contracts}
        def recover_account():
            return reconcile_account_reservations_and_claims(
                cfg.db_path,
                account_fingerprint=broker.account.identity_fingerprint,
                orders=(*broker.pending_orders, *broker.recent_orders),
                deals=broker.recent_deals,
                positions=broker.positions,
                contracts=contracts_by_symbol,
                now_utc=datetime.now(UTC),
            )
        recovery_error = None
        try:
            intent_errors = _reconcile_intents(cfg.db_path, intents, reconcile_intent)
            reconcile_grid()
        finally:
            try:
                recovery = recover_account()
            except Exception as exc:
                recovery_error = exc
        if recovery_error is not None:
            exc = recovery_error
            log_audit_event(
                cfg.db_path,
                event_type="EXECUTION_RECONCILIATION_DEGRADED",
                source="execution_reconciler",
                payload={"error": f"{type(exc).__name__}: {exc}", "account_fingerprint": broker.account.identity_fingerprint},
            )
            print(json.dumps({
                "status": "degraded",
                "reason": f"RESERVATION_RECOVERY_ERROR:{type(exc).__name__}",
                "reconciled": len(results),
                "results": results,
            }))
            return 5

        log_audit_event(
            cfg.db_path,
            event_type="EXECUTION_RECONCILIATION",
            source="execution_reconciler",
            payload={
                "count": len(results),
                "states": [item["state"] for item in results],
                "account_fingerprint": broker.account.identity_fingerprint,
                "recovery_promoted_open": list(recovery.promoted_open),
                "recovery_released": list(recovery.released),
                "recovery_quarantined": list(recovery.quarantined),
            },
        )
        blockers = load_fill_risk_blockers(cfg.db_path, account_fingerprint=bound_account_fp, downgrade_proven_overruns=True)
        orphans = _unprotected_orphans(tuple(reconciled_intents), broker.positions)
        if recovery.degraded or cancellation_errors or blockers or orphans or intent_errors:
            print(json.dumps({
                "status": "degraded",
                "reason": ("CANCEL_RECONCILIATION_REQUIRED" if cancellation_errors else
                           "INFLIGHT_RECOVERY_QUARANTINED" if recovery.degraded else
                           "UNPROTECTED_ORPHAN_POSITION" if orphans else
                           "ACTUAL_FILL_RISK_RECONCILIATION_REQUIRED" if blockers else "RECONCILE_INTENT_FAILED"),
                "failed_intent_ids": intent_errors,
                "unprotected_orphan_tickets": orphans,
                "fill_risk_blockers": [{"intent_id": iid, "reason": reason} for iid, reason in blockers],
                "cancellation_error_count": len(cancellation_errors),
                "reconciled": len(results),
                "results": results,
                "quarantined": list(recovery.quarantined),
            }))
            return 6
        print(json.dumps({
            "status": "ok",
            "reconciled": len(results),
            "results": results,
            "recovery": {
                "expired_pending": recovery.expired_pending,
                "promoted_open": list(recovery.promoted_open),
                "released": list(recovery.released),
                "quarantined": list(recovery.quarantined),
            },
        }))
        return 0
    finally:
        coordinator.close()


if __name__ == "__main__":
    raise SystemExit(main())
