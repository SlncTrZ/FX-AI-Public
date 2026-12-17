"""Shadow-only capital proposal for one account snapshot. No broker or journal effects."""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal

from forex_ai.risk.acs_allocation import Proposal, allocate
from forex_ai.risk.acs_competence import NetObservation, assess_competence
from forex_ai.risk.acs_curve import capital_fraction
from forex_ai.risk.acs_defense import DefenseState
from forex_ai.risk.acs_maturity import MaturityObservation, assess_maturity
from forex_ai.risk.acs_memory import CapitalMemory
from forex_ai.risk.acs_shadow import evaluate_shadow


@dataclass(frozen=True)
class CapitalRules:
    small_limit: Decimal
    growth_fraction: Decimal
    survival_fraction: Decimal
    defense_at: Decimal
    recover_below: Decimal
    curve: str
    min_cycles: int
    min_clusters: int
    expiry: timedelta


@dataclass(frozen=True)
class Opportunity:
    candidate_id: str
    scope: str  # reviewed account/strategy/revision scope, never a display label
    group: str
    priority: Decimal
    owner_budget: Decimal
    capacity: Decimal
    min_loss: Decimal
    evidence: tuple[NetObservation, ...]


@dataclass(frozen=True)
class CapitalReport:
    budgets: dict[str, Decimal]
    reasons: dict[str, tuple[str, ...]]
    defense: DefenseState
    activation_allowed: bool = field(default=False, init=False)


def propose_portfolio(
    *,
    memory: CapitalMemory,
    history: Sequence[MaturityObservation],
    opportunities: Sequence[Opportunity],
    rules: CapitalRules,
    defense: DefenseState,
    inception_at: datetime | None,
    event_id: str,
    available: Decimal,
    slots: int,
    group_caps: Mapping[str, Decimal],
    recovery_confirmations: int,
) -> CapitalReport:
    """Use only resolved outcomes available at the snapshot. All limits are remaining money."""
    stage = assess_maturity(
        history,
        scope=memory.account,
        as_of=memory.at,
        inception_at=inception_at,
        min_distinct_cycles=rules.min_cycles,
        min_independent_clusters=rules.min_clusters,
        expiry=rules.expiry,
    )
    verified = stage.verified and not (
        stage.future_count
        or stage.invalid_count
        or stage.ambiguous_count
        or stage.wrong_scope_count
        or "BEFORE_INCEPTION" in stage.reason_codes
    )
    guard = defense.advance(
        drawdown=memory.drawdown,
        defense_at=rules.defense_at,
        recover_below=rules.recover_below,
        confirmations=recovery_confirmations,
        evidence_ok=verified,
        event_id=event_id,
        at=memory.at,
    )
    fraction = capital_fraction(
        peak_equity=memory.peak_equity,
        small_limit=rules.small_limit,
        growth_fraction=rules.growth_fraction,
        survival_fraction=rules.survival_fraction,
        early=stage.early,
        curve=rules.curve,
    )
    proposals = []
    reasons = {}
    for item in opportunities:
        if not item.scope.startswith(memory.account + ":"):
            raise ValueError("ACS_ACCOUNT_SCOPE_MISMATCH")
        skill = assess_competence(
            item.evidence,
            scope=item.scope,
            as_of=memory.at,
            min_clusters=rules.min_clusters,
            window=rules.expiry,
        )
        # Apply the drawdown haircut once. Further multipliers may only reduce the proposal.
        result = evaluate_shadow(
            equity=memory.equity,
            peak_equity=memory.peak_equity,
            drawdown=memory.drawdown,
            early=stage.early,
            small_limit=rules.small_limit,
            owner_budget=item.owner_budget,
            capacity=item.capacity,
            min_lot_loss=item.min_loss,
            growth_fraction=fraction,
            survival_fraction=fraction,
            defense_at=rules.defense_at,
            verified=verified,
        )
        value = result["budget"] * skill.factor * guard.factor
        proposals.append(
            Proposal(
                candidate_id=item.candidate_id,
                account=memory.account,
                group=item.group,
                priority=item.priority,
                budget=value,
                capacity=item.capacity,
                min_loss=item.min_loss,
            )
        )
        reasons[item.candidate_id] = (
            result["state"],
            result["reason"],
            skill.state,
            guard.state,
        )
    budgets = allocate(
        proposals,
        account=memory.account,
        available=available,
        slots=slots,
        group_caps=group_caps,
    )
    for row in proposals:
        if budgets[row.candidate_id] < row.budget:
            reasons[row.candidate_id] += ("PORTFOLIO_OR_LOT_LIMIT",)
    return CapitalReport(budgets, reasons, guard)
