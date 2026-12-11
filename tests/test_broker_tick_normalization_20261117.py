"""Regression: broker-tick normalization must not suppress strategy-owned candidates.

The original CandidateInput is immutable; broker approval records each price
change and recomputes risk, reward, volume, stop distance and margin.
"""
from __future__ import annotations

from datetime import timedelta
from decimal import Decimal as D

import pytest

from forex_ai.mt5.contracts import SymbolContract, TickSnapshot
from forex_ai.risk.broker_engine import CandidateInput, RiskContext
from test_rcm_a2_proposed_sizing_and_env_isolation import (
    NOW, _make_account, _make_engine, _make_safety,
)


def broker(step: str = "0.01", *, point: str = "0.001"):
    return SymbolContract(
        symbol="XAUUSDc", digits=3, point=float(point),
        trade_tick_size=float(step), trade_contract_size=100.,
        volume_min=0.01, volume_max=100., volume_step=0.01,
        trade_stops_level=0, trade_freeze_level=0,
        filling_mode=1, trade_allowed=True, session_open=True,
    )


def candidate(strategy: str = "range_liquidity_trap", *, fixed_lot: str | None = None):
    sl, tp = (
        ("3874.322657142857", "3822.906685714286")
        if strategy == "range_liquidity_trap"
        else ("3873.75624", "3846.1231399999997")
    )
    return CandidateInput(
        candidate_id="risk-blocked-" + strategy,
        symbol="XAUUSDc", side="SELL",
        reference_entry=D("3857.184"), stop_loss=D(sl), take_profit=D(tp),
        expires_at_utc=NOW + timedelta(minutes=15),
        sizing_mode="risk_budget" if fixed_lot is None else "fixed_lot",
        proposed_risk_pct=D("2") if fixed_lot is None else None,
        proposed_volume=D(fixed_lot) if fixed_lot else None,
        strategy_id=strategy,
    )


def risk(cand: CandidateInput, *, step: str | None = "0.01", point: str = "0.001",
         bid: str = "3857.184", equity: str = "1924", run_mode: str = "trade",
         slippage_points: str = "0"):
    account = _make_account().model_copy(update={
        "equity":float(equity), "balance":float(equity), "margin_free":float(equity),
    })
    con = broker(step or "0.01", point=point)
    if step is None:
        con = con.model_copy(update={"trade_tick_size":None})
    tick = TickSnapshot(
        symbol="XAUUSDc", bid=float(bid), ask=float(D(bid)+D("0.02")),
        time_msc=int(NOW.timestamp()*1000),captured_at_utc=NOW,
    )
    result = _make_engine(per_trade_pct="2").evaluate(
        cand, account=account, contract=con, tick=tick,
        safety=_make_safety(), context=RiskContext(expected_slippage_points=D(slippage_points),
            daily_reference_equity=D(equity), weekly_reference_equity=D(equity)),
        calc_profit=lambda side, symbol, vol, start, stop: (
            -abs(D(start)-D(stop))*D(vol)*D("100")),
        calc_margin=lambda side, symbol, vol, entry: D(vol)*D("50"),
        now_utc=NOW, run_mode=run_mode,
    )
    return result, con


@pytest.mark.parametrize("strategy",["range_liquidity_trap","supertrend_stochastic"])
@pytest.mark.parametrize("step",["0.01","0.005"])
def test_strategy_broker_alignment_is_audited_and_budget_safe(strategy,step):
    raw = candidate(strategy)
    result, con = risk(raw, step=step)
    assert result.approved, result.reason_codes
    assert result.normalized_volume > 0
    assert result.risk_budget == D("38.48")
    assert result.projected_loss_account_currency <= result.risk_budget
    assert result.stop_loss != raw.stop_loss
    assert result.take_profit != raw.take_profit
    assert raw.stop_loss == candidate(strategy).stop_loss  # immutable original
    for value in (result.executable_entry,result.risk_entry,result.stop_loss,result.take_profit):
        assert value is not None and value % D(step) == 0
    assert result.take_profit < result.risk_entry < result.stop_loss
    evidence = result.price_normalization
    assert evidence["changed"] is True
    assert evidence["step_source"] == "BROKER_TRADE_TICK_SIZE"
    assert evidence["tick_size"] == step
    assert evidence["point"] == "0.001"
    assert evidence["raw_stop_loss"] == str(raw.stop_loss)
    assert evidence["normalized_stop_loss"] == str(result.stop_loss)
    assert evidence["normalized_take_profit"] == str(result.take_profit)
    assert evidence["contract_fingerprint"] == con.contract_fingerprint
    assert D(evidence["risk_reward_after"]) <= D(evidence["risk_reward_before"])


def test_point_is_not_broker_trade_tick_size():
    c=candidate()
    out, contract = risk(c,step="0.1",point="0.001")
    assert out.approved, out.reason_codes
    assert out.stop_loss == D("3874.4")
    assert out.take_profit == D("3823.0")
    assert out.risk_entry == D("3857.1")
    assert out.price_normalization["point"] != out.price_normalization["tick_size"]
    assert out.normalized_volume > 0
    assert out.projected_loss_account_currency <= D("38.48")


def test_fixed_lot_allows_small_broker_rounding_but_never_unbounded_risk():
    from dataclasses import replace
    raw=candidate(fixed_lot="0.02")
    result,_=risk(raw, step="0.01")
    assert result.approved, result.reason_codes
    assert result.normalized_volume == D("0.02")
    assert result.price_normalization["changed"] is True
    evidence=result.price_normalization
    assert evidence["max_fixed_lot_risk_increase_pct"] == "1"
    assert D(evidence["actual_fixed_lot_risk_increase_pct"]) < D("1")
    assert result.projected_loss_account_currency <= D(evidence["original_fixed_lot_loss"])*D("1.01")

    # A very tight stop would grow risk far beyond this tolerance.
    narrow=replace(raw,stop_loss=D("3857.1841"),take_profit=D("3830.12345"))
    blocked,_=risk(narrow,step="0.01")
    assert not blocked.approved
    assert "NORMALIZED_FIXED_VOLUME_RISK_INCREASE" in blocked.reason_codes
    assert blocked.normalized_volume == 0


def test_fixed_lot_tolerance_is_explicit_and_configurable():
    from forex_ai.risk.profile import RiskProfile
    from test_rcm_a2_proposed_sizing_and_env_isolation import _make_engine
    base=_make_engine().profile
    assert base.max_price_rounding_risk_increase_pct == D("1")
    assert RiskProfile.model_validate({
        **base.model_dump(),"max_price_rounding_risk_increase_pct":D("0")
    }).max_price_rounding_risk_increase_pct == D("0")
    with pytest.raises(Exception):
        RiskProfile.model_validate({
            **base.model_dump(),"max_price_rounding_risk_increase_pct":D("6")
        })


def test_normalization_preserves_aligned_prices():
    # CandidateInput is a frozen dataclass, not Pydantic.
    from dataclasses import replace
    raw=replace(candidate(),stop_loss=D("3874.322"),take_profit=D("3822.906"))
    result,_=risk(raw,step="0.001")
    assert result.approved, result.reason_codes
    assert result.stop_loss==raw.stop_loss
    assert result.take_profit==raw.take_profit
    assert result.price_normalization["changed"] is False


def test_minimum_lot_over_budget_rejected_before_margin_check():
    # Capped min-lot (2026-11-19): min-lot loss exceeds the per-trade budget,
    # so the engine rejects with MIN_VOLUME_EXCEEDS_RISK + PER_TRADE_RISK_LIMIT
    # and never applies the min-lot exception. The old uncapped design applied
    # the exception here and was blocked only by MARGIN_RESERVE_LIMIT.
    from dataclasses import replace
    raw=replace(candidate(),stop_loss=D("3857.1841"),take_profit=D("3857.1001"))
    result,_=risk(raw,step="0.01",equity="0.2")
    assert not result.approved
    assert not result.minimum_lot_applied
    assert "MIN_VOLUME_EXCEEDS_RISK" in result.reason_codes
    assert "PER_TRADE_RISK_LIMIT" in result.reason_codes
    assert result.normalized_volume==0


def test_normalized_geometry_collapse_is_rejected():
    from dataclasses import replace
    raw=replace(candidate(),stop_loss=D("3857.1841"),take_profit=D("3857.1839"))
    result,_=risk(raw,step="0.01")
    assert not result.approved
    assert "INVALID_PRICE_ORDER" in result.reason_codes
    assert result.normalized_volume==0



def test_normalized_risk_is_persisted_with_original_candidate_and_builds_broker_request(tmp_path):
    import json
    import sqlite3
    from forex_ai.execution.mt5 import MT5MarketRequestPolicy, build_market_request
    from forex_ai.execution.state import ExecutionState, OrderIntent
    from forex_ai.journal.db import initialize
    from forex_ai.journal.integration_repository import persist_candidate, persist_risk_result
    from forex_ai.strategy.contracts import CandidateEnvelope
    from tests.test_gate3_execution import constants

    raw=candidate()
    decision,con=risk(raw)
    assert decision.approved, decision.reason_codes
    db=tmp_path/"tick-normalization.db"
    initialize(db)
    persisted_candidate=CandidateEnvelope(
        candidate_id=raw.candidate_id,correlation_id=raw.candidate_id,
        strategy_id="range_liquidity_trap",strategy_version="3.0",
        symbol=raw.symbol,side=raw.side,
        reference_entry=float(raw.reference_entry),
        stop_loss=float(raw.stop_loss),take_profit=float(raw.take_profit),
        generated_at_utc=NOW,expires_at_utc=raw.expires_at_utc,
        market_time_msc=int(NOW.timestamp()*1000),
        evidence_hash="fixture-evidence",market_snapshot_fingerprint="fixture-snapshot",
    )
    persist_candidate(db,persisted_candidate)
    persist_risk_result(db,decision,created_at_utc=NOW)
    with sqlite3.connect(db) as journal:
        old=json.loads(journal.execute(
            "SELECT payload_json FROM candidate_decisions WHERE candidate_id=?",
            (raw.candidate_id,),
        ).fetchone()[0])
        new=json.loads(journal.execute(
            "SELECT payload_json FROM risk_decisions_v1 WHERE candidate_id=?",
            (raw.candidate_id,),
        ).fetchone()[0])
    assert str(old["stop_loss"]).startswith("3874.322657"), old
    assert new["price_normalization"]["changed"] is True
    assert new["price_normalization"]["raw_stop_loss"]==str(raw.stop_loss)
    assert D(new["price_normalization"]["risk_reward_after"]) <= D(new["price_normalization"]["risk_reward_before"])
    assert new["price_normalization"]["normalized_stop_loss"]==str(decision.stop_loss)
    assert D(new["projected_loss_account_currency"])<=D(new["risk_budget"])
    order=OrderIntent(
        intent_id="test-approved-intent",candidate_id=raw.candidate_id,
        idempotency_key="fixture-only",symbol=raw.symbol,side=raw.side,
        volume=decision.normalized_volume,entry=decision.executable_entry,
        stop_loss=decision.stop_loss,take_profit=decision.take_profit,
        created_at_utc=NOW,state=ExecutionState.RISK_APPROVED,
    )
    request=build_market_request(
        order,contract=con,constants=constants(),
        policy=MT5MarketRequestPolicy(deviation_points=20,magic=1234),
    )
    assert request["price"] == float(decision.executable_entry)
    assert request["sl"] == float(decision.stop_loss)
    assert request["tp"] == float(decision.take_profit)
    assert request["volume"] == float(decision.normalized_volume)
    # Merely constructed a request: no MT5 order_check / order_send.



def test_live_requires_real_broker_trade_tick_size_not_display_point():
    raw = candidate()
    failed, contract = risk(raw, step=None)
    assert contract.trade_tick_size is None
    assert not failed.approved
    assert "BROKER_TRADE_TICK_SIZE_UNAVAILABLE" in failed.reason_codes
    assert failed.normalized_volume == 0
    assert failed.price_normalization["step_source"] == "BROKER_POINT_FALLBACK"

    # Historical observation may still compute a hypothetical feasibility
    # estimate, but it is explicitly labeled as a point fallback.
    shadow, _ = risk(raw, step=None, run_mode="shadow")
    assert shadow.approved, shadow.reason_codes
    assert shadow.price_normalization["step_source"] == "BROKER_POINT_FALLBACK"



def test_three_percent_owner_budget_resizes_lot_after_broker_rounding():
    from dataclasses import replace
    raw=replace(candidate(),proposed_risk_pct=D("3"))
    result,_=risk(raw)
    assert result.approved, result.reason_codes
    assert result.nominal_risk_pct == D("3")
    assert result.risk_budget == D("57.72")
    assert D("0") < result.projected_loss_account_currency <= D("57.72")
    assert result.normalized_volume % D("0.01") == 0


def test_adverse_slippage_uses_point_then_rounds_to_broker_tick():
    result,_=risk(candidate(),point="0.001",step="0.01",slippage_points="10")
    assert result.approved, result.reason_codes
    assert result.executable_entry == D("3857.18")
    assert result.risk_entry == D("3857.17")
    assert result.stop_loss == D("3874.33")
    assert result.price_normalization["raw_risk_entry"] == "3857.174"
    assert result.projected_loss_account_currency <= result.risk_budget


def test_buy_entry_stop_target_round_conservatively():
    from dataclasses import replace
    raw=replace(candidate(),side="BUY",reference_entry=D("3857.204"),
        stop_loss=D("3840.123456"),take_profit=D("3890.123456"))
    result,_=risk(raw)
    assert result.approved, result.reason_codes
    assert result.executable_entry == D("3857.21")
    assert result.risk_entry == D("3857.21")
    assert result.stop_loss == D("3840.12")
    assert result.take_profit == D("3890.12")
    assert result.stop_loss < result.risk_entry < result.take_profit
    assert D(result.price_normalization["risk_reward_after"]) <= D(result.price_normalization["risk_reward_before"])
    assert result.projected_loss_account_currency <= result.risk_budget
