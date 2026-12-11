"""Batch 6 tests: Operating Profile export to research (WP5.1/WP5.7)
and SHADOW all-candidate baseline vs managed admission comparison (WP5.8).
"""
from __future__ import annotations

from decimal import Decimal as D

import pytest

from forex_ai.research.profile_export import export_operating_profile_bundle
from forex_ai.research.shadow_comparison import compare_shadow_cohorts
from forex_ai.risk.capital_profile import (
    CapitalBasis,
    DeRiskMode,
    DeRiskPolicy,
    GlobalLimits,
    MinLotPolicy,
    OperatingProfile,
    OriginalPresetProfile,
    ProfileScope,
    RiskUnit,
    SizingMode,
    resolve_effective_policy,
)


def test_export_operating_profile_bundle_and_certification_lineage():
    scope = ProfileScope(
        account_fingerprint="acct-res-1",
        strategy_id="supertrend_cci",
        symbol="XAUUSD",
        decision_timeframe="M15",
        instance_id="gold_m15_1",
    )
    orig = OriginalPresetProfile(
        scope=scope,
        sizing_mode=SizingMode.RISK_BUDGET,
        risk_unit=RiskUnit.PERCENT_POINTS,
        capital_basis=CapitalBasis.EQUITY,
        risk_per_trade=D("1.0"),
        derisk=DeRiskPolicy(mode=DeRiskMode.EXACT_RISK),
    )
    op = OperatingProfile(scope=scope, risk_per_trade=D("0.5"))
    limits = GlobalLimits(account_fingerprint="acct-res-1", min_lot_floor=MinLotPolicy.BROKER_FLOOR)

    eff_orig = resolve_effective_policy(original=orig, operating=None, limits=limits)
    eff_mod = resolve_effective_policy(original=orig, operating=op, limits=limits)

    bundle_cert = export_operating_profile_bundle(
        eff_orig,
        source_fingerprint="src-sha-1",
        dataset_id="xauusd_2020_2025",
        cost_model_id="icm_raw_spread",
        seed=42,
        authorization_id="auth-lab-1",
        certified_effective_fingerprint=eff_orig.fingerprint,
    )
    assert bundle_cert["certification_status"] == "MATCHED_CERTIFIED"
    assert bundle_cert["lab_remains_certifier"] is True
    assert len(bundle_cert["bundle_fingerprint"]) == 64

    # Modified effective profile must NOT inherit certified status!
    bundle_mod = export_operating_profile_bundle(
        eff_mod,
        source_fingerprint="src-sha-1",
        dataset_id="xauusd_2020_2025",
        cost_model_id="icm_raw_spread",
        seed=42,
        certified_effective_fingerprint=eff_orig.fingerprint,
    )
    assert bundle_mod["certification_status"] == "MODIFIED_FROM_CERTIFIED"
    assert bundle_mod["effective_fingerprint"] != bundle_cert["effective_fingerprint"]
    assert bundle_mod["bundle_fingerprint"] != bundle_cert["bundle_fingerprint"]


def test_shadow_cohort_comparison_separates_baseline_managed_and_refuses_live():
    records = [
        {"candidate_id": "c1", "managed_admitted": True, "status": "CLOSED", "simulated_pnl": 120.0},
        {"candidate_id": "c2", "managed_admitted": False, "status": "CLOSED", "simulated_pnl": -80.0},
        {"candidate_id": "c3", "managed_admitted": True, "status": "OPEN", "simulated_pnl": 0.0},
    ]
    report = compare_shadow_cohorts(records)
    assert report["real_send_count"] == 0
    assert report["cohort_isolation_verified"] is True
    assert report["baseline_all"]["candidate_count"] == 3
    assert report["baseline_all"]["closed_count"] == 2
    assert report["baseline_all"]["net_simulated_pnl"] == 40.0
    assert report["managed_admitted"]["candidate_count"] == 2
    assert report["managed_admitted"]["closed_count"] == 1
    assert report["managed_admitted"]["net_simulated_pnl"] == 120.0
    assert report["capital_rejected"]["candidate_count"] == 1
    assert report["capital_rejected"]["net_simulated_pnl"] == -80.0

    with pytest.raises(ValueError, match="SHADOW_CANNOT_MIX_LIVE_PNL"):
        compare_shadow_cohorts([{"candidate_id": "live1", "real_send": True, "status": "CLOSED", "simulated_pnl": 10.0}])
