"""Read-only bridge from a completed scanner decision to an ACS opportunity.

No scanner registration or broker I/O. Caller must supply a reviewed account
snapshot and session. Money conversion assumes linear loss per lot for the
same instrument and contract; never use it to approve an executable volume.
"""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal
from typing import TYPE_CHECKING

from forex_ai.risk.acs_capacity import FillSample, proven_volume
from forex_ai.risk.acs_competence import NetObservation
from forex_ai.risk.acs_memory import CapitalMemory
from forex_ai.risk.acs_portfolio import Opportunity

if TYPE_CHECKING:
    from collections.abc import Iterable

    from forex_ai.integration.engine import IntegratedDecision


def observe_decision(
    decision: IntegratedDecision,
    *,
    account: str,
    currency: str,
    memory: CapitalMemory,
    session: str,
    group: str,
    priority: Decimal,
    min_lot: Decimal,
    samples: Iterable[FillSample],
    max_shortfall_bps: Decimal,
    min_fills: int,
    window: timedelta,
    evidence: tuple[NetObservation, ...],
) -> Opportunity:
    risk = decision.risk_result
    if (
        not decision.executable
        or risk is None
        or risk.expires_at_utc <= memory.at
        or (account, currency) != (memory.account, memory.currency)
        or risk.equity_before_entry != memory.equity
        or not decision.config_fingerprint
    ):
        raise ValueError("ACS_INELIGIBLE_DECISION")
    parts = (
        account,
        currency,
        decision.config_fingerprint,
        risk.normalized_symbol,
        session,
    )
    if any(not x.strip() or ":" in x for x in parts):
        raise ValueError("ACS_INVALID_SCOPE")
    scope = ":".join(parts)
    budget = risk.risk_budget
    if budget is None or not all(
        isinstance(x, Decimal) and x.is_finite() and x > 0
        for x in (
            min_lot,
            budget,
            risk.normalized_volume,
            risk.projected_loss_account_currency,
        )
    ):
        raise ValueError("ACS_UNPRICED_DECISION")
    volume = proven_volume(
        samples,
        scope=scope,
        as_of=memory.at,
        window=window,
        max_shortfall_bps=max_shortfall_bps,
        min_fills=min_fills,
    )
    per_lot = risk.projected_loss_account_currency / risk.normalized_volume
    return Opportunity(
        risk.candidate_id,
        scope,
        group,
        priority,
        budget,
        min(risk.projected_loss_account_currency, volume * per_lot),
        min_lot * per_lot,
        evidence,
    )
