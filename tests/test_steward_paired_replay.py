from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal as D

import pytest

from forex_ai.learning.steward_replay import MaturedOutcome, compare_steward_selection
from forex_ai.risk.portfolio_arbiter import (
    ActivePortfolioExposure,
    PortfolioArbiterPolicy,
    PortfolioCandidate,
)

NOW = datetime(2026, 1, 1, tzinfo=UTC)
POOL = tuple(PortfolioCandidate(k, "XAUUSD", "BUY", k, D(10), NOW, score=D(score))
             for k, score in (("alpha", 51), ("beta", 49)))
POLICY = PortfolioArbiterPolicy(1, D(100), D(100), symbol_correlation_groups={"XAUUSD": "METALS"})
BASE = MaturedOutcome("SHADOW", "BOT_ONLY", NOW + timedelta(minutes=1), D(-3), "USD", True)


def replay(**kwargs):
    params = {"candidates": POOL, "exposures": (), "policy": POLICY, "decision_at": NOW,
                  "as_of": NOW + timedelta(hours=1), "deltas": {"beta": D(5)}, "demoted": frozenset(),
                  "outcomes": {"alpha": BASE, "beta": replace(BASE, net_after_costs=D(2))}}
    return compare_steward_selection(**{**params, **kwargs})


def test_changed_vs_noop_and_full_slot():
    changed = replay()
    assert changed["baseline"] == ["alpha"] and changed["steward"] == ["beta"]
    assert changed["net_delta"] == "5" and changed["evidence"] == "SHADOW"
    assert changed["activation_allowed"] is False
    assert replay(candidates=tuple(reversed(POOL))) == changed
    assert replay(deltas={}, demoted=frozenset({"alpha"}))["added"] == ["beta"]
    assert replay(deltas={})["reason"] == "SAME_SELECTION"
    full = replay(exposures=(ActivePortfolioExposure("held", "XAUUSD", "BUY", D(10)),))
    assert full["reason"] == "FULL_SLOT" and full["net_delta"] is None


@pytest.mark.parametrize("change", [
    {"actor": "MANUAL_PARTIAL"}, {"actor": "UNKNOWN"}, {"actor": "MIXED"},
    {"source": "REAL"}, {"currency": "EUR"}, {"net_after_costs": D("NaN")},
    {"known_at": NOW}, {"known_at": NOW + timedelta(days=1)}, {"executable": False},
])
def test_incomparable_outcomes_do_not_create_profit(change):
    result = replay(outcomes={"alpha": BASE, "beta": replace(BASE, **change)})
    assert result["net_delta"] is None and result["evidence"] == "INSUFFICIENT"


def test_missing_and_loss_and_flat():
    assert replay(outcomes={})["net_delta"] is None
    assert replay(outcomes={"alpha": BASE, "beta": BASE})["effect"] == "FLAT"
    assert replay(outcomes={"alpha": BASE, "beta": replace(BASE, net_after_costs=D(-4))})["effect"] == "LOSS"


@pytest.mark.parametrize("change", [
    {"deltas": {"beta": D(16)}}, {"deltas": {"beta": D("NaN")}},
    {"candidates": POOL + POOL}, {"demoted": frozenset({"bogus"})},
    {"decision_at": NOW - timedelta(seconds=1)},
])
def test_invalid_pair_fails_closed(change):
    with pytest.raises(ValueError):
        replay(**change)


def test_opposing_near_tie_retains_conflict_stand_aside():
    report = replay(candidates=(POOL[0], replace(POOL[1], side="SELL")), deltas={})
    assert report["baseline"] == report["steward"] == []
    assert report["baseline_rejections"]["alpha"][0] == "CONFLICT_STAND_ASIDE"
