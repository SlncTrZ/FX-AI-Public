"""Agent 1 Regression and Unit Tests — Risk, Compound Sizing & Missed Sizing Adapter.
Topics:
- Baseline policy audit and defaults (LEVEL_COMPOUND vs CAP_1PCT)
- Level calculation (growth 1.1x, decline 0.9x, boundary conditions)
- Hysteresis dampening
- Input validation: zero, negative, NaN, Inf
- Volume stepping, min/max volume limits, forced min lot
- Cap precedence (null cap vs explicit 1% cap)
- Multi-asset conversion (FX EURUSD, JPY USDJPY, Metals XAUUSD, Crypto BTCUSD)
- Fees, commission, slippage breakdown and all-in evidence
- Fixed lot explicit override vs rejection
- Immutable snapshot and fingerprint consistency across decisions
- Pure missed sizing adapter and Agent 3 contract/stub
"""
from __future__ import annotations

import json
import math
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

import pytest

from forex_ai.mt5.contracts import AccountSnapshot, BrokerPosition, SafetySnapshot, SymbolContract, TickSnapshot
from forex_ai.risk.broker_engine import (
    BrokerAwareRiskEngine,
    CandidateInput,
    ProfitCalculator,
    RiskContext,
)
from forex_ai.risk.missed_sizing import (
    MissedSizingInput,
    MissedSizingResult,
    calculate_missed_sizing,
    compute_contract_fingerprint,
    create_missed_sizing_stub,
    label_legacy_missed_sizing,
)
from forex_ai.risk.profile import RiskProfile
from forex_ai.risk.sizing_policy import (
    Band,
    Limits,
    SizingPolicy,
    load_sizing_policy,
    load_sizing_profile,
)
from forex_ai.risk.tiered_compound import (
    TieredCompoundRiskEngine,
    TieredRiskEvaluation,
    TieredSizingEvidence,
)

D = Decimal
NOW = datetime(2026, 11, 2, 12, 0, tzinfo=timezone.utc)


# ==============================================================================
# 1. Baseline Policy Audit and Defaults
# ==============================================================================

def test_baseline_sizing_policy_structure():
    """Verify default sizing policy bands, factors, and profiles."""
    policy = load_sizing_policy()
    assert policy.schema_version == 1
    assert policy.growth_factor == D("1.1")
    assert policy.decline_factor == D("0.9")
    assert policy.hysteresis_pct == D("0.015")

    # LEVEL_COMPOUND profile has NO additional cap (None)
    name, level_compound = load_sizing_profile(policy, "LEVEL_COMPOUND")
    assert name == "LEVEL_COMPOUND"
    assert level_compound.max_risk_per_trade_pct is None
    assert level_compound.max_total_open_risk_pct == D("9")
    assert level_compound.max_drawdown_pct == D("10")
    assert level_compound.max_active_orders == 3

    # CAP_1PCT profile has explicit 1% cap
    name_cap, cap_1pct = load_sizing_profile(policy, "CAP_1PCT")
    assert name_cap == "CAP_1PCT"
    assert cap_1pct.max_risk_per_trade_pct == D("1")


def test_baseline_policy_bands_cover_all_levels():
    """Ensure bands cover drawdown, baseline, and growth levels up to infinity."""
    policy = load_sizing_policy()
    engine = TieredCompoundRiskEngine(v0=D("1000"), policy=policy)

    # Drawdown bands
    assert engine.get_risk_pct(-10) == D("0.005")  # <= -6
    assert engine.get_risk_pct(-6) == D("0.005")
    assert engine.get_risk_pct(-5) == D("0.01")   # -5 to -3
    assert engine.get_risk_pct(-3) == D("0.01")
    assert engine.get_risk_pct(-2) == D("0.02")   # -2 to -1
    assert engine.get_risk_pct(-1) == D("0.02")

    # Growth bands
    assert engine.get_risk_pct(0) == D("0.03")    # 0 to 28
    assert engine.get_risk_pct(28) == D("0.03")
    assert engine.get_risk_pct(29) == D("0.02")   # 29 to 34
    assert engine.get_risk_pct(34) == D("0.02")
    assert engine.get_risk_pct(35) == D("0.01")   # 35 to 54
    assert engine.get_risk_pct(54) == D("0.01")
    assert engine.get_risk_pct(55) == D("0.007")  # 55 to 65
    assert engine.get_risk_pct(65) == D("0.007")
    assert engine.get_risk_pct(66) == D("0.005")  # 66 to 89
    assert engine.get_risk_pct(89) == D("0.005")
    assert engine.get_risk_pct(90) == D("0.002")  # >= 90
    assert engine.get_risk_pct(200) == D("0.002")


# ==============================================================================
# 2. Immutable Policy Snapshot and Fingerprint
# ==============================================================================

def test_policy_snapshot_immutability_and_fingerprint(tmp_path):
    """Policy fingerprint changes deterministically when configuration changes."""
    policy = load_sizing_policy()
    fp1 = policy.fingerprint
    snapshot = policy.snapshot()
    assert snapshot.fingerprint == fp1

    # Modify policy on disk in temp dir
    data = policy.model_dump(mode="json")
    data["hysteresis_pct"] = "0.020"
    policy_file = tmp_path / "modified_policy.json"
    policy_file.write_text(json.dumps(data))

    modified = load_sizing_policy(policy_file)
    assert modified.fingerprint != fp1
    # Original snapshot fingerprint unchanged
    assert snapshot.fingerprint == fp1


def test_profile_fingerprint_incorporates_policy_without_reload():
    """RiskProfile canonical_json uses explicit policy fingerprint without reloading disk."""
    policy = load_sizing_policy()
    custom_fp = "f" * 64
    profile = RiskProfile(
        max_risk_per_trade_pct=D("1"),
        max_total_open_risk_pct=D("5"),
        daily_loss_limit_pct=D("5"),
        weekly_loss_limit_pct=D("10"),
        max_active_orders=2,
        enable_tiered_compound=True,
        sizing_policy_fingerprint=custom_fp,
    )
    canon = json.loads(profile.canonical_json())
    assert canon["sizing_policy_fingerprint"] == custom_fp


# ==============================================================================
# 3. Level Calculation and Hysteresis
# ==============================================================================

def test_growth_and_decline_level_progression():
    """Verify exact formula for growth (1.1x) and decline (0.9x)."""
    engine = TieredCompoundRiskEngine(v0=D("1000"))

    # Initial deposit
    assert engine.calculate_level(D("1000")) == 0

    # Growth: 1000 * 1.1 = 1100 -> L1, 1000 * 1.21 = 1210 -> L2
    assert engine.calculate_level(D("1100")) == 1
    assert engine.calculate_level(D("1210")) == 2
    assert engine.calculate_level(D("1331")) == 3

    # Small fluctuation between 900 and 1000 remains level 0
    assert engine.calculate_level(D("950")) == 0
    assert engine.calculate_level(D("900")) == 0

    # Drawdown steps: 1000 * 0.9^2 = 810 -> L-2, 1000 * 0.9^3 = 729 -> L-3
    assert engine.calculate_level(D("810")) == -2
    assert engine.calculate_level(D("729")) == -3


def test_hysteresis_dampening_edge_cases():
    """Test hysteresis filtering across level transitions."""
    # 1.5% hysteresis default: 1100 * (1 - 0.015) = 1083.5
    engine = TieredCompoundRiskEngine(v0=D("1000"))

    # Upward: from level 0, equity 1099 must NOT promote to level 1
    assert engine.calculate_level(D("1099"), previous_level=0) == 0
    # Reaching threshold 1100 promotes to level 1
    assert engine.calculate_level(D("1100"), previous_level=0) == 1

    # Downward: from level 1, dropping to 1085 (> 1083.5) stays at level 1
    assert engine.calculate_level(D("1085"), previous_level=1) == 1
    # Dropping to 1080 (< 1083.5) demotes to level 0
    assert engine.calculate_level(D("1080"), previous_level=1) == 0


# ==============================================================================
# 4. Zero, Negative, and NaN/Inf Input Validation
# ==============================================================================

def test_tiered_engine_rejects_invalid_inputs():
    """TieredCompoundRiskEngine handles non-finite, zero, and negative inputs safely."""
    # Invalid V0 raises ValueError
    with pytest.raises(ValueError):
        TieredCompoundRiskEngine(v0=D("0"))
    with pytest.raises(ValueError):
        TieredCompoundRiskEngine(v0=D("-1000"))
    with pytest.raises(ValueError):
        TieredCompoundRiskEngine(v0=D("NaN"))
    with pytest.raises(ValueError):
        TieredCompoundRiskEngine(v0=D("Infinity"))

    # Invalid hysteresis
    with pytest.raises(ValueError):
        TieredCompoundRiskEngine(v0=D("1000"), hysteresis_pct=D("1.5"))
    with pytest.raises(ValueError):
        TieredCompoundRiskEngine(v0=D("1000"), hysteresis_pct=D("NaN"))

    engine = TieredCompoundRiskEngine(v0=D("1000"))
    # Non-finite or non-positive equity returns level -999 and budget 0
    assert engine.calculate_level(D("0")) == -999
    assert engine.calculate_level(D("-500")) == -999
    assert engine.calculate_level(D("NaN")) == -999
    assert engine.calculate_level(D("Infinity")) == -999

    eval_nan = engine.evaluate_budget(D("NaN"))
    assert eval_nan.level == -999
    assert eval_nan.risk_budget == D("0")
    assert eval_nan.status == "INVALID_OR_ZERO_EQUITY"


def test_missed_sizing_rejects_nan_zero_and_negative():
    """calculate_missed_sizing rejects invalid numeric inputs gracefully."""
    base_input = MissedSizingInput(
        symbol="EURUSD",
        side="BUY",
        entry_price=D("1.1000"),
        stop_loss=D("1.0950"),
        equity=D("10000"),
        initial_deposit=D("10000"),
        contract_size=D("100000"),
    )

    # NaN equity
    res_nan_eq = calculate_missed_sizing(
        MissedSizingInput(**{**base_input.__dict__, "equity": D("NaN")})
    )
    assert not res_nan_eq.feasible
    assert res_nan_eq.reason == "INVALID_NUMERIC_VALUE"

    # Zero equity
    res_zero_eq = calculate_missed_sizing(
        MissedSizingInput(**{**base_input.__dict__, "equity": D("0")})
    )
    assert not res_zero_eq.feasible
    assert res_zero_eq.reason == "INVALID_EQUITY"

    # Negative SL
    res_neg_sl = calculate_missed_sizing(
        MissedSizingInput(**{**base_input.__dict__, "stop_loss": D("-1.0")})
    )
    assert not res_neg_sl.feasible
    assert res_neg_sl.reason == "INVALID_PRICE"

    # Wrong side price ordering: BUY with SL >= entry
    res_bad_order = calculate_missed_sizing(
        MissedSizingInput(**{**base_input.__dict__, "stop_loss": D("1.1050")})
    )
    assert not res_bad_order.feasible
    assert res_bad_order.reason == "INVALID_PRICE_ORDER_BUY"

    # SELL with SL <= entry
    res_bad_sell = calculate_missed_sizing(
        MissedSizingInput(**{**base_input.__dict__, "side": "SELL", "stop_loss": D("1.0950")})
    )
    assert not res_bad_sell.feasible
    assert res_bad_sell.reason == "INVALID_PRICE_ORDER_SELL"


# ==============================================================================
# 5. Volume Stepping, Min/Max Limits, and Forced Min Lot
# ==============================================================================

def test_volume_stepping_and_forced_min_lot():
    """Verify volume rounding down to step and forced min lot behavior."""
    # Equity $1000, Level 0, risk 3% = $30.
    # SL distance 40 pips (0.0040) on EURUSD (100k) = $400/lot.
    # Raw volume = 30 / 400 = 0.075 lots.
    # Step 0.01 -> 0.07 lots.
    res = calculate_missed_sizing(MissedSizingInput(
        symbol="EURUSD",
        side="BUY",
        entry_price=D("1.1040"),
        stop_loss=D("1.1000"),
        equity=D("1000"),
        initial_deposit=D("1000"),
        contract_size=D("100000"),
        volume_min=D("0.01"),
        volume_step=D("0.01"),
        volume_max=D("10.0"),
    ))
    assert res.feasible
    assert res.raw_volume == D("0.075")
    assert res.final_volume == D("0.07")

    # Infeasible min lot:
    # Deep drawdown equity $100, level -18 -> risk 0.5% = $0.50 budget.
    # Loss for 0.01 lot is $4.00 > $0.50.
    # Stepped volume is 0.00 < 0.01 min lot.
    res_strict = calculate_missed_sizing(MissedSizingInput(
        symbol="EURUSD",
        side="BUY",
        entry_price=D("1.1040"),
        stop_loss=D("1.1000"),
        equity=D("100"),
        initial_deposit=D("1000"),
        contract_size=D("100000"),
        volume_min=D("0.01"),
        volume_step=D("0.01"),
        allow_forced_min_lot=False,
    ))
    assert not res_strict.feasible
    assert res_strict.final_volume == D("0")
    assert res_strict.reason == "REJECT_MIN_LOT_RISK_BUDGET"

    # With allow_forced_min_lot=True
    res_forced = calculate_missed_sizing(MissedSizingInput(
        symbol="EURUSD",
        side="BUY",
        entry_price=D("1.1040"),
        stop_loss=D("1.1000"),
        equity=D("100"),
        initial_deposit=D("1000"),
        contract_size=D("100000"),
        volume_min=D("0.01"),
        volume_step=D("0.01"),
        allow_forced_min_lot=True,
    ))
    assert res_forced.feasible
    assert res_forced.final_volume == D("0.01")
    assert res_forced.reason == "BROKER_MINIMUM_APPLIED"
    assert res_forced.initial_risk > res_forced.risk_budget


# ==============================================================================
# 6. Cap Precedence (Null Cap vs Explicit 1% Cap)
# ==============================================================================

def test_cap_precedence_in_missed_sizing():
    """Verify LEVEL_COMPOUND unconstrained (null cap) vs explicit CAP_1PCT."""
    # At Level 0: nominal tiered risk is 3.0%.
    # Equity $10,000 -> 3% budget = $300.
    inp_uncapped = MissedSizingInput(
        symbol="EURUSD",
        side="BUY",
        entry_price=D("1.1050"),
        stop_loss=D("1.1000"),
        equity=D("10000"),
        initial_deposit=D("10000"),
        contract_size=D("100000"),
        max_risk_per_trade_pct=None,  # pure LEVEL_COMPOUND
    )
    res_uncapped = calculate_missed_sizing(inp_uncapped)
    assert res_uncapped.nominal_risk_pct == D("3.0")
    assert res_uncapped.effective_risk_pct == D("3.0")
    assert res_uncapped.risk_budget == D("300.0")
    assert res_uncapped.final_volume == D("0.60")

    # With explicit 1% cap (CAP_1PCT)
    inp_capped = MissedSizingInput(
        symbol="EURUSD",
        side="BUY",
        entry_price=D("1.1050"),
        stop_loss=D("1.1000"),
        equity=D("10000"),
        initial_deposit=D("10000"),
        contract_size=D("100000"),
        sizing_mode="tiered_compound",
        max_risk_per_trade_pct=D("1.0"),  # explicit 1% cap
    )
    res_capped = calculate_missed_sizing(inp_capped)
    assert res_capped.nominal_risk_pct == D("3.0")
    assert res_capped.effective_risk_pct == D("1.0")
    assert res_capped.risk_budget == D("100.0")
    assert res_capped.final_volume == D("0.20")


# ==============================================================================
# 7. Multi-Asset and Units Conversion (EURUSD, USDJPY, XAUUSD, BTCUSD)
# ==============================================================================

def test_multi_asset_sizing():
    """Test sizing across Forex, JPY, Metals, and Crypto."""
    # 1. USDJPY: SL 50 pips (0.50), price 150.0, contract 100k
    # Loss per lot = 0.50 * 100,000 / 150.0 = $333.33 USD
    # Equity $10,000, 3% = $300 -> volume = 300 / 333.33 = 0.90 lots
    res_jpy = calculate_missed_sizing(MissedSizingInput(
        symbol="USDJPYm",
        side="BUY",
        entry_price=D("150.00"),
        stop_loss=D("149.50"),
        equity=D("10000"),
        initial_deposit=D("10000"),
        contract_size=D("100000"),
    ))
    assert res_jpy.feasible
    assert res_jpy.final_volume == D("0.90")

    # 2. XAUUSD (Gold): SL $10, contract 100 oz
    # Loss per lot = 10 * 100 = $1,000 USD
    # Equity $10,000, 3% = $300 -> volume = 300 / 1000 = 0.30 lots
    res_gold = calculate_missed_sizing(MissedSizingInput(
        symbol="XAUUSDm",
        side="BUY",
        entry_price=D("2750.00"),
        stop_loss=D("2740.00"),
        equity=D("10000"),
        initial_deposit=D("10000"),
        contract_size=D("100"),
    ))
    assert res_gold.feasible
    assert res_gold.final_volume == D("0.30")

    # 3. BTCUSD (Crypto): SL $1000, contract 1 coin
    # Loss per lot = 1000 * 1 = $1,000 USD
    # Equity $10,000, 3% = $300 -> volume = 300 / 1000 = 0.30 lots
    res_btc = calculate_missed_sizing(MissedSizingInput(
        symbol="BTCUSDm",
        side="BUY",
        entry_price=D("70000.00"),
        stop_loss=D("69000.00"),
        equity=D("10000"),
        initial_deposit=D("10000"),
        contract_size=D("1"),
    ))
    assert res_btc.feasible
    assert res_btc.final_volume == D("0.30")

    # 4. Non-USD currency conversion rate (e.g. quote_to_account_rate = 1.30)
    # EURUSD into CAD account or cross pair with rate 1.30
    res_rate = calculate_missed_sizing(MissedSizingInput(
        symbol="EURUSDm",
        side="BUY",
        entry_price=D("1.1050"),
        stop_loss=D("1.1000"),
        equity=D("10000"),
        initial_deposit=D("10000"),
        contract_size=D("100000"),
        quote_to_account_rate=D("1.30"),
    ))
    # Loss per lot = 0.0050 * 100,000 * 1.30 = $650
    # Raw volume = 300 / 650 = 0.4615 -> 0.46 lots
    assert res_rate.feasible
    assert res_rate.final_volume == D("0.46")


# ==============================================================================
# 8. Costs, Fees, Slippage Breakdown and All-in Evidence
# ==============================================================================

def test_fee_commission_slippage_accounting():
    """Verify nominal stop exposure, fee exposure, and all-in initial risk."""
    # SL distance 50 pips = $500 base loss/lot on EURUSD 100k.
    # Commission $7/lot, conservative fee $3/lot, slippage 20 points (0.00020 * 100k = $20/lot).
    # Total fee per lot = 7 + 3 + 20 = $30/lot.
    # All-in loss per lot = 500 + 30 = $530/lot.
    # Budget $300 -> raw volume = 300 / 530 = 0.566 -> 0.56 lots.
    res = calculate_missed_sizing(MissedSizingInput(
        symbol="EURUSD",
        side="BUY",
        entry_price=D("1.1050"),
        stop_loss=D("1.1000"),
        equity=D("10000"),
        initial_deposit=D("10000"),
        contract_size=D("100000"),
        conservative_fee_per_lot=D("3.0"),
        commission_per_lot_roundtrip=D("7.0"),
        slippage_points=D("20"),
        point=D("0.00001"),
        digits=5,
    ))
    assert res.feasible
    # Slippage: 20 * 0.00001 * 100,000 = $20.00/lot
    assert Decimal(res.cost_assumptions["slippage_cost_per_lot"]) == D("20.0")
    assert res.cost_assumptions["all_in_fees_included"] is True
    assert res.final_volume == D("0.56")

    # Stop exposure = 500 * 0.56 = 280.0
    assert res.stop_exposure == D("280.00")
    # Fee exposure = 30 * 0.56 = 16.80
    assert res.fee_exposure == D("16.80000")
    # Initial risk = stop + fee = 296.80 <= 300 budget!
    assert res.initial_risk == res.stop_exposure + res.fee_exposure
    assert res.initial_risk <= res.risk_budget


def test_zero_fees_does_not_claim_all_in():
    """When fees are omitted, all_in_fees_included is recorded as False."""
    res = calculate_missed_sizing(MissedSizingInput(
        symbol="EURUSD",
        side="BUY",
        entry_price=D("1.1050"),
        stop_loss=D("1.1000"),
        equity=D("10000"),
        initial_deposit=D("10000"),
        contract_size=D("100000"),
    ))
    assert res.cost_assumptions["all_in_fees_included"] is False
    assert res.fee_exposure == D("0")


# ==============================================================================
# 9. Fixed-Lot Override and Ablation
# ==============================================================================

def test_fixed_lot_explicit_override_and_rejection():
    """Fixed lot is only allowed when explicitly specified and within budget."""
    # Budget $300. SL 50 pips = $500/lot.
    # Fixed lot 0.10 lot = $50 risk <= $300 budget -> approved!
    res_ok = calculate_missed_sizing(MissedSizingInput(
        symbol="EURUSD",
        side="BUY",
        entry_price=D("1.1050"),
        stop_loss=D("1.1000"),
        equity=D("10000"),
        initial_deposit=D("10000"),
        contract_size=D("100000"),
        fixed_lot=D("0.10"),
    ))
    assert res_ok.feasible
    assert res_ok.final_volume == D("0.10")
    assert "FIXED_LOT_0.10" in res_ok.reason

    # Fixed lot 1.00 lot = $500 risk > $300 budget -> rejected!
    res_over = calculate_missed_sizing(MissedSizingInput(
        symbol="EURUSD",
        side="BUY",
        entry_price=D("1.1050"),
        stop_loss=D("1.1000"),
        equity=D("10000"),
        initial_deposit=D("10000"),
        contract_size=D("100000"),
        fixed_lot=D("1.00"),
        allow_forced_min_lot=False,
    ))
    assert not res_over.feasible
    assert res_over.reason == "FIXED_LOT_EXCEEDS_RISK_BUDGET"


# ==============================================================================
# 10. Agent 3 Contract, Fixture Stub, and Legacy Fallback
# ==============================================================================

def test_create_missed_sizing_stub():
    """Verify stub factory produces compliant schema for Agent 3."""
    stub = create_missed_sizing_stub(
        symbol="EURUSD",
        side="BUY",
        equity=D("12000"),
        initial_deposit=D("10000"),
        current_level=2,
        final_volume=D("0.45"),
    )
    assert isinstance(stub, MissedSizingResult)
    assert stub.feasible is True
    assert stub.current_level == 2
    assert stub.final_volume == D("0.45")
    evidence = stub.to_evidence_dict()
    assert "policy_fingerprint" in evidence
    assert "contract_fingerprint" in evidence


def test_label_legacy_missed_sizing():
    """Legacy records are labeled explicitly without faking compound evidence."""
    legacy = label_legacy_missed_sizing(symbol="EURUSD", lot=D("0.02"))
    assert legacy.is_legacy_fallback is True
    assert legacy.final_volume == D("0.02")
    assert legacy.reason == "LEGACY_MISSED_MISSING_EVIDENCE"
    assert legacy.cost_assumptions["legacy"] is True


# ==============================================================================
# 11. BrokerAwareRiskEngine Initial Deposit V0 vs HWM Audit
# ==============================================================================

def test_broker_engine_does_not_override_initial_deposit_with_hwm():
    """HWM does not replace initial deposit V0 in tiered compound calculation."""
    # When initial_deposit_v0 is 10,000 and equity is 12,100 (Level 2).
    # If high_water_mark was 13,000, old flawed code replaced V0 with 13,000,
    # falsely treating 12,100 as drawdown below V0!
    # With fix: V0 remains 10,000 -> Level 2 (nominal risk 3.0%).
    profile = RiskProfile(
        max_total_open_risk_pct=D("10"),
        daily_loss_limit_pct=D("10"),
        weekly_loss_limit_pct=D("20"),
        max_active_orders=3,
        min_margin_reserve_pct=D("10"),
        enable_tiered_compound=True,
        initial_deposit_v0=D("10000"),
    )
    engine = BrokerAwareRiskEngine(profile)

    contract = SymbolContract(
        symbol="EURUSD",
        digits=5,
        point=0.00001, trade_tick_size=0.00001,
        trade_contract_size=100000,
        volume_min=0.01,
        volume_max=100,
        volume_step=0.01,
        trade_stops_level=10,
    )
    account = AccountSnapshot(
        login=1, server="demo", currency="USD", balance=12100, equity=12100,
        margin=0, margin_free=12100, leverage=100, captured_at_utc=NOW,
    )
    tick = TickSnapshot(symbol="EURUSD", bid=1.1000, ask=1.1001, time_msc=1, captured_at_utc=NOW)
    safety = SafetySnapshot(account_fingerprint="a" * 64, contracts_fingerprint="b" * 64, reconciled=True, captured_at_utc=NOW)
    context = RiskContext(
        daily_reference_equity=D("12100"),
        weekly_reference_equity=D("12100"),
        high_water_mark=D("13000"),  # HWM is higher than equity
        level_reference_equity=D("10000"),
    )

    cand = CandidateInput(
        candidate_id="c_hwm_audit",
        symbol="EURUSD",
        side="BUY",
        reference_entry=D("1.1001"),
        stop_loss=D("1.0951"),  # 50 pips SL = $500/lot
        take_profit=D("1.1101"),
        expires_at_utc=NOW + timedelta_stub(),
    )

    def calc_profit(side, sym, vol, entry, exit_p):
        return (exit_p - entry) * vol * D("100000")

    def calc_margin(side, sym, vol, entry):
        return entry * vol * D("1000")

    result = engine.evaluate(
        cand,
        account=account,
        contract=contract,
        tick=tick,
        safety=safety,
        context=context,
        calc_profit=calc_profit,
        calc_margin=calc_margin,
        now_utc=NOW,
    )

    assert result.approved is True
    # Level must be calculated from V0=10,000 (12100 / 10000 = 1.21 -> Level 2)
    assert result.level == 2
    # At Level 2, risk is 3.0% = $363. Volume = 363 / 500 = 0.72 lots.
    assert result.normalized_volume == D("0.72")


def timedelta_stub():
    from datetime import timedelta
    return timedelta(minutes=10)
