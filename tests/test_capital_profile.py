"""Typed capital profile, single resolver and stable identity regression tests.

These tests exercise the financial-input layer only: no broker, no live config,
no execution authority. Failure is expected to be reason-coded, never silent.
"""
from decimal import Decimal

import pytest

from forex_ai.risk.capital_profile import (
    CapitalBasis,
    CapitalProfileError,
    DeRiskMode,
    DeRiskPolicy,
    GlobalLimits,
    InstanceCaps,
    LevelPolicy,
    MinLotPolicy,
    OperatingProfile,
    OriginalPresetProfile,
    ProfileScope,
    ProfileTaxonomy,
    RiskUnit,
    SizingMode,
    financial_only_diff,
    original_profile_from_parameters,
    resolve_effective_policy,
    risk_decision_fingerprint,
)

D = Decimal


def scope(**overrides):
    payload = {
        "account_fingerprint": "acct-152-demo",
        "strategy_id": "supertrend_volume",
        "symbol": "xauusdm",
        "decision_timeframe": "m15",
        "instance_id": "stv-gold-1",
    }
    payload.update(overrides)
    return ProfileScope(**payload)


def exact_risk():
    return DeRiskPolicy(mode=DeRiskMode.EXACT_RISK)


def original(**overrides):
    payload = {
        "scope": scope(),
        "sizing_mode": SizingMode.RISK_BUDGET,
        "risk_per_trade": D("2"),
        "capital_basis": CapitalBasis.EQUITY,
        "derisk": exact_risk(),
        "min_lot_floor": MinLotPolicy.BROKER_FLOOR,
    }
    payload.update(overrides)
    return OriginalPresetProfile(**payload)


def limits(**overrides):
    payload = {
        "account_fingerprint": "acct-152-demo",
        "min_lot_floor": MinLotPolicy.BROKER_FLOOR,
        "max_total_open_risk_pct": D("10"),
    }
    payload.update(overrides)
    return GlobalLimits(**payload)


def test_scope_normalises_symbol_and_timeframe():
    scoped = scope()
    assert scoped.symbol == "XAUUSDM"
    assert scoped.decision_timeframe == "M15"


def test_scope_rejects_bad_timeframe_and_empty_identity():
    with pytest.raises(CapitalProfileError) as exc:
        scope(decision_timeframe="15M")
    assert exc.value.code == "DECISION_TIMEFRAME_INVALID"
    with pytest.raises(CapitalProfileError):
        scope(instance_id="  ")


def test_risk_fraction_normalises_to_percent_points():
    profile = original(risk_per_trade=D("0.005"), risk_unit=RiskUnit.FRACTION)
    assert profile.risk_per_trade_pct == D("0.5")
    assert original(risk_per_trade=D("5")).risk_per_trade_pct == D("5")


def test_risk_unit_bounds_and_finite_rejection():
    with pytest.raises(CapitalProfileError) as exc:
        original(risk_per_trade=D("2"), risk_unit=RiskUnit.FRACTION)
    assert exc.value.code == "RISK_FRACTION_OUT_OF_RANGE"
    with pytest.raises(CapitalProfileError) as exc:
        original(risk_per_trade=D("250"))
    assert exc.value.code == "RISK_PERCENT_OUT_OF_RANGE"
    with pytest.raises(CapitalProfileError):
        original(risk_per_trade=D("NaN"))


def test_ambiguous_risk_and_fixed_volume_rejected():
    with pytest.raises(CapitalProfileError) as exc:
        OriginalPresetProfile(
            scope=scope(),
            sizing_mode=SizingMode.RISK_BUDGET,
            risk_per_trade=D("1"),
            fixed_volume=D("0.10"),
            capital_basis=CapitalBasis.EQUITY,
            derisk=exact_risk(),
            min_lot_floor=MinLotPolicy.BROKER_FLOOR,
        )
    assert exc.value.code == "AMBIGUOUS_RISK_AND_FIXED_VOLUME"


def test_allocated_basis_requires_amount():
    with pytest.raises(CapitalProfileError) as exc:
        original(capital_basis=CapitalBasis.ALLOCATED)
    assert exc.value.code == "ALLOCATED_CAPITAL_AMOUNT_REQUIRED"
    ok = original(capital_basis=CapitalBasis.ALLOCATED, allocated_capital_amount=D("5000"))
    assert ok.allocated_capital_amount == D("5000")


def test_fixed_lot_forbids_risk_and_level_policy():
    with pytest.raises(CapitalProfileError):
        original(sizing_mode=SizingMode.FIXED_LOT, risk_per_trade=D("1"), fixed_volume=D("0.01"))
    with pytest.raises(CapitalProfileError) as exc:
        original(sizing_mode=SizingMode.FIXED_LOT, risk_per_trade=None, fixed_volume=D("0.01"),
                 level_policy=LevelPolicy.FACTOR)
    assert exc.value.code == "FIXED_LOT_FORBIDS_LEVEL_POLICY"


def test_derisk_modes_are_strict():
    with pytest.raises(CapitalProfileError) as exc:
        DeRiskPolicy(mode=DeRiskMode.EXACT_RISK, de_risk_factor=D("0.5"))
    assert exc.value.code == "EXACT_RISK_FORBIDS_DERISK_FIELDS"
    with pytest.raises(CapitalProfileError) as exc:
        DeRiskPolicy(mode=DeRiskMode.ALLOW_DERISK, de_risk_after_losses=2, de_risk_factor=D("0.5"))
    assert exc.value.code == "ALLOW_DERISK_REQUIRES_TRIGGER_FACTOR_MINIMUM"
    with pytest.raises(CapitalProfileError):
        DeRiskPolicy(mode=DeRiskMode.ALLOW_DERISK, de_risk_after_losses=2,
                     de_risk_factor=D("1.5"), min_effective_risk_pct=D("0.1"))


def test_derisk_minimum_above_requested_risk_fails_closed():
    derisk = DeRiskPolicy(mode=DeRiskMode.ALLOW_DERISK, de_risk_after_losses=2,
                          de_risk_factor=D("0.5"), min_effective_risk_pct=D("1"))
    base = original(risk_per_trade=D("0.5"), derisk=derisk)
    with pytest.raises(CapitalProfileError) as exc:
        resolve_effective_policy(original=base, operating=None, limits=limits())
    assert exc.value.code == "DERISK_MINIMUM_ABOVE_RISK"

    ok = resolve_effective_policy(
        original=original(risk_per_trade=D("2"), derisk=derisk), operating=None, limits=limits())
    assert ok.derisk.min_effective_risk_pct == D("1")


def test_alpha_fields_are_not_part_of_the_profile_schema():
    with pytest.raises(CapitalProfileError) as exc:
        OriginalPresetProfile(
            scope=scope(),
            sizing_mode=SizingMode.RISK_BUDGET,
            risk_per_trade=D("1"),
            atr_multiplier=D("2"),
        )
    assert exc.value.code == "INVALID_ATR_MULTIPLIER"


def test_operating_profile_cannot_claim_original_taxonomy():
    with pytest.raises(CapitalProfileError) as exc:
        OperatingProfile(scope=scope(), taxonomy=ProfileTaxonomy.ORIGINAL)
    assert exc.value.code == "OPERATING_TAXONOMY_CANNOT_BE_ORIGINAL"


def test_resolver_inherits_then_overrides_with_provenance():
    base = original()
    inherited = resolve_effective_policy(original=base, operating=None, limits=limits())
    assert inherited.risk_per_trade_pct == D("2")
    assert inherited.provenance["risk_per_trade_pct"] == "original"

    owner = OperatingProfile(scope=scope(), taxonomy=ProfileTaxonomy.CUSTOM, risk_per_trade=D("0.5"))
    effective = resolve_effective_policy(original=base, operating=owner, limits=limits())
    assert effective.risk_per_trade_pct == D("0.5")
    assert effective.provenance["risk_per_trade_pct"] == "operating"
    assert effective.provenance["derisk"] == "original"
    assert effective.operating_fingerprint == owner.fingerprint
    assert effective.original_fingerprint == base.fingerprint


def test_original_preset_identity_is_unchanged_by_an_owner_edit():
    base = original()
    owner = OperatingProfile(scope=scope(), risk_per_trade=D("5"))
    first = resolve_effective_policy(original=base, operating=owner, limits=limits())
    second = resolve_effective_policy(
        original=base, operating=owner.model_copy(update={"revision": 2}), limits=limits())
    assert first.original_fingerprint == second.original_fingerprint
    assert first.fingerprint != second.fingerprint


def test_global_limits_only_tighten_and_record_provenance():
    base = original(risk_per_trade=D("5"))
    effective = resolve_effective_policy(
        original=base, operating=None, limits=limits(max_risk_per_trade_pct=D("1")))
    # The requested risk is preserved for diagnostics, the cap binds and sizing is
    # scaled down to it; the resolver never silently rewrites the Owner's request.
    assert effective.risk_per_trade_pct == D("5")
    assert effective.caps.max_risk_per_trade_pct == D("1")
    assert effective.provenance["caps.max_risk_per_trade_pct"] == "global_cap"
    assert "RISK_EXCEEDS_PER_TRADE_CAP" in effective.violations

    looser = resolve_effective_policy(
        original=original(risk_per_trade=D("1")), operating=None,
        limits=limits(max_risk_per_trade_pct=D("5")))
    assert looser.caps.max_risk_per_trade_pct == D("5")
    assert looser.provenance["caps.max_risk_per_trade_pct"] == "global_cap"
    assert looser.violations == ()


def test_instance_cap_tighter_than_global_is_kept():
    base = original(caps=InstanceCaps(max_active_orders=2))
    effective = resolve_effective_policy(
        original=base, operating=None, limits=limits(max_active_orders=10))
    assert effective.caps.max_active_orders == 2
    assert effective.provenance["caps.max_active_orders"] == "original"


def test_declared_open_risk_cap_survives_lower_account_percentage():
    effective = resolve_effective_policy(
        original=original(caps=InstanceCaps(max_total_open_risk_pct=D("5"))),
        operating=None, limits=limits(max_total_open_risk_pct=D("3")))
    assert effective.caps.max_total_open_risk_pct == D("3")
    assert effective.declared_caps.max_total_open_risk_pct == D("5")


def test_resolver_fails_closed_on_unset_financial_fields():
    incomplete = OriginalPresetProfile(scope=scope(), sizing_mode=SizingMode.RISK_BUDGET,
                                       risk_per_trade=D("2"))
    with pytest.raises(CapitalProfileError) as exc:
        resolve_effective_policy(original=incomplete, operating=None, limits=limits())
    assert exc.value.code == "CAPITAL_BASIS_UNSET"

    with pytest.raises(CapitalProfileError) as exc:
        resolve_effective_policy(
            original=original(derisk=None), operating=None, limits=limits())
    assert exc.value.code == "DERISK_UNSET"

    with pytest.raises(CapitalProfileError) as exc:
        resolve_effective_policy(
            original=OriginalPresetProfile(scope=scope(), sizing_mode=SizingMode.RISK_BUDGET,
                                           capital_basis=CapitalBasis.EQUITY,
                                           derisk=exact_risk(),
                                           min_lot_floor=MinLotPolicy.BROKER_FLOOR),
            operating=None, limits=limits())
    assert exc.value.code == "RISK_PER_TRADE_UNSET"

    with pytest.raises(CapitalProfileError) as exc:
        resolve_effective_policy(
            original=OriginalPresetProfile(scope=scope(), sizing_mode=SizingMode.FIXED_LOT,
                                           capital_basis=CapitalBasis.EQUITY,
                                           derisk=exact_risk(),
                                           min_lot_floor=MinLotPolicy.BROKER_FLOOR),
            operating=None, limits=limits())
    assert exc.value.code == "FIXED_VOLUME_UNSET"


def test_scope_and_account_mismatch_are_rejected():
    base = original()
    foreign = OperatingProfile(scope=scope(instance_id="stv-gold-2"), risk_per_trade=D("1"))
    with pytest.raises(CapitalProfileError) as exc:
        resolve_effective_policy(original=base, operating=foreign, limits=limits())
    assert exc.value.code == "SCOPE_MISMATCH"

    with pytest.raises(CapitalProfileError) as exc:
        resolve_effective_policy(original=base, operating=None,
                                 limits=limits(account_fingerprint="acct-227-real"))
    assert exc.value.code == "ACCOUNT_SCOPE_MISMATCH"


def test_min_lot_policy_is_global_and_conflict_fails_closed():
    effective = resolve_effective_policy(original=original(), operating=None, limits=limits())
    assert effective.min_lot_floor is MinLotPolicy.BROKER_FLOOR
    assert effective.provenance["min_lot_floor"] == "global"

    denying = original(min_lot_floor=MinLotPolicy.DENY)
    with pytest.raises(CapitalProfileError) as exc:
        resolve_effective_policy(original=denying, operating=None, limits=limits())
    assert exc.value.code == "MIN_LOT_POLICY_CONFLICT"


def test_level_policy_requires_risk_budget():
    base = original(sizing_mode=SizingMode.TIERED_COMPOUND, risk_per_trade=None)
    owner = OperatingProfile(scope=scope(), level_policy=LevelPolicy.FACTOR)
    with pytest.raises(CapitalProfileError) as exc:
        resolve_effective_policy(original=base, operating=owner, limits=limits())
    assert exc.value.code == "LEVEL_POLICY_REQUIRES_RISK_BUDGET"


def test_risk_decision_fingerprint_is_idempotent_and_scope_bound():
    effective = resolve_effective_policy(
        original=original(), operating=OperatingProfile(scope=scope(), risk_per_trade=D("0.5")),
        limits=limits())
    first = risk_decision_fingerprint(effective, candidate_id="cand-1", config_revision=7)
    again = risk_decision_fingerprint(effective, candidate_id="cand-1", config_revision=7)
    assert first == again
    assert first != risk_decision_fingerprint(effective, candidate_id="cand-2", config_revision=7)
    assert first != risk_decision_fingerprint(effective, candidate_id="cand-1", config_revision=8)
    with pytest.raises(CapitalProfileError) as exc:
        risk_decision_fingerprint(effective, candidate_id="cand-1", config_revision=7,
                                  account_fingerprint="acct-227-real")
    assert exc.value.code == "ACCOUNT_SCOPE_MISMATCH"
    with pytest.raises(CapitalProfileError):
        risk_decision_fingerprint(effective, candidate_id="cand-1", config_revision=0)


def test_profile_edit_cannot_touch_alpha_parameters():
    before = {"proposed_risk_pct": 2, "atr_period": 14, "proposed_volume": None}
    after = {"proposed_risk_pct": 0.5, "atr_period": 14, "proposed_volume": None}
    assert financial_only_diff(before, after) == ("proposed_risk_pct",)
    with pytest.raises(CapitalProfileError) as exc:
        financial_only_diff(before, {**after, "atr_period": 21})
    assert exc.value.code == "NON_FINANCIAL_MUTATION"


def test_legacy_parameter_mapping_is_explicit_and_fail_closed():
    migrated = original_profile_from_parameters(
        scope=scope(),
        parameters={"sizing_mode": "risk_budget", "proposed_risk_pct": "2"},
        capital_basis=CapitalBasis.EQUITY,
    )
    assert migrated.sizing_mode is SizingMode.RISK_BUDGET
    assert migrated.risk_per_trade_pct == D("2")
    assert migrated.capital_basis is CapitalBasis.EQUITY

    fixed = original_profile_from_parameters(
        scope=scope(strategy_id="super_nova", instance_id="nova-1"),
        parameters={"fixed_lot": 0.01},
        capital_basis=CapitalBasis.EQUITY,
    )
    assert fixed.sizing_mode is SizingMode.FIXED_LOT
    assert fixed.fixed_volume == D("0.01")

    with pytest.raises(CapitalProfileError) as exc:
        original_profile_from_parameters(scope=scope(), parameters={}, capital_basis=CapitalBasis.EQUITY)
    assert exc.value.code == "SIZING_MODE_UNAVAILABLE"

    with pytest.raises(CapitalProfileError) as exc:
        original_profile_from_parameters(
            scope=scope(),
            parameters={"fixed_lot": 0.01, "proposed_volume": 0.02},
            capital_basis=CapitalBasis.EQUITY,
        )
    assert exc.value.code == "AMBIGUOUS_FIXED_LOT_SOURCES"

    with pytest.raises(CapitalProfileError) as exc:
        original_profile_from_parameters(
            scope=scope(),
            parameters={"sizing_mode": "proposed_everything"},
            capital_basis=CapitalBasis.EQUITY,
        )
    assert exc.value.code == "INVALID_SIZING_INPUT"


def test_migration_preserves_original_identity_of_two_instances():
    first = original_profile_from_parameters(
        scope=scope(instance_id="a"), parameters={"proposed_risk_pct": "1"},
        capital_basis=CapitalBasis.EQUITY)
    second = original_profile_from_parameters(
        scope=scope(instance_id="b"), parameters={"proposed_risk_pct": "1"},
        capital_basis=CapitalBasis.EQUITY)
    assert first.fingerprint != second.fingerprint
