"""Diagnostic controls for the legacy Level discontinuities, not trading thresholds."""

from decimal import Decimal as D, ROUND_CEILING
from pathlib import Path

import pytest

from forex_ai.risk.sizing_policy import SizingPolicy
from forex_ai.risk.tiered_compound import TieredCompoundRiskEngine


@pytest.mark.parametrize("boundary", [29, 35, 55, 66, 90])
def test_loss_across_legacy_band_cannot_increase_shadow_budget(boundary):
    from forex_ai.risk.acs_shadow import evaluate_shadow

    root = Path(__file__).resolve().parents[1]
    policy = SizingPolicy.model_validate_json(
        (root / "config/sizing-policy.json").read_bytes()
    )
    engine = TieredCompoundRiskEngine(D(100), policy=policy)
    cent = D("0.01")
    before = engine.get_threshold(boundary).quantize(cent, rounding=ROUND_CEILING)
    after = before - cent
    prior = engine.evaluate_budget(before)
    assert engine.evaluate_budget(after).risk_budget > prior.risk_budget
    assert (
        engine.evaluate_budget(after, previous_level=prior.level).risk_budget
        < prior.risk_budget
    )

    def proposed(equity):
        result = evaluate_shadow(
            equity=equity,
            peak_equity=before,
            drawdown=(before - equity) / before,
            early=False,
            small_limit=D(1000),
            owner_budget=equity * D("0.03"),
            growth_fraction=D("0.02"),
            survival_fraction=D("0.01"),
            defense_at=D("0.2"),
            min_lot_loss=cent,
            capacity=equity,
            verified=True,
        )
        assert result["activation_allowed"] is False
        return result["budget"]

    first, second = proposed(before), proposed(after)
    assert 0 < second < first
    assert second / after <= first / before
