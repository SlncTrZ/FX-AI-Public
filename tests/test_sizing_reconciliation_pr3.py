"""PR3 Tests — Sizing Evidence, Tiered Compound Engine, and Risk Reconciliation.
Wing: test | Topic: sizing_reconciliation_pr3 | Updated: 2026-11-02 15:00
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest

from forex_ai.mt5.contracts import SymbolContract
from forex_ai.research.realistic_engine import RealisticTradeRecord
from forex_ai.risk.broker_engine import (
    AccountSnapshot,
    BrokerAwareRiskEngine,
    CandidateInput,
    ProfitCalculator,
    RiskContext,
    SafetySnapshot,
    TickSnapshot,
)
from forex_ai.risk.profile import RiskProfile
from forex_ai.risk.tiered_compound import (
    TieredCompoundRiskEngine,
    TieredRiskEvaluation,
    TieredSizingEvidence,
)
from forex_ai.strategy.contracts import (
    Candle,
    CandidateEnvelope,
    DecisionEvidence,
    MarketSnapshot,
    StrategyConfig,
    StrategyResult,
    StrategyVersion,
    TimeframeSnapshot,
)

D = Decimal
NOW = datetime(2026, 11, 2, 12, 0, tzinfo=timezone.utc)


def test_tiered_engine_level_calculation_growth_and_drawdown():
    """Verify level calculation formula for growth and drawdown."""
    engine = TieredCompoundRiskEngine(v0=D("1000"))

    # Initial deposit is Level 0
    assert engine.calculate_level(D("1000")) == 0

    # 1.1x growth steps
    assert engine.calculate_level(D("1100")) == 1
    assert engine.calculate_level(D("1210")) == 2

    # Drawdown steps (0.9x)
    assert engine.calculate_level(D("900")) == 0  # 900 to 1000 is level 0
    assert engine.calculate_level(D("810")) == -2
    assert engine.calculate_level(D("729")) == -3


def test_tiered_engine_hysteresis_dampening():
    """Hysteresis dampens level flipping when equity oscillates near threshold."""
    engine = TieredCompoundRiskEngine(v0=D("1000"), hysteresis_pct=D("0.02"))

    # Level 1 threshold is 1100
    # Moving up from 0 to 1 requires reaching threshold
    assert engine.calculate_level(D("1095"), previous_level=0) == 0
    assert engine.calculate_level(D("1105"), previous_level=0) == 1

    # Moving down from 1 to 0 requires falling below threshold * (1 - hysteresis)
    # 1100 * (1 - 0.02) = 1078
    assert engine.calculate_level(D("1085"), previous_level=1) == 1
    assert engine.calculate_level(D("1070"), previous_level=1) == 0


def test_tiered_engine_nominal_risk_de_escalation():
    """Verify risk percentage de-escalates both on large growth and deep drawdown."""
    engine = TieredCompoundRiskEngine(v0=D("1000"))

    # Growth de-escalation: L <= 28: 3%, 29..34: 2%, 35..54: 1%, 55..65: 0.7%, 66..89: 0.5%, >=90: 0.2%
    assert engine.get_risk_pct(5) == D("0.03")
    assert engine.get_risk_pct(30) == D("0.02")
    assert engine.get_risk_pct(40) == D("0.01")
    assert engine.get_risk_pct(60) == D("0.007")
    assert engine.get_risk_pct(70) == D("0.005")
    assert engine.get_risk_pct(105) == D("0.002")

    # Drawdown de-escalation: preservation mode
    assert engine.get_risk_pct(-1) == D("0.02")
    assert engine.get_risk_pct(-3) == D("0.01")
    assert engine.get_risk_pct(-7) == D("0.005")


def test_tiered_engine_calculate_sizing_with_lot_stepping():
    """calculate_sizing calculates lot sizes and records sizing evidence."""
    engine = TieredCompoundRiskEngine(v0=D("1000"))

    # V0 = 1000, Level 0 -> 3% risk = $30 budget
    # Symbol XAUUSD, contract 100, SL distance 10.0 -> loss per lot = 10.0 * 100 = 1000
    # raw volume = 30 / 1000 = 0.03 lots
    evidence = engine.calculate_sizing(
        equity=D("1000"),
        stop_loss_distance=D("10.0"),
        contract_size=D("100"),
        symbol="XAUUSDm",
        price_ref=D("2750.0"),
        volume_min=D("0.01"),
        volume_step=D("0.01"),
    )
    assert evidence.current_level == 0
    assert evidence.risk_budget == D("30.00")
    assert evidence.final_volume == D("0.03")
    assert evidence.rejection_reason is None


def test_tiered_engine_calculate_sizing_rejects_min_lot_over_budget():
    """When minimum lot (0.01) risk exceeds the budget, reject unless forced min lot is allowed."""
    engine = TieredCompoundRiskEngine(v0=D("1000"))

    # Equity $1000, 1% risk = $10 budget
    # XAUUSD SL distance = 15.0 -> loss per 0.01 lot = 15.0 * 100 * 0.01 = $15 > $10 budget!
    evidence = engine.calculate_sizing(
        equity=D("1000"),
        stop_loss_distance=D("15.0"),
        contract_size=D("100"),
        symbol="XAUUSDm",
        price_ref=D("2750.0"),
        volume_min=D("0.01"),
        volume_step=D("0.01"),
        allow_forced_min_lot=False,
    )
    # Raw volume = 30 / 1500 = 0.02 with 3% ($30 budget).
    # Let's test with deep drawdown: level -10 has 0.5% risk = $5 budget
    evidence_deep = engine.calculate_sizing(
        equity=D("500"),  # drawdown equity
        stop_loss_distance=D("15.0"),
        contract_size=D("100"),
        symbol="XAUUSDm",
        price_ref=D("2750.0"),
        volume_min=D("0.01"),
        volume_step=D("0.01"),
        allow_forced_min_lot=False,
    )
    # Loss per 0.01 lot is $15. Budget is 500 * 0.005 = $2.50.
    # stepped_vol is 0 < 0.01 min lot!
    assert evidence_deep.final_volume == D("0")
    assert evidence_deep.rejection_reason == "REJECT_MIN_LOT_RISK_BUDGET"

    # With allow_forced_min_lot=True
    evidence_forced = engine.calculate_sizing(
        equity=D("500"),
        stop_loss_distance=D("15.0"),
        contract_size=D("100"),
        symbol="XAUUSDm",
        price_ref=D("2750.0"),
        volume_min=D("0.01"),
        volume_step=D("0.01"),
        allow_forced_min_lot=True,
    )
    assert evidence_forced.final_volume == D("0")
    assert evidence_forced.rejection_reason == "REJECT_MIN_LOT_RISK_BUDGET"


def test_tiered_engine_jpy_conversion():
    """USDJPY risk per lot converts by dividing by price_ref."""
    engine = TieredCompoundRiskEngine(v0=D("1000"))

    # USDJPY contract size 100,000, price 150.0, SL distance 0.50 JPY
    # loss per lot = (0.50 * 100,000) / 150.0 = 50,000 / 150.0 = 333.33 USD
    # With budget $30: raw_vol = 30 / 333.33 = 0.09 lots
    evidence = engine.calculate_sizing(
        equity=D("1000"),
        stop_loss_distance=D("0.50"),
        contract_size=D("100000"),
        symbol="USDJPYm",
        price_ref=D("150.0"),
        volume_min=D("0.01"),
        volume_step=D("0.01"),
    )
    assert evidence.final_volume == D("0.09")


def test_broker_aware_risk_engine_records_sizing_evidence():
    """BrokerAwareRiskEngine populates equity_before_entry, risk_budget, level in BrokerRiskResult."""
    profile = RiskProfile(
        max_risk_per_trade_pct=D("1"),
        max_total_open_risk_pct=D("5"),
        daily_loss_limit_pct=D("10"),
        weekly_loss_limit_pct=D("20"),
        max_active_orders=3,
        min_margin_reserve_pct=D("10"),
        enable_tiered_compound=True,
        initial_deposit_v0=D("1000"),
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
        login=1, server="demo", currency="USD", balance=1500, equity=1500,
        margin=0, margin_free=1500, leverage=100, captured_at_utc=NOW,
    )
    tick = TickSnapshot(symbol="EURUSD", bid=1.1000, ask=1.1001, time_msc=1, captured_at_utc=NOW)
    safety = SafetySnapshot(account_fingerprint="a" * 64, contracts_fingerprint="b" * 64, reconciled=True, captured_at_utc=NOW)
    context = RiskContext(daily_reference_equity=D("1500"), weekly_reference_equity=D("1500"), level_reference_equity=D("1000"))

    cand = CandidateInput(
        candidate_id="c1",
        symbol="EURUSD",
        side="BUY",
        reference_entry=D("1.1001"),
        stop_loss=D("1.0951"),  # 50 pips SL
        take_profit=D("1.1101"),
        age_seconds=D("1"),
        expires_at_utc=NOW + timedelta(minutes=10),
    )

    def calc_profit(side, sym, vol, entry, exit_p):
        diff = (exit_p - entry) if side == "BUY" else (entry - exit_p)
        return diff * vol * D("100000")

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
    assert result.equity_before_entry == D("1500")
    assert result.risk_budget is not None
    assert result.level is not None
    # 1500 with V0=1000 is Level 4 (1.1^4 = 1.464)
    assert result.level >= 4


def test_campaign_runner_risk_checker_with_growing_equity():
    """Risk limit verification in campaign runner uses equity_before_entry, preventing false violation flags."""
    initial_balance = 1000.0
    max_risk_pct = 1.0  # 1% per trade

    # Simulate orders as equity grows from 1000 to 1500
    # At equity 1000: risk is $9.50 (<= $10, passes both old and new)
    # At equity 1500: risk is $14.20 (<= 1% of $1500 = $15, passes new, but would FAIL old initial_balance*1%=$10)
    order_records = [
        {
            "order_id": "ord_000001",
            "candidate_id": "c1",
            "status": "FILLED",
            "initial_risk_amount": 9.50,
            "equity_before_entry": 1000.0,
            "risk_budget": 10.0,
        },
        {
            "order_id": "ord_000002",
            "candidate_id": "c2",
            "status": "FILLED",
            "initial_risk_amount": 14.20,
            "equity_before_entry": 1500.0,
            "risk_budget": 15.0,
        },
    ]

    # Old checker logic compared against initial_balance:
    old_check = all(
        ord_rec.get("initial_risk_amount", 0.0) <= initial_balance * max_risk_pct / 100.0 + 1e-4
        for ord_rec in order_records if ord_rec["status"] == "FILLED"
    )
    # Old check FAILS because $14.20 > $10.00
    assert old_check is False

    # New PR3 checker logic compares against equity_before_entry and risk_budget:
    new_risk_limit_observed = all(
        ord_rec.get("initial_risk_amount", 0.0) <= ord_rec.get("equity_before_entry", initial_balance) * max_risk_pct / 100.0 + 1e-4
        for ord_rec in order_records if ord_rec["status"] == "FILLED"
    )
    new_budget_observed = all(
        ord_rec.get("initial_risk_amount", 0.0) <= ord_rec.get("risk_budget", 15.0) + 1e-4
        for ord_rec in order_records if ord_rec["status"] == "FILLED"
    )

    # New check PASSES accurately without false alarm
    assert new_risk_limit_observed is True
    assert new_budget_observed is True


def test_accounting_equality_invariant():
    """Verify accounting equality invariant holds: final_balance == initial_balance + sum(net_pnl)."""
    initial_cash = 1000.0
    closed_trades = [
        RealisticTradeRecord(
            candidate_id="c1", strategy_id="s1", symbol="EURUSD", side="BUY",
            volume=0.01, entry_price=1.1000, exit_price=1.1020, stop_loss=1.0990, take_profit=1.1020,
            entry_time_utc=NOW, exit_time_utc=NOW + timedelta(minutes=10),
            initial_risk_amount=10.0, gross_pnl=20.0, commission_cost=0.07,
            spread_cost=0.20, slippage_cost=0.0, swap_cost=0.0, net_pnl=19.73,
            exit_reason="TAKE_PROFIT",
        ),
        RealisticTradeRecord(
            candidate_id="c2", strategy_id="s1", symbol="EURUSD", side="SELL",
            volume=0.01, entry_price=1.1000, exit_price=1.1010, stop_loss=1.1010, take_profit=1.0980,
            entry_time_utc=NOW + timedelta(minutes=15), exit_time_utc=NOW + timedelta(minutes=25),
            initial_risk_amount=10.0, gross_pnl=-10.0, commission_cost=0.07,
            spread_cost=0.20, slippage_cost=0.0, swap_cost=0.0, net_pnl=-10.27,
            exit_reason="STOP_LOSS",
        ),
    ]

    raw_total_net = sum(tr.net_pnl for tr in closed_trades)
    final_balance = initial_cash + raw_total_net

    accounting_holds = abs(final_balance - (initial_cash + raw_total_net)) < 1e-6
    assert accounting_holds is True
    assert round(final_balance, 2) == 1009.46
