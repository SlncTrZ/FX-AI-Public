"""Regression tests verifying ShadowSimulator ignores account WEEKLY_LOSS_LIMIT."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal as D

from forex_ai.integration.engine import DecisionOrchestrator, StrategyBinding
from forex_ai.journal.db import initialize, session
from forex_ai.mt5.contracts import AccountSnapshot, SafetySnapshot, SymbolContract, TickSnapshot
from forex_ai.risk.broker_engine import RiskContext
from forex_ai.risk.profile import RiskProfile
from forex_ai.strategy.config import RunMode
from forex_ai.strategy.contracts import (
    Candle,
    DecisionEvidence,
    MarketSnapshot,
    StrategyResult,
    TimeframeSnapshot,
    build_candidate,
)
from tests.execution_fixture import certified_test_config

UTC = timezone.utc


def _setup_scan_inputs(db, *, now: datetime, sid: str = "shadow_wll_fixture"):
    cfg = certified_test_config(
        db,
        sid=sid,
        version="1.0.0",
        symbol="EURUSD",
        decision_timeframe="M5",
        parameters={"decision_timeframe": "M5", "sizing_mode": "risk_budget", "proposed_risk_pct": "1"},
        now=now,
    )
    bar = Candle(now - timedelta(minutes=5), 1.099, 1.101, 1.098, 1.100, 100.0)
    market = MarketSnapshot(
        "EURUSD",
        now,
        int(now.timestamp() * 1000),
        1.0999,
        1.1000,
        {"M5": TimeframeSnapshot("M5", (bar,))},
        metadata={"canonical_symbol": "EURUSD", "broker_symbol": "EURUSD"},
    )

    def eval_fn(snap, c, at):
        ev = DecisionEvidence(("SHADOW_WLL_TEST",), {"score": 1.0})
        cand = build_candidate(
            snapshot=snap,
            config=c,
            side="BUY",
            entry=1.1000,
            stop_loss=1.0900,
            take_profit=1.1200,
            generated_at_utc=at,
            expires_at_utc=at + timedelta(minutes=30),
            evidence=ev,
            decision_timeframe="M5",
        )
        return StrategyResult.from_candidate(cand, ev)

    profile = RiskProfile(
        max_risk_per_trade_pct=D("1"),
        max_total_open_risk_pct=D("3"),
        daily_loss_limit_pct=D("3"),
        weekly_loss_limit_pct=D("5"),
        weekly_loss_limit_amount=D("500"),
        max_active_orders=3,
        min_margin_reserve_pct=D("0"),
    )
    acct = AccountSnapshot(
        login=1,
        server="demo",
        currency="USD",
        balance=10000.0,
        equity=10000.0,
        margin=0.0,
        margin_free=10000.0,
        leverage=100,
        captured_at_utc=now,
    )
    contract = SymbolContract(
        symbol="EURUSD",
        digits=5,
        point=0.00001,
        trade_tick_size=0.00001,
        trade_contract_size=100000,
        volume_min=0.01,
        volume_max=100,
        volume_step=0.01,
        trade_stops_level=10,
    )
    tick = TickSnapshot(
        symbol="EURUSD",
        bid=1.0999,
        ask=1.1000,
        time_msc=int(now.timestamp() * 1000),
        captured_at_utc=now,
    )
    safety = SafetySnapshot(
        account_fingerprint=acct.identity_fingerprint,
        contracts_fingerprint="b" * 64,
        reconciled=True,
        captured_at_utc=now,
    )
    return cfg, market, eval_fn, profile, acct, contract, tick, safety


def test_shadow_simulator_ignores_account_weekly_loss_limit_while_trade_stays_blocked(tmp_path):
    now = datetime(2026, 12, 5, 12, 0, tzinfo=UTC)

    # 1. TRADE binding: live order blocked by WEEKLY_LOSS_LIMIT, shadow trade still opens.
    db_trade = tmp_path / "trade_wll.db"
    initialize(db_trade)
    cfg_t, market_t, eval_t, profile_t, acct_t, contract_t, tick_t, safety_t = _setup_scan_inputs(
        db_trade, now=now, sid="trade_wll_fixture"
    )
    orch_trade = DecisionOrchestrator(
        db_path=db_trade,
        risk_profile=profile_t,
        strategies=(StrategyBinding(eval_t, cfg_t, RunMode.TRADE),),
    )
    decisions_trade = orch_trade.scan(
        market_t,
        account=acct_t,
        contract=contract_t,
        tick=tick_t,
        safety=safety_t,
        risk_context=RiskContext(
            daily_reference_equity=D("10000"),
            weekly_reference_equity=D("10000"),
            weekly_realized_loss_amount=D("600"),
        ),
        calc_profit=lambda s, sym, v, e, sl: (sl - e) * D("100000") * v,
        calc_margin=lambda s, sym, v, e: e * D("100000") * v / D("100"),
        now_utc=now,
    )
    assert decisions_trade[0].executable is False
    assert "WEEKLY_LOSS_LIMIT" in decisions_trade[0].risk_result.reason_codes
    with session(db_trade) as con:
        rows_trade = con.execute("SELECT status, volume FROM shadow_simulated_trades_v1").fetchall()
    assert len(rows_trade) == 1
    assert rows_trade[0]["status"] == "OPEN"
    assert rows_trade[0]["volume"] > 0

    # 2. SHADOW binding: shadow trade opens despite account WEEKLY_LOSS_LIMIT.
    db_shadow = tmp_path / "shadow_wll.db"
    initialize(db_shadow)
    cfg_s, market_s, eval_s, profile_s, acct_s, contract_s, tick_s, safety_s = _setup_scan_inputs(
        db_shadow, now=now, sid="shadow_wll_fixture"
    )
    orch_shadow = DecisionOrchestrator(
        db_path=db_shadow,
        risk_profile=profile_s,
        strategies=(StrategyBinding(eval_s, cfg_s, RunMode.SHADOW),),
    )
    decisions_shadow = orch_shadow.scan(
        market_s,
        account=acct_s,
        contract=contract_s,
        tick=tick_s,
        safety=safety_s,
        risk_context=RiskContext(
            daily_reference_equity=D("10000"),
            weekly_reference_equity=D("10000"),
            weekly_realized_loss_amount=D("600"),
        ),
        calc_profit=lambda s, sym, v, e, sl: (sl - e) * D("100000") * v,
        calc_margin=lambda s, sym, v, e: e * D("100000") * v / D("100"),
        now_utc=now,
    )
    assert decisions_shadow[0].executable is False
    with session(db_shadow) as con:
        rows_shadow = con.execute("SELECT status, volume FROM shadow_simulated_trades_v1").fetchall()
    assert len(rows_shadow) == 1
    assert rows_shadow[0]["status"] == "OPEN"
    assert rows_shadow[0]["volume"] > 0


def test_shadow_simulator_still_enforces_daily_loss_limit(tmp_path):
    now = datetime(2026, 12, 5, 12, 0, tzinfo=UTC)
    db = tmp_path / "daily_limit.db"
    initialize(db)
    cfg, market, eval_fn, profile, acct, contract, tick, safety = _setup_scan_inputs(
        db, now=now, sid="shadow_dll_fixture"
    )
    orch = DecisionOrchestrator(
        db_path=db,
        risk_profile=profile,
        strategies=(StrategyBinding(eval_fn, cfg, RunMode.SHADOW),),
    )
    orch.scan(
        market,
        account=acct,
        contract=contract,
        tick=tick,
        safety=safety,
        risk_context=RiskContext(
            daily_reference_equity=D("10000"),
            weekly_reference_equity=D("10000"),
            daily_realized_loss_amount=D("400"),
        ),
        calc_profit=lambda s, sym, v, e, sl: (sl - e) * D("100000") * v,
        calc_margin=lambda s, sym, v, e: e * D("100000") * v / D("100"),
        now_utc=now,
    )
    with session(db) as con:
        count = con.execute("SELECT COUNT(*) FROM shadow_simulated_trades_v1").fetchone()[0]
    assert count == 0
