"""Tests for Wave A2: Proposed Sizing separation from Admission & FOREX_AI_FIXED_LOT isolation."""
from datetime import datetime, timezone, timedelta
from decimal import Decimal
import pytest

from forex_ai.risk.broker_engine import (
    BrokerAwareRiskEngine,
    CandidateInput,
    SafetySnapshot,
    TickSnapshot,
    RiskContext,
    AccountSnapshot,
    SymbolContract,
)
from forex_ai.risk.profile import RiskProfile

D = Decimal
NOW = datetime(2026, 11, 14, 14, 0, tzinfo=timezone.utc)


def _make_contract() -> SymbolContract:
    return SymbolContract(
        symbol="EURUSD",
        digits=5,
        point=0.00001, trade_tick_size=0.00001,
        trade_contract_size=100000,
        volume_min=0.01,
        volume_max=100.0,
        volume_step=0.01,
        trade_stops_level=0,
        trade_freeze_level=0,
    )


def _make_account() -> AccountSnapshot:
    return AccountSnapshot(
        login=1,
        server="demo",
        equity=10000.0,
        balance=10000.0,
        margin=0.0,
        margin_free=8000.0,
        leverage=100,
        currency="USD",
        captured_at_utc=NOW,
    )


def _make_tick() -> TickSnapshot:
    return TickSnapshot(
        symbol="EURUSD",
        bid=1.10000,
        ask=1.10010,
        time_msc=int(NOW.timestamp() * 1000),
        captured_at_utc=NOW,
    )


def _make_safety() -> SafetySnapshot:
    return SafetySnapshot(
        account_fingerprint="a" * 64,
        contracts_fingerprint="b" * 64,
        reconciled=True,
        blocking_reasons=(),
        captured_at_utc=NOW,
    )


def _make_engine(per_trade_pct="1.0"):
    profile = RiskProfile(
        max_risk_per_trade_pct=D(per_trade_pct),
        max_total_open_risk_pct=D("5.0"),
        daily_loss_limit_pct=D("3.0"),
        weekly_loss_limit_pct=D("5.0"),
        max_active_orders=5,
        min_risk_reward=D("1.0"),
    )
    return BrokerAwareRiskEngine(profile)


def test_proposed_volume_evaluated_directly_when_within_budget():
    engine = _make_engine(per_trade_pct="1.0")  # 1% of 10000 = $100 budget
    contract = _make_contract()
    account = _make_account()
    tick = _make_tick()
    safety = _make_safety()
    context = RiskContext(
        daily_reference_equity=D("10000"),
        weekly_reference_equity=D("10000"),
    )

    # Strategy proposes 0.50 lots with 10 pip SL (distance = 0.0010)
    # 0.50 lots * 100,000 * 0.0010 = $50 loss (well within $100 budget)
    cand_input = CandidateInput(
        candidate_id="c1",
        symbol="EURUSD",
        side="BUY",
        reference_entry=D("1.10010"),
        stop_loss=D("1.09910"),
        take_profit=D("1.10210"),
        expires_at_utc=NOW + timedelta(minutes=10),
        proposed_volume=D("0.50"),
        sizing_mode="fixed_lot",
    )

    def calc_profit(side, symbol, vol, entry, exit_p):
        return -vol * D("100000") * abs(entry - exit_p)

    def calc_margin(side, symbol, vol, price):
        return vol * D("1000")

    res = engine.evaluate(
        cand_input,
        account=account,
        contract=contract,
        tick=tick,
        safety=safety,
        context=context,
        calc_profit=calc_profit,
        calc_margin=calc_margin,
        now_utc=NOW,
    )
    assert res.approved is True
    # Crucial assertion: Volume is preserved exactly as proposed (0.05),
    # not re-sized or capped to a different engine lot size!
    assert res.normalized_volume == D("0.50")
    assert res.projected_loss_account_currency == D("50")


def test_strategy_fixed_volume_not_vetoed_by_generic_account_budget():
    engine = _make_engine(per_trade_pct="1.0")  # 1% of 10000 = $100 budget
    contract = _make_contract()
    account = _make_account()
    tick = _make_tick()
    safety = _make_safety()
    context = RiskContext(
        daily_reference_equity=D("10000"),
        weekly_reference_equity=D("10000"),
    )

    # Strategy proposes 2.0 lots with 10 pip SL -> $200 loss (exceeds $100 budget)
    cand_input = CandidateInput(
        candidate_id="c2",
        symbol="EURUSD",
        side="BUY",
        reference_entry=D("1.10010"),
        stop_loss=D("1.09910"),
        take_profit=D("1.10210"),
        expires_at_utc=NOW + timedelta(minutes=10),
        proposed_volume=D("2.0"),
        sizing_mode="fixed_lot",
    )

    def calc_profit(side, symbol, vol, entry, exit_p):
        return -vol * D("100000") * abs(entry - exit_p)

    def calc_margin(side, symbol, vol, price):
        return vol * D("1000")

    res = engine.evaluate(
        cand_input,
        account=account,
        contract=contract,
        tick=tick,
        safety=safety,
        context=context,
        calc_profit=calc_profit,
        calc_margin=calc_margin,
        now_utc=NOW,
    )
    # Under SSOT-01/02 (26/11 Owner decision), fixed_lot exceeding hard cap denies
    assert res.approved is False
    assert "PER_TRADE_RISK_LIMIT" in res.reason_codes
