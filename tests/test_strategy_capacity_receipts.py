"""AI-STR-17: strategy geometry, executable sizing and one-slot receipts.

Synthetic quotes only. Approval is not a fill; no modeled return is asserted.
"""

from dataclasses import replace
from datetime import timedelta
from decimal import Decimal as D

import pytest

from forex_ai.risk.broker_engine import BrokerAwareRiskEngine, RiskContext
from forex_ai.risk.portfolio_arbiter import (
    ActivePortfolioExposure,
    PortfolioArbiter,
    PortfolioArbiterPolicy,
    PortfolioCandidate,
    SameSideConflictPolicy,
)
from tests import test_p6_portfolio_and_reservations as fx

NOW = fx.NOW


def _profile(percent):
    return fx._make_profile(
        max_active_orders=1,
        max_risk_per_trade_pct=D(percent),
        conservative_fee_per_lot=D(7),
    )


@pytest.mark.parametrize(
    "side,entry,stop,target",
    [
        ("BUY", D("1.10000"), D("1.09500"), D("1.11000")),
        ("SELL", D("1.09990"), D("1.10490"), D("1.08990")),
    ],
)
def test_budget_changes_lots_not_geometry(side, entry, stop, target):
    candidate = fx._make_candidate(
        side=side, reference_entry=entry, stop_loss=stop, take_profit=target
    )
    # $500 price loss + $2 adverse slippage + $7 fee per synthetic lot.
    loss_per_lot = D(509)
    for pct, lots in (("0.1", "0"), ("1", "0.01"), ("2", "0.03")):
        decision = BrokerAwareRiskEngine(_profile(pct)).evaluate(
            candidate,
            account=fx._make_account(),
            contract=fx._make_contract(),
            tick=fx._make_tick(),
            safety=fx._make_safety(),
            context=RiskContext(
                daily_reference_equity=D(1000),
                weekly_reference_equity=D(1000),
                expected_slippage_points=D(2),
            ),
            calc_profit=fx._calc_profit,
            calc_margin=fx._calc_margin,
            now_utc=NOW,
        )
        geometry = (side, entry, stop, target)
        assert (
            candidate.side,
            candidate.reference_entry,
            candidate.stop_loss,
            candidate.take_profit,
        ) == geometry
        assert (
            decision.side,
            decision.executable_entry,
            decision.stop_loss,
            decision.take_profit,
        ) == geometry
        assert decision.normalized_volume == D(lots)
        assert decision.projected_loss_account_currency == D(lots) * loss_per_lot
        budget = D(pct) * 10
        assert D(lots) * loss_per_lot <= budget < (D(lots) + D("0.01")) * loss_per_lot
        if D(lots):
            assert decision.approved
        else:
            assert not decision.approved
            assert {"MIN_VOLUME_EXCEEDS_RISK", "PER_TRADE_RISK_LIMIT"} <= set(
                decision.reason_codes
            )


@pytest.mark.parametrize(
    "scenario,winner,rejected,reason",
    [
        ("occupied", None, "base", "MAX_ACTIVE_ORDERS"),
        ("competing", "priority", "base", "MAX_ACTIVE_ORDERS"),
        ("expired", "base", "priority", "CANDIDATE_EXPIRED"),
        ("over_cap", "base", "priority", "PER_TRADE_RISK_LIMIT"),
        ("duplicate", "priority", "base", "DUPLICATE_OPPORTUNITY"),
    ],
)
def test_single_slot_explains_loser_and_preserves_capacity(
    scenario, winner, rejected, reason
):
    profile = _profile("1")
    limits = profile.portfolio_risk_limits(D(1000))
    arbiter = PortfolioArbiter(
        PortfolioArbiterPolicy(
            max_active_orders=profile.max_active_orders,
            max_total_open_risk_amount=limits.total_budget,
            max_correlated_risk_amount=limits.correlated_budget,
            max_risk_per_trade_amount=D(10),
            symbol_correlation_groups={"EURUSD": "USD_BLOC", "XAUUSD": "METALS"},
            same_side_policy=SameSideConflictPolicy.ALLOW_WITHIN_BASKET,
            enforce_total_budget=limits.enforce_total,
            enforce_correlated_budget=limits.enforce_correlated,
        )
    )
    base = PortfolioCandidate(
        "base",
        "EURUSD",
        "BUY",
        "fixture_a",
        D("5.09"),
        NOW,
        expires_at_utc=NOW + timedelta(minutes=5),
        score=D("0.80"),
        entry_price=D("1.10000"),
        stop_loss=D("1.09500"),
        take_profit=D("1.11000"),
    )
    priority = PortfolioCandidate(
        "priority",
        "XAUUSD",
        "SELL",
        "fixture_b",
        D(8),
        NOW,
        expires_at_utc=NOW + timedelta(minutes=5),
        score=D("0.90"),
        entry_price=D(2700),
        stop_loss=D(2702),
        take_profit=D(2696),
    )
    if scenario == "expired":
        priority = replace(priority, expires_at_utc=NOW)
    elif scenario == "over_cap":
        priority = replace(priority, risk_amount=D("10.01"))
    elif scenario == "duplicate":
        priority = replace(base, candidate_id="priority", score=priority.score)
    if scenario == "occupied":
        exposures = [ActivePortfolioExposure("reserved", "XAUUSD", "SELL", D(8))]
        candidates = [base]
    else:
        exposures = []
        candidates = [base, priority]
    result = arbiter.arbitrate(candidates, existing_exposures=exposures, now_utc=NOW)
    assert result == arbiter.arbitrate(
        candidates[::-1], existing_exposures=exposures, now_utc=NOW
    )
    assert [(d.candidate_id, d.reason_codes) for d in result.rejected] == [
        (rejected, (reason,))
    ]
    assert [d.candidate_id for d in result.admitted] == (
        [] if winner is None else [winner]
    )
    assert len(result.admitted) + len(exposures) == 1
    expected = sum(c.risk_amount for c in candidates if c.candidate_id == winner)
    assert result.total_admitted_risk == expected
    assert result.total_portfolio_risk == expected + sum(
        x.risk_amount for x in exposures
    )
