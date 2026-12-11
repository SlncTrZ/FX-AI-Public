"""Batch 4 tests: persistent lifetime HWM (WP3.2), strategy virtual capital &
attributable PnL (WP3.5), equity freshness (WP3.1), D06 de-risk policy, and
deterministic breach diagnostics (WP3.10).
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal as D

import pytest

from forex_ai.mt5.contracts import AccountSnapshot, BrokerState, SafetySnapshot, SymbolContract, TickSnapshot
from forex_ai.journal.db import initialize, session
from forex_ai.journal.repository import upsert_mt5_deals
from forex_ai.risk.account_hwm import compute_virtual_capital_state, record_and_get_persistent_hwm
from forex_ai.risk.broker_engine import BrokerAwareRiskEngine, CandidateInput, RiskContext
from forex_ai.runtime.risk_context import build_risk_context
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
from forex_ai.risk.profile import RiskProfile

UTC = timezone.utc
NOW = datetime(2026, 11, 25, 12, 0, tzinfo=UTC)


def test_persistent_hwm_survives_rollback_and_adjusts_cashflow(tmp_path):
    db = tmp_path / "hwm.db"
    acct = "acct-hwm-1"

    r1 = record_and_get_persistent_hwm(
        db, account_fingerprint=acct, currency="USD", equity=D("10000"), source_revision="rev-1", now_utc=NOW
    )
    assert r1.hwm_equity == D("10000") and r1.lifetime_drawdown == D("0")

    # Profit to 12000, then config rollback / restart with equity 11200 -> HWM stays 12000!
    r2 = record_and_get_persistent_hwm(
        db, account_fingerprint=acct, currency="USD", equity=D("12000"), source_revision="rev-2", now_utc=NOW
    )
    assert r2.hwm_equity == D("12000")

    r3 = record_and_get_persistent_hwm(
        db, account_fingerprint=acct, currency="USD", equity=D("11200"), source_revision="rev-1-rollback", now_utc=NOW
    )
    assert r3.hwm_equity == D("12000")
    assert r3.lifetime_drawdown == D("800")

    # Withdrawal of 2000 -> equity drops to 9200, HWM adjusts to 10000, DD stays 800 (not 2800!)
    r4 = record_and_get_persistent_hwm(
        db,
        account_fingerprint=acct,
        currency="USD",
        equity=D("9200"),
        net_cashflow_delta=D("-2000"),
        source_revision="rev-1-rollback",
        now_utc=NOW,
    )
    assert r4.hwm_equity == D("10000")
    assert r4.lifetime_drawdown == D("800")
    assert r4.total_net_cashflow == D("-2000")


def test_strategy_virtual_capital_isolates_manual_pnl_and_keeps_hwm(tmp_path):
    db = tmp_path / "hwm.db"
    acct = "acct-virt-1"

    deals_up = [
        {"instance_id": "gold_m15_1", "profit": 250, "commission": -5, "swap": -2, "fee": 0},
        {"instance_id": "other_strat", "profit": -999, "commission": 0, "swap": 0, "fee": 0},
    ]
    s1 = compute_virtual_capital_state(
        db,
        account_fingerprint=acct,
        instance_id="gold_m15_1",
        currency="USD",
        allocated_capital=D("2000"),
        attributable_deals=deals_up,
        unrealized_pnl=D("57"),
        manual_or_unknown_pnl=D("-500"),
        now_utc=NOW,
    )
    # 2000 + (250 - 5 - 2) + 57 = 2300; other_strat and manual_or_unknown_pnl excluded!
    assert s1.attributable_realized_pnl == D("243")
    assert s1.virtual_equity == D("2300")
    assert s1.strategy_hwm == D("2300")
    assert s1.manual_or_unknown_pnl == D("-500")
    assert s1.deal_count == 1

    # Later drawdown to 2100 -> strategy_hwm remains 2300, dd = 200
    s2 = compute_virtual_capital_state(
        db,
        account_fingerprint=acct,
        instance_id="gold_m15_1",
        currency="USD",
        allocated_capital=D("2000"),
        attributable_deals=deals_up,
        unrealized_pnl=D("-143"),
        now_utc=NOW,
    )
    assert s2.virtual_equity == D("2100")
    assert s2.strategy_hwm == D("2300")
    assert s2.strategy_drawdown == D("200")


def _engine_inputs():
    profile = RiskProfile(
        max_risk_per_trade_pct=D("3"),
        max_total_open_risk_pct=D("5"),
        daily_loss_limit_pct=D("5"),
        weekly_loss_limit_pct=D("10"),
        max_active_orders=3,
        min_margin_reserve_pct=D("10"),
    )
    account = AccountSnapshot(
        login=101,
        server="Demo",
        currency="USD",
        balance=10000.0,
        equity=10000.0,
        margin=0.0,
        margin_free=10000.0,
        leverage=100,
        captured_at_utc=NOW,
    )
    contract = SymbolContract(
        symbol="XAUUSD",
        digits=2,
        point=0.01,
        trade_tick_size=0.01,
        trade_contract_size=100.0,
        volume_min=0.01,
        volume_max=100.0,
        volume_step=0.01,
        trade_stops_level=10,
    )
    tick = TickSnapshot(symbol="XAUUSD", bid=2600.0, ask=2600.2, time_msc=int(NOW.timestamp() * 1000), captured_at_utc=NOW)
    safety = SafetySnapshot(account_fingerprint="a" * 64, contracts_fingerprint="b" * 64, reconciled=True, captured_at_utc=NOW)
    scope = ProfileScope(
        strategy_id="supertrend_cci",
        symbol="XAUUSD",
        decision_timeframe="M15",
        account_fingerprint=account.identity_fingerprint,
        instance_id="gold_1",
    )
    orig = OriginalPresetProfile(
        scope=scope,
        sizing_mode=SizingMode.RISK_BUDGET,
        risk_unit=RiskUnit.PERCENT_POINTS,
        capital_basis=CapitalBasis.EQUITY,
        risk_per_trade=D("2.0"),
    )
    op = OperatingProfile(
        scope=scope,
        derisk=DeRiskPolicy(
            mode=DeRiskMode.ALLOW_DERISK,
            de_risk_after_losses=2,
            de_risk_factor=D("0.5"),
            min_effective_risk_pct=D("0.5"),
        ),
    )
    eff = resolve_effective_policy(
        original=orig,
        operating=op,
        limits=GlobalLimits(account_fingerprint=account.identity_fingerprint, min_lot_floor=MinLotPolicy.BROKER_FLOOR),
    )
    cand = CandidateInput(
        candidate_id="cand-b4-1",
        symbol="XAUUSD",
        side="BUY",
        reference_entry=D("2600.2"),
        stop_loss=D("2590.2"),
        take_profit=D("2620.2"),
        age_seconds=D("1"),
        expires_at_utc=NOW + timedelta(minutes=5),
        sizing_mode="risk_budget",
        proposed_risk_pct=D("2.0"),
        effective_capital_policy=eff,
    )
    return profile, account, contract, tick, safety, cand


def test_d06_consecutive_loss_derisk_and_diagnostics():
    profile, account, contract, tick, safety, cand = _engine_inputs()
    engine = BrokerAwareRiskEngine(profile)
    calc_profit = lambda side, sym, vol, entry, sl: (sl - entry) * vol * D("100") if side == "BUY" else (entry - sl) * vol * D("100")
    calc_margin = lambda side, sym, vol, entry: vol * D("100")

    # 0 losses -> full 2.0% ($200)
    res_full = engine.evaluate(
        cand, account=account, contract=contract, tick=tick, safety=safety,
        context=RiskContext(consecutive_losses=0, daily_reference_equity=D("10000"), weekly_reference_equity=D("10000")), calc_profit=calc_profit, calc_margin=calc_margin, now_utc=NOW, run_mode="trade",
    )
    assert res_full.approved
    assert not res_full.de_risk_applied
    assert res_full.requested_risk_pct == D("2.0")
    assert res_full.effective_risk_pct == D("2.0")
    assert res_full.risk_budget == D("200")

    # 2 consecutive losses -> de-risked by 0.5x to 1.0% ($100)
    res_derisk = engine.evaluate(
        cand, account=account, contract=contract, tick=tick, safety=safety,
        context=RiskContext(consecutive_losses=2, daily_reference_equity=D("10000"), weekly_reference_equity=D("10000")), calc_profit=calc_profit, calc_margin=calc_margin, now_utc=NOW, run_mode="trade",
    )
    assert res_derisk.approved
    assert res_derisk.de_risk_applied
    assert res_derisk.de_risk_reason == "CONSECUTIVE_LOSS_DERISK"
    assert res_derisk.requested_risk_pct == D("2.0")
    assert res_derisk.effective_risk_pct == D("1.0")
    assert res_derisk.risk_budget == D("100")
    assert res_derisk.binding_cap is None


def test_allow_derisk_equity_basis_seeds_instance_streak_before_first_entry(tmp_path):
    """An ALLOW_DERISK instance that is not 'allocated' must still prove its streak.

    Without seeding, no reservation/allocation entry exists yet, so the engine
    could never see a zero-loss streak and would reject the first ENTRY forever.
    """
    profile, account, contract, tick, safety, cand = _engine_inputs()
    db = tmp_path / "derisk-first.db"
    initialize(db)
    with session(db) as con:
        con.execute(
            "INSERT INTO accounts(timestamp,login,server,currency,balance,equity,raw_json) VALUES(?,?,?,?,?,?,'{}')",
            (account.captured_at_utc.isoformat(), account.login, account.server,
             account.currency, account.balance, account.equity),
        )
    week_start = account.captured_at_utc.replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(
        days=account.captured_at_utc.weekday())
    upsert_mt5_deals(
        db, [], account_identity=(account.login, account.server, account.currency),
        history_window=(int(week_start.timestamp()), int(account.captured_at_utc.timestamp())),
    )
    broker = BrokerState(
        account=account, positions=(), pending_orders=(), contracts=(), ticks=(tick,),
        reconciled_at_utc=account.captured_at_utc,
    )
    engine = BrokerAwareRiskEngine(profile)
    evaluate = dict(
        account=account, contract=contract, tick=tick, safety=safety,
        calc_profit=lambda side, sym, vol, entry, sl: (sl - entry) * vol * D("100"),
        calc_margin=lambda side, sym, vol, entry: vol * D("100"),
        now_utc=NOW, run_mode="trade",
    )

    unseeded = build_risk_context(db, broker, now_utc=NOW)
    assert unseeded.instance_loss_streaks == {}
    blocked = engine.evaluate(cand, context=unseeded, **evaluate)
    assert not blocked.approved and "DERISK_LOSS_STREAK_UNAVAILABLE" in blocked.reason_codes

    seeded = build_risk_context(db, broker, now_utc=NOW, instance_ids={"gold_1"})
    assert seeded.instance_loss_streaks == {"gold_1": 0}
    approved = engine.evaluate(cand, context=seeded, **evaluate)
    assert approved.approved and not approved.de_risk_applied
    assert approved.effective_risk_pct == D("2.0")


def test_stale_equity_fails_closed_with_binding_cap_diagnostic():
    profile, account, contract, tick, safety, cand = _engine_inputs()
    engine = BrokerAwareRiskEngine(profile)
    calc_profit = lambda side, sym, vol, entry, sl: (sl - entry) * vol * D("100")
    calc_margin = lambda side, sym, vol, entry: vol * D("100")

    res = engine.evaluate(
        cand, account=account, contract=contract, tick=tick, safety=safety,
        context=RiskContext(equity_age_seconds=D("120")),
        calc_profit=calc_profit, calc_margin=calc_margin, now_utc=NOW, run_mode="trade",
    )
    assert not res.approved
    assert "STALE_ACCOUNT_EQUITY" in res.reason_codes
    assert res.binding_cap == "STALE_ACCOUNT_EQUITY"


@pytest.mark.parametrize("streak,cap,reason", [
    (None, D("3"), "DERISK_LOSS_STREAK_UNAVAILABLE"),
    (0, D("0.05"), "PER_TRADE_RISK_LIMIT"),
])
def test_d06_requires_attributable_streak_and_hard_caps(streak, cap, reason):
    profile, account, contract, tick, safety, cand = _engine_inputs()
    engine = BrokerAwareRiskEngine(profile.model_copy(update={"max_risk_per_trade_pct":cap}))
    result=engine.evaluate(cand,account=account,contract=contract,tick=tick,safety=safety,
        context=RiskContext(consecutive_losses=streak,daily_reference_equity=D("10000"),
            weekly_reference_equity=D("10000")),
        calc_profit=lambda side,sym,vol,entry,sl:(sl-entry)*vol*D("100"),
        calc_margin=lambda side,sym,vol,entry:vol*D("100"),now_utc=NOW,run_mode="trade")
    assert not result.approved
    assert reason in result.reason_codes

    # Eligible risk_budget (2%) with 1% hard cap sizes down to 1% ($100 -> 0.10 lots)
    if streak == 0:
        sd_engine = BrokerAwareRiskEngine(profile.model_copy(update={"max_risk_per_trade_pct": D("1")}))
        sd = sd_engine.evaluate(
            cand, account=account, contract=contract, tick=tick, safety=safety,
            context=RiskContext(consecutive_losses=0, daily_reference_equity=D("10000"), weekly_reference_equity=D("10000")),
            calc_profit=lambda side, sym, vol, entry, sl: (sl - entry) * vol * D("100"),
            calc_margin=lambda side, sym, vol, entry: vol * D("100"), now_utc=NOW, run_mode="trade",
        )
        assert sd.approved and sd.normalized_volume == D("0.10") and sd.projected_loss_account_currency == D("100")
