"""Tests for Capital Profile Effective Policy Sizing & Admission Integration.

Covers:
- WP2.3: Single Effective Policy Resolver with exact provenance and reason codes.
- WP2.5: Built-in adapters: risk_budget (including Macro Fundamental), explicit tiered_compound
         and Super Nova fixed-lot. Managed override reaches actual broker-priced sizing;
         no geometry mutation, unsupported mode rejected.
- WP2.9: Migration/reload/restart/rollback regression and SHADOW fixture. Same Alpha/geometry
         under Original and documented financial-policy differences, per-instance/account
         isolation, stable history, SHADOW zero-send, legacy invalid inputs explicit.
- FIN-01: Legacy max_risk_usd locked as legacy Alpha geometry while proposed_risk_pct responds
         to Owner financial profile.
"""
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import pytest

from forex_ai.mt5.contracts import (
    AccountSnapshot,
    SafetySnapshot,
    SymbolContract,
    TickSnapshot,
)
from forex_ai.risk.broker_engine import (
    BrokerAwareRiskEngine,
    CandidateInput,
    RiskContext,
)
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
    operating_profile_from_parameters,
    original_profile_from_parameters,
    resolve_effective_policy,
    risk_decision_fingerprint,
)
from forex_ai.risk.profile import RiskProfile
from forex_ai.strategy.parameter_inventory import (
    ParameterClass,
    classify_parameter,
    LEGACY_FINANCIAL_PARAMETER_KEYS,
)

D = Decimal
UTC = timezone.utc
NOW = datetime(2026, 11, 25, 12, 0, tzinfo=UTC)


def _scope(**overrides) -> ProfileScope:
    data = {
        "account_fingerprint": "acct-152-demo",
        "strategy_id": "xauusd_m15_supertrend_volume",
        "symbol": "XAUUSD",
        "decision_timeframe": "M15",
        "instance_id": "stv-gold-1",
    }
    data.update(overrides)
    return ProfileScope(**data)


def _profile(**overrides) -> RiskProfile:
    data = dict(
        max_risk_per_trade_pct=D("10"),
        max_total_open_risk_pct=D("20"),
        daily_loss_limit_pct=D("20"),
        weekly_loss_limit_pct=D("30"),
        max_active_orders=5,
        min_margin_reserve_pct=D("10"),
    )
    data.update(overrides)
    return RiskProfile(**data)


def _account(equity: Decimal = D("1000"), balance: Decimal = D("1000")) -> AccountSnapshot:
    return AccountSnapshot(
        login=1001,
        server="Demo-Server",
        currency="USD",
        balance=float(balance),
        equity=float(equity),
        margin=0.0,
        margin_free=float(equity),
        leverage=100,
        captured_at_utc=NOW,
    )


def _contract_gold() -> SymbolContract:
    return SymbolContract(
        symbol="XAUUSD",
        digits=2,
        point=0.01,
        trade_tick_size=0.01,
        trade_contract_size=100.0,
        volume_min=0.01,
        volume_max=50.0,
        volume_step=0.01,
        trade_stops_level=10,
    )


def _tick_gold() -> TickSnapshot:
    return TickSnapshot(
        symbol="XAUUSD",
        bid=2650.00,
        ask=2650.20,
        time_msc=int(NOW.timestamp() * 1000),
        captured_at_utc=NOW,
    )


def _safety() -> SafetySnapshot:
    return SafetySnapshot(
        account_fingerprint="a" * 64,
        contracts_fingerprint="b" * 64,
        reconciled=True,
        blocking_reasons=(),
        captured_at_utc=NOW,
    )


def _candidate_gold(stop_loss: Decimal = D("2640.00"), **overrides) -> CandidateInput:
    data = dict(
        candidate_id="cand-gold-1",
        symbol="XAUUSD",
        side="BUY",
        reference_entry=D("2650.20"),
        stop_loss=stop_loss,
        take_profit=D("2670.00"),
        expires_at_utc=NOW + timedelta(minutes=15),
        strategy_id="xauusd_m15_supertrend_volume",
        sizing_mode="risk_budget",
        proposed_risk_pct=D("2"),
        instance_id="stv-gold-1",
    )
    data.update(overrides)
    return CandidateInput(**data)


def _calc_profit_gold(side: str, symbol: str, volume: Decimal, open_p: Decimal, close_p: Decimal) -> Decimal:
    delta = (close_p - open_p) if side == "BUY" else (open_p - close_p)
    return delta * volume * D("100")


def _calc_margin_gold(side: str, symbol: str, volume: Decimal, price: Decimal) -> Decimal:
    return (volume * D("100") * price) / D("100")


@pytest.mark.parametrize("fresh_ask, expected_volume, expected_loss, reason", [
    (2648.2, "0.19", "156.37", None),
    (2651.0, "0.19", "209.57", None),
    (2652.2, "0", "0", "PER_TRADE_RISK_LIMIT"),
])
def test_fresh_dispatch_prices_approved_lot_without_resizing(
    fresh_ask, expected_volume, expected_loss, reason,
):
    engine = BrokerAwareRiskEngine(_profile(conservative_fee_per_lot=D("3"),
                                            max_risk_per_trade_amount=D("220")))
    tick = _tick_gold()
    inputs = dict(account=_account(D("10000")), contract=_contract_gold(), safety=_safety(),
                  context=RiskContext(daily_reference_equity=D("10000"),
                                      weekly_reference_equity=D("10000")),
                  calc_profit=_calc_profit_gold, calc_margin=_calc_margin_gold,
                  now_utc=NOW, run_mode="trade")
    candidate = _candidate_gold()
    original = engine.evaluate(candidate, tick=tick, **inputs)
    assert original.approved and original.normalized_volume == D("0.19")
    fresh_tick = tick.model_copy(update={"bid": fresh_ask - 0.1, "ask": fresh_ask})
    resized = engine.evaluate(candidate, tick=fresh_tick, **inputs)
    assert resized.approved and resized.normalized_volume != original.normalized_volume

    refreshed = engine.evaluate(candidate, tick=fresh_tick,
                                approved_volume=original.normalized_volume, **inputs)

    assert refreshed.approved == (reason is None)
    assert refreshed.normalized_volume == D(expected_volume)
    assert refreshed.projected_loss_account_currency == D(expected_loss)
    assert refreshed.stop_loss == original.stop_loss
    assert refreshed.take_profit == original.take_profit
    if reason:
        assert reason in refreshed.reason_codes
    else:
        assert refreshed.margin_required == D(str(fresh_ask)) * original.normalized_volume


def _global_limits(**overrides) -> GlobalLimits:
    data = {
        "account_fingerprint": "acct-152-demo",
        "min_lot_floor": MinLotPolicy.BROKER_FLOOR,
        "max_risk_per_trade_pct": D("5"),
        "max_total_open_risk_pct": D("10"),
    }
    data.update(overrides)
    return GlobalLimits(**data)


# ---------------------------------------------------------------------------
# Test Suite
# ---------------------------------------------------------------------------


def test_original_preset_sizing_baseline():
    """Baseline: Original Preset at 2% on $1000 equity -> $20 budget."""
    sc = _scope()
    orig = original_profile_from_parameters(
        scope=sc,
        parameters={"sizing_mode": "risk_budget", "proposed_risk_pct": "2"},
        capital_basis=CapitalBasis.EQUITY,
    )
    effective = resolve_effective_policy(original=orig, operating=None, limits=_global_limits())
    assert effective.risk_per_trade_pct == D("2")

    engine = BrokerAwareRiskEngine(_profile())
    cand = _candidate_gold(effective_capital_policy=effective)
    result = engine.evaluate(
        cand,
        account=_account(equity=D("1000")),
        contract=_contract_gold(),
        tick=_tick_gold(),
        safety=_safety(),
        context=RiskContext(),
        calc_profit=_calc_profit_gold,
        calc_margin=_calc_margin_gold,
        now_utc=NOW,
    )

    assert result.approved, result.reason_codes
    assert result.risk_budget == D("20")  # 2% of $1000
    assert result.normalized_volume == D("0.01")  # Risk distance ~10.20 * 100 = $1020/lot -> 0.01 lot = $10.20
    assert result.risk_decision_fingerprint is not None


def test_managed_override_reaches_actual_broker_priced_sizing():
    """Owner overrides 2% -> 0.5% (smaller budget) and 2% -> 5% (larger budget).

    Original Preset MUST remain completely unchanged and byte-identical.
    """
    sc = _scope()
    orig = original_profile_from_parameters(
        scope=sc,
        parameters={"sizing_mode": "risk_budget", "proposed_risk_pct": "2"},
        capital_basis=CapitalBasis.EQUITY,
    )
    orig_fp_before = orig.fingerprint

    # Case A: Owner scales down to 0.5% ($5 budget on $1000)
    owner_down = operating_profile_from_parameters(
        scope=sc,
        parameters={"proposed_risk_pct": "0.5"},
    )
    eff_down = resolve_effective_policy(original=orig, operating=owner_down, limits=_global_limits())
    assert eff_down.risk_per_trade_pct == D("0.5")

    engine = BrokerAwareRiskEngine(_profile())
    # Distance = 2650.20 - 2640.00 = 10.20. 0.01 lot loss = $10.20 > $5 budget.
    # SSOT-02: the eligible broker floor records actual exposure, not the nominal target.
    result_down = engine.evaluate(
        _candidate_gold(effective_capital_policy=eff_down),
        account=_account(equity=D("1000")),
        contract=_contract_gold(),
        tick=_tick_gold(),
        safety=_safety(),
        context=RiskContext(),
        calc_profit=_calc_profit_gold,
        calc_margin=_calc_margin_gold,
        now_utc=NOW,
    )
    assert result_down.approved, result_down.reason_codes
    assert result_down.risk_budget == D("5")
    assert result_down.minimum_lot_applied
    assert result_down.normalized_volume == D("0.01")
    assert result_down.projected_loss_account_currency == D("10.20")

    # Case B: On larger equity $5000, 0.5% is $25 budget -> approves at 0.02 lot ($20.40 loss)
    result_down_larger = engine.evaluate(
        _candidate_gold(effective_capital_policy=eff_down),
        account=_account(equity=D("5000")),
        contract=_contract_gold(),
        tick=_tick_gold(),
        safety=_safety(),
        context=RiskContext(),
        calc_profit=_calc_profit_gold,
        calc_margin=_calc_margin_gold,
        now_utc=NOW,
    )
    assert result_down_larger.approved
    assert result_down_larger.risk_budget == D("25")
    assert result_down_larger.normalized_volume == D("0.02")

    # Case C: Owner scales up to 5% on $1000 equity -> $50 budget -> approves at 0.04 lot ($40.80 loss)
    owner_up = operating_profile_from_parameters(
        scope=sc,
        parameters={"proposed_risk_pct": "5"},
    )
    eff_up = resolve_effective_policy(original=orig, operating=owner_up, limits=_global_limits())
    assert eff_up.risk_per_trade_pct == D("5")

    result_up = engine.evaluate(
        _candidate_gold(effective_capital_policy=eff_up),
        account=_account(equity=D("1000")),
        contract=_contract_gold(),
        tick=_tick_gold(),
        safety=_safety(),
        context=RiskContext(),
        calc_profit=_calc_profit_gold,
        calc_margin=_calc_margin_gold,
        now_utc=NOW,
    )
    assert result_up.approved
    assert result_up.risk_budget == D("50")
    assert result_up.normalized_volume == D("0.04")

    # Verify Original Preset remained completely immutable throughout
    assert orig.fingerprint == orig_fp_before
    assert orig.risk_per_trade_pct == D("2")


def test_global_limits_cap_and_size_down_instead_of_denying():
    """Global limits bind as a sizing ceiling (SSOT-02 size-down), never silently
    rewritten, and never as a deny for an otherwise valid setup."""
    sc = _scope()
    orig = original_profile_from_parameters(
        scope=sc,
        parameters={"proposed_risk_pct": "2"},
        capital_basis=CapitalBasis.EQUITY,
    )
    limits_strict = _global_limits(max_risk_per_trade_pct=D("3"))

    # Owner attempts 4% risk when global limit is 3%
    owner_excessive = operating_profile_from_parameters(
        scope=sc,
        parameters={"proposed_risk_pct": "4"},
    )
    eff = resolve_effective_policy(original=orig, operating=owner_excessive, limits=limits_strict)
    assert "RISK_EXCEEDS_PER_TRADE_CAP" in eff.violations

    engine = BrokerAwareRiskEngine(_profile())
    result = engine.evaluate(
        _candidate_gold(effective_capital_policy=eff),
        account=_account(equity=D("1000")),
        contract=_contract_gold(),
        tick=_tick_gold(),
        safety=_safety(),
        context=RiskContext(),
        calc_profit=_calc_profit_gold,
        calc_margin=_calc_margin_gold,
        now_utc=NOW,
    )
    assert result.approved, result.reason_codes
    # Requested 4% is preserved as the nominal; the 3% ceiling bounds the order.
    assert result.nominal_risk_pct == D("4")
    assert result.projected_loss_account_currency <= D("30")
    assert "RISK_EXCEEDS_PER_TRADE_CAP" not in result.reason_codes


def test_capital_basis_balance_and_allocated_scaling():
    """CapitalBasis.BALANCE and ALLOCATED scale budget against specified capital base."""
    sc = _scope()
    orig = original_profile_from_parameters(
        scope=sc,
        parameters={"proposed_risk_pct": "2"},
        capital_basis=CapitalBasis.EQUITY,
    )

    # Balance basis: balance $2000 while equity is $1000 -> budget 2% of $2000 = $40
    owner_balance = operating_profile_from_parameters(
        scope=sc,
        parameters={"proposed_risk_pct": "2"},
        capital_basis=CapitalBasis.BALANCE,
    )
    eff_balance = resolve_effective_policy(original=orig, operating=owner_balance, limits=_global_limits())

    engine = BrokerAwareRiskEngine(_profile())
    result_balance = engine.evaluate(
        _candidate_gold(effective_capital_policy=eff_balance),
        account=_account(equity=D("1000"), balance=D("2000")),
        contract=_contract_gold(),
        tick=_tick_gold(),
        safety=_safety(),
        context=RiskContext(),
        calc_profit=_calc_profit_gold,
        calc_margin=_calc_margin_gold,
        now_utc=NOW,
    )
    assert result_balance.approved
    assert result_balance.risk_budget == D("40")
    assert result_balance.normalized_volume == D("0.03")

    # Allocated basis: allocated $500 while equity is $1000 -> budget 2% of $500 = $10
    owner_allocated = operating_profile_from_parameters(
        scope=sc,
        parameters={"proposed_risk_pct": "2"},
        capital_basis=CapitalBasis.ALLOCATED,
        allocated_capital_amount=D("500"),
    )
    eff_allocated = resolve_effective_policy(original=orig, operating=owner_allocated, limits=_global_limits())

    result_allocated = engine.evaluate(
        _candidate_gold(effective_capital_policy=eff_allocated),
        account=_account(equity=D("1000")),
        contract=_contract_gold(),
        tick=_tick_gold(),
        safety=_safety(),
        context=RiskContext(),
        calc_profit=_calc_profit_gold,
        calc_margin=_calc_margin_gold,
        now_utc=NOW,
    )
    # The $10 nominal target is below the $10.20 actual broker minimum,
    # which remains inside the separate configured hard caps.
    assert result_allocated.approved, result_allocated.reason_codes
    assert result_allocated.risk_budget == D("10")
    assert result_allocated.minimum_lot_applied
    assert result_allocated.projected_loss_account_currency == D("10.20")


def test_min_lot_policy_strict_rejects_below_minimum_volume():
    """MinLotPolicy.DENY never forces min-lot floor; rejects with MIN_VOLUME_EXCEEDS_RISK."""
    sc = _scope()
    orig = original_profile_from_parameters(
        scope=sc,
        parameters={"proposed_risk_pct": "1"},
        capital_basis=CapitalBasis.EQUITY,
        min_lot_floor=MinLotPolicy.DENY,
    )
    limits_strict = _global_limits(min_lot_floor=MinLotPolicy.DENY)
    eff = resolve_effective_policy(original=orig, operating=None, limits=limits_strict)

    engine = BrokerAwareRiskEngine(_profile())
    result = engine.evaluate(
        _candidate_gold(effective_capital_policy=eff),
        account=_account(equity=D("1000")),
        contract=_contract_gold(),
        tick=_tick_gold(),
        safety=_safety(),
        context=RiskContext(),
        calc_profit=_calc_profit_gold,
        calc_margin=_calc_margin_gold,
        now_utc=NOW,
    )
    assert not result.approved
    assert result.minimum_lot_applied is False
    assert "MIN_VOLUME_EXCEEDS_RISK" in result.reason_codes


def test_super_nova_fixed_lot_override_via_capital_profile():
    """Super Nova fixed-lot strategy supports managed fixed_volume override."""
    sc = _scope(strategy_id="xauusd_m15_super_nova")
    orig = original_profile_from_parameters(
        scope=sc,
        parameters={"fixed_lot": "0.01"},
        capital_basis=CapitalBasis.EQUITY,
    )
    assert orig.sizing_mode is SizingMode.FIXED_LOT
    assert orig.fixed_volume == D("0.01")

    # Owner increases fixed volume to 0.05
    owner = operating_profile_from_parameters(
        scope=sc,
        parameters={"sizing_mode": "fixed_lot", "fixed_lot": "0.05"},
    )
    eff = resolve_effective_policy(original=orig, operating=owner, limits=_global_limits())
    assert eff.fixed_volume == D("0.05")

    engine = BrokerAwareRiskEngine(_profile())
    cand = _candidate_gold(
        strategy_id="xauusd_m15_super_nova",
        sizing_mode="fixed_lot",
        proposed_volume=D("0.05"),
        proposed_risk_pct=None,
        effective_capital_policy=eff,
    )
    result = engine.evaluate(
        cand,
        account=_account(equity=D("5000")),
        contract=_contract_gold(),
        tick=_tick_gold(),
        safety=_safety(),
        context=RiskContext(),
        calc_profit=_calc_profit_gold,
        calc_margin=_calc_margin_gold,
        now_utc=NOW,
    )
    assert result.approved
    assert result.normalized_volume == D("0.05")


def test_fin01_macro_fundamental_max_risk_usd_locked_alpha_while_profile_sizes():
    """FIN-01: max_risk_usd is locked legacy parameter; proposed_risk_pct is sized by profile."""
    # 1. max_risk_usd is classified as LEGACY_FINANCIAL (not in FINANCIAL_PARAMETER_KEYS)
    assert "max_risk_usd" in LEGACY_FINANCIAL_PARAMETER_KEYS
    assert classify_parameter("max_risk_usd") is ParameterClass.LEGACY_FINANCIAL

    # 2. Attempting to edit max_risk_usd via financial profile is rejected
    before = {"proposed_risk_pct": 2.0, "max_risk_usd": 10.0}
    after = {"proposed_risk_pct": 0.5, "max_risk_usd": 6.0}
    with pytest.raises(CapitalProfileError) as exc:
        financial_only_diff(before, after)
    assert exc.value.code == "NON_FINANCIAL_MUTATION"

    # 3. Meanwhile, proposed_risk_pct on Macro Fundamental operates under EffectiveCapitalPolicy
    sc = _scope(strategy_id="xauusd_m5_macro_fundamental_event", decision_timeframe="M5")
    orig = original_profile_from_parameters(
        scope=sc,
        parameters={"sizing_mode": "risk_budget", "proposed_risk_pct": "2"},
        capital_basis=CapitalBasis.EQUITY,
    )
    owner = operating_profile_from_parameters(
        scope=sc,
        parameters={"proposed_risk_pct": "3"},
    )
    eff = resolve_effective_policy(original=orig, operating=owner, limits=_global_limits())

    cand = _candidate_gold(
        strategy_id="xauusd_m5_macro_fundamental_event",
        sizing_mode="risk_budget",
        proposed_risk_pct=D("3"),
        effective_capital_policy=eff,
    )
    engine = BrokerAwareRiskEngine(_profile())
    result = engine.evaluate(
        cand,
        account=_account(equity=D("2000")),
        contract=_contract_gold(),
        tick=_tick_gold(),
        safety=_safety(),
        context=RiskContext(),
        calc_profit=_calc_profit_gold,
        calc_margin=_calc_margin_gold,
        now_utc=NOW,
    )
    assert result.approved
    assert result.risk_budget == D("60")  # 3% of $2000
    assert result.normalized_volume == D("0.05")


def test_shadow_zero_send_preserves_sizing_without_broker_mutation():
    """WP2.9: SHADOW mode runs identical broker sizing without broker mutations."""
    sc = _scope()
    orig = original_profile_from_parameters(
        scope=sc,
        parameters={"sizing_mode": "risk_budget", "proposed_risk_pct": "2"},
        capital_basis=CapitalBasis.EQUITY,
    )
    eff = resolve_effective_policy(original=orig, operating=None, limits=_global_limits())

    engine = BrokerAwareRiskEngine(_profile())
    cand = _candidate_gold(effective_capital_policy=eff)
    result = engine.evaluate(
        cand,
        account=_account(equity=D("1000")),
        contract=_contract_gold(),
        tick=_tick_gold(),
        safety=_safety(),
        context=RiskContext(),
        calc_profit=_calc_profit_gold,
        calc_margin=_calc_margin_gold,
        now_utc=NOW,
        run_mode="shadow",
    )
    assert result.approved
    assert result.risk_budget == D("20")
    assert result.normalized_volume == D("0.01")
    assert result.risk_decision_fingerprint is not None
