"""ACS shadow observer — offline risk proposal, no execution authority.
Wing: risk | Topic: acs_shadow | Updated: 2026-12-17 14:30

Pure keyword-only observer returning a proposal budget without mutating runtime
state or granting activation. peak_equity is the absolute money peak, while
drawdown is a unitized flow-neutral fraction; they are not derived from each
other. Both growth and survival fractions scale with (1 - drawdown), so a loss
alone never raises the pre-cap risk fraction. Owner budget is already effective
money after existing gates and buffer; no second 95% factor is applied.
"""

from __future__ import annotations

from decimal import Decimal

ZERO = Decimal(0)

UNVERIFIED = "UNVERIFIED"
EARLY_SMALL_GROWTH = "EARLY_SMALL_GROWTH"
SURVIVAL_FIRST = "SURVIVAL_FIRST"
DEFENSE_HOLD = "DEFENSE_HOLD"

__all__ = ["evaluate_shadow"]


def _result(budget: Decimal, state: str, reason: str) -> dict:
    return {
        "budget": budget,
        "state": state,
        "reason": reason,
        "activation_allowed": False,
    }


def evaluate_shadow(
    *,
    equity: Decimal,
    peak_equity: Decimal,
    drawdown: Decimal,
    early: bool,
    small_limit: Decimal,
    owner_budget: Decimal,
    growth_fraction: Decimal,
    survival_fraction: Decimal,
    defense_at: Decimal,
    min_lot_loss: Decimal,
    capacity: Decimal,
    verified: bool,
) -> dict:
    """Return an offline ACS budget proposal; invalid input fails closed."""
    decimals = (
        equity,
        peak_equity,
        drawdown,
        small_limit,
        owner_budget,
        growth_fraction,
        survival_fraction,
        defense_at,
        min_lot_loss,
        capacity,
    )
    if type(early) is not bool or type(verified) is not bool:
        return _result(ZERO, DEFENSE_HOLD, "INVALID_INPUT")
    if not all(isinstance(value, Decimal) and value.is_finite() for value in decimals):
        return _result(ZERO, DEFENSE_HOLD, "INVALID_INPUT")
    if (
        equity <= ZERO
        or peak_equity <= ZERO
        or equity > peak_equity
        or small_limit <= ZERO
        or owner_budget < ZERO
        or capacity < ZERO
        or min_lot_loss <= ZERO
        or not (ZERO < growth_fraction <= Decimal(1))
        or not (ZERO < survival_fraction <= Decimal(1))
        or growth_fraction < survival_fraction
        or not (ZERO < defense_at <= Decimal(1))
        or not (ZERO <= drawdown < Decimal(1))
    ):
        return _result(ZERO, DEFENSE_HOLD, "INVALID_INPUT")

    if not verified:
        return _result(ZERO, UNVERIFIED, "UNVERIFIED")

    if drawdown >= defense_at:
        return _result(ZERO, DEFENSE_HOLD, "DEFENSE_THRESHOLD")

    if early and peak_equity < small_limit:
        state = EARLY_SMALL_GROWTH
        proposed_fraction = growth_fraction * (Decimal(1) - drawdown)
        reason = "GROWTH_FRACTION"
    else:
        state = SURVIVAL_FIRST
        proposed_fraction = survival_fraction * (Decimal(1) - drawdown)
        reason = "SURVIVAL_CAP"

    budget = equity * proposed_fraction

    if owner_budget < budget:
        budget = owner_budget
        reason = "OWNER_BUDGET_CAP"
    if capacity < budget:
        budget = capacity
        reason = "CAPACITY_CAP"

    if min_lot_loss > budget:
        return _result(ZERO, state, "MIN_LOT_EXCEEDS_BUDGET")

    return _result(budget, state, reason)
