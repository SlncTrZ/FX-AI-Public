"""Decision Engine & Strategy Orchestrator.

Wing: code | Topic: decision_engine | Updated: 2026-12-10 15:08

Production bindings come from the reviewed package catalog only: the instance id
is the package id (schema 4), the evaluator is the registered package plugin, and
there is no built-in ID table, alias resolution, retired-ID filter or per-strategy
financial exemption. Risk reservation/idempotency/UNKNOWN/protection behaviour is
unchanged; every strategy is FX-AI-managed.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, replace
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any, Callable

from forex_ai.risk.tiered_compound import resolve_level_baseline
from forex_ai.advisory.models import Advisory
from forex_ai.advisory.regime_auto_mode import (
    RegimeHysteresisState,
    advance_regime_hysteresis,
    evaluate_auto_run_mode,
)
from forex_ai.advisory.regime_router import RegimeDecision
from forex_ai.advisory.confluence_scoring import ConfluenceDecision
from forex_ai.advisory.ai_gate import evaluate_ai_admission_gate, load_fresh_macro_bias
from forex_ai.mt5.contracts import AccountSnapshot, SafetySnapshot, SymbolContract, TickSnapshot
from forex_ai.risk.broker_engine import apply_fixed_volume, BrokerAwareRiskEngine, BrokerRiskResult, MarginCalculator, ProfitCalculator, RiskContext
from forex_ai.risk.candidate_priority import (
    AGREEMENT_BONUS, CONFLICT_MARGIN, MAX_STEWARD_DELTA,
    arbitration_score, composite_score, timeframe_priority,
)
from forex_ai.risk.portfolio_arbiter import (
    ActivePortfolioExposure,
    ArbitrationDecision,
    DEFAULT_SYMBOL_CORRELATION_GROUPS,
    PortfolioArbiter,
    PortfolioArbiterPolicy,
    PortfolioArbitrationResult,
    PortfolioCandidate,
    SameSideConflictPolicy,
    UnknownCorrelationPolicy,
    normalize_symbol,
)
from forex_ai.risk.profile import RiskProfile
from forex_ai.risk.reservations import (
    CurrencyConversionSpec,
    ReservationRequest,
    RiskReservationStore,
    derive_account_fingerprint,
)
from forex_ai.strategy.contracts import CandidateEnvelope, MarketSnapshot, StrategyConfig, StrategyResult, TimeframeSnapshot, fingerprint
from forex_ai.journal.grid_baskets import GridBasketLedger
from forex_ai.strategy.scope import symbol_scope_reason, market_scope_reason
from forex_ai.integration.strategy_runtime import StrategyRuntimeContext, evaluate_with_context
from forex_ai.strategy.config import (
    RunMode,
    SCHEMA_VERSION,
    StrategyConfigSnapshot,
    bundled_strategy_snapshot,
)
# NOTE: this module binds only verified Strategy Packages
# (production_strategy_bindings); research scripts use strategy_evaluators()
# below, which is catalog-backed.

from forex_ai.journal.integration_repository import (
    persist_advisory,
    persist_candidate,
    persist_risk_result,
    persist_safety_snapshot,
)
from forex_ai.journal.db import log_audit_event, session
from forex_ai.macro.entry_deadline import catalyst_deadline
from forex_ai.advisory.decision_provider import observation_model_id, DecisionProviderProtocol
from forex_ai.advisory.d3_history import D3EvaluationQueue
from forex_ai.advisory.candidate_advisory import CandidateAdvisoryQueue
from forex_ai.journal.missed_tracker import (
    MissedSetupTracker,
    persist_admissibility_decision,
    persist_scan_record,
)
from .adapters import candidate_input


StrategyCallable = Callable[[MarketSnapshot, StrategyConfig, datetime], StrategyResult]


def _like_prefix(value: str) -> str:
    """Escape a literal prefix for a SQL LIKE pattern (ESCAPE '\\')."""
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"


def _reservation_key_base(candidate_id: str, fingerprint: str) -> str:
    """Base idempotency key shared by the held-lookup and the reserve call."""
    return f"scan-res:{candidate_id}:{fingerprint[:16]}"


def _next_reservation_key(db_path, *, account_fingerprint: str, candidate_id: str,
                          fingerprint: str) -> str:
    """W6/G3: per-approval-round reservation key.

    A candidate whose prior reservation went terminal (RELEASED/EXPIRED)
    re-reserves under a new key ``<base>:rN`` so reserve() no longer
    answers RESERVATION_ALREADY_TERMINAL for a fresh approval. The count
    only runs after the held-lookup has excluded an ACTIVE reservation,
    so every counted row is already terminal. reserve() still rejects a
    same-key replay and any duplicate ACTIVE reservation for the candidate.
    """
    base = _reservation_key_base(candidate_id, fingerprint)
    with session(db_path) as con:
        prior = 0
        if con.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' "
            "AND name='risk_reservations_v1'"
        ).fetchone():
            prior = con.execute(
                "SELECT COUNT(*) FROM risk_reservations_v1 "
                "WHERE account_fingerprint=? AND candidate_id=? "
                "AND idempotency_key LIKE ? ESCAPE '\\'",
                (account_fingerprint, candidate_id, _like_prefix(base)),
            ).fetchone()[0]
    return f"{base}:r{int(prior) + 1}"


@dataclass(frozen=True)
class StrategyBinding:
    evaluate: StrategyCallable
    config: StrategyConfig
    run_mode: RunMode = RunMode.TRADE
    operating_profile: dict[str, Any] | None = None
    applied_revision: str | None = None
    exit_planner: Callable[..., tuple[str, Decimal | None, str]] | None = None
    allowed_regimes: tuple[str, ...] = ()
    auto_trade_eligible: bool = False

    @property
    def can_trade(self) -> bool:
        return self.run_mode is RunMode.TRADE


def _binding_candidate_input(binding, candidate, *, account, profile, now, contract):
    from forex_ai.risk.capital_profile import CapitalProfileError, resolve_instance_capital_policy
    inst_id = candidate.instance_id or binding.config.resolved_instance_id
    if binding.applied_revision is None and binding.operating_profile is None:
        # Explicit legacy/research fixture, not the production binding path.
        return replace(candidate_input(candidate, now_utc=now, contract=contract), instance_id=inst_id)
    try:
        effective = resolve_instance_capital_policy(binding.config, binding.operating_profile,
            account_fingerprint=account.identity_fingerprint, risk_profile=profile)
    except (CapitalProfileError, ValueError) as exc:
        base = candidate_input(candidate, now_utc=now, contract=contract,
            config_revision=binding.applied_revision)
        return replace(base, instance_id=inst_id, capital_policy_error=getattr(exc, "code", "CAPITAL_POLICY_INVALID"))
    return replace(
        candidate_input(candidate, now_utc=now, contract=contract,
            effective_capital_policy=effective, config_revision=binding.applied_revision),
        instance_id=inst_id,
    )


def package_declares(config: StrategyConfig, field: str) -> bool:
    """True when the verified package's typed model declares parameter ``field``.

    Schema-4 instances carry the package's original preset, so a declared field is
    catalog-derived evidence about that package (its own typed schema), never a
    strategy-ID table lookup.
    """
    from forex_ai.strategy.v3.registry import REGISTRY, StrategyRegistryError

    try:
        package = REGISTRY.bound_package(config)
    except (StrategyRegistryError, ValueError):
        return False
    return field in package.plugin.metadata.parameter_model.model_fields


def frozen_partial_close_plan(config: StrategyConfig, account_fingerprint: str):
    """Use only a reviewed package's original typed exit geometry."""
    if (not config.package_fingerprint or not package_declares(config, "partial_fraction")
            or not package_declares(config, "partial_trigger_r")):
        return None
    fraction = Decimal(str(config.parameters["partial_fraction"]))
    trigger = Decimal(str(config.parameters["partial_trigger_r"]))
    if not (fraction.is_finite() and 0 < fraction < 1 and trigger.is_finite() and trigger > 0):
        return None
    return account_fingerprint, config.package_fingerprint, (("take-1", str(trigger), str(fraction)),)


@dataclass(frozen=True)
class IntegratedDecision:
    strategy_result: StrategyResult
    advisory: Advisory | None
    risk_result: BrokerRiskResult | None
    blocked_reasons: tuple[str, ...] = ()
    confluence: ConfluenceDecision | None = None
    instance_id: str | None = None
    strategy_id: str | None = None
    config_fingerprint: str | None = None
    arbitration: ArbitrationDecision | None = None
    reservation_id: str | None = None
    effective_run_mode: str | None = None
    auto_mode_reason: str | None = None
    close_open_positions: bool = False

    @property
    def executable(self) -> bool:
        return self.risk_result is not None and self.risk_result.approved and not self.blocked_reasons


def strategy_evaluators() -> tuple[tuple[str, StrategyCallable], ...]:
    """Research-only evaluator table, backed by the reviewed package catalog.

    The production path (``production_strategy_bindings``) never uses this: it
    binds one exact configured instance to its own pinned package. This table
    exists so research scripts can enumerate the same package evaluators without
    importing strategy modules directly.
    """
    from forex_ai.config import PROJECT_ROOT
    from forex_ai.strategy.v3.registry import REGISTRY

    REGISTRY.ensure_loaded(PROJECT_ROOT)
    evaluators: list[tuple[str, StrategyCallable]] = []
    for package in REGISTRY.release_catalog():
        meta = package.plugin.metadata
        evaluators.append((meta.strategy_id, package.plugin().evaluate))
    return tuple(evaluators)


def _inactive_exit_planner(config: StrategyConfig):
    from forex_ai.strategy.v3.registry import REGISTRY, StrategyRegistryError

    try:
        return getattr(REGISTRY.bound_package(config).plugin, 'plan_position_exit', None)
    except StrategyRegistryError:
        return None


def production_strategy_bindings(snapshot: StrategyConfigSnapshot) -> tuple[StrategyBinding, ...]:
    """Bind every configured instance to its own verified pinned package.

    The instance id is the package id (schema 4), so the evaluator is the
    registered package plugin. No alias resolution, retired-ID filter or built-in
    ID table is consulted; a config compiled against a different catalog is
    rejected before any evaluator is built.
    """
    from forex_ai.strategy.v3.registry import REGISTRY

    if snapshot.schema_version != SCHEMA_VERSION:
        raise RuntimeError("PACKAGE_CONFIG_REQUIRED")
    if snapshot.package_catalog_fingerprint != REGISTRY.release_catalog_fingerprint:
        raise RuntimeError("PACKAGE_CATALOG_BINDING_MISMATCH")
    bindings: list[StrategyBinding] = []
    seen: set[str] = set()
    for instance_id, spec in snapshot.strategies.items():
        if instance_id != spec.config.resolved_instance_id or instance_id in seen:
            raise RuntimeError(f"STRATEGY_DUPLICATE_BINDING:{instance_id}")
        try:
            plugin_cls = REGISTRY.bound_package(spec.config).plugin
        except Exception as exc:
            raise RuntimeError(f"STRATEGY_ENABLED_WITHOUT_BINDING:{instance_id}") from exc
        seen.add(instance_id)
        bindings.append(StrategyBinding(
            evaluate=plugin_cls().evaluate,
            exit_planner=getattr(plugin_cls, "plan_position_exit", None),
            config=spec.config,
            run_mode=spec.run_mode,
            operating_profile=snapshot.operating_profile_for(instance_id),
            applied_revision=snapshot.fingerprint,
            allowed_regimes=spec.allowed_regimes,
            auto_trade_eligible=spec.auto_trade_eligible,
        ))
    return tuple(bindings)


def clamp_bindings_for_last_good(bindings, *, loaded_from_last_good: bool):
    """A last-good/rejected active config never keeps new live entry authority.

    The runtime still evaluates the restored snapshot (for visibility and
    protective context) but every TRADE binding is clamped to SHADOW until the
    active config is valid again and the normal certificate/grant path applies.
    """
    if not loaded_from_last_good:
        return tuple(bindings)
    return tuple(replace(binding, run_mode=RunMode.SHADOW)
                 if binding.run_mode is RunMode.TRADE else binding
                 for binding in bindings)


def instance_eligible_for_symbol(config: StrategyConfig, symbol: str, *, canonical_symbol: str | None = None) -> bool:
    """New-entry routing uses the exact configured instance, never type fallback."""
    return symbol_scope_reason(config, symbol, canonical_symbol=canonical_symbol) is None


_instance_eligible_for_symbol = instance_eligible_for_symbol


def paired_eligible_decisions(
    decisions: tuple[IntegratedDecision, ...] | list[IntegratedDecision],
    bindings: tuple[StrategyBinding, ...] | list[StrategyBinding],
    symbol: str,
    *,
    canonical_symbol: str | None = None,
) -> tuple[tuple[IntegratedDecision, StrategyBinding], ...]:
    """Pair only exact, unique instance/config receipts; never positional fallback."""
    eligible = tuple(
        binding for binding in bindings
        if instance_eligible_for_symbol(binding.config, symbol, canonical_symbol=canonical_symbol)
    )
    if len(decisions) != len(eligible):
        raise ValueError("DECISION_BINDING_COUNT_MISMATCH")
    by_instance = {b.config.resolved_instance_id: b for b in eligible}
    if len(by_instance) != len(eligible):
        raise ValueError("DUPLICATE_ELIGIBLE_BINDING")
    paired = []
    seen = set()
    for decision in decisions:
        instance_id = decision.instance_id
        if instance_id is None:
            raise ValueError("DECISION_BINDING_IDENTITY_MISMATCH")
        binding = by_instance.get(instance_id)
        if binding is None or instance_id in seen:
            raise ValueError("DECISION_BINDING_IDENTITY_MISMATCH")
        if (decision.strategy_id != binding.config.version.strategy_id
                or decision.config_fingerprint != binding.config.fingerprint):
            raise ValueError("DECISION_BINDING_FINGERPRINT_MISMATCH")
        seen.add(instance_id)
        paired.append((decision, binding))
    return tuple(paired)


def strategy_eligible_for_symbol(strategy_id: str, symbol: str) -> bool:
    """Deprecated compatibility query: a type alone cannot qualify a symbol."""
    return False


class DecisionOrchestrator:
    """Joins Strategy V3 -> optional Advisory -> deterministic RiskEngine.

    This component does not send broker orders. Execution remains a separate,
    explicitly armed phase after the decision has been persisted.
    """

    def __init__(
        self,
        *,
        db_path: Path,
        risk_profile: RiskProfile,
        strategies: tuple[StrategyBinding, ...] | None = None,
        provider: DecisionProviderProtocol | None = None,
        risk_profile_for_symbol: Callable[..., RiskProfile] | None = None,
        inactive_shadow_configs: tuple[StrategyConfig, ...] | None = None,
        initial_sizing_headroom: Decimal = Decimal("1"),
        enforce_ai_admission_gate: bool = False,
    ):
        self.db_path = db_path
        self.risk_profile = risk_profile
        self.risk_profile_for_symbol = risk_profile_for_symbol
        self.initial_sizing_headroom = initial_sizing_headroom
        self.enforce_ai_admission_gate = enforce_ai_admission_gate
        # None binds the bundled package config; an explicit catalog is authoritative.
        self.strategies = (production_strategy_bindings(bundled_strategy_snapshot())
                           if strategies is None else strategies)
        self._scope_universe_complete = inactive_shadow_configs is not None
        self.inactive_shadow_configs = tuple(inactive_shadow_configs or ())
        self.missed_tracker = MissedSetupTracker(db_path)
        self.evaluation_queue = D3EvaluationQueue(db_path, model_id=observation_model_id())
        self.provider = provider

    @property
    def d3_queue(self) -> D3EvaluationQueue:
        return self.evaluation_queue

    @d3_queue.setter
    def d3_queue(self, queue: D3EvaluationQueue) -> None:
        self.evaluation_queue = queue

    def _entries_allowed_by_control(self, now: datetime) -> bool:
        """Fail-closed pre-reservation control gate.

        Reserving while disarmed/KILL only fences later candidates until the
        lease expires. Honour an existing persisted control state; a database
        without one keeps legacy behaviour (the execution controller still
        enforces the same control at dispatch time).
        """
        from forex_ai.journal.db import session
        from forex_ai.journal.integration_repository import load_trading_control

        try:
            with session(self.db_path) as con:
                row = con.execute(
                    "SELECT 1 FROM trading_control_state WHERE singleton=1"
                ).fetchone()
            if row is None:
                return True
            control = load_trading_control(self.db_path)
            return bool(control.allows_new_entries(now_utc=now))
        except Exception:
            return False

    def _evaluate_strategy(self, binding: StrategyBinding, market: MarketSnapshot,
                           now: datetime, context: StrategyRuntimeContext):
        return evaluate_with_context(binding, market, now, context)

    def _simulate_shadow(
        self,
        *,
        candidate: CandidateEnvelope | None,
        binding: StrategyBinding,
        market: MarketSnapshot,
        decision_tf: TimeframeSnapshot | None,
        now: datetime,
        account: AccountSnapshot | None = None,
        contract: SymbolContract | None = None,
        tick: TickSnapshot | None = None,
        safety: SafetySnapshot | None = None,
        risk_context: RiskContext | None = None,
        calc_profit: ProfitCalculator | None = None,
        calc_margin: MarginCalculator | None = None,
        profile: RiskProfile | None = None,
    ) -> None:
        """Run the SHADOW virtual-execution step for one binding (protocol 6.2).

        Resolve strategy-owned volume through the existing broker-aware engine,
        then replay bounded closed bars in an account/instance/revision/TF scope.
        Unknown costs remain unavailable, not zero. OBSERVE bindings never reach
        this helper; a non-TRADE binding never reaches it.

        Fail-open for the scan: the candidate is still journaled and the
        decision still recorded when the simulator fails; the failure is
        logged as an audit event so a broken simulator can never silently
        drop shadow PnL.
        """
        from forex_ai.strategy.v3.simulator import ShadowSimulator

        def audit_failure(exc: Exception) -> None:
            log_audit_event(
                self.db_path,
                event_type="SHADOW_SIMULATION_FAILED",
                source="decision_engine",
                symbol=market.symbol,
                entity_id=candidate.candidate_id if candidate is not None else None,
                payload={
                    "strategy_id": binding.config.version.strategy_id,
                    "instance_id": binding.config.resolved_instance_id,
                    "error": repr(exc),
                },
            )

        simulator = None
        try:
            if account is None:
                raise ValueError("SHADOW_FINANCIAL_CONTEXT_UNAVAILABLE")
            simulator = ShadowSimulator(self.db_path,
                account_fingerprint=account.identity_fingerprint,
                instance_id=binding.config.resolved_instance_id,
                config_fingerprint=binding.config.fingerprint,
                decision_timeframe=str(binding.config.parameters.get("decision_timeframe", "M15")),
                strategy_id=binding.config.version.strategy_id, exit_planner=binding.exit_planner,
                calc_profit=calc_profit)
            # Existing stops can still execute with unavailable financial values.
            if contract is None or calc_profit is None:
                raise ValueError("SHADOW_FINANCIAL_CONTEXT_UNAVAILABLE")
            if candidate is not None:
                if tick is None or safety is None or risk_context is None or calc_margin is None:
                    raise ValueError("SHADOW_FINANCIAL_CONTEXT_UNAVAILABLE")
                effective_profile = profile or self.risk_profile
                # Use the same strategy-owned sizing/broker validation as TRADE,
                # except ignore account WEEKLY_LOSS_LIMIT so shadow evaluation
                # continues while the live account is weekly-capped.
                # Never invoke the legacy shadow sizing fallback: a package that
                # sizes its own volume must arrive with it.
                shadow_profile = effective_profile.model_copy(update={
                    "weekly_loss_limit_pct": Decimal("100"),
                    "weekly_loss_limit_amount": None,
                })
                sized_candidate = candidate
                risk_input = _binding_candidate_input(binding, sized_candidate, account=account,
                    profile=effective_profile, now=now, contract=contract)
                result = BrokerAwareRiskEngine(shadow_profile).evaluate(
                    risk_input,
                    account=account, contract=contract, tick=tick, safety=safety,
                    context=risk_context, calc_profit=calc_profit, calc_margin=calc_margin,
                    now_utc=now, run_mode="trade")
                fixed_lot = (binding.config.parameters.get("fixed_lot")
                    if sized_candidate.sizing_mode == "fixed_lot"
                    and risk_input.effective_capital_policy is None else None)
                result = apply_fixed_volume(result,
                    fixed_volume=Decimal(str(fixed_lot)) if fixed_lot is not None else None,
                    contract=contract, conservative_fee_per_lot=effective_profile.conservative_fee_per_lot,
                    calc_profit=calc_profit, calc_margin=calc_margin)
                shadow_min_lot_only = (
                    not result.approved
                    and not getattr(risk_input.effective_capital_policy, "owner_sizing_budget", False)
                    and bool(result.reason_codes)
                    and set(result.reason_codes) <= {"MIN_VOLUME_EXCEEDS_RISK", "PER_TRADE_RISK_LIMIT"}
                    and float(contract.volume_min) > 0
                )
                if result.approved or shadow_min_lot_only:
                    # Broker executable entry already includes spread; do not add it twice.
                    # BUG-007: candidates on 07 / EXECUTION WORKFLOW blocked only by min-lot risk cap
                    # simulate with broker volume_min in shadow without relaxing TRADE gates.
                    sim_vol = float(result.normalized_volume) if result.approved else float(contract.volume_min)
                    plan = frozen_partial_close_plan(binding.config, account.identity_fingerprint)
                    simulator.open_virtual_trade(replace(sized_candidate,
                        reference_entry=float(result.executable_entry)), volume=sim_vol,
                        partial_close_steps=plan[2] if plan else (), partial_close_contract=contract,
                        original_risk_anchor=(result.executable_entry, result.stop_loss) if plan else None)
                else:
                    simulator.mark_unavailable(market.symbol, "SHADOW_SIZING_UNAVAILABLE")
        except Exception as exc:  # noqa: BLE001 - failed admission must not strand existing positions
            audit_failure(exc)
            if simulator is None:
                return

        try:
            if decision_tf is not None and decision_tf.closed_bars:
                simulator.replay_closed_bars(market.symbol, decision_tf.closed_bars, now)
            else:
                simulator.mark_unavailable(market.symbol, "SHADOW_BARS_UNAVAILABLE")
        except Exception as exc:  # noqa: BLE001 - simulator must never break a scan
            audit_failure(exc)

    def scan(
        self,
        market: MarketSnapshot,
        *,
        account: AccountSnapshot,
        contract: SymbolContract,
        tick: TickSnapshot,
        safety: SafetySnapshot,
        risk_context: RiskContext,
        calc_profit: ProfitCalculator,
        calc_margin: MarginCalculator,
        now_utc: datetime,
        advisory_for: Callable[[str], Advisory | None] | None = None,
        provider: DecisionProviderProtocol | None = None,
        deterministic_gate_ok: bool = True,
        deterministic_gate_reason: str = "DETERMINISTIC_GATE_BLOCKED",
        regime_decision: RegimeDecision | None = None,
        confluence_for: Callable[[StrategyResult, RegimeDecision], ConfluenceDecision] | None = None,
        priority_adjustment_for: Callable[[StrategyBinding, StrategyResult, ConfluenceDecision | None], Decimal] | None = None,
        shadow_directive_for: Callable[[StrategyBinding], str | None] | None = None,
        steward_generation_check: Callable[[], bool] | None = None,
        auto_regime_mode_enabled: bool = False,
        regime_hysteresis_states: dict[str, RegimeHysteresisState] | None = None,
        macro_veto: bool = False,
    ) -> tuple[IntegratedDecision, ...]:
        now = now_utc.astimezone(timezone.utc)
        if not (market.symbol == contract.symbol == tick.symbol):
            raise ValueError("MARKET_CONTRACT_TICK_SYMBOL_MISMATCH")
        canonical_symbol = str(market.metadata.get("canonical_symbol") or market.symbol)
        if "canonical_symbol" in market.metadata and market.metadata.get("broker_symbol") != market.symbol:
            raise ValueError("SYMBOL_MAPPING_IDENTITY_MISMATCH")
        profile = (self.risk_profile_for_symbol(contract.symbol, canonical_symbol=canonical_symbol)
                   if self.risk_profile_for_symbol is not None else self.risk_profile)
        level_baseline, baseline_source = resolve_level_baseline(
            risk_context.level_reference_equity, None,
        )
        if level_baseline is not None:
            self.missed_tracker.sizing_context = ({
                "equity": Decimal(str(account.equity)),
                "initial_deposit": level_baseline,
                "contract_size": Decimal(str(contract.trade_contract_size)),
                "volume_min": Decimal(str(contract.volume_min)),
                "volume_max": Decimal(str(contract.volume_max)),
                "volume_step": Decimal(str(contract.volume_step)),
                "point": Decimal(str(contract.point)), "digits": contract.digits,
                "max_risk_per_trade_pct": profile.max_risk_per_trade_pct,
                "conservative_fee_per_lot": profile.conservative_fee_per_lot,
            }, calc_profit)
        else:
            self.missed_tracker.sizing_context = None
        persist_safety_snapshot(self.db_path, safety)
        # Inventory stale SHADOW scopes read-only before any replay/opening.
        # A pin or config change must not rebind old OPEN rows to the new
        # configuration. Inventory never closes or reassigns positions.
        try:
            from forex_ai.strategy.v3.simulator import (
                record_stale_shadow_scope_inventory,
            )
            known_scopes = [
                (cfg.resolved_instance_id, cfg.fingerprint,
                 str(cfg.parameters.get("decision_timeframe", "M15")))
                for cfg in (*[binding.config for binding in self.strategies],
                            *self.inactive_shadow_configs)
            ]
            record_stale_shadow_scope_inventory(
                self.db_path,
                account_fingerprint=account.identity_fingerprint,
                known_scopes=known_scopes,
                include_absent_instances=self._scope_universe_complete,
            )
        except Exception as exc:  # noqa: BLE001 - simulator must not break a scan
            log_audit_event(
                self.db_path,
                event_type="SHADOW_STALE_SCOPE_INVENTORY_FAILED",
                source="decision_engine",
                symbol=market.symbol,
                payload={"error": repr(exc)},
            )
        eligible_bindings = tuple(
            binding for binding in self.strategies
            if instance_eligible_for_symbol(binding.config, market.symbol, canonical_symbol=canonical_symbol)
        )
        # Retained origins replay only existing virtual positions. No inactive
        # evaluator, candidate, risk admission or new virtual order is called.
        def no_evaluation(*args):
            raise RuntimeError("INACTIVE_PACKAGE_EVALUATION_FORBIDDEN")

        for cfg in self.inactive_shadow_configs:
            if (cfg.package_fingerprint is not None
                    and instance_eligible_for_symbol(cfg, market.symbol, canonical_symbol=canonical_symbol)):
                reason = market_scope_reason(cfg, market)
                self._simulate_shadow(candidate=None,
                    binding=StrategyBinding(no_evaluation, cfg, RunMode.SHADOW,
                                            exit_planner=_inactive_exit_planner(cfg)),
                    market=market,
                    decision_tf=None if reason else market.timeframes.get(str(cfg.parameters["decision_timeframe"])),
                    now=now, account=account, contract=contract, calc_profit=calc_profit)
        decisions_by_idx: dict[int, IntegratedDecision] = {}

        @dataclass(frozen=True)
        class _AdmissionProposal:
            index: int
            binding: StrategyBinding
            instance_id: str
            cfg_fp: str
            strategy_result: StrategyResult
            advisory: Advisory | None
            confluence: ConfluenceDecision | None
            risk_result: BrokerRiskResult
            portfolio_candidate: PortfolioCandidate

        proposals: list[_AdmissionProposal] = []
        staged_scores: dict[int, tuple[Decimal, Decimal]] = {}
        base_risk_context = risk_context

        from forex_ai.strategy.certificates import entry_certificate_status
        hysteresis_states = regime_hysteresis_states
        if auto_regime_mode_enabled and hysteresis_states is None:
            hysteresis_states = {}
        auto_mode_reason_by_idx: dict[int, str | None] = {}
        auto_effective_mode_by_idx: dict[int, str | None] = {}
        observed_regime = (
            regime_decision.regime
            if regime_decision is not None and isinstance(regime_decision.regime, str) and regime_decision.regime
            else "DATA_UNAVAILABLE"
        )
        if (
            auto_regime_mode_enabled
            and hysteresis_states is not None
            and any(
                binding.allowed_regimes
                and binding.run_mode in (RunMode.TRADE, RunMode.SHADOW)
                for binding in eligible_bindings
            )
        ):
            state = hysteresis_states.get(market.symbol)
            if state is None:
                state = RegimeHysteresisState(observed_regime, None, 0)
            hysteresis_states[market.symbol] = advance_regime_hysteresis(state, observed_regime)
        for idx, binding in enumerate(eligible_bindings):
            certificate_reason = None
            if binding.can_trade:
                certificate_reason = entry_certificate_status(binding.config, db_path=self.db_path,
                    now_utc=now).reason
                if certificate_reason:
                    binding = replace(binding, run_mode=RunMode.SHADOW)
            auto_mode_reason: str | None = None
            if (
                auto_regime_mode_enabled
                and binding.allowed_regimes
                and binding.run_mode in (RunMode.TRADE, RunMode.SHADOW)
                and hysteresis_states is not None
            ):
                state = hysteresis_states.get(market.symbol)
                if state is None:
                    state = RegimeHysteresisState(observed_regime, None, 0)
                    hysteresis_states[market.symbol] = state
                auto_decision = evaluate_auto_run_mode(
                    strategy_id=binding.config.version.strategy_id,
                    current_mode=binding.run_mode.value,
                    active_regime=state.active_regime,
                    detailed_regime=(
                        regime_decision.detailed_regime if regime_decision is not None else None
                    ),
                    allowed_regimes=frozenset(binding.allowed_regimes),
                    auto_trade_eligible=binding.auto_trade_eligible,
                    macro_veto=macro_veto,
                )
                auto_mode_reason = auto_decision.reason_code
                if auto_decision.target_mode == "trade":
                    if binding.run_mode is not RunMode.TRADE:
                        promote_reason = entry_certificate_status(
                            binding.config, db_path=self.db_path, now_utc=now
                        ).reason
                        if promote_reason is None and binding.auto_trade_eligible:
                            binding = replace(binding, run_mode=RunMode.TRADE)
                        else:
                            binding = replace(binding, run_mode=RunMode.SHADOW)
                else:
                    binding = replace(binding, run_mode=RunMode.SHADOW)
            if auto_mode_reason is not None:
                auto_mode_reason_by_idx[idx] = auto_mode_reason
                auto_effective_mode_by_idx[idx] = binding.run_mode.value
            steward_reason = shadow_directive_for(binding) if shadow_directive_for and binding.can_trade else None
            instance_id = binding.config.resolved_instance_id
            cfg_fp = binding.config.fingerprint
            canonical_sid = binding.config.version.strategy_id
            is_macro_v2 = package_declares(binding.config, "pass2_min_confidence")
            evaluation = self._evaluate_strategy(binding, market, now,
                StrategyRuntimeContext(self.db_path, account, contract, calc_profit))
            strategy_result = evaluation.result
            candidate = strategy_result.candidate
            if is_macro_v2 and candidate is not None:
                published = strategy_result.evidence.values.get("published_at_utc")
                try:
                    if not isinstance(published, str):
                        raise ValueError("MACRO_SOURCE_TIME_INVALID")
                    deadline = catalyst_deadline(published, int(binding.config.parameters.get("max_signal_age_minutes", 120)), now)
                except (ValueError, OverflowError):
                    reason = "MACRO_SIGNAL_EXPIRED_OR_UNAVAILABLE"
                    strategy_result = StrategyResult.no_setup(reason)
                    candidate = None
                else:
                    candidate = replace(candidate, expires_at_utc=min(candidate.expires_at_utc, deadline))
                    strategy_result = replace(strategy_result, candidate=candidate)

            decision_tf_name = str(binding.config.parameters.get("decision_timeframe", "M15"))
            decision_tf = market.timeframes.get(decision_tf_name)
            closed_bar_time = (
                decision_tf.closed_bars[-1].time_utc
                if decision_tf and decision_tf.closed_bars
                else now
            )
            data_age = max(0.0, (now - market.captured_at_utc).total_seconds())
            scan_id = f"scan-{now.isoformat()}-{instance_id}-{market.symbol}-{cfg_fp[:12]}"

            if candidate is None:
                no_setup_reason = strategy_result.no_setup_reason_codes[0] if strategy_result.no_setup_reason_codes else "NO_SETUP"
                persist_scan_record(
                    self.db_path,
                    scan_id=scan_id,
                    strategy_id=canonical_sid,
                    strategy_params_hash=cfg_fp,
                    symbol=market.symbol,
                    decision_timeframe=decision_tf_name,
                    closed_bar_time_utc=closed_bar_time,
                    observed_at_utc=now,
                    run_mode=binding.run_mode.value,
                    has_setup=False,
                    reason=no_setup_reason,
                    candidate_id=None,
                    data_age_seconds=data_age,
                    payload={
                        "instance_id": instance_id,
                        "strategy_config_fingerprint": cfg_fp,
                        "evidence": {
                            "reason_codes": list(strategy_result.evidence.reason_codes),
                            "values": dict(strategy_result.evidence.values),
                        },
                    },
                )
                decisions_by_idx[idx] = IntegratedDecision(
                    strategy_result=strategy_result,
                    advisory=None,
                    risk_result=None,
                    blocked_reasons=strategy_result.no_setup_reason_codes,
                    confluence=None,
                    instance_id=instance_id,
                    strategy_id=canonical_sid,
                    config_fingerprint=cfg_fp,
                )
                # Universal Execution SHADOW: resolve open virtual trades on
                # the latest closed decision-TF bar for both SHADOW and TRADE.
                if binding.run_mode is not RunMode.OBSERVE:
                    self._simulate_shadow(
                        candidate=None, binding=binding, market=market,
                        decision_tf=decision_tf, now=now,
                        account=account, contract=contract, tick=tick, safety=safety,
                        risk_context=base_risk_context, calc_profit=calc_profit,
                        calc_margin=calc_margin, profile=profile,
                    )
                continue

            persist_candidate(self.db_path, candidate, partial_close_plan=
                              frozen_partial_close_plan(binding.config, account.identity_fingerprint))
            # Capture every signal before advisory/admission; live execution is independent.
            # Resolve the same operating_profile / effective_capital_policy used by live TRADE
            # so shadow sizing and PnL stay in parity with real orders.
            missed_risk_input = _binding_candidate_input(
                binding, candidate, account=account, profile=profile, now=now, contract=contract,
            )
            eff_policy = missed_risk_input.effective_capital_policy
            policy_error = missed_risk_input.capital_policy_error
            if eff_policy is not None:
                eff_sizing_mode = eff_policy.sizing_mode.value
                eff_risk_pct = (
                    eff_policy.risk_per_trade_pct if eff_sizing_mode == "risk_budget" else None
                )
                eff_fixed_lot = (
                    eff_policy.fixed_volume if eff_sizing_mode == "fixed_lot" else None
                )
                eff_level_policy = eff_policy.level_policy.value
                eff_allow_min_lot = (
                    eff_policy.min_lot_floor.value == "broker"
                    and eff_sizing_mode in ("risk_budget", "tiered_compound")
                )
                cap_candidates = [
                    c for c in (profile.max_risk_per_trade_pct, eff_policy.caps.max_risk_per_trade_pct)
                    if c is not None
                ]
                eff_max_risk_pct = min(cap_candidates) if cap_candidates else None
                eff_capital_basis = eff_policy.capital_basis.value
                eff_allocated_capital = eff_policy.allocated_capital_amount
            elif policy_error is not None:
                eff_sizing_mode = None
                eff_risk_pct = None
                eff_fixed_lot = None
                eff_level_policy = None
                eff_allow_min_lot = False
                eff_max_risk_pct = profile.max_risk_per_trade_pct
                eff_capital_basis = None
                eff_allocated_capital = None
            else:
                eff_sizing_mode = candidate.sizing_mode
                eff_risk_pct = candidate.proposed_risk_pct
                raw_fixed_lot = (
                    binding.config.parameters.get("fixed_lot")
                    if eff_sizing_mode == "fixed_lot" else None
                )
                eff_fixed_lot = Decimal(str(raw_fixed_lot)) if raw_fixed_lot is not None else None
                eff_level_policy = candidate.level_policy
                eff_allow_min_lot = eff_sizing_mode in ("risk_budget", "tiered_compound")
                eff_max_risk_pct = profile.max_risk_per_trade_pct
                eff_capital_basis = None
                eff_allocated_capital = None

            sizing_values = self.missed_tracker.sizing_context
            owner_sizing_budget = bool(getattr(eff_policy, "owner_sizing_budget", False))
            owner_cash_cap = profile.max_risk_per_trade_amount
            owner_account_pct = profile.max_risk_per_trade_pct
            if sizing_values is not None and policy_error is None:
                values, calculator = sizing_values
                updated_values = {
                    **values,
                    "allow_forced_min_lot": eff_allow_min_lot,
                    "sizing_mode": eff_sizing_mode,
                    "proposed_risk_pct": eff_risk_pct,
                    "level_policy": eff_level_policy,
                    "max_risk_per_trade_pct": eff_max_risk_pct,
                    "owner_sizing_budget": owner_sizing_budget,
                    "owner_account_ceiling": None,
                }
                if eff_fixed_lot is not None:
                    updated_values["fixed_lot"] = eff_fixed_lot
                if owner_sizing_budget and owner_account_pct is not None:
                    account_ceiling = Decimal(str(account.equity)) * owner_account_pct / Decimal("100")
                    updated_values["owner_account_ceiling"] = (
                        min(account_ceiling, owner_cash_cap) if owner_cash_cap is not None else account_ceiling
                    )
                if eff_capital_basis == "balance":
                    updated_values["equity"] = Decimal(str(account.balance))
                elif eff_capital_basis == "allocated" and eff_allocated_capital is not None:
                    updated_values["equity"] = eff_allocated_capital
                self.missed_tracker.sizing_context = (updated_values, calculator)
            missed_metadata: dict[str, Any] = {
                **{key: strategy_result.evidence.values[key] for key in (
                    "simulation_unavailable_reason", "entry_kind", "source_sha256",
                    "preset_sha256", "parity", "capital_basis", "source_risk_pct",
                ) if key in strategy_result.evidence.values},
                "ranking_eligible": True,
                "ranking_basis": "SHADOW_NET_V1",
                "account_currency": account.currency,
                "level_baseline_source": baseline_source,
                "account_identity_fingerprint": account.identity_fingerprint,
                "strategy_config_fingerprint": cfg_fp,
                "instance_id": instance_id,
                "decision_timeframe": decision_tf_name,
                "fixed_lot": str(eff_fixed_lot) if eff_fixed_lot is not None else None,
                "sizing_mode": eff_sizing_mode,
                "proposed_risk_pct": str(eff_risk_pct) if eff_risk_pct is not None else None,
                "level_policy": eff_level_policy,
                "max_risk_per_trade_pct": str(eff_max_risk_pct) if eff_max_risk_pct is not None else None,
                "allow_forced_min_lot": eff_allow_min_lot,
            }
            if binding.exit_planner is not None:
                missed_metadata['exit_package_pin'] = binding.config.package_fingerprint
                missed_metadata['canonical_symbol'] = candidate.canonical_symbol
            if eff_capital_basis is not None:
                missed_metadata["capital_basis"] = eff_capital_basis
            if eff_allocated_capital is not None:
                missed_metadata["allocated_capital_amount"] = str(eff_allocated_capital)
            if eff_policy is not None:
                missed_metadata["operating_profile_fingerprint"] = eff_policy.operating_fingerprint
                missed_metadata["effective_policy_fingerprint"] = eff_policy.fingerprint
                missed_metadata["owner_sizing_budget"] = owner_sizing_budget
                if owner_sizing_budget:
                    missed_metadata["owner_account_cap_pct"] = str(owner_account_pct)
                    missed_metadata["owner_cash_cap"] = str(owner_cash_cap) if owner_cash_cap is not None else None
            if policy_error is not None:
                missed_metadata["capital_policy_error"] = policy_error
                missed_metadata.setdefault("simulation_unavailable_reason", policy_error)
            self.missed_tracker.register_missed_candidate(
                candidate,
                reason="CANDIDATE_GENERATED",
                metadata=missed_metadata,
            )
            self.missed_tracker.sizing_context = sizing_values
            # Optional advisory work must not precede durable signal capture.
            CandidateAdvisoryQueue(self.db_path).enqueue(
                candidate, now_utc=now,
                evidence={"reason_codes": list(strategy_result.evidence.reason_codes),
                          "values": dict(strategy_result.evidence.values),
                          "market_context": {
                              "symbol": market.symbol,
                              "captured_at_utc": market.captured_at_utc,
                              "bid": market.bid, "ask": market.ask,
                              "closed_bars": {
                                  name: [asdict(bar) for bar in tf.closed_bars[-32:]]
                                  for name, tf in market.timeframes.items()
                              },
                              "context_basis": "LAST_32_CLOSED_BARS_PER_AVAILABLE_TIMEFRAME",
                          }},
            )
            self.evaluation_queue.enqueue(
                candidate, evaluation_window="initial",
                policy_hash=profile.fingerprint, now_utc=now,
            )
            # Preserve the original TRADE binding through evaluation. The
            # scan record below is the first durable run-mode commitment.
            # Never reopen a SHADOW receipt after this boundary.
            if (steward_reason is not None and steward_generation_check is not None
                    and not steward_generation_check()):
                steward_reason = None
            if steward_reason is not None:
                binding = replace(binding, run_mode=RunMode.SHADOW)
                if idx in auto_effective_mode_by_idx:
                    auto_effective_mode_by_idx[idx] = binding.run_mode.value
            persist_scan_record(
                self.db_path,
                scan_id=scan_id,
                strategy_id=canonical_sid,
                strategy_params_hash=cfg_fp,
                symbol=market.symbol,
                decision_timeframe=decision_tf_name,
                closed_bar_time_utc=closed_bar_time,
                observed_at_utc=now,
                run_mode=binding.run_mode.value,
                has_setup=True,
                reason="SETUP_PRODUCED",
                candidate_id=candidate.candidate_id,
                data_age_seconds=data_age,
                payload={
                    "instance_id": instance_id,
                    "strategy_config_fingerprint": cfg_fp,
                    "evidence": {
                        "reason_codes": list(strategy_result.evidence.reason_codes),
                        "values": dict(strategy_result.evidence.values),
                    },
                },
            )

            # Macro Pass2 D3 runs ONLY in the Observation Worker. The scan
            # stores a frozen 20-closed-M5-bar evidence snapshot (not live ticks).
            # Model confidence, timeout and queue availability have NO veto power.
            # The package declares this optional Pass-2 input in its own typed
            # schema; no strategy-ID table selects it.
            active_provider: Any = provider if provider is not None else self.provider
            if is_macro_v2:
                from forex_ai.macro.pass2_advisory_queue import MacroPass2AdvisoryQueue

                try:
                    MacroPass2AdvisoryQueue(self.db_path).enqueue(
                        candidate=candidate,
                        evidence=strategy_result.evidence.values,
                        now_utc=now,
                        provider_fingerprint=getattr(active_provider, "fingerprint", None),
                        account_fingerprint=account.identity_fingerprint,
                        min_confidence=float(binding.config.parameters.get("pass2_min_confidence", 0.50)),
                    )
                except Exception as exc:
                    # Optional AI telemetry cannot block deterministic admission.
                    # Log only the sanitized exception class, never raw payloads.
                    try:
                        log_audit_event(
                            self.db_path,
                            event_type="MACRO_PASS2_QUEUE_CAPTURE_UNAVAILABLE",
                            source="decision_engine",
                            symbol=candidate.symbol,
                            entity_id=candidate.candidate_id,
                            payload={
                                "error_type": type(exc).__name__,
                                "authority": "ADVISORY_ONLY",
                                "execution_effect": False,
                            },
                        )
                    except Exception:
                        pass

            # Universal independent Execution SHADOW (WP5.8): record and replay
            # virtual execution for every non-OBSERVE candidate (both SHADOW and
            # TRADE, regardless of certificate/deterministic/risk/arbitration outcome),
            # strictly isolated from mt5_deals and order_intents_v1.
            if binding.run_mode is not RunMode.OBSERVE:
                self._simulate_shadow(
                    candidate=candidate, binding=binding, market=market,
                    decision_tf=decision_tf, now=now,
                    account=account, contract=contract, tick=tick, safety=safety,
                    risk_context=base_risk_context, calc_profit=calc_profit,
                    calc_margin=calc_margin, profile=profile,
                )

            # Defense in depth: only an explicit TRADE binding reaches risk approval.
            if not binding.can_trade:
                block_reason = certificate_reason or "NOT_EXECUTED_RUN_MODE"
                if steward_reason is not None:
                    block_reason = f"STEWARD_SHADOW_DEMOTION:{steward_reason}"
                    log_audit_event(self.db_path, event_type="STEWARD_INTERVENTION", source="decision_orchestrator",
                                    symbol=canonical_symbol, entity_id=candidate.candidate_id,
                                    payload={"reason": block_reason, "scope": [account.identity_fingerprint, instance_id, cfg_fp]})
                decisions_by_idx[idx] = IntegratedDecision(
                    strategy_result=strategy_result,
                    advisory=None,
                    risk_result=None,
                    blocked_reasons=(block_reason,),
                    confluence=None,
                    instance_id=instance_id,
                    strategy_id=canonical_sid,
                    config_fingerprint=cfg_fp,
                )
                persist_admissibility_decision(
                    self.db_path,
                    decision_id=f"admiss-{candidate.candidate_id}",
                    candidate_id=candidate.candidate_id,
                    run_mode=binding.run_mode.value,
                    admissible=False,
                    reason=block_reason,
                    decision_time_utc=now,
                    policy_hash=profile.fingerprint,
                    arbitration_status="REJECTED_RUN_MODE",
                )
                self.missed_tracker.register_missed_candidate(candidate, reason=block_reason)
                continue

            if not deterministic_gate_ok:
                decisions_by_idx[idx] = IntegratedDecision(
                    strategy_result=strategy_result,
                    advisory=None,
                    risk_result=None,
                    blocked_reasons=(deterministic_gate_reason,),
                    confluence=None,
                    instance_id=instance_id,
                    strategy_id=canonical_sid,
                    config_fingerprint=cfg_fp,
                )
                persist_admissibility_decision(
                    self.db_path,
                    decision_id=f"admiss-{candidate.candidate_id}",
                    candidate_id=candidate.candidate_id,
                    run_mode=binding.run_mode.value,
                    admissible=False,
                    reason=deterministic_gate_reason,
                    decision_time_utc=now,
                    policy_hash=profile.fingerprint,
                    arbitration_status="BLOCKED_DETERMINISTIC_GATE",
                    payload={"account_fingerprint": account.identity_fingerprint, "config_fingerprint": cfg_fp},
                )
                self.missed_tracker.register_missed_candidate(candidate, reason=deterministic_gate_reason)
                continue

            # A previously admitted candidate can be scanned again on fresh
            # ticks while its PENDING/INFLIGHT/OPEN reservation is still held.
            # Its immutable candidate ID must not be re-reserved with a changed
            # price/volume/risk amount: that would overwrite the usable initial
            # approval with RESERVATION_IDENTITY_MISMATCH.  Keep the first
            # approval intact for owner/pre-send fresh-risk checks, but NEVER
            # grant a second executable decision for the repeated scan.
            if (profile.enabled and not profile.kill_switch
                    and safety.reconciled and not safety.blocking_reasons
                    and candidate.expires_at_utc > now):
                # Read-only, indexed candidate-scoped lookup. Do not trigger
                # RiskReservationStore schema DDL on every scanner tick.
                with session(self.db_path) as con:
                    held = None
                    terminal_intent = None
                    if con.execute(
                        "SELECT 1 FROM sqlite_master WHERE type='table' "
                        "AND name='risk_reservations_v1'"
                    ).fetchone():
                        held = con.execute(
                            """SELECT reservation_id,state FROM risk_reservations_v1
                               WHERE account_fingerprint=? AND candidate_id=?
                                 AND broker_symbol=? AND side=?
                                 AND strategy_id IN (?,?)
                                 AND idempotency_key LIKE ? ESCAPE '\\'
                                 AND state IN ('PENDING','INFLIGHT','OPEN')
                                 AND (
                                    state!='PENDING' OR
                                    (lease_expires_at_utc IS NOT NULL AND
                                     julianday(lease_expires_at_utc)>julianday(?))
                                 )
                               ORDER BY updated_at_utc DESC LIMIT 1""",
                            (
                                account.identity_fingerprint, candidate.candidate_id,
                                candidate.symbol, candidate.side,
                                instance_id, canonical_sid,
                                _like_prefix(_reservation_key_base(candidate.candidate_id, profile.fingerprint)),
                                now.isoformat(),
                            ),
                        ).fetchone()
                    if held is None and con.execute(
                        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='order_intents_v1'"
                    ).fetchone():
                        terminal_intent = con.execute(
                            "SELECT intent_id, state FROM order_intents_v1 WHERE candidate_id=? AND state IN ('REJECTED','CANCELLED') LIMIT 1",
                            (candidate.candidate_id,),
                        ).fetchone()
                        if terminal_intent is not None:
                            held = {"reservation_id": f"terminal:{terminal_intent['intent_id']}", "state": str(terminal_intent["state"])}
                    # W6 (2026-11-21): a terminal reservation no longer
                    # vetoes re-evaluation. A candidate with a RELEASED /
                    # EXPIRED reservation falls through to fresh risk
                    # evaluation and, if approved, re-reserves under a new
                    # per-round key (see the reserve call below).
                    # reserve() still rejects a same-key replay and any
                    # duplicate ACTIVE reservation for the candidate.
                    prior_risk = None
                    prior_admission = None
                    if held is not None:
                        prior_risk = con.execute(
                            """SELECT approved,risk_profile_fingerprint,expires_at_utc
                               FROM risk_decisions_v1 WHERE candidate_id=?
                               ORDER BY created_at_utc DESC,rowid DESC LIMIT 1""",
                            (candidate.candidate_id,),
                        ).fetchone()
                        prior_admission = con.execute(
                            """SELECT admissible,run_mode FROM admissibility_decisions_v1
                               WHERE candidate_id=?
                               ORDER BY decision_time_utc DESC,rowid DESC LIMIT 1""",
                            (candidate.candidate_id,),
                        ).fetchone()
                if (held is not None and prior_risk is not None
                        and int(prior_risk["approved"]) == 1
                        and prior_risk["risk_profile_fingerprint"] == profile.fingerprint
                        and datetime.fromisoformat(prior_risk["expires_at_utc"]) > now
                        and prior_admission is not None
                        and int(prior_admission["admissible"]) == 1
                        and prior_admission["run_mode"] == "trade"):
                    if terminal_intent is not None:
                        reason = "TERMINAL_INTENT_ALREADY_RECORDED"
                        event_type = "TERMINAL_INTENT_RESCAN_SKIPPED"
                        binding = {"intent_id": terminal_intent["intent_id"], "intent_state": terminal_intent["state"]}
                    else:
                        reason = "ACTIVE_RESERVATION_ALREADY_HELD"
                        event_type = "ACTIVE_RESERVATION_RESCAN_SKIPPED"
                        binding = {"reservation_id": held["reservation_id"], "reservation_state": held["state"]}
                    decisions_by_idx[idx] = IntegratedDecision(
                        strategy_result=strategy_result,
                        advisory=None,
                        risk_result=None,
                        blocked_reasons=(reason,),
                        instance_id=instance_id,
                        strategy_id=canonical_sid,
                        config_fingerprint=cfg_fp,
                    )
                    log_audit_event(
                        self.db_path,
                        event_type=event_type,
                        source="decision_engine",
                        symbol=candidate.symbol,
                        entity_id=candidate.candidate_id,
                        payload={
                            "reason": reason,
                            **binding,
                            "duplicate_execution_authority": False,
                            "prior_admission_preserved": True,
                        },
                    )
                    continue

            advisory: Advisory | None = None
            if advisory_for is not None:
                advisory = advisory_for(candidate.candidate_id)
            elif active_provider is not None and getattr(active_provider, "advisory_for", None) is not None:
                res = active_provider.advisory_for(candidate.candidate_id)
                advisory = res if isinstance(res, Advisory) else None
            elif callable(active_provider):
                try:
                    res = active_provider(candidate.candidate_id)
                    advisory = res if isinstance(res, Advisory) else None
                except Exception:
                    advisory = None
            if advisory is not None:
                if advisory.candidate_id != candidate.candidate_id:
                    raise ValueError("advisory candidate_id mismatch")
                persist_advisory(self.db_path, advisory, created_at_utc=now)

            confluence = None
            if confluence_for is not None:
                if regime_decision is None:
                    raise ValueError("confluence requires regime")
                confluence = confluence_for(strategy_result, regime_decision)
                if confluence.candidate_id != candidate.candidate_id:
                    raise ValueError("confluence candidate mismatch")

            gate = None
            if self.enforce_ai_admission_gate:
                mb_dir, mb_conf = load_fresh_macro_bias(self.db_path, canonical_symbol, now)
                gate = evaluate_ai_admission_gate(
                    strategy_id=binding.config.version.strategy_id,
                    side=candidate.side,
                    symbol=canonical_symbol,
                    regime=regime_decision,
                    confluence=confluence,
                    evidence_codes=tuple(strategy_result.evidence.reason_codes),
                    macro_bias_direction=mb_dir,
                    macro_bias_confidence=mb_conf,
                )
                if not gate.allowed:
                    decisions_by_idx[idx] = IntegratedDecision(
                        strategy_result=strategy_result,
                        advisory=advisory,
                        risk_result=None,
                        blocked_reasons=gate.reason_codes,
                        confluence=confluence,
                        instance_id=instance_id,
                        strategy_id=canonical_sid,
                        config_fingerprint=cfg_fp,
                    )
                    continue

            multiplier = Decimal("1")
            effective_profile = profile
            # Resolve applied Owner finance before broker-aware sizing; Alpha
            # geometry and the immutable package preset are unchanged.
            risk_input = _binding_candidate_input(binding, candidate, account=account,
                profile=effective_profile, now=now, contract=contract)
            headroom = self.initial_sizing_headroom if binding.run_mode.value == "trade" else Decimal("1")
            if gate is not None and gate.risk_multiplier < Decimal("1"):
                headroom *= gate.risk_multiplier
            risk_result = BrokerAwareRiskEngine(effective_profile).evaluate(
                risk_input,
                account=account,
                contract=contract,
                tick=tick,
                safety=safety,
                context=base_risk_context,
                calc_profit=calc_profit,
                calc_margin=calc_margin,
                now_utc=now,
                run_mode=binding.run_mode.value,
                initial_sizing_headroom=headroom,
            )
            fixed_lot_raw = (
                str(binding.config.parameters["fixed_lot"])
                if candidate.sizing_mode == "fixed_lot" and "fixed_lot" in binding.config.parameters
                and risk_input.effective_capital_policy is None else None
            )
            risk_result = apply_fixed_volume(
                risk_result,
                fixed_volume=Decimal(fixed_lot_raw) if fixed_lot_raw is not None else None,
                contract=contract,
                conservative_fee_per_lot=effective_profile.conservative_fee_per_lot,
                calc_profit=calc_profit,
                calc_margin=calc_margin,
            )
            risk_result = replace(risk_result, sizing_multiplier=multiplier)

            if not risk_result.approved:
                risk_result = persist_risk_result(self.db_path, risk_result, created_at_utc=now)
                if is_macro_v2:
                    from forex_ai.macro.two_pass import MacroFlowStore

                    MacroFlowStore(self.db_path).update_stage(
                        candidate_id=candidate.candidate_id,
                        stage="RISK_BLOCKED",
                        reason=risk_result.reason_codes[0] if risk_result.reason_codes else "REJECTED_RISK",
                        now_utc=now,
                        account_fingerprint=account.identity_fingerprint,
                    )
                decisions_by_idx[idx] = IntegratedDecision(
                    strategy_result=strategy_result,
                    advisory=advisory,
                    risk_result=risk_result,
                    blocked_reasons=risk_result.reason_codes,
                    confluence=confluence,
                    instance_id=instance_id,
                    strategy_id=canonical_sid,
                    config_fingerprint=cfg_fp,
                )
                persist_admissibility_decision(
                    self.db_path,
                    decision_id=f"admiss-{candidate.candidate_id}",
                    candidate_id=candidate.candidate_id,
                    run_mode=binding.run_mode.value,
                    admissible=False,
                    reason=risk_result.reason_codes[0] if risk_result.reason_codes else "REJECTED_RISK",
                    decision_time_utc=now,
                    policy_hash=profile.fingerprint,
                    arbitration_status="REJECTED_RISK",
                    payload={"account_fingerprint": account.identity_fingerprint, "config_fingerprint": cfg_fp},
                )
                self.missed_tracker.register_missed_candidate(
                    candidate,
                    reason=risk_result.reason_codes[0] if risk_result.reason_codes else "REJECTED_RISK",
                )
                continue

            delta = Decimal(0)
            if priority_adjustment_for is not None:
                adjustment = priority_adjustment_for(binding, strategy_result, confluence)
                if isinstance(adjustment, Decimal) and adjustment.is_finite():
                    delta = max(-MAX_STEWARD_DELTA, min(MAX_STEWARD_DELTA, adjustment))
            confluence_score = None if confluence is None or confluence.reason_code in {
                "CONFLUENCE_D3_UNAVAILABLE", "CONFLUENCE_INVALID_EVIDENCE",
            } else confluence.score
            quality = strategy_result.evidence.values.get("score")
            cand_score = composite_score(quality, confluence_score, Decimal(0))
            if delta:
                staged_scores[idx] = (composite_score(quality, confluence_score, delta), delta)
            p_cand = PortfolioCandidate(
                candidate_id=candidate.candidate_id,
                symbol=risk_result.normalized_symbol,
                side=risk_result.side,
                strategy_id=canonical_sid,
                instance_id=instance_id,
                decision_timeframe=decision_tf_name,
                decision_bar_time_utc=closed_bar_time,
                risk_amount=risk_result.projected_loss_account_currency,
                generated_at_utc=candidate.generated_at_utc,
                expires_at_utc=candidate.expires_at_utc,
                score=cand_score,
                correlation_group=base_risk_context.proposed_correlation_group,
                entry_price=risk_result.executable_entry,
                stop_loss=risk_result.stop_loss,
                take_profit=risk_result.take_profit,
                sub_opportunity_key=getattr(candidate, "opportunity_key", None),
            )
            proposals.append(
                _AdmissionProposal(
                    index=idx,
                    binding=binding,
                    instance_id=instance_id,
                    cfg_fp=cfg_fp,
                    strategy_result=strategy_result,
                    advisory=advisory,
                    confluence=confluence,
                    risk_result=risk_result,
                    portfolio_candidate=p_cand,
                )
            )

        # Phase 2: Deterministic Permutation-Invariant Portfolio Arbitration + Atomic SQLite Reservations
        self.last_arbitration_result: PortfolioArbitrationResult | None = None
        if proposals:
            equity_val = Decimal(str(account.equity))
            effective_eq = equity_val if (equity_val.is_finite() and equity_val > 0) else Decimal("1")
            limits = profile.portfolio_risk_limits(effective_eq)
            total_risk_cap, corr_risk_cap = limits.total_budget, limits.correlated_budget
            per_trade_cap = (effective_eq * profile.max_risk_per_trade_pct / Decimal("100")
                             if profile.max_risk_per_trade_pct is not None else None)
            if profile.max_risk_per_trade_amount is not None:
                per_trade_cap = (min(per_trade_cap, profile.max_risk_per_trade_amount)
                                 if per_trade_cap is not None else profile.max_risk_per_trade_amount)

            corr_groups = dict(DEFAULT_SYMBOL_CORRELATION_GROUPS)
            canonical_group = corr_groups.get(normalize_symbol(canonical_symbol))
            if canonical_group:
                corr_groups[normalize_symbol(contract.symbol)] = canonical_group
            prop_grp_raw = str(base_risk_context.proposed_correlation_group or "").strip().upper()
            if prop_grp_raw and prop_grp_raw != "UNKNOWN":
                try:
                    corr_groups[normalize_symbol(contract.symbol)] = prop_grp_raw
                except ValueError:
                    pass
            unknown_corr_policy = (
                UnknownCorrelationPolicy.FAIL_CLOSED
                if prop_grp_raw == "UNKNOWN"
                else UnknownCorrelationPolicy.CONSERVATIVE
            )

            arb_policy = PortfolioArbiterPolicy(
                max_active_orders=profile.max_active_orders,
                max_total_open_risk_amount=total_risk_cap,
                max_correlated_risk_amount=corr_risk_cap,
                max_risk_per_trade_amount=per_trade_cap,
                symbol_correlation_groups=corr_groups,
                symbol_aliases={contract.symbol: normalize_symbol(canonical_symbol)},
                unknown_correlation_policy=unknown_corr_policy,
                same_side_policy=SameSideConflictPolicy.ALLOW_WITHIN_BASKET,
                enforce_total_budget=limits.enforce_total,
                enforce_correlated_budget=limits.enforce_correlated,
            )

            existing_exposures: list[ActivePortfolioExposure] = []
            grid_ownership = GridBasketLedger(self.db_path).portfolio_ownership(account.identity_fingerprint)
            for item in getattr(base_risk_context, "existing_positions", ()):
                pos = getattr(item, "position", item)
                pos_risk_raw = getattr(item, "risk_amount", None) or getattr(pos, "risk_amount", None)
                if pos_risk_raw is not None:
                    pos_risk = Decimal(str(pos_risk_raw))
                elif getattr(pos, "sl", 0) and float(pos.sl) > 0:
                    try:
                        pos_pnl = Decimal(
                            str(
                                calc_profit(
                                    str(pos.side).upper(),
                                    str(pos.symbol),
                                    Decimal(str(pos.volume)),
                                    Decimal(str(pos.price_current)),
                                    Decimal(str(pos.sl)),
                                )
                            )
                        )
                        pos_risk = max(Decimal("0"), -pos_pnl) + profile.conservative_fee_per_lot * Decimal(
                            str(pos.volume)
                        )
                    except Exception:
                        pos_risk = total_risk_cap
                else:
                    pos_risk = total_risk_cap
                item_grp = getattr(item, "correlation_group", None) or corr_groups.get(normalize_symbol(str(pos.symbol)))
                existing_exposures.append(
                    ActivePortfolioExposure(
                        exposure_id=f"open:{getattr(item, 'intent_id', None) or getattr(pos, 'ticket', id(pos))}",
                        symbol=str(pos.symbol),
                        side=str(pos.side).upper(),
                        risk_amount=pos_risk if pos_risk >= 0 else Decimal("0"),
                        correlation_group=item_grp,
                        **grid_ownership.get(("position", int(getattr(pos,"ticket",0)), str(pos.symbol)), {}),
                    )
                )
            for pe in getattr(base_risk_context, "pending_exposures", ()):
                pe_risk = Decimal(str(getattr(pe, "risk_amount", None) or total_risk_cap))
                if getattr(pe, "stop_loss", None) is not None and getattr(pe, "entry", None) is not None:
                    try:
                        pe_pnl = Decimal(
                            str(
                                calc_profit(
                                    str(pe.side).upper(),
                                    str(pe.symbol),
                                    Decimal(str(pe.volume)),
                                    Decimal(str(pe.entry)),
                                    Decimal(str(pe.stop_loss)),
                                )
                            )
                        )
                        pe_risk = max(Decimal("0"), -pe_pnl) + profile.conservative_fee_per_lot * Decimal(
                            str(pe.volume)
                        )
                    except Exception:
                        pe_risk = total_risk_cap
                pe_grp = getattr(pe, "correlation_group", None) or corr_groups.get(normalize_symbol(str(pe.symbol)))
                existing_exposures.append(
                    ActivePortfolioExposure(
                        exposure_id=str(pe.intent_id),
                        symbol=str(pe.symbol),
                        side=str(pe.side).upper(),
                        risk_amount=pe_risk if pe_risk >= 0 else Decimal("0"),
                        correlation_group=pe_grp,
                        **grid_ownership.get(("order", int(str(pe.intent_id).split(":")[-1]) if str(pe.intent_id).split(":")[-1].isdigit() else 0, str(pe.symbol)), {}),
                    )
                )

            arbiter = PortfolioArbiter(arb_policy)
            # Confluence may have outlived the Owner revision. Commit the
            # entire score vector once, or use every original neutral score.
            if staged_scores and (steward_generation_check is None or steward_generation_check()):
                for pos, prop in enumerate(proposals):
                    if prop.index not in staged_scores:
                        continue
                    score, delta = staged_scores[prop.index]
                    proposals[pos] = replace(prop, portfolio_candidate=replace(prop.portfolio_candidate, score=score))
                    if delta < 0:
                        log_audit_event(self.db_path, event_type="STEWARD_INTERVENTION", source="decision_orchestrator",
                                        symbol=canonical_symbol, entity_id=prop.portfolio_candidate.candidate_id,
                                        payload={"priority_delta": str(delta), "scope": [account.identity_fingerprint,
                                                 prop.instance_id, prop.cfg_fp]})
            # Count strategy types, not repeated signals or instances of one type.
            supporters: dict[str, set[str]] = {}
            for prop in proposals:
                cand = prop.portfolio_candidate
                if cand.expires_at_utc is None or cand.expires_at_utc > now:
                    supporters.setdefault(cand.side, set()).add(cand.strategy_id)
            proposals = [
                replace(prop, portfolio_candidate=replace(
                    prop.portfolio_candidate, score=prop.portfolio_candidate.score + AGREEMENT_BONUS,
                )) if len(supporters.get(prop.portfolio_candidate.side, ())) >= 2 else prop
                for prop in proposals
            ]
            candidates = [replace(c, score=arbitration_score(c.score, c.decision_timeframe))
                          for c in (p.portfolio_candidate for p in proposals)]
            arb_result = arbiter.arbitrate(candidates, existing_exposures=existing_exposures, now_utc=now)
            # An opposing candidate only counts if it could win without the
            # other side present. Keep broker-exposure conflict reasons intact.
            if len(supporters) == 2 and not any(
                normalize_symbol(exp.symbol, symbol_aliases=arb_policy.symbol_aliases) == normalize_symbol(canonical_symbol)
                for exp in existing_exposures
            ):
                leaders = []
                by_id = {p.portfolio_candidate.candidate_id: p.portfolio_candidate.score for p in proposals}
                for side in ("BUY", "SELL"):
                    side_result = arbiter.arbitrate([c for c in candidates if c.side == side],
                                                  existing_exposures=existing_exposures, now_utc=now)
                    if side_result.admitted:
                        leaders.append(by_id[side_result.admitted[0].candidate_id])
                if len(leaders) == 2 and abs(leaders[0] - leaders[1]) <= CONFLICT_MARGIN:
                    baseline = arbiter.arbitrate((), existing_exposures=existing_exposures, now_utc=now)
                    held = tuple(replace(d, admitted=False, reason_codes=("CONFLICT_STAND_ASIDE", *d.reason_codes))
                                 for d in arb_result.decisions)
                    arb_result = replace(baseline, decisions=held, rejected=held, batch_fingerprint=fingerprint({
                        "policy": "CONFLICT_STAND_ASIDE", "provisional_batch": arb_result.batch_fingerprint,
                    }))
            self.last_arbitration_result = arb_result
            arb_by_cand = {d.candidate_id: d for d in arb_result.decisions}
            admitted_any = len(arb_result.admitted) > 0
            reservation_store = RiskReservationStore(self.db_path)

            acc_cur = str(account.currency or "USD").strip().upper()
            units_per_usd = Decimal("100") if acc_cur == "USC" else Decimal("1")
            acct_fp = account.identity_fingerprint or derive_account_fingerprint(
                account.login, account.server, acc_cur
            )
            from forex_ai.risk.exposure_capacity import build_capacity_evidence
            capacity_evidence=None
            capacity_error=None
            try:
                capacity_evidence=build_capacity_evidence(account=account,profile=profile,
                    context=base_risk_context,calc_profit=calc_profit,
                    symbol_aliases={contract.symbol:normalize_symbol(canonical_symbol)},groups=corr_groups)
            except ValueError as exc:
                capacity_error=str(exc) or "CAPACITY_EVIDENCE_UNAVAILABLE"

            for prop in sorted(proposals, key=lambda item: arb_by_cand[item.portfolio_candidate.candidate_id].rank_index):
                arb_dec = arb_by_cand[prop.portfolio_candidate.candidate_id]
                candidate = prop.strategy_result.candidate
                assert candidate is not None
                risk_result = replace(
                    prop.risk_result,
                    composite_score=float(prop.portfolio_candidate.score),
                    timeframe_priority=timeframe_priority(prop.portfolio_candidate.decision_timeframe),
                )
                reservation_id: str | None = None

                if not arb_dec.admitted:
                    extra_reasons = list(arb_dec.reason_codes)
                    if admitted_any or existing_exposures:
                        extra_reasons.append("PORTFOLIO_SLOT_CLAIMED")
                    risk_result = replace(
                        risk_result,
                        approved=False,
                        reason_codes=tuple(dict.fromkeys((*risk_result.reason_codes, *extra_reasons))),
                    )
                    risk_result = persist_risk_result(self.db_path, risk_result, created_at_utc=now)
                    decisions_by_idx[prop.index] = IntegratedDecision(
                        strategy_result=prop.strategy_result,
                        advisory=prop.advisory,
                        risk_result=risk_result,
                        blocked_reasons=risk_result.reason_codes,
                        confluence=prop.confluence,
                        instance_id=prop.instance_id,
                        strategy_id=prop.binding.config.version.strategy_id,
                        config_fingerprint=prop.cfg_fp,
                        arbitration=arb_dec,
                    )
                    persist_admissibility_decision(
                        self.db_path,
                        decision_id=f"admiss-{candidate.candidate_id}",
                        candidate_id=candidate.candidate_id,
                        run_mode=prop.binding.run_mode.value,
                        admissible=False,
                        reason=risk_result.reason_codes[0] if risk_result.reason_codes else "REJECTED_ARBITRATION",
                        decision_time_utc=now,
                        policy_hash=profile.fingerprint,
                        arbitration_status="REJECTED_ARBITRATION",
                        payload={
                            "account_fingerprint": account.identity_fingerprint,
                            "config_fingerprint": prop.cfg_fp,
                            "arbitration_batch_fingerprint": arb_result.batch_fingerprint,
                            "opportunity_id": arb_dec.opportunity_id,
                            "rank_index": arb_dec.rank_index,
                            "composite_score": risk_result.composite_score,
                            "reason_codes": list(arb_dec.reason_codes),
                        },
                    )
                    self.missed_tracker.register_missed_candidate(
                        candidate,
                        reason=risk_result.reason_codes[0] if risk_result.reason_codes else "REJECTED_ARBITRATION",
                    )
                    continue

                # Admitted by PortfolioArbiter -> Atomic DB Reservation (R4).
                risk_budget = risk_result.risk_budget
                if risk_result.approved and (risk_budget is None or risk_budget <= 0):
                    risk_result = replace(risk_result, approved=False,
                        reason_codes=(*risk_result.reason_codes, "RISK_BUDGET_MISSING"))
                if risk_result.approved and not self._entries_allowed_by_control(now):
                    # A disarmed / kill-switched / execution-disabled control must
                    # not consume a reservation slot or keep non-zero sizing.
                    risk_result = replace(
                        risk_result,
                        approved=False,
                        normalized_volume=Decimal("0"),
                        projected_loss_account_currency=Decimal("0"),
                        margin_required=Decimal("0"),
                        reason_codes=(*risk_result.reason_codes, "NOT_EXECUTED_RUN_MODE"),
                    )
                if risk_result.approved and risk_budget is not None:
                    # W6/G4: cap the PENDING lease at 600s; a stale pending
                    # reservation must not fence the slot until candidate expiry.
                    lease_secs = min(600, max(30, int((candidate.expires_at_utc - now).total_seconds())))
                    # W6/G3: per-approval-round key; a terminal prior
                    # reservation must not veto a fresh approval.
                    reserve_key = _next_reservation_key(
                        self.db_path, account_fingerprint=acct_fp,
                        candidate_id=candidate.candidate_id,
                        fingerprint=risk_result.risk_profile_fingerprint,
                    )
                    eff_corr = arb_dec.effective_correlation_bucket or arb_dec.correlation_group or "UNGROUPED"
                    res_req = ReservationRequest(
                        account_fingerprint=acct_fp,
                        opportunity_id=arb_dec.opportunity_id,
                        candidate_id=candidate.candidate_id,
                        idempotency_key=reserve_key,
                        strategy_id=prop.binding.config.version.strategy_id,
                        instance_id=prop.instance_id,
                        symbol=risk_result.normalized_symbol,
                        symbol_aliases={contract.symbol: normalize_symbol(canonical_symbol)},
                        side=risk_result.side,
                        correlation_group=eff_corr,
                        volume=risk_result.normalized_volume,
                        volume_min=Decimal(str(contract.volume_min)),
                        volume_max=Decimal(str(contract.volume_max)),
                        volume_step=Decimal(str(contract.volume_step)),
                        risk_amount=risk_result.projected_loss_account_currency,
                        margin_required=risk_result.margin_required,
                        # A floor approval reserves its true broker-priced loss,
                        # not the smaller nominal sizing target. Preserve the
                        # account hard ceiling independently.
                        per_trade_budget=min(
                            max(risk_budget, risk_result.projected_loss_account_currency)
                            if risk_result.minimum_lot_applied else risk_budget,
                            per_trade_cap if per_trade_cap is not None else Decimal("Infinity"),
                        ),
                        total_risk_budget=total_risk_cap,
                        correlated_risk_budget=corr_risk_cap,
                        max_active_orders=profile.max_active_orders,
                        strategy_max_orders=risk_result.instance_order_limit,
                        strategy_max_risk_amount=risk_result.instance_open_risk_budget,
                        lease_seconds=lease_secs,
                        conversion=CurrencyConversionSpec(
                            account_currency=acc_cur,
                            equity=effective_eq,
                            equity_currency=acc_cur,
                            risk_amount_currency=acc_cur,
                            budget_currency=acc_cur,
                            account_units_per_usd=units_per_usd,
                        ),
                        available_margin_free=Decimal(str(account.margin_free)) if getattr(account, "margin_free", None) is not None else None,
                        min_margin_reserve=profile.min_margin_reserve_pct * effective_eq / Decimal("100"),
                        metadata={
                            "batch_fingerprint": arb_result.batch_fingerprint,
                            "rank_index": arb_dec.rank_index,
                            "instance_id": prop.instance_id,
                        },
                        block_duplicate_strategy_symbol=True,
                    )
                    try:
                        if capacity_evidence is None:
                            raise ValueError(capacity_error or "CAPACITY_EVIDENCE_UNAVAILABLE")
                        res_outcome = reservation_store.reserve(
                            replace(res_req,capacity_evidence=capacity_evidence), now_utc=now)
                    except ValueError as exc:
                        res_reason = str(exc) or "RESERVATION_REJECTED"
                        res_outcome = None
                        risk_result = replace(
                            risk_result,
                            approved=False,
                            reason_codes=tuple(dict.fromkeys((*risk_result.reason_codes, res_reason, "PORTFOLIO_SLOT_CLAIMED"))),
                        )
                    if res_outcome is not None:
                        if not res_outcome.approved:
                            risk_result = replace(
                                risk_result,
                                approved=False,
                                reason_codes=tuple(dict.fromkeys((*risk_result.reason_codes, *res_outcome.reason_codes, "PORTFOLIO_SLOT_CLAIMED"))),
                            )
                        elif res_outcome.reservation is not None:
                            reservation_id = res_outcome.reservation.reservation_id

                risk_result = persist_risk_result(self.db_path, risk_result, created_at_utc=now)
                if package_declares(prop.binding.config, "pass2_min_confidence"):
                    from forex_ai.macro.two_pass import MacroFlowStore

                    MacroFlowStore(self.db_path).update_stage(
                        candidate_id=candidate.candidate_id,
                        stage="RISK_APPROVED" if risk_result.approved else "RISK_BLOCKED",
                        reason="RISK_APPROVED" if risk_result.approved else (risk_result.reason_codes[0] if risk_result.reason_codes else "REJECTED_RESERVATION"),
                        now_utc=now,
                        account_fingerprint=acct_fp,
                    )
                decisions_by_idx[prop.index] = IntegratedDecision(
                    strategy_result=prop.strategy_result,
                    advisory=prop.advisory,
                    risk_result=risk_result,
                    blocked_reasons=risk_result.reason_codes if not risk_result.approved else (),
                    confluence=prop.confluence,
                    instance_id=prop.instance_id,
                    strategy_id=prop.binding.config.version.strategy_id,
                    config_fingerprint=prop.cfg_fp,
                    arbitration=arb_dec,
                    reservation_id=reservation_id,
                )
                persist_admissibility_decision(
                    self.db_path,
                    decision_id=f"admiss-{candidate.candidate_id}",
                    candidate_id=candidate.candidate_id,
                    run_mode=prop.binding.run_mode.value,
                    admissible=risk_result.approved,
                    reason="APPROVED" if risk_result.approved else (risk_result.reason_codes[0] if risk_result.reason_codes else "REJECTED_RESERVATION"),
                    decision_time_utc=now,
                    policy_hash=profile.fingerprint,
                    arbitration_status="APPROVED" if risk_result.approved else "REJECTED_RESERVATION",
                    payload={
                        "account_fingerprint": account.identity_fingerprint,
                        "config_fingerprint": prop.cfg_fp,
                        "arbitration_batch_fingerprint": arb_result.batch_fingerprint,
                        "opportunity_id": arb_dec.opportunity_id,
                        "rank_index": arb_dec.rank_index,
                        "composite_score": risk_result.composite_score,
                        "reservation_id": reservation_id,
                    },
                )
                if not risk_result.approved:
                    self.missed_tracker.register_missed_candidate(
                        candidate,
                        reason=risk_result.reason_codes[0] if risk_result.reason_codes else "REJECTED_RESERVATION",
                    )

        ordered_decisions = tuple(
            replace(
                decisions_by_idx[i],
                effective_run_mode=auto_effective_mode_by_idx.get(i),
                auto_mode_reason=auto_mode_reason_by_idx.get(i),
                close_open_positions=False,
            )
            for i in range(len(eligible_bindings))
        )
        self.last_paired_decisions = tuple(zip(ordered_decisions, eligible_bindings))
        return ordered_decisions
