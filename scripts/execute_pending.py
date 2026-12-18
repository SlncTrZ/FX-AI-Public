#!/usr/bin/env python3
from __future__ import annotations

import json
import sqlite3
import os
import sys
from pathlib import Path
from typing import Any

# Ensure release src takes precedence over site-packages
RELEASE_SRC = Path(__file__).resolve().parent.parent / "src"
if RELEASE_SRC.is_dir() and str(RELEASE_SRC) not in sys.path:
    sys.path.insert(0, str(RELEASE_SRC))

from dataclasses import replace
from datetime import datetime, timezone
from decimal import Decimal

from forex_ai.dashboard.strategy_controls import record_financial_policy_applied, record_strategy_applied, record_terminal_readiness
from forex_ai.config import load_execution_enabled, load_risk_profile, load_runtime_config
from forex_ai.advisory.execution_safety_advisory import ExecutionSafetyAdvisoryQueue
from forex_ai.execution.account_mode import account_mode_label
from forex_ai.execution.state import ExecutionState
from forex_ai.execution.readiness import broker_trade_permitted, execution_blockers
from forex_ai.execution.mt5 import (
    MT5MarketRequestPolicy,
    MT5RequestError,
    MT5RetcodeClassifier,
    build_market_request,
    build_smart_trade_request,
    order_check_passed,
)
from forex_ai.execution.manual_watchdog_sweep import load_owned_position_identity
from forex_ai.execution.manual_mt5_adapter import ManualMT5Adapter
from forex_ai.execution.manual_protection_manager import protect_positions
from forex_ai.integration.adapters import candidate_input
from forex_ai.integration.execution import GuardedExecutionService, ExecutionDisarmed
from forex_ai.journal.db import log_audit_event
from forex_ai.journal.worker_boot import initialize
from forex_ai.journal.integration_repository import latest_approved_risk_result, load_candidate
from forex_ai.learning.steward_agent import cold_streak_directives, eligible_configs, load_active_steward_advisory
from forex_ai.mt5.client import MT5Client
from forex_ai.risk.account_guard import AccountBindingError, account_matches, assert_account_matches
from forex_ai.risk.broker_engine import effective_risk_profile, BrokerAwareRiskEngine
from forex_ai.runtime.market_schedule import new_entries_allowed
from forex_ai.runtime.resilience import MT5ResyncCoordinator
from forex_ai.runtime.risk_context import build_risk_context
from forex_ai.strategy.capabilities import capabilities_for
from forex_ai.strategy.history_planner import compute_history_requirements
from forex_ai.strategy.config import load_strategy_snapshot, required_raw_bars
from forex_ai.strategy.scope import entry_scope_reason

UTC = timezone.utc
D = Decimal


def _dispatch_priority(risk):
    score = risk.composite_score
    if score is None:
        return (True, 0.0, 0, risk.expires_at_utc, risk.candidate_id)
    return (False, -score, -risk.timeframe_priority, datetime.min.replace(tzinfo=UTC), risk.candidate_id)


def _policy() -> MT5MarketRequestPolicy:
    return MT5MarketRequestPolicy(
        deviation_points=int(os.getenv("FOREX_AI_DEVIATION_POINTS", "20")),
        magic=int(os.getenv("FOREX_AI_MAGIC", "260904")),
        comment_prefix="FXAI",
    )


def _public_execution_guard_reason(message: str) -> str:
    """Expose audited deterministic blockers, never untrusted exception text."""
    code, _, detail = str(message).partition(":")
    if code == "ACTUAL_FILL_RISK_RECONCILIATION_REQUIRED":
        if detail in {
            "ACTUAL_FILL_RISK_UNAVAILABLE",
            "ACTUAL_FILL_RISK_APPROVAL_UNAVAILABLE",
            "ACTUAL_FILL_RISK_EVIDENCE_CONFLICT",
        }:
            return f"{code}:{detail}"
        return code
    from forex_ai.strategy.certificates import REASONS as CERTIFICATE_REASONS
    if code in CERTIFICATE_REASONS:
        return code
    if code in {
        "CANDIDATE_EXPIRED", "APPROVAL_EXPIRED", "STRATEGY_RETIRED",
        "RELEASE_CUTOVER_IN_PROGRESS", "ACTUAL_FILL_RISK_PROOF_UNAVAILABLE",
        "PROTECTION_RECONCILIATION_REQUIRED", "STRATEGY_PARAMETERS_CHANGED",
        "SUPERNOVA_PARAMETERS_CHANGED",
        "SYMBOL_SCOPE_UNASSIGNED", "SYMBOL_SCOPE_MULTIPLE", "SYMBOL_SCOPE_MISMATCH",
        "SYMBOL_MAPPING_IDENTITY_MISMATCH", "DECISION_TIMEFRAME_UNASSIGNED",
        "DECISION_TIMEFRAME_MISMATCH", "DECISION_TIMEFRAME_UNAVAILABLE",
        "CANDIDATE_SYMBOL_MISMATCH", "CANDIDATE_SCOPE_IDENTITY_MISMATCH",
    }:
        return code
    if "MT5_TRADING_PERMISSION_BLOCKED" in message:
        return "MT5_TRADING_PERMISSION_BLOCKED"
    if message == "execution_enabled=false":
        return "EXECUTION_DISABLED"
    if message.startswith("trading control is disarmed"):
        return "TRADING_CONTROL_BLOCKED"
    if message == "unresolved execution intent requires reconciliation":
        return "UNRESOLVED_EXECUTION_INTENT"
    return "EXECUTION_GUARD_BLOCKED"


from forex_ai.runtime.strategy_worker import serial_invocation

def sweep_manual(db_path, client, synced, symbol):
    """Use the same original-R anchor and dispatch lock as the dedicated watchdog."""
    try:
        rows = [p for p in synced.raw_positions if p.get('symbol') == symbol and p.get('sl') and p.get('tp')]
        if not rows:
            return
        adapter = ManualMT5Adapter(client)
        fingerprint = adapter.fingerprint()
        journal_fp = adapter.journal_fingerprint()
        if journal_fp != synced.broker_state.account.identity_fingerprint:
            return
        results = protect_positions(
            db_path=db_path, broker=adapter, rows=rows, account_fingerprint=fingerprint,
            owned=lambda: load_owned_position_identity(db_path, account_fingerprint=(journal_fp, fingerprint)),
        )
        print(json.dumps({'status': 'watchdog_sweep', 'scanned': len(rows),
                          'acted': sum(':SENT:' in item for item in results), 'events': len(results)}))
    except Exception as exc:  # noqa: BLE001 - protection failure must not block entry evaluation
        try:
            log_audit_event(db_path, event_type='MANUAL_WATCHDOG_SWEEP_FAILED', source='manual_trade_watchdog',
                            payload={'reason_class': type(exc).__name__})
        except Exception:  # noqa: BLE001, S110 - diagnostic is still printed below
            pass
        print(json.dumps({'status': 'watchdog_sweep_failed', 'reason_class': type(exc).__name__}))


@serial_invocation("execution_worker")
def main() -> int:
    cfg = load_runtime_config()
    initialize(cfg.db_path)
    execution_enabled = load_execution_enabled()
    strategy_snapshot = load_strategy_snapshot(allow_last_good=False)
    from forex_ai.strategy.certificates import record_expirations, certificate_path, certificate_candidate_filter
    try:
        record_expirations(cfg.db_path, now_utc=datetime.now(UTC), path=certificate_path(strategy_snapshot.source_path))
    except (OSError, ValueError, RuntimeError, sqlite3.Error):
        log_audit_event(cfg.db_path, event_type="STRATEGY_CERTIFICATE_SWEEP_UNAVAILABLE",
                        source="execution_worker", payload={})
    record_strategy_applied(cfg.db_path, strategy_snapshot, worker="execution_worker")

    coordinator = None
    outcome = None
    client = None
    selected_risk = None
    last_reason = "BROKER_STATE_NOT_READY"
    healthy_symbol = False
    last_healthy_terminal: tuple[dict, dict] | None = None
    unavailable_reasons: list[str] = []

    def report_idle() -> int:
        reasons = list(dict.fromkeys(unavailable_reasons)) or ["NO_UNEXPIRED_APPROVED_RISK"]
        log_audit_event(cfg.db_path, event_type="EXECUTION_ADMISSION_STATUS", source="execution_worker",
                        payload={"stage": "SETUP", "reasons": reasons})
        print(json.dumps({"status": "idle", "reason": reasons[0]}))
        return 0

    try:
        bars_count = max(80, required_raw_bars(strategy_snapshot, production_only=False, include_observe=True))
        for base_symbol in cfg.symbols:
            probe_client = MT5Client(cfg)
            probe = MT5ResyncCoordinator(
                client=probe_client, symbols=(base_symbol,), db_path=cfg.db_path,
                bars_count=bars_count, load_history=True, history_refresh_seconds=0, exact_history=True,
                history_requirements=compute_history_requirements(strategy_snapshot),
            )
            try:
                synced = probe.sync_once(now_utc=datetime.now(UTC))
                record_financial_policy_applied(cfg.db_path, strategy_snapshot, worker="execution_worker",
                                                canonical_symbol=base_symbol, outcome=synced, now=datetime.now(UTC))
                if not synced.ready or synced.broker_state is None or synced.safety is None or not synced.raw_account:
                    last_reason = synced.reason or last_reason
                    continue
                healthy_symbol = True
                last_healthy_terminal = (probe_client.terminal_info() or {}, synced.raw_account)
                symbol = (getattr(synced, "symbol_mapping", None) or {}).get(base_symbol, base_symbol)
                if account_matches(synced.raw_account):
                    sweep_manual(cfg.db_path, probe_client, synced, symbol)
                risk = None
                if len(cfg.symbols) > 1:
                    risk = latest_approved_risk_result(
                        cfg.db_path, now_utc=datetime.now(UTC), symbol=synced.symbol_mapping[base_symbol],
                        unavailable_reasons=unavailable_reasons,
                        certificate_filter=certificate_candidate_filter(strategy_snapshot,db_path=cfg.db_path,now_utc=datetime.now(UTC)),
                    )
                    if risk is None:
                        continue
                if selected_risk is None or (risk is not None and _dispatch_priority(risk) < _dispatch_priority(selected_risk)):
                    if coordinator is not None:
                        coordinator.close()
                    client, coordinator, outcome = probe_client, probe, synced
                    selected_risk = risk
                    if len(cfg.symbols) == 1:
                        break
            finally:
                if probe is not coordinator:
                    probe.close()
        if outcome is None and healthy_symbol:
            if last_healthy_terminal is not None:
                term_info, raw_acct = last_healthy_terminal
                record_terminal_readiness(
                    cfg.db_path,
                    term_info,
                    raw_acct,
                    account_bound=account_matches(raw_acct),
                )
            return report_idle()
        if outcome is None or client is None:
            print(json.dumps({"status": "blocked", "reasons": [last_reason]}))
            return 4

        # Narrow the optional sync payload once; every later use assumes a
        # healthy broker snapshot and fails closed when it is missing.
        broker_state = outcome.broker_state
        raw_account = outcome.raw_account
        if broker_state is None or raw_account is None:
            print(json.dumps({"status": "blocked", "reasons": ["BROKER_STATE_INCOMPLETE"]}))
            return 4

        record_terminal_readiness(cfg.db_path, client.terminal_info() or {}, raw_account, account_bound=account_matches(raw_account))

        def identity_guard() -> None:
            raw = client.account_info() or {}
            assert_account_matches(raw, require_binding=True)
            if not broker_trade_permitted(raw, client.terminal_info() or {}):
                raise ExecutionDisarmed("MT5_TRADING_PERMISSION_BLOCKED")

        reasons = execution_blockers(
            cfg.db_path,
            account_identity_bound=account_matches(raw_account),
            execution_enabled=execution_enabled,
            now_utc=datetime.now(UTC),
        )
        if reasons:
            log_audit_event(cfg.db_path, event_type="EXECUTION_ADMISSION_STATUS", source="execution_worker",
                            payload={"stage": "POLICY", "reasons": list(reasons)})
            print(json.dumps({"status": "blocked", "reasons": list(reasons)}))
            return 0

        identity_guard()

        risk_result = selected_risk
        if len(cfg.symbols) == 1:
            risk_result = latest_approved_risk_result(
                cfg.db_path, now_utc=datetime.now(UTC), symbol=outcome.symbol_mapping[cfg.symbols[0]],
                unavailable_reasons=unavailable_reasons,
                         certificate_filter=certificate_candidate_filter(strategy_snapshot,db_path=cfg.db_path,now_utc=datetime.now(UTC)),
            )
        if risk_result is None:
            return report_idle()
        candidate = load_candidate(cfg.db_path, risk_result.candidate_id)
        if candidate is None:
            raise RuntimeError("APPROVED_RISK_CANDIDATE_MISSING")
        strategy_id = candidate.strategy_id

        constants = client.execution_constants()
        broker = broker_state
        contracts = {item.symbol: item for item in broker.contracts}
        contract = contracts.get(risk_result.normalized_symbol)
        if contract is None:
            raise RuntimeError("RISK_SYMBOL_CONTRACT_MISSING")

        # AI Safety D3 is retrospective only: the observation worker consumes
        # a durable, allowlisted preflight snapshot, never an HTTP call here.
        # All deterministic risk, ARM, account, order_check and send fences remain.
        service = GuardedExecutionService(
            db_path=cfg.db_path,
            bound_account_fingerprint=broker.account.identity_fingerprint,
            execution_enabled=execution_enabled,
            identity_guard=identity_guard,
            strategy_snapshot=lambda: load_strategy_snapshot(allow_last_good=False),
            require_safety_gate=False,
        )
        intent = service.create_intent(risk_result, now_utc=datetime.now(UTC))
        capability = capabilities_for(strategy_id)
        prefer_limit = capability.entry_policy == "smart_limit"
        ticks = {item.symbol: item for item in broker.ticks}
        tick = ticks[intent.symbol]
        candidate_expiry = getattr(candidate, "expires_at_utc", None)
        req_kwargs: dict[str, Any] = {"prefer_limit": prefer_limit}
        if candidate_expiry is not None:
            req_kwargs["expires_at_utc"] = candidate_expiry
        if intent.state is ExecutionState.REJECTED:
            print(json.dumps({"status": "rejected", "intent_id": intent.intent_id, "reason": intent.last_reason}))
            return 6
        try:
            request = build_smart_trade_request(intent, contract=contract, tick=tick, constants=constants, policy=_policy(), **req_kwargs)
        except Exception as exc:
            expected = isinstance(exc, MT5RequestError)
            reason = "REQUEST_CONSTRUCTION_REJECTED" if expected else "REQUEST_CONSTRUCTION_ERROR"
            rejected = service.reject_before_dispatch(intent.intent_id, reason=reason, now_utc=datetime.now(UTC))
            log_audit_event(cfg.db_path, event_type="EXECUTION_REQUEST_REJECTED", source="execution_worker",
                entity_id=rejected.intent_id, payload={"reason": reason, "error_type": type(exc).__name__, "broker_send_attempted": False})
            print(json.dumps({"status": "rejected" if expected else "blocked", "intent_id": rejected.intent_id, "reason": reason}))
            return 6 if expected else 7
        if intent.state.value == "RISK_APPROVED":
            intent = service.preflight(
                intent.intent_id,
                now_utc=datetime.now(UTC),
                request=request,
                check=client.order_check,
                is_passed=order_check_passed,
            )
        if intent.state.value != "PREFLIGHT_PASSED":
            print(json.dumps({"status": "rejected", "intent_id": intent.intent_id, "reason": intent.last_reason}))
            return 6

        # Freeze only public, broker-observed facts before dispatch. Do not
        # perform model inference, D3 networking or optional journal writes here.
        safety_snapshot_at = datetime.now(UTC)
        quoted = {item.symbol: item for item in broker.ticks}.get(intent.symbol)
        point = D(str(contract.point))
        if quoted is not None and point > 0:
            spread = (D(str(quoted.ask)) - D(str(quoted.bid))) / point
            order_entry = D(str(intent.entry))
            safety_context = {
                "strategy_id": candidate.strategy_id,
                "tick_age_ms": max(0, int(safety_snapshot_at.timestamp() * 1000) - int(quoted.time_msc)),
                "bid": quoted.bid, "ask": quoted.ask,
                "spread_points": round(float(spread), 2),
                "stop_distance_points": round(float(abs(order_entry - intent.stop_loss) / point), 2),
                "target_distance_points": round(float(abs(intent.take_profit - order_entry) / point), 2),
            }
        else:
            safety_context = {"strategy_id": candidate.strategy_id}

        is_market_request = request.get("action") == constants["TRADE_ACTION_DEAL"]
        dispatch_capacity = None
        def fresh_revalidate(current_intent):
            nonlocal dispatch_capacity
            dispatch_capacity = None
            fresh_now = datetime.now(UTC)
            if coordinator is None:
                raise RuntimeError("FRESH_SYNC_FAILED:COORDINATOR_UNAVAILABLE")
            fresh = coordinator.sync_once(now_utc=fresh_now)
            if not fresh.ready or fresh.broker_state is None or fresh.safety is None or not fresh.raw_account:
                raise RuntimeError(f"FRESH_SYNC_FAILED:{fresh.reason}")
            assert_account_matches(fresh.raw_account, require_binding=True)
            fresh_broker = fresh.broker_state
            # Sync/history latency must not disappear from account/tick age.
            fresh_now = datetime.now(UTC)
            fresh_contracts = {item.symbol: item for item in fresh_broker.contracts}
            fresh_ticks = {item.symbol: item for item in fresh_broker.ticks}
            fresh_contract = fresh_contracts[current_intent.symbol]
            tick = fresh_ticks[current_intent.symbol]
            def _safe_replace(obj, **kwargs):
                if hasattr(obj, "__dataclass_fields__"):
                    return replace(obj, **kwargs)
                import copy
                res = copy.copy(obj)
                for k, v in kwargs.items():
                    setattr(res, k, v)
                return res

            # Reload the validated current policy even when sizing is supplied by
            # the candidate. Historical decoding is not permission to skip policy.
            try:
                current_snapshot = load_strategy_snapshot(allow_last_good=False)
                current_instance = getattr(candidate, "instance_id", None) or strategy_id
                current_config = current_snapshot.config_for(current_instance)
                if current_config is None or current_config.parameters is None:
                    raise ValueError("strategy configuration missing")
            except Exception:
                return _safe_replace(risk_result, approved=False,
                    reason_codes=(*risk_result.reason_codes, "STRATEGY_CONFIG_UNAVAILABLE"))

            alloc_map = None
            derisk_ids = None
            op_raw = current_snapshot.operating_profile_for(current_instance)
            if op_raw and op_raw.get("capital_basis") == "allocated" and op_raw.get("allocated_capital_amount") is not None:
                alloc_map = {current_instance: D(str(op_raw["allocated_capital_amount"]))}
            if ((op_raw or {}).get("derisk") or {}).get("mode") == "allow_derisk":
                derisk_ids = {current_instance}
            from forex_ai.journal.repository import persist_scoped_sync_history

            persist_scoped_sync_history(cfg.db_path, fresh)
            context = build_risk_context(cfg.db_path, fresh_broker, now_utc=fresh_now,
                                         instance_allocations=alloc_map, instance_ids=derisk_ids)
            tick_age = max(D("0"), D(str((fresh_now.timestamp() * 1000 - tick.time_msc) / 1000.0)))
            context = replace(context, tick_age_seconds=tick_age)
            order_types = {"BUY": constants["ORDER_TYPE_BUY"], "SELL": constants["ORDER_TYPE_SELL"]}

            def calc_profit(side: str, symbol: str, volume: D, open_price: D, close_price: D) -> D:
                value = client.order_calc_profit(order_types[side], symbol, float(volume), float(open_price), float(close_price))
                if value is None:
                    raise RuntimeError("order_calc_profit returned None")
                return D(str(value))

            def calc_margin(side: str, symbol: str, volume: D, open_price: D) -> D:
                value = client.order_calc_margin(order_types[side], symbol, float(volume), float(open_price))
                if value is None:
                    raise RuntimeError("order_calc_margin returned None")
                return D(str(value))

            mappings = [base for base, actual in fresh.symbol_mapping.items()
                        if actual == current_intent.symbol]
            if len(mappings) != 1:
                return _safe_replace(risk_result, approved=False,
                    reason_codes=(*risk_result.reason_codes, "SYMBOL_MAPPING_IDENTITY_MISMATCH"))
            canonical = mappings[0]
            profile = effective_risk_profile(load_risk_profile(
                symbol=current_intent.symbol, canonical_symbol=canonical), risk_result.sizing_multiplier)

            current_fingerprint = getattr(current_config, "fingerprint", None)
            candidate_fingerprint = getattr(candidate, "strategy_config_fingerprint", None)
            if not current_fingerprint or not candidate_fingerprint or current_fingerprint != candidate_fingerprint:
                return _safe_replace(risk_result, approved=False,
                    reason_codes=(*risk_result.reason_codes, "STRATEGY_PARAMETERS_CHANGED"))

            scope_reason = entry_scope_reason(
                current_config, symbol=candidate.symbol,
                decision_timeframe=candidate.decision_timeframe,
                expected_symbol=current_intent.symbol,
                candidate_canonical=getattr(candidate, "canonical_symbol", None),
                verified_canonical=canonical,
            )
            if scope_reason:
                return _safe_replace(risk_result, approved=False,
                    reason_codes=(*risk_result.reason_codes, scope_reason))

            directives = cold_streak_directives(
                load_active_steward_advisory(cfg.db_path, fresh_now), canonical,
                fresh_broker.account.identity_fingerprint,
                eligible_configs(current_snapshot.strategies.values(), current_intent.symbol, canonical),
            )
            if current_instance in directives:
                return _safe_replace(risk_result, approved=False,
                    reason_codes=(*risk_result.reason_codes, "STEWARD_SHADOW_DEMOTION:COLD_STREAK"))

            from forex_ai.risk.capital_profile import CapitalProfileError, resolve_instance_capital_policy
            try:
                effective = resolve_instance_capital_policy(current_config,
                    current_snapshot.operating_profile_for(current_instance),
                    account_fingerprint=fresh_broker.account.identity_fingerprint, risk_profile=profile)
            except (CapitalProfileError, ValueError) as exc:
                return _safe_replace(risk_result, approved=False,
                    reason_codes=(*risk_result.reason_codes, getattr(exc, "code", "CAPITAL_POLICY_INVALID")))
            if (getattr(risk_result, "applied_config_fingerprint", None) != current_snapshot.fingerprint
                    or getattr(risk_result, "capital_policy_fingerprint", None) != effective.fingerprint):
                return _safe_replace(risk_result, approved=False,
                    reason_codes=(*risk_result.reason_codes, "CAPITAL_POLICY_CHANGED"))
            cand_input = candidate_input(candidate, now_utc=fresh_now, contract=fresh_contract,
                effective_capital_policy=effective, config_revision=current_snapshot.fingerprint)

            refreshed = BrokerAwareRiskEngine(profile).evaluate(
                cand_input,
                account=fresh_broker.account,
                contract=fresh_contract,
                tick=tick,
                safety=fresh.safety,
                context=context,
                calc_profit=calc_profit,
                calc_margin=calc_margin,
                now_utc=fresh_now, run_mode="trade",
                approved_volume=current_intent.volume,
                approved_limit_entry=None if is_market_request else current_intent.entry,
            )
            if getattr(refreshed, "risk_decision_fingerprint", None) != getattr(risk_result, "risk_decision_fingerprint", None):
                return _safe_replace(refreshed, approved=False,
                    reason_codes=(*refreshed.reason_codes, "CAPITAL_RISK_DECISION_CHANGED"))
            from forex_ai.macro.calendar_snapshot import entry_guard

            calendar_reason, _ = entry_guard(canonical, fresh_now)
            if calendar_reason is not None:
                return _safe_replace(refreshed, approved=False, reason_codes=(*refreshed.reason_codes, calendar_reason))
            if not new_entries_allowed(fresh_now, current_intent.symbol):
                return _safe_replace(refreshed, approved=False, reason_codes=(*refreshed.reason_codes, "WEEKEND_ENTRY_CUTOFF"))
            inst_cfg = current_config
            if inst_cfg.parameters is not None:
                session_spec = inst_cfg.parameters.get("session")
                if session_spec is not None:
                    try:
                        from forex_ai.strategy.v3.session import is_session_open
                        s_ok, s_meta = is_session_open(fresh_now, session_spec, current_intent.symbol)
                        if not s_ok:
                            reason = s_meta.get("reason", "OUTSIDE_SESSION_WINDOW")
                            return _safe_replace(refreshed, approved=False, reason_codes=(*refreshed.reason_codes, reason))
                    except Exception as exc:
                        try:
                            log_audit_event(
                                cfg.db_path, event_type="SESSION_VALIDATION_UNAVAILABLE",
                                source="execute_pending",
                                symbol=current_intent.symbol,
                                payload={"reason_class": type(exc).__name__},
                            )
                        except Exception:
                            pass
                        return _safe_replace(refreshed, approved=False, reason_codes=(*refreshed.reason_codes, "SESSION_VALIDATION_UNAVAILABLE"))
            if refreshed.risk_profile_fingerprint != risk_result.risk_profile_fingerprint:
                return _safe_replace(refreshed, approved=False,
                               reason_codes=(*refreshed.reason_codes, "RISK_PROFILE_CHANGED"))
            # Fresh broker-priced exposure and the durable reservation
            # ledger are reconciled atomically at the known-unsent fence.
            if refreshed.approved:
                from forex_ai.risk.exposure_capacity import build_capacity_evidence
                dispatch_capacity = build_capacity_evidence(account=fresh_broker.account,
                    profile=profile,context=context,calc_profit=calc_profit,
                    symbol_aliases={actual:base for base,actual in fresh.symbol_mapping.items()})
            return refreshed

        classifier = MT5RetcodeClassifier(constants)
        intent = service.send_once(
            intent.intent_id,
            now_utc=datetime.now(UTC),
            request=request,
            send=client.order_send,
            classify=classifier.classify,
            fresh_revalidate=fresh_revalidate,
            final_check=client.order_check,
            is_final_check_passed=order_check_passed,
            # Market orders dispatch at the live price: send_once refreshes
            # the intent and the request from the fresh evaluation. Limit
            # orders keep the frozen level (the level is the strategy's
            # intent, not a stale price).
            is_market_request=is_market_request,
            fresh_capacity=lambda: dispatch_capacity,
        )

        if coordinator is None:
            raise RuntimeError("POST_SYNC_FAILED:COORDINATOR_UNAVAILABLE")
        post = coordinator.sync_once(now_utc=datetime.now(UTC))
        if post.broker_state is not None:
            def fill_calc_profit(side: str, symbol: str, volume: D, entry: D, stop: D) -> D:
                order_type = constants["ORDER_TYPE_BUY" if side == "BUY" else "ORDER_TYPE_SELL"]
                value = client.order_calc_profit(order_type, symbol, float(volume), float(entry), float(stop))
                if value is None:
                    raise RuntimeError("order_calc_profit returned None")
                return D(str(value))

            reconciled = service.reconcile(
                intent.intent_id,
                orders=post.broker_state.recent_orders,
                deals=post.broker_state.recent_deals,
                positions=post.broker_state.positions,
                pending_orders=post.broker_state.pending_orders,
                calc_profit=fill_calc_profit,
                observed_account_fingerprint=post.broker_state.account.identity_fingerprint,
                observed_at_utc=min(post.broker_state.reconciled_at_utc, post.broker_state.account.captured_at_utc),
                now_utc=datetime.now(UTC),
                contract=next((c for c in post.broker_state.contracts if c.symbol == intent.symbol), None),
            )
            intent = reconciled.intent

        # Post-dispatch + post-reconciliation telemetry only. A slow journal
        # or unavailable D3 cannot hold a valid order awaiting inference.
        try:
            ExecutionSafetyAdvisoryQueue(cfg.db_path).enqueue(
                intent, request, context=safety_context,
                now_utc=datetime.now(UTC), captured_at_utc=safety_snapshot_at,
            )
        except Exception as exc:
            # Advisory capture is never execution authority; even a journal
            # lock or unsupported payload must not change the broker outcome.
            # Only sanitized exception classes may appear in operator logs.
            try:
                log_audit_event(
                    cfg.db_path, event_type="EXECUTION_SAFETY_ADVISORY_CAPTURE_UNAVAILABLE",
                    source="execution_safety_advisory", entity_id=intent.intent_id,
                    payload={"candidate_id": intent.candidate_id,
                             "reason_class": type(exc).__name__,
                             "authority": "ADVISORY_ONLY", "execution_effect": False},
                )
            except Exception:
                print(json.dumps({"event": "EXECUTION_SAFETY_ADVISORY_CAPTURE_UNAVAILABLE",
                                  "reason_class": type(exc).__name__}), file=sys.stderr)

        log_audit_event(
            cfg.db_path,
            event_type="EXECUTION_RUNNER_RESULT",
            source="execution_runner",
            symbol=intent.symbol,
            entity_id=intent.intent_id,
            payload={"account_trade_mode": account_mode_label(raw_account), "state": intent.state.value, "reason": intent.last_reason},
        )
        print(json.dumps({"status": "ok", "intent_id": intent.intent_id, "state": intent.state.value, "reason": intent.last_reason}))
        return 0
    except ExecutionDisarmed as exc:
        reason = _public_execution_guard_reason(str(exc))
        log_audit_event(cfg.db_path,event_type="EXECUTION_ADMISSION_STATUS",source="execution_worker",
                        payload={"stage":"PERMISSION","reasons":[reason]})
        print(json.dumps({"status":"blocked","reasons":[reason]}))
        return 0  # A deliberate permission denial is not a failed worker process.
    except Exception as exc:
        error_code = "EXECUTION_WORKER_FAILED"
        if isinstance(exc, AccountBindingError) and exc.reason in {
            "ACCOUNT_BINDING_INVALID", "ACCOUNT_BINDING_MISSING",
            "ACCOUNT_IDENTITY_MISMATCH", "ACCOUNT_IDENTITY_UNAVAILABLE",
        }:
            error_code = exc.reason
        log_audit_event(
            cfg.db_path,
            event_type="EXECUTION_RUNNER_BLOCKED",
            source="execution_runner",
            payload={"error": error_code, "exception_type": type(exc).__name__},
        )
        print(json.dumps({"status": "blocked", "reasons": [error_code]}))
        return 7
    finally:
        if coordinator is not None:
            coordinator.close()


if __name__ == "__main__":
    raise SystemExit(main())
