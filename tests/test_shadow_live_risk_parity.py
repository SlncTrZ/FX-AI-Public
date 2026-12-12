"""Parity tests: Shadow (MissedSetupTracker + BrokerMissedValuation) vs Live (BrokerAwareRiskEngine).

Updated: 2026-12-10 13:38
Verifies that operating_profiles overrides (e.g. 0.3% risk overriding a 1% strategy preset),
max_risk_per_trade_pct hard caps, level_policy (off/factor/absolute), and capital_basis
produce identical effective risk and volume on both Live and Shadow paths.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace

import pytest

from forex_ai.integration.engine import DecisionOrchestrator, StrategyBinding
from forex_ai.journal.db import initialize
from forex_ai.journal.missed_tracker import load_missed_setup
from forex_ai.journal.repository import insert_account
from forex_ai.mt5.contracts import canonical_fingerprint
from forex_ai.risk.broker_engine import RiskContext
from forex_ai.risk.missed_sizing import MissedSizingInput, calculate_missed_sizing
from forex_ai.risk.profile import RiskProfile
from forex_ai.risk.tiered_compound import TieredCompoundRiskEngine
from forex_ai.runtime.missed_broker_sizing import BrokerMissedValuation
from forex_ai.strategy.config import RunMode
from forex_ai.strategy.contracts import (
    Candle,
    MarketSnapshot,
    StrategyConfig,
    StrategyVersion,
    TimeframeSnapshot,
)

from test_integration_phase import (
    D,
    NOW,
    _PINNED_FP,
    _account,
    _calc_margin,
    _calc_profit,
    _contract,
    _fixture_strategy,
    _profile,
    _safety,
    _tick,
)

UTC = timezone.utc


def _market(symbol: str = "EURUSD") -> MarketSnapshot:
    return MarketSnapshot(
        symbol,
        NOW,
        int(NOW.timestamp() * 1000),
        1.0999,
        1.1,
        {"M5": TimeframeSnapshot("M5", (Candle(NOW - timedelta(minutes=5), 1.099, 1.101, 1.098, 1.1, 100),))},
    )


def test_owner_budget_parity_between_live_and_shadow(tmp_path):
    """Both paths use the account budget despite a legacy 0.3% instance input."""
    from tests.execution_fixture import certified_test_config

    db = tmp_path / "journal.db"
    initialize(db)
    cfg = certified_test_config(
        db,
        sid="fixture",
        version="1",
        symbol="EURUSD",
        decision_timeframe="M5",
        parameters={"sizing_mode": "risk_budget", "proposed_risk_pct": "1", "decision_timeframe": "M5"},
        now=NOW,
    )
    operating_profile = {
        "taxonomy": "personal",
        "sizing_mode": "risk_budget",
        "risk_per_trade_pct": "0.3",
        "level_policy": "off",
        "revision": 1,
    }
    binding = StrategyBinding(
        _fixture_strategy,
        cfg,
        run_mode=RunMode.TRADE,
        operating_profile=operating_profile,
    )
    orchestrator = DecisionOrchestrator(
        db_path=db,
        risk_profile=_profile(),
        strategies=(binding,),
    )
    decision = orchestrator.scan(
        _market(),
        account=_account(),
        contract=_contract(),
        tick=_tick(),
        safety=_safety(),
        risk_context=RiskContext(
            daily_reference_equity=D("10000"),
            weekly_reference_equity=D("10000"),
            level_reference_equity=D("10000"),
        ),
        calc_profit=_calc_profit,
        calc_margin=_calc_margin,
        now_utc=NOW,
    )[0]

    assert decision.risk_result is not None
    assert decision.risk_result.approved
    assert decision.risk_result.effective_risk_pct == D("1")
    assert decision.risk_result.risk_budget == D("95")

    candidate = decision.strategy_result.candidate
    assert candidate is not None
    missed = load_missed_setup(db, candidate.candidate_id, orchestrator.missed_tracker.policy_hash)
    assert missed is not None
    assert missed.payload["proposed_risk_pct"] == "1"
    assert missed.payload["owner_sizing_budget"] is True
    assert missed.payload["sizing_mode"] == "risk_budget"
    assert missed.payload["level_policy"] == "off"
    assert missed.payload["max_risk_per_trade_pct"] == "1"
    assert missed.payload["operating_profile_fingerprint"] is not None
    assert missed.payload["effective_policy_fingerprint"] is not None

    sizing = missed.payload["sizing"]
    assert sizing["feasible"] is True
    assert D(sizing["effective_risk_pct"]) == decision.risk_result.effective_risk_pct == D("1")
    assert D(sizing["risk_budget"]) == D("95")
    assert D(sizing["final_volume"]) == decision.risk_result.normalized_volume


def test_missed_broker_valuation_fill_respects_operating_profile_and_risk_cap(tmp_path, monkeypatch):
    """BrokerMissedValuation.fill() must apply payload's resolved policy and profile.max_risk_per_trade_pct."""
    db = tmp_path / "journal.db"
    initialize(db)
    now = datetime.now(UTC)
    acct = {
        "login": 12345,
        "server": "Demo-Srv",
        "currency": "USD",
        "balance": 10000.0,
        "equity": 10000.0,
        "margin": 0.0,
        "margin_free": 10000.0,
        "margin_level": 0.0,
    }
    insert_account(db, acct, captured_at=now)
    fp = canonical_fingerprint({"login": 12345, "server": "Demo-Srv", "currency": "USD"})

    class _FakeClient:
        def account_info(self):
            return dict(acct)

        def symbol_info(self, _symbol):
            return {
                "trade_contract_size": 100000.0,
                "volume_min": 0.01,
                "volume_max": 50.0,
                "volume_step": 0.01,
                "point": 0.0001,
                "digits": 5,
            }

        def constants(self):
            return {"ORDER_TYPE_BUY": 0, "ORDER_TYPE_SELL": 1}

        def order_calc_profit(self, order_type, _symbol, volume, entry, exit_price):
            diff = (exit_price - entry) if order_type == 0 else (entry - exit_price)
            return round(diff * 100000.0 * volume, 2)

    risk_prof = RiskProfile(
        max_risk_per_trade_pct=D("1"),
        max_total_open_risk_pct=D("10"),
        daily_loss_limit_pct=D("5"),
        weekly_loss_limit_pct=D("10"),
        max_active_orders=5,
        min_margin_reserve_pct=D("0"),
        conservative_fee_per_lot=D("0"),
    )
    monkeypatch.setattr("forex_ai.runtime.missed_broker_sizing.load_risk_profile", lambda symbol=None: risk_prof)
    monkeypatch.setattr("forex_ai.runtime.missed_broker_sizing.recorded_baseline", lambda *a, **kw: D("10000"))

    valuation = BrokerMissedValuation(_FakeClient(), db)

    # Case A: operating_profile override to 0.3%
    setup_03 = SimpleNamespace(
        symbol="EURUSD",
        side="BUY",
        stop_loss=1.0900,
        payload={
            "account_identity_fingerprint": fp,
            "account_currency": "USD",
            "sizing_mode": "risk_budget",
            "proposed_risk_pct": "0.3",
            "level_policy": "off",
            "max_risk_per_trade_pct": "1",
            "allow_forced_min_lot": True,
        },
    )
    ev_03 = valuation.fill(setup_03, entry=1.1000, event_time=now)
    assert ev_03["feasible"] is True
    assert D(ev_03["effective_risk_pct"]) == D("0.3")
    # Risk budget = 10000 * 0.3% = $30; loss per lot = 0.01 * 100000 = $1000 => 0.03 lot
    assert D(ev_03["final_volume"]) == D("0.03")

    # Case B: legacy/uncapped payload proposing 2.0% must still be capped by profile.max_risk_per_trade_pct (1%)
    setup_20 = SimpleNamespace(
        symbol="EURUSD",
        side="BUY",
        stop_loss=1.0900,
        payload={
            "account_identity_fingerprint": fp,
            "account_currency": "USD",
            "sizing_mode": "risk_budget",
            "proposed_risk_pct": "2.0",
        },
    )
    ev_20 = valuation.fill(setup_20, entry=1.1000, event_time=now)
    assert ev_20["feasible"] is True
    assert D(ev_20["effective_risk_pct"]) == D("1")
    assert D(ev_20["final_volume"]) == D("0.10")

    # Case C: capital_basis = allocated uses allocated_capital_amount
    setup_alloc = SimpleNamespace(
        symbol="EURUSD",
        side="BUY",
        stop_loss=1.0900,
        payload={
            "account_identity_fingerprint": fp,
            "account_currency": "USD",
            "sizing_mode": "risk_budget",
            "proposed_risk_pct": "1.0",
            "capital_basis": "allocated",
            "allocated_capital_amount": "3000",
        },
    )
    ev_alloc = valuation.fill(setup_alloc, entry=1.1000, event_time=now)
    assert ev_alloc["feasible"] is True
    assert D(ev_alloc["equity"]) == D("3000")
    # 3000 * 1% = $30 => 0.03 lot
    assert D(ev_alloc["final_volume"]) == D("0.03")


def test_calculate_missed_sizing_level_policy_parity():
    """level_policy='factor' and 'absolute' in calculate_missed_sizing match TieredCompoundRiskEngine."""
    v0 = D("10000")
    # Drawdown equity to trigger a lower level (e.g., L=-4 -> 1% vs L=0 -> 3%, factor = 1/3)
    eq = D("6500")
    engine = TieredCompoundRiskEngine(v0)
    eval_res = engine.evaluate_budget(eq)
    base_fraction = engine.get_risk_pct(0)
    assert eval_res.risk_pct < base_fraction

    common = dict(
        symbol="EURUSD",
        side="BUY",
        entry_price=D("1.1000"),
        stop_loss=D("1.0900"),
        equity=eq,
        initial_deposit=v0,
        contract_size=D("100000"),
        sizing_mode="risk_budget",
        proposed_risk_pct=D("0.3"),
        max_risk_per_trade_pct=D("5"),
        allow_forced_min_lot=True,
    )

    res_off = calculate_missed_sizing(MissedSizingInput(**common, level_policy="off"))
    assert res_off.effective_risk_pct == D("0.3")

    res_factor = calculate_missed_sizing(MissedSizingInput(**common, level_policy="factor"))
    expected_factor = D("0.3") * eval_res.risk_pct / base_fraction
    assert res_factor.risk_budget == eq * (expected_factor / D("100"))

    res_abs = calculate_missed_sizing(MissedSizingInput(**common, level_policy="absolute"))
    assert res_abs.effective_risk_pct == eval_res.risk_pct * D("100")

    res_bad = calculate_missed_sizing(MissedSizingInput(**common, level_policy="invalid_mode"))
    assert res_bad.feasible is False
    assert res_bad.reason == "INVALID_LEVEL_POLICY"


def test_capital_policy_error_rejects_shadow_sizing_without_preset_fallback(tmp_path):
    """When operating_profile fails validation, Shadow must reject sizing just like Live."""
    from tests.execution_fixture import certified_test_config

    db = tmp_path / "journal.db"
    initialize(db)
    cfg = certified_test_config(
        db,
        sid="fixture_bad_op",
        version="1",
        symbol="EURUSD",
        decision_timeframe="M5",
        parameters={"sizing_mode": "risk_budget", "proposed_risk_pct": "1", "decision_timeframe": "M5"},
        now=NOW,
    )
    # Invalid operating_profile: capital_basis='allocated' without allocated_capital_amount
    bad_operating_profile = {
        "taxonomy": "personal",
        "sizing_mode": "risk_budget",
        "risk_per_trade_pct": "0.3",
        "capital_basis": "allocated",
        "revision": 1,
    }
    binding = StrategyBinding(
        _fixture_strategy,
        cfg,
        run_mode=RunMode.TRADE,
        operating_profile=bad_operating_profile,
    )
    orchestrator = DecisionOrchestrator(db_path=db, risk_profile=_profile(), strategies=(binding,))
    decision = orchestrator.scan(
        _market(),
        account=_account(),
        contract=_contract(),
        tick=_tick(),
        safety=_safety(),
        risk_context=RiskContext(
            daily_reference_equity=D("10000"),
            weekly_reference_equity=D("10000"),
            level_reference_equity=D("10000"),
        ),
        calc_profit=_calc_profit,
        calc_margin=_calc_margin,
        now_utc=NOW,
    )[0]

    assert decision.risk_result is not None
    assert decision.risk_result.approved is False
    candidate = decision.strategy_result.candidate
    assert candidate is not None
    setup = load_missed_setup(db, candidate.candidate_id, orchestrator.missed_tracker.policy_hash)
    assert setup is not None
    assert setup.payload["sizing"]["feasible"] is False
    assert setup.payload["sizing"]["final_volume"] == "0"
    assert setup.payload["sizing_basis"] == "CAPITAL_POLICY_REJECTED"
    assert setup.payload.get("simulation_unavailable_reason") == setup.payload.get("capital_policy_error")


def test_historical_fill_valuation_uses_historical_balance_not_live_balance(tmp_path, monkeypatch):
    """Delayed tick replay (>5s) with capital_basis='balance' must use historical balance, not live balance."""
    db = tmp_path / "journal.db"
    initialize(db)
    hist_time = datetime.now(UTC) - timedelta(seconds=30)
    insert_account(
        db,
        {
            "login": 77,
            "server": "Demo-Server",
            "currency": "USD",
            "balance": 5000.0,
            "equity": 6000.0,
            "margin": 0.0,
            "margin_free": 5000.0,
            "margin_level": 0.0,
        },
        captured_at=hist_time - timedelta(seconds=5),
    )
    risk_prof = RiskProfile(
        max_risk_per_trade_pct=D("2"),
        max_total_open_risk_pct=D("10"),
        daily_loss_limit_pct=D("5"),
        weekly_loss_limit_pct=D("10"),
        max_active_orders=5,
        min_margin_reserve_pct=D("0"),
        conservative_fee_per_lot=D("0"),
    )
    monkeypatch.setattr("forex_ai.runtime.missed_broker_sizing.load_risk_profile", lambda symbol=None: risk_prof)
    monkeypatch.setattr("forex_ai.runtime.missed_broker_sizing.recorded_baseline", lambda *a, **kw: D("5000"))
    fp = canonical_fingerprint({"login": 77, "server": "Demo-Server", "currency": "USD"})

    class _FakeClient:
        def account_info(self):
            # Live balance jumped to $20,000 later; historical fill at hist_time must NOT use $20,000!
            return {"login": 77, "server": "Demo-Server", "currency": "USD", "equity": 20000.0, "balance": 20000.0}

        def symbol_info(self, symbol):
            return {
                "trade_contract_size": 100000.0,
                "volume_min": 0.01,
                "volume_max": 100.0,
                "volume_step": 0.01,
                "point": 0.00001,
                "digits": 5,
            }

        def constants(self):
            return {"ORDER_TYPE_BUY": 0, "ORDER_TYPE_SELL": 1}

        def order_calc_profit(self, kind, symbol, volume, entry, exit_price):
            diff = (exit_price - entry) if kind == 0 else (entry - exit_price)
            return round(diff * 100000.0 * volume, 2)

    setup = SimpleNamespace(
        symbol="EURUSD",
        side="BUY",
        stop_loss=1.0900,
        payload={
            "account_identity_fingerprint": fp,
            "account_currency": "USD",
            "sizing_mode": "risk_budget",
            "proposed_risk_pct": "1.0",
            "capital_basis": "balance",
        },
    )
    ev = BrokerMissedValuation(_FakeClient(), db).fill(setup, entry=1.1000, event_time=hist_time)
    assert ev["feasible"] is True
    assert D(ev["equity"]) == D("5000")
    assert D(ev["final_volume"]) == D("0.05")
