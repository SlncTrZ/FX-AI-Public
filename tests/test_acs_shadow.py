"""Offline observer tests for ACS shadow evaluation.
Wing: risk | Topic: acs_shadow | Updated: 2026-12-17 14:30
"""

from __future__ import annotations

import inspect
from decimal import Decimal as D

import pytest

from forex_ai.risk.acs_shadow import evaluate_shadow

ZERO = D("0")


def _base(**overrides):
    values = {
        "equity": D("100"),
        "peak_equity": D("100"),
        "drawdown": D("0"),
        "early": True,
        "small_limit": D("1000"),
        "owner_budget": D("100"),
        "growth_fraction": D("0.03"),
        "survival_fraction": D("0.02"),
        "defense_at": D("0.20"),
        "min_lot_loss": D("0.10"),
        "capacity": D("100"),
        "verified": True,
    }
    values.update(overrides)
    return values


def test_signature_is_keyword_only_without_defaults():
    sig = inspect.signature(evaluate_shadow)
    expected = [
        "equity",
        "peak_equity",
        "drawdown",
        "early",
        "small_limit",
        "owner_budget",
        "growth_fraction",
        "survival_fraction",
        "defense_at",
        "min_lot_loss",
        "capacity",
        "verified",
    ]
    assert list(sig.parameters) == expected
    for name in expected:
        param = sig.parameters[name]
        assert param.kind is inspect.Parameter.KEYWORD_ONLY
        assert param.default is inspect.Parameter.empty


def test_early_small_growth_uses_growth_fraction_and_never_activates():
    result = evaluate_shadow(**_base())
    assert result == {
        "budget": D("3"),
        "state": "EARLY_SMALL_GROWTH",
        "reason": "GROWTH_FRACTION",
        "activation_allowed": False,
    }
    assert isinstance(result["budget"], D)
    assert result["activation_allowed"] is False


def test_equal_growth_and_survival_fraction_is_allowed():
    result = evaluate_shadow(
        **_base(
            growth_fraction=D("0.02"),
            survival_fraction=D("0.02"),
        )
    )
    assert result["state"] == "EARLY_SMALL_GROWTH"
    assert result["budget"] == D("2")


def test_growth_and_survival_differ_at_same_equity_zero_drawdown():
    common = _base(
        equity=D("1000"),
        peak_equity=D("1000"),
        drawdown=D("0"),
        small_limit=D("2000"),
        growth_fraction=D("0.02"),
        survival_fraction=D("0.01"),
        owner_budget=D("1000"),
        capacity=D("1000"),
    )
    growth = evaluate_shadow(**{**common, "early": True})
    survival = evaluate_shadow(**{**common, "early": False})
    assert growth["state"] == "EARLY_SMALL_GROWTH"
    assert growth["budget"] == D("20")
    assert survival["state"] == "SURVIVAL_FIRST"
    assert survival["budget"] == D("10")
    assert growth["budget"] > survival["budget"]


def test_early_small_growth_fraction_also_scales_with_one_minus_drawdown():
    result = evaluate_shadow(
        **_base(
            equity=D("450"),
            peak_equity=D("900"),
            drawdown=D("0.5"),
            small_limit=D("1000"),
            defense_at=D("0.9"),
            growth_fraction=D("0.05"),
            survival_fraction=D("0.02"),
        )
    )
    assert result["state"] == "EARLY_SMALL_GROWTH"
    assert result["budget"] == D("11.25")  # 450 * 0.05 * (1 - 0.5)


def test_early_boundary_requires_peak_equity_strictly_below_small_limit():
    at_limit = evaluate_shadow(
        **_base(
            peak_equity=D("1000"),
            equity=D("900"),
            drawdown=D("0.1"),
            small_limit=D("1000"),
        )
    )
    assert at_limit["state"] == "SURVIVAL_FIRST"
    assert at_limit["budget"] == D("16.2")  # 900 * 0.02 * (1 - 0.1)
    assert at_limit["reason"] == "SURVIVAL_CAP"

    not_early = evaluate_shadow(**_base(early=False))
    assert not_early["state"] == "SURVIVAL_FIRST"
    assert not_early["budget"] == D("2")


def test_withdrawal_after_large_peak_does_not_rejuvenate_growth():
    result = evaluate_shadow(
        **_base(
            peak_equity=D("10000"),
            equity=D("100"),
            drawdown=D("0"),
            early=True,
            small_limit=D("1000"),
        )
    )
    assert result["state"] == "SURVIVAL_FIRST"
    assert result["reason"] == "SURVIVAL_CAP"
    assert result["budget"] == D("2")  # 100 * 0.02 * (1 - 0)


def test_drawdown_is_flow_neutral_not_derived_from_peak_and_equity():
    result = evaluate_shadow(
        **_base(
            peak_equity=D("10000"),
            equity=D("100"),
            drawdown=D("0.2"),
            early=True,
            small_limit=D("1000"),
            defense_at=D("0.3"),
        )
    )
    assert result["state"] == "SURVIVAL_FIRST"
    assert result["budget"] == D("1.6")  # 100 * 0.02 * (1 - 0.2)


def test_survival_pre_cap_fraction_falls_when_drawdown_worsens():
    common = _base(
        early=False,
        peak_equity=D("1000"),
        growth_fraction=D("0.03"),
        survival_fraction=D("0.02"),
        min_lot_loss=D("0.01"),
        owner_budget=D("1000"),
        capacity=D("1000"),
        defense_at=D("0.90"),
    )
    flat = evaluate_shadow(**{**common, "equity": D("1000"), "drawdown": D("0")})
    dip_20 = evaluate_shadow(**{**common, "equity": D("800"), "drawdown": D("0.20")})
    dip_50 = evaluate_shadow(**{**common, "equity": D("500"), "drawdown": D("0.50")})

    assert flat["budget"] == D("20")
    assert dip_20["budget"] == D("12.8")  # 800 * 0.02 * 0.8
    assert dip_50["budget"] == D("5")  # 500 * 0.02 * 0.5
    fractions = [
        r["budget"] / eq
        for r, eq in (
            (flat, D("1000")),
            (dip_20, D("800")),
            (dip_50, D("500")),
        )
    ]
    assert fractions == sorted(fractions, reverse=True)


def test_fixed_money_cap_can_raise_post_cap_ratio_when_equity_drops():
    common = _base(
        early=False,
        peak_equity=D("1000"),
        growth_fraction=D("0.03"),
        survival_fraction=D("0.02"),
        min_lot_loss=D("0.01"),
        owner_budget=D("5"),
        capacity=D("1000"),
        defense_at=D("0.90"),
    )
    high = evaluate_shadow(**{**common, "equity": D("800"), "drawdown": D("0.20")})
    mid = evaluate_shadow(**{**common, "equity": D("500"), "drawdown": D("0.50")})
    low = evaluate_shadow(**{**common, "equity": D("400"), "drawdown": D("0.60")})

    assert high["budget"] == D("5")
    assert high["reason"] == "OWNER_BUDGET_CAP"
    assert mid["budget"] == D("5")
    assert low["budget"] == D("3.2")
    assert high["budget"] / D("800") < mid["budget"] / D("500")
    assert mid["budget"] <= D("5") and high["budget"] <= D("5")


def test_owner_budget_is_effective_money_without_second_95_percent_buffer():
    result = evaluate_shadow(**_base(owner_budget=D("2.5")))
    assert result["budget"] == D("2.5")
    assert result["reason"] == "OWNER_BUDGET_CAP"


def test_capacity_caps_proposal():
    result = evaluate_shadow(**_base(capacity=D("2.4")))
    assert result["budget"] == D("2.4")
    assert result["reason"] == "CAPACITY_CAP"


def test_owner_budget_and_capacity_always_bound_result():
    for owner_budget in (D("0.05"), D("0.5"), D("5"), D("500")):
        for capacity in (D("0.03"), D("0.3"), D("3"), D("300")):
            result = evaluate_shadow(
                **_base(
                    owner_budget=owner_budget,
                    capacity=capacity,
                    min_lot_loss=D("0.01"),
                )
            )
            assert result["budget"] <= owner_budget
            assert result["budget"] <= capacity


def test_defense_threshold_denies_proposal_zero_budget():
    result = evaluate_shadow(
        **_base(
            equity=D("80"),
            peak_equity=D("100"),
            drawdown=D("0.20"),
            defense_at=D("0.20"),
        )
    )
    assert result == {
        "budget": ZERO,
        "state": "DEFENSE_HOLD",
        "reason": "DEFENSE_THRESHOLD",
        "activation_allowed": False,
    }


def test_unverified_evidence_returns_unverified_zero_budget():
    result = evaluate_shadow(**_base(verified=False))
    assert result == {
        "budget": ZERO,
        "state": "UNVERIFIED",
        "reason": "UNVERIFIED",
        "activation_allowed": False,
    }


def test_min_lot_loss_above_budget_denies_and_equal_is_allowed():
    denied = evaluate_shadow(**_base(min_lot_loss=D("3.0001")))
    assert denied["budget"] == ZERO
    assert denied["reason"] == "MIN_LOT_EXCEEDS_BUDGET"
    assert denied["activation_allowed"] is False

    equal = evaluate_shadow(**_base(min_lot_loss=D("3")))
    assert equal["budget"] == D("3")
    assert equal["activation_allowed"] is False


@pytest.mark.parametrize(
    "overrides",
    [
        {"equity": D("0")},
        {"equity": D("-1")},
        {"equity": D("NaN")},
        {"equity": D("Infinity")},
        {"peak_equity": D("Infinity")},
        {"peak_equity": D("50")},
        {"drawdown": D("-0.01")},
        {"drawdown": D("1")},
        {"small_limit": D("0")},
        {"owner_budget": D("-1")},
        {"growth_fraction": D("0")},
        {"growth_fraction": D("1.1")},
        {"growth_fraction": D("0.01"), "survival_fraction": D("0.02")},
        {"survival_fraction": D("0")},
        {"survival_fraction": D("1.01")},
        {"defense_at": D("0")},
        {"defense_at": D("1.01")},
        {"defense_at": D("NaN")},
        {"min_lot_loss": D("0")},
        {"min_lot_loss": D("-0.01")},
        {"capacity": D("-0.01")},
        {"equity": "100"},
        {"early": 1},
        {"verified": 1},
    ],
)
def test_invalid_inputs_fail_closed_without_raising(overrides):
    result = evaluate_shadow(**_base(**overrides))
    assert result["budget"] == ZERO
    assert result["activation_allowed"] is False
    assert result["state"] == "DEFENSE_HOLD"
    assert result["reason"] == "INVALID_INPUT"


def test_rejects_positional_call_and_missing_argument():
    with pytest.raises(TypeError):
        evaluate_shadow(*[D("1")] * 12)
    values = _base()
    values.pop("verified")
    with pytest.raises(TypeError):
        evaluate_shadow(**values)


def test_pure_repeatable_and_does_not_mutate_inputs():
    first = evaluate_shadow(**_base())
    second = evaluate_shadow(**_base())
    assert first == second
    assert first is not second
    assert first["budget"] == D("3")
    assert first["activation_allowed"] is False


def test_zero_capacity_or_zero_owner_budget_denies_via_min_lot():
    for overrides in ({"owner_budget": D("0")}, {"capacity": D("0")}):
        result = evaluate_shadow(**_base(min_lot_loss=D("0.01"), **overrides))
        assert result["budget"] == ZERO
        assert result["state"] != "UNVERIFIED"
        assert result["activation_allowed"] is False
