"""Strategy-selected equity budget reaches the production broker calculator."""

from datetime import timedelta
from decimal import Decimal as D

import pytest

from forex_ai.risk.broker_engine import CandidateInput, RiskContext
from test_rcm_a2_proposed_sizing_and_env_isolation import (
    NOW, _make_account, _make_contract, _make_engine, _make_safety, _make_tick,
)


@pytest.mark.parametrize("equity, expected_budget", [
    ("10000", "200"),
    ("5000", "100"),
])
@pytest.mark.parametrize("tiered", [False, True])
def test_strategy_two_percent_nominal_budget_is_equity_based_and_sized_down(
    equity, expected_budget, tiered,
):
    """SSOT-02: the instance declares 2% nominal; FX-AI sizes down to the
    configured hard per-trade ceiling instead of denying the setup."""
    engine = _make_engine(per_trade_pct="0.5")
    engine = type(engine)(engine.profile.model_copy(update={
        "enable_tiered_compound": tiered, "max_risk_per_trade_amount": D("10"),
    }))
    candidate = CandidateInput(
        candidate_id="equity-policy", symbol="EURUSD", side="BUY",
        reference_entry=D("1.10010"), stop_loss=D("1.09910"),
        take_profit=D("1.10210"), expires_at_utc=NOW + timedelta(minutes=10),
        proposed_risk_pct=D("2"), sizing_mode="risk_budget",
    )
    result = engine.evaluate(
        candidate,
        account=_make_account().model_copy(update={"equity": float(equity), "balance": 90000.0}),
        contract=_make_contract(), tick=_make_tick(), safety=_make_safety(),
        context=RiskContext(daily_reference_equity=D("10000"), weekly_reference_equity=D("10000")),
        calc_profit=lambda side, symbol, volume, entry, exit: -volume * D("100000") * abs(entry - exit),
        calc_margin=lambda side, symbol, volume, price: volume * D("1000"),
        now_utc=NOW,
    )
    assert result.approved, result.reason_codes
    # Nominal budget stays equity-based and is reported unchanged.
    assert result.risk_budget == D(expected_budget)
    assert result.nominal_risk_pct == D("2")
    assert result.equity_before_entry == D(equity)
    # Sizing honours the binding hard ceiling (max_risk_per_trade_amount here).
    assert result.normalized_volume == D("0.10")
    assert result.projected_loss_account_currency <= D("10")


@pytest.mark.parametrize("equity, expected_volume", [("10000", "2.00"), ("5000", "1.00")])
def test_strategy_two_percent_keeps_nominal_volume_when_ceiling_allows(equity, expected_volume):
    engine = _make_engine(per_trade_pct="2.5")
    candidate = CandidateInput(
        candidate_id="equity-policy-full", symbol="EURUSD", side="BUY",
        reference_entry=D("1.10010"), stop_loss=D("1.09910"),
        take_profit=D("1.10210"), expires_at_utc=NOW + timedelta(minutes=10),
        proposed_risk_pct=D("2"), sizing_mode="risk_budget",
    )
    result = engine.evaluate(
        candidate,
        account=_make_account().model_copy(update={"equity": float(equity), "balance": 90000.0}),
        contract=_make_contract(), tick=_make_tick(), safety=_make_safety(),
        context=RiskContext(daily_reference_equity=D("10000"), weekly_reference_equity=D("10000")),
        calc_profit=lambda side, symbol, volume, entry, exit: -volume * D("100000") * abs(entry - exit),
        calc_margin=lambda side, symbol, volume, price: volume * D("1000"),
        now_utc=NOW,
    )
    assert result.approved, result.reason_codes
    assert result.normalized_volume == D(expected_volume)
    assert result.projected_loss_account_currency <= D("200")


@pytest.mark.parametrize("technical_block", [False, True])
def test_daily_weekly_and_drawdown_caps_bind_for_strategy_owned_sizing(technical_block):
    """SSOT-01: daily/weekly/drawdown limits are hard for every strategy; the
    old strategy-owned financial exemption is gone."""
    engine = _make_engine(per_trade_pct="0.5")
    engine = type(engine)(engine.profile.model_copy(update={
        "max_total_open_risk_pct": D("0.5"),
        "max_correlated_risk_pct": D("0.5"),
        "min_risk_reward": D("10"),
        "max_active_orders": 1,
    }))
    candidate = CandidateInput(
        candidate_id="owned-policy", symbol="EURUSD", side="BUY",
        reference_entry=D("1.10010"), stop_loss=D("1.09910"),
        take_profit=D("1.10210"), expires_at_utc=NOW + timedelta(minutes=10),
        proposed_risk_pct=D("2"), sizing_mode="risk_budget",
    )
    safety = _make_safety()
    if technical_block:
        safety = safety.model_copy(update={"reconciled": False})
    result = engine.evaluate(
        candidate, account=_make_account(), contract=_make_contract(),
        tick=_make_tick(), safety=safety,
        context=RiskContext(
            daily_realized_loss_amount=D("1000"), weekly_realized_loss_amount=D("2000"),
            drawdown_amount=D("2000"), cooldown_active=True,
            proposed_correlation_group="USD_MAJOR",
        ),
        calc_profit=lambda side, symbol, volume, entry, exit: -volume * D("100000") * abs(entry - exit),
        calc_margin=lambda side, symbol, volume, price: volume * D("1000"),
        now_utc=NOW,
    )
    assert not result.approved
    for reason in ("DAILY_LOSS_LIMIT", "WEEKLY_LOSS_LIMIT", "DRAWDOWN_LIMIT"):
        assert reason in result.reason_codes
    if technical_block:
        assert "SAFETY_STATE_BLOCKED" in result.reason_codes


@pytest.mark.parametrize("shared_policy", ["spread", "slippage", "drift"])
@pytest.mark.parametrize("strategy_owned", [True, False])
@pytest.mark.parametrize("sizing_mode", ["risk_budget", "fixed_lot"])
def test_strategy_owned_entry_has_no_universal_price_policy_veto(shared_policy, strategy_owned, sizing_mode):
    overrides = {
        "spread": {"max_spread_points": 1},
        "slippage": {"max_slippage_points": 1},
        "drift": {"max_price_drift_pct": D("0.001")},
    }[shared_policy]
    engine = _make_engine()
    engine = type(engine)(engine.profile.model_copy(update=overrides))
    candidate = CandidateInput(
        candidate_id="owned-price-policy", symbol="EURUSD", side="BUY",
        reference_entry=D("1.10000"), stop_loss=D("1.09910"),
        take_profit=D("1.10210"), expires_at_utc=NOW + timedelta(minutes=10),
        proposed_risk_pct=D("2") if strategy_owned and sizing_mode == "risk_budget" else None,
        proposed_volume=D("0.01") if strategy_owned and sizing_mode == "fixed_lot" else None,
        sizing_mode=sizing_mode,
    )
    result = engine.evaluate(
        candidate, account=_make_account(), contract=_make_contract(),
        tick=_make_tick(), safety=_make_safety(),
        context=RiskContext(expected_slippage_points=D("2")),
        calc_profit=lambda side, symbol, volume, entry, exit: -volume * D("100000") * abs(entry - exit),
        calc_margin=lambda *args: D("10"), now_utc=NOW,
    )
    if not strategy_owned or shared_policy in {"spread", "slippage", "drift"}:
        assert not result.approved
        assert {"spread": "SPREAD_LIMIT", "slippage": "SLIPPAGE_LIMIT",
                "drift": "PRICE_DRIFT_LIMIT"}[shared_policy] in result.reason_codes
        return
    assert result.approved, result.reason_codes
    assert result.stop_loss == candidate.stop_loss
    assert result.take_profit == candidate.take_profit
    assert result.projected_loss_account_currency <= D("200")


@pytest.mark.parametrize("tiered", [False, True])
def test_fixed_lot_over_hard_cap_is_denied_and_never_silently_resized(tiered):
    """SSOT-02: an explicit fixed lot never overrides hard caps. If the lot's
    loss exceeds the ceiling the setup is denied, not quietly resized."""
    from forex_ai.risk.broker_engine import apply_fixed_volume
    candidate = CandidateInput(
        candidate_id="fixed-policy", symbol="EURUSD", side="BUY",
        reference_entry=D("1.10010"), stop_loss=D("1.09910"),
        take_profit=D("1.10210"), expires_at_utc=NOW + timedelta(minutes=10),
        proposed_volume=D("2"), sizing_mode="fixed_lot",
    )
    profit = lambda side, symbol, volume, entry, exit: -volume * D("100000") * abs(entry - exit)
    margin = lambda *args: D("10")
    engine = _make_engine(per_trade_pct="0.5")
    engine = type(engine)(engine.profile.model_copy(update={"enable_tiered_compound": tiered}))
    result = engine.evaluate(
        candidate, account=_make_account(), contract=_make_contract(), tick=_make_tick(),
        safety=_make_safety(), context=RiskContext(
            daily_reference_equity=D("10000"), weekly_reference_equity=D("10000")),
        calc_profit=profit, calc_margin=margin, now_utc=NOW,
    )
    assert not result.approved
    assert "PER_TRADE_RISK_LIMIT" in result.reason_codes
    assert result.normalized_volume == D("0")
    checked = apply_fixed_volume(result, fixed_volume=D("2"), contract=_make_contract(),
        conservative_fee_per_lot=D("0"), calc_profit=profit, calc_margin=margin)
    assert not checked.approved
    assert checked.normalized_volume == D("0")


@pytest.mark.parametrize("tiered", [False, True])
def test_fixed_lot_within_hard_cap_keeps_exact_requested_lot(tiered):
    from forex_ai.risk.broker_engine import apply_fixed_volume
    candidate = CandidateInput(
        candidate_id="fixed-policy-ok", symbol="EURUSD", side="BUY",
        reference_entry=D("1.10010"), stop_loss=D("1.09910"),
        take_profit=D("1.10210"), expires_at_utc=NOW + timedelta(minutes=10),
        proposed_volume=D("0.10"), sizing_mode="fixed_lot",
    )
    profit = lambda side, symbol, volume, entry, exit: -volume * D("100000") * abs(entry - exit)
    margin = lambda *args: D("10")
    engine = _make_engine(per_trade_pct="0.5")
    engine = type(engine)(engine.profile.model_copy(update={"enable_tiered_compound": tiered}))
    result = engine.evaluate(
        candidate, account=_make_account(), contract=_make_contract(), tick=_make_tick(),
        safety=_make_safety(), context=RiskContext(
            daily_reference_equity=D("10000"), weekly_reference_equity=D("10000")),
        calc_profit=profit, calc_margin=margin, now_utc=NOW,
    )
    assert result.approved, result.reason_codes
    assert result.normalized_volume == D("0.10")
    checked = apply_fixed_volume(result, fixed_volume=D("0.10"), contract=_make_contract(),
        conservative_fee_per_lot=D("0"), calc_profit=profit, calc_margin=margin)
    assert checked.approved, checked.reason_codes
    assert checked.normalized_volume == D("0.10")
