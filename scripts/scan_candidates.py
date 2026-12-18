#!/usr/bin/env python3
from __future__ import annotations

import json
import os
import sqlite3
import re
import sys
from pathlib import Path

# Use the same immutable release source root as execute_pending/dashboard.
RELEASE_SRC = Path(__file__).resolve().parent.parent / "src"
if RELEASE_SRC.is_dir() and str(RELEASE_SRC) not in sys.path:
    sys.path.insert(0, str(RELEASE_SRC))
from dataclasses import replace
from datetime import datetime, timezone
from decimal import Decimal
from time import perf_counter

from forex_ai.advisory.decision_provider import DecisionProvider, GateUnavailable, D3DecisionSafetyGate
from forex_ai.advisory.regime_router import resolve_regime
from forex_ai.advisory.confluence_scoring import assess_confluence
from forex_ai.dashboard.strategy_controls import record_financial_policy_applied, record_strategy_applied
from forex_ai.config import load_risk_profile, load_runtime_config
from forex_ai.integration.engine import (
    DecisionOrchestrator,
    clamp_bindings_for_last_good,
    paired_eligible_decisions,
    production_strategy_bindings,
)
from forex_ai.journal.db import log_audit_event, session
from forex_ai.journal.worker_boot import initialize
from forex_ai.learning.steward_agent import eligible_configs, load_active_steward_advisory, scan_hooks
from forex_ai.learning.steward_config import read_steward_config, record_steward_config_applied, steward_generation_current
from forex_ai.market.context_config import load_market_context_snapshot
from forex_ai.mt5.client import MT5Client
from forex_ai.risk.account_guard import AccountBindingError, assert_account_matches
from forex_ai.runtime.market_schedule import new_entries_allowed
from forex_ai.runtime.ops import assess_runtime_health
from forex_ai.runtime.resilience import MT5ResyncCoordinator
from forex_ai.runtime.risk_context import RiskContext, build_risk_context
from forex_ai.runtime.cashflow_drawdown import CashflowReconciliationPending
from forex_ai.advisory.regime_auto_mode import RegimeHysteresisState
from forex_ai.strategy.config import RunMode, load_strategy_snapshot, required_raw_bars
from forex_ai.strategy.history_planner import compute_history_requirements

UTC = timezone.utc
D = Decimal
enforce_ai_gate = os.getenv("FOREX_AI_ENFORCE_AI_GATE", "1").strip() != "0"
_REGIME_HYSTERESIS_STATES: dict[str, RegimeHysteresisState] = {}


def _auto_regime_mode_enabled() -> bool:
    return os.getenv("FOREX_AI_AUTO_REGIME_MODE", "0").strip() == "1"


def _already_scanned(db_path, scan_key: str) -> bool:
    with session(db_path) as con:
        row = con.execute(
            "SELECT 1 FROM audit_events WHERE source='production_v1_scanner' AND entity_id=? "
            "AND event_type IN ('V1_CANDIDATE_ACCEPTED','V1_STRATEGY_REJECTED') LIMIT 1",
            (scan_key,),
        ).fetchone()
    return row is not None


def _safety_with_account_binding(outcome):
    safety = outcome.safety
    if safety is None:
        return None
    reasons = list(safety.blocking_reasons)
    try:
        assert_account_matches(outcome.raw_account or {}, require_binding=True)
    except AccountBindingError as exc:
        reasons.append(exc.reason)
    return safety.model_copy(update={
        "reconciled": safety.reconciled and not reasons,
        "blocking_reasons": tuple(dict.fromkeys(reasons)),
    })


# Single authoritative receipt pairing, shared with orchestrator tests.
_paired_eligible_decisions = paired_eligible_decisions


def _scan_symbol(
    *,
    client: MT5Client,
    cfg,
    outcome,
    base_symbol: str,
    orchestrator: DecisionOrchestrator,
    constants: dict,
    sync_latency_ms: int = 0,
    auto_regime_mode_enabled: bool = False,
    regime_hysteresis_states: dict[str, RegimeHysteresisState] | None = None,
) -> list[dict]:
    started = perf_counter()
    market = outcome.markets[base_symbol]
    actual = outcome.symbol_mapping[base_symbol]
    broker = outcome.broker_state
    safety = _safety_with_account_binding(outcome)
    if broker is None or safety is None:
        raise RuntimeError("BROKER_STATE_UNAVAILABLE")

    contracts = {item.symbol: item for item in broker.contracts}
    ticks = {item.symbol: item for item in broker.ticks}
    contract = contracts[actual]
    tick = ticks[actual]
    now = datetime.now(UTC)
    risk_block = None
    allocations = {
        b.config.resolved_instance_id: D(str(b.operating_profile["allocated_capital_amount"]))
        for b in orchestrator.strategies
        if b.operating_profile
        and b.operating_profile.get("capital_basis") == "allocated"
        and b.operating_profile.get("allocated_capital_amount") is not None
    }
    # ALLOW_DERISK needs an attributable instance streak even when the capital
    # basis is not "allocated" and no reservation exists yet (first ENTRY).
    derisk_instances = {
        b.config.resolved_instance_id
        for b in orchestrator.strategies
        if b.operating_profile
        and (b.operating_profile.get("derisk") or {}).get("mode") == "allow_derisk"
    }
    try:
        from forex_ai.journal.repository import persist_scoped_sync_history

        persist_scoped_sync_history(cfg.db_path, outcome)
        context = build_risk_context(
            cfg.db_path, broker, now_utc=now,
            instance_allocations=allocations or None,
            instance_ids=derisk_instances or None,
        )
    except CashflowReconciliationPending as exc:
        risk_block = str(exc)
        context = RiskContext()
        log_audit_event(
            cfg.db_path, event_type="V1_SCAN_BLOCKED", source="production_v1_scanner",
            symbol=base_symbol, payload={"base_symbol": base_symbol, "reasons": [risk_block],
                                         "observation_continues": True},
        )
    tick_age = max(D("0"), D(str((now.timestamp() * 1000 - tick.time_msc) / 1000.0)))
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

    # Active strategy admission: exactly one cached D3 regime decision per
    # symbol/H1 closed-bar fingerprint, before candidate risk assessment.
    try:
        d3 = DecisionProvider.from_environment()
    except GateUnavailable:
        d3 = None
    t_regime = perf_counter()
    regime = resolve_regime(market, db_path=cfg.db_path, provider=d3)
    regime_latency_ms = int((perf_counter() - t_regime) * 1000)
    entry_window_open = new_entries_allowed(now, actual)
    from forex_ai.macro.calendar_snapshot import entry_guard

    calendar_reason, blackout = entry_guard(base_symbol, now)
    t_eval = perf_counter()
    snapshot = load_active_steward_advisory(cfg.db_path, now)
    priority_hook = shadow_hook = None
    if snapshot and snapshot.get('effective_mode') == 'RANKING_ACTIVE':
        active_configs = eligible_configs(orchestrator.strategies, actual, base_symbol)
        priority_hook, shadow_hook = scan_hooks(snapshot, base_symbol, regime.regime, now, active_configs,
                                               account=broker.account.identity_fingerprint)
    decisions = orchestrator.scan(
        market,
        account=broker.account,
        contract=contract,
        tick=tick,
        safety=safety,
        risk_context=context,
        calc_profit=calc_profit,
        calc_margin=calc_margin,
        now_utc=now,
        provider=d3,
        deterministic_gate_ok=calendar_reason is None and entry_window_open and risk_block is None,
        deterministic_gate_reason=calendar_reason or risk_block or "WEEKEND_ENTRY_CUTOFF",
        regime_decision=regime,
        auto_regime_mode_enabled=auto_regime_mode_enabled,
        regime_hysteresis_states=regime_hysteresis_states,
        macro_veto=bool(blackout is not None or calendar_reason == "MACRO_EVENT_BLACKOUT"),
        priority_adjustment_for=priority_hook,
        shadow_directive_for=shadow_hook,
        steward_generation_check=(
            (lambda: steward_generation_current(cfg.db_path, snapshot, now_utc=datetime.now(UTC)))
            if snapshot and (priority_hook or shadow_hook) else None
        ),
        confluence_for=lambda result, decision: assess_confluence(
            result, decision, db_path=cfg.db_path, provider=d3, market=market,
        ),
    )
    eval_latency_ms = int((perf_counter() - t_eval) * 1000)

    tf_ref = market.timeframes.get("M15") or market.timeframes.get("M5") or next(iter(market.timeframes.values()))
    latest_closed_m15 = tf_ref.closed_bars[-1].time_utc if tf_ref.closed_bars else now
    output: list[dict] = []
    for decision, binding in _paired_eligible_decisions(decisions, orchestrator.strategies, actual, canonical_symbol=base_symbol):
        row = decision.strategy_result
        candidate = row.candidate
        strategy_id = binding.config.version.strategy_id
        strategy_version = binding.config.version.version
        instance_id = (
            getattr(binding.config, "resolved_instance_id", None)
            or getattr(binding.config, "instance_id", None)
            or strategy_id
        )
        cfg_fp = getattr(binding.config, "fingerprint", "") or ""
        if candidate is not None and candidate.opportunity_key:
            scan_key = candidate.opportunity_key
        else:
            tf_name = str(binding.config.parameters.get("decision_timeframe", "M15"))
            strat_tf = market.timeframes.get(tf_name) or market.timeframes.get("M15")
            latest_bar_t = strat_tf.closed_bars[-1].time_utc if (strat_tf and strat_tf.closed_bars) else now
            scan_key = f"{instance_id}:{strategy_id}:{strategy_version}:{cfg_fp[:12]}:{actual}:{int(latest_bar_t.timestamp())}"
        if _already_scanned(cfg.db_path, scan_key):
            output.append({"instance_id": instance_id, "strategy": strategy_id, "status": "ALREADY_SCANNED", "scan_key": scan_key})
            continue

        arb_dec = getattr(decision, "arbitration", None)
        payload = {
            "instance_id": instance_id,
            "strategy_id": strategy_id,
            "strategy_version": strategy_version,
            "strategy_config_fingerprint": cfg_fp,
            "candidate": None if candidate is None else candidate.__dict__,
            "reason_codes": list(row.no_setup_reason_codes),
            "evidence": {"reason_codes": list(row.evidence.reason_codes), "values": dict(row.evidence.values)},
            "base_symbol": base_symbol,
            "symbol": actual,
            "market_snapshot_fingerprint": market.decision_fingerprint,
            "scan_key": scan_key,
            "closed_m15_time_utc": latest_closed_m15.isoformat(),
            "market_captured_at_utc": market.captured_at_utc.isoformat(),
            "strategy_evaluated_at_utc": now.isoformat(),
            "risk_status": ("NOT_EVALUATED" if decision.risk_result is None else
                            "APPROVED" if decision.risk_result.approved else "REJECTED"),
            "risk_approved": decision.risk_result.approved if decision.risk_result is not None else None,
            "arbitration_admitted": arb_dec.admitted if arb_dec is not None else None,
            "arbitration_rank": arb_dec.rank_index if arb_dec is not None else None,
            "opportunity_id": arb_dec.opportunity_id if arb_dec is not None else (candidate.opportunity_key if candidate is not None else None),
            "regime": regime.regime,
            "regime_reason": regime.reason_code,
            "regime_diagnostic_only": not enforce_ai_gate,
            "confluence_score": decision.confluence.score if decision.confluence else None,
            "confluence_reason": decision.confluence.reason_code if decision.confluence else None,
            "confluence_diagnostic_only": not enforce_ai_gate,
            "regime_feature_fingerprint": regime.feature_fingerprint,
            "regime_model_fingerprint": regime.model_fingerprint,
            "risk_reason_codes": list(decision.risk_result.reason_codes) if decision.risk_result is not None else [],
            "admission_reason_codes": list(decision.blocked_reasons),
            "risk_profile_fingerprint": decision.risk_result.risk_profile_fingerprint if decision.risk_result is not None else None,
            "safety_snapshot_fingerprint": safety.fingerprint,
            "safety_blocking_reasons": list(safety.blocking_reasons),
            "higher_timeframe_structure": market.context.get("higher_timeframe_structure"),
        }
        event_type = "V1_CANDIDATE_ACCEPTED" if candidate is not None else "V1_STRATEGY_REJECTED"
        log_audit_event(
            cfg.db_path,
            event_type=event_type,
            source="production_v1_scanner",
            symbol=actual,
            entity_id=scan_key,
            correlation_id=candidate.correlation_id if candidate is not None else None,
            market_time_msc=market.market_time_msc,
            payload=payload,
        )
        output.append({
            "instance_id": instance_id,
            "strategy": strategy_id,
            "status": "ACCEPTED" if candidate is not None else "REJECTED",
            "candidate_id": candidate.candidate_id if candidate is not None else None,
            "opportunity_key": candidate.opportunity_key if candidate is not None else None,
            "risk_status": payload["risk_status"],
            "risk_approved": payload["risk_approved"],
            "arbitration_admitted": payload["arbitration_admitted"],
            "reservation_id": decision.reservation_id,
            "risk_reason_codes": payload["risk_reason_codes"],
            "regime": regime.regime,
            "regime_reason": regime.reason_code,
            "regime_diagnostic_only": not enforce_ai_gate,
            "confluence_score": decision.confluence.score if decision.confluence else None,
        })

    latency_ms = int((perf_counter() - started) * 1000)
    log_audit_event(
        cfg.db_path,
        event_type="V1_SYMBOL_SCAN_LATENCY",
        source="production_v1_scanner",
        symbol=actual,
        entity_id=base_symbol,
        payload={
            "base_symbol": base_symbol,
            "symbol": actual,
            "latency_ms": latency_ms,
            "sync_latency_ms": sync_latency_ms,
            "regime_latency_ms": regime_latency_ms,
            "eval_latency_ms": eval_latency_ms,
            "calendar_blackout": blackout,
            "calendar_reason": calendar_reason,
        },
    )
    for item in output:
        item["latency_ms"] = latency_ms
    return output


from forex_ai.runtime.strategy_worker import serial_invocation

@serial_invocation("candidate_scanner")
def main() -> int:
    cfg = load_runtime_config()
    initialize(cfg.db_path)
    owner_steward_config = read_steward_config(db_path=cfg.db_path)
    if owner_steward_config.get("present") and owner_steward_config.get("valid"):
        # Record the exact revision ACK before any active advisory can apply.
        try:
            record_steward_config_applied(cfg.db_path, owner_steward_config)
        except sqlite3.Error:
            pass
    strategy_snapshot = load_strategy_snapshot()
    from forex_ai.strategy.certificates import record_expirations, certificate_path
    try:
        record_expirations(cfg.db_path, now_utc=datetime.now(UTC), path=certificate_path(strategy_snapshot.source_path))
    except (OSError, ValueError, RuntimeError, sqlite3.Error):
        # Invalid certificate catalog independently fails closed for new entries.
        log_audit_event(cfg.db_path, event_type="STRATEGY_CERTIFICATE_SWEEP_UNAVAILABLE",
                        source="candidate_scanner", payload={})
    if not strategy_snapshot.loaded_from_last_good:
        # A rejected active config never receives a worker ACK; the fallback is
        # still evaluated (clamped to SHADOW) below and never implies ENTRY.
        record_strategy_applied(cfg.db_path, strategy_snapshot, worker="candidate_scanner")
    health = assess_runtime_health(cfg.db_path)
    if not health.healthy:
        log_audit_event(
            cfg.db_path,
            event_type="V1_SCAN_BLOCKED",
            source="production_v1_scanner",
            payload={"reasons": list(health.reasons), "latest_heartbeat_state": health.latest_heartbeat_state},
        )
        print(json.dumps({"status": "blocked", "reasons": list(health.reasons)}))
        return 0

    strategy_snapshot = load_strategy_snapshot()
    market_context_snapshot = load_market_context_snapshot()
    scan_started = perf_counter()
    if strategy_snapshot.loaded_from_last_good:
        log_audit_event(
            cfg.db_path, event_type="STRATEGY_CONFIG_RELOAD_REJECTED",
            source="production_v1_scanner", entity_id=strategy_snapshot.fingerprint,
            payload={"source_path": str(strategy_snapshot.source_path),
                     "rejected_error": strategy_snapshot.rejected_error,
                     "active_fingerprint": strategy_snapshot.fingerprint},
        )
    if market_context_snapshot.loaded_from_last_good:
        log_audit_event(
            cfg.db_path, event_type="MARKET_CONTEXT_CONFIG_RELOAD_REJECTED",
            source="production_v1_scanner", entity_id=market_context_snapshot.fingerprint,
            payload={"source_path": str(market_context_snapshot.source_path),
                     "rejected_error": market_context_snapshot.rejected_error,
                     "active_fingerprint": market_context_snapshot.fingerprint},
        )
    orchestrator = DecisionOrchestrator(
        db_path=cfg.db_path, risk_profile=load_risk_profile(),
        risk_profile_for_symbol=lambda symbol, canonical_symbol=None: load_risk_profile(symbol=symbol, canonical_symbol=canonical_symbol),
        strategies=clamp_bindings_for_last_good(
            production_strategy_bindings(strategy_snapshot),
            loaded_from_last_good=strategy_snapshot.loaded_from_last_good,
        ),
        inactive_shadow_configs=tuple(record.spec.config for record in strategy_snapshot.inactive_instances.values()),
        initial_sizing_headroom=Decimal("0.90"),
        enforce_ai_admission_gate=enforce_ai_gate,
    )
    if strategy_snapshot.loaded_from_last_good:
        log_audit_event(
            cfg.db_path, event_type="ROLLBACK_TRADE_CLAMPED", source="production_v1_scanner",
            entity_id=strategy_snapshot.fingerprint,
            payload={"reason": "CONFIG_FALLBACK_ACTIVE",
                     "clamped_bindings": sum(1 for item in orchestrator.strategies
                                             if item.run_mode is not RunMode.TRADE)},
        )
    output = []
    blocked = 0
    ranking_account = None
    for base_symbol in cfg.symbols:
        # A closed XAU session cannot abort a separately live BTC scan.
        # Each coordinator owns/cleans up its own MT5 connection and heartbeat.
        client = MT5Client(cfg)
        coordinator = MT5ResyncCoordinator(
            client=client, symbols=(base_symbol,), db_path=cfg.db_path,
            bars_count=max(261, required_raw_bars(strategy_snapshot, production_only=False, include_observe=True)),
            history_requirements=compute_history_requirements(strategy_snapshot),
            load_history=True, exact_history=True, market_context=market_context_snapshot,
        )
        sym_started = perf_counter()
        outcome = coordinator.sync_once(now_utc=datetime.now(UTC))
        sync_latency_ms = int((perf_counter() - sym_started) * 1000)
        try:
            record_financial_policy_applied(cfg.db_path, strategy_snapshot, worker="candidate_scanner",
                                            canonical_symbol=base_symbol, outcome=outcome, now=datetime.now(UTC))
            if not outcome.ready:
                blocked += 1
                raw_reason = str(outcome.reason or "")
                safe_reason = (raw_reason if re.fullmatch(r"[A-Z][A-Z0-9_]*(?::[A-Za-z0-9_.-]{1,64}){0,3}", raw_reason)
                               else "SYMBOL_SYNC_FAILED")
                log_audit_event(
                    cfg.db_path, event_type="V1_SYMBOL_SYNC_BLOCKED",
                    source="production_v1_scanner", symbol=base_symbol,
                    payload={"base_symbol": base_symbol, "reason": safe_reason, "sync_latency_ms": sync_latency_ms},
                )
                output.append({"base_symbol": base_symbol, "status": "sync_blocked",
                               "reason": safe_reason, "sync_latency_ms": sync_latency_ms, "production_v1": []})
                continue
            ranking_account = getattr(outcome, "raw_account", None) or ranking_account
            v1 = _scan_symbol(
                client=client, cfg=cfg, outcome=outcome,
                base_symbol=base_symbol, orchestrator=orchestrator,
                constants=client.constants(),
                sync_latency_ms=sync_latency_ms,
                auto_regime_mode_enabled=_auto_regime_mode_enabled(),
                regime_hysteresis_states=_REGIME_HYSTERESIS_STATES,
            )
            output.append({"base_symbol": base_symbol, "status": "scanned", "sync_latency_ms": sync_latency_ms, "production_v1": v1})
        except CashflowReconciliationPending as exc:
            # Unknown broker funding state is a deterministic risk denial,
            # not an invitation to bypass risk or repeatedly crash the worker.
            blocked += 1
            reason = str(exc)
            log_audit_event(
                cfg.db_path, event_type="V1_SCAN_BLOCKED",
                source="production_v1_scanner", symbol=base_symbol,
                payload={"base_symbol": base_symbol, "reasons": [reason]},
            )
            output.append({"base_symbol": base_symbol, "status": "risk_blocked",
                           "reasons": [reason], "production_v1": []})
        except Exception as exc:
            blocked += 1
            log_audit_event(
                cfg.db_path, event_type="V1_SCAN_ERROR",
                source="production_v1_scanner", symbol=base_symbol,
                payload={"base_symbol": base_symbol, "error_type": type(exc).__name__},
            )
            output.append({"base_symbol": base_symbol, "status": "error",
                           "error_type": type(exc).__name__, "production_v1": []})
        finally:
            coordinator.close()
    try:
        from forex_ai.dashboard.strategy_ranking import read_strategy_ranking
        if ranking_account is not None:
            read_strategy_ranking(cfg.db_path, account=ranking_account)
    except Exception as exc:
        log_audit_event(cfg.db_path,event_type="STRATEGY_RANKING_UNAVAILABLE",source="candidate_scanner",
                        payload={"error_type":type(exc).__name__})
    total_latency_ms = int((perf_counter() - scan_started) * 1000)
    log_audit_event(
        cfg.db_path, event_type="V1_SCAN_LATENCY",
        source="production_v1_scanner",
        payload={"total_latency_ms": total_latency_ms, "symbol_count": len(cfg.symbols),
                 "blocked_symbols": blocked},
    )
    status = "sync_blocked" if blocked == len(cfg.symbols) else "partial" if blocked else "ok"
    has_trade_admission = any(
        any(
            d.get("status") == "ACCEPTED"
            and d.get("risk_approved") is True
            and d.get("arbitration_admitted") is True
            and bool(d.get("reservation_id"))
            for d in item.get("production_v1", [])
        )
        for item in output
    )
    if has_trade_admission:
        try:
            from forex_ai.runtime.strategy_worker import notify_workers
            notify_workers(config_path=strategy_snapshot.source_path)
        except Exception:
            pass
    print(json.dumps({"status": status, "total_latency_ms": total_latency_ms,
                      "results": output}, ensure_ascii=False, indent=2, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
