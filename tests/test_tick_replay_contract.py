"""Historical contract cost provenance and deterministic stop-level tests."""
from decimal import Decimal

import pytest

from forex_ai.research.tick_replay import (
    BrokerAssumptions, HistoricalSignal, HistoricalTick, TickReplayBlocked,
    TickReplayPolicy, run_tick_replay,
)
from forex_ai.research.tick_replay_contract import (
    HistoricalBrokerContractEvidence, broker_assumptions_for_research_window,
)

SHA = "a"*64
S = 1_000_000


def contract(**changes):
    fields = dict(
        symbol="XAUUSDm", account_currency="USD", profit_currency="USD",
        valid_from_msc=100, valid_until_msc=10_000,
        contract_units_per_lot=Decimal("100"),
        min_lot=Decimal(".01"), max_lot=Decimal("5"),
        lot_step=Decimal(".01"),
        margin_account_per_lot=Decimal("100"),
        commission_account_per_lot_per_side=Decimal("2.0"),
        swap_account_per_lot_per_day=Decimal("0"),
        tick_size_u6=10_000, stop_level_u6=200_000, freeze_level_u6=0,
        source_kind="RESEARCH_SCENARIO",
        contract_source_sha256=SHA,margin_source_sha256=SHA,
        fee_source_sha256=SHA,
        provenance="SYNTHETIC_UNIT_TEST_NO_BROKER_HISTORY",
    )
    fields.update(changes)
    return HistoricalBrokerContractEvidence(**fields)


def tick(ms, bid, ask):
    return HistoricalTick("XAUUSDm",ms,int(bid*S),int(ask*S),ms)


def signal(*,stop=95.0,target=110.0):
    return HistoricalSignal(
        "fix","fixture","XAUUSDm","BUY",1000,9999,
        round(stop*S),round(target*S),"fixtureconfig","snapshotfixture",
    )


def replay(rows, signal_value, broker):
    return run_tick_replay(
        rows,(signal_value,),broker=broker,policy=TickReplayPolicy(
            starting_equity=Decimal("1000"),risk_fraction=Decimal("0.01"),
            latency_ms=0,slippage_u6=0,max_tick_gap_ms=10000,
            allow_research_only_source=True,
        ),source_status="STRUCTURAL_QA_RESEARCH_ONLY",
        source_provenance="SYNTHETIC_UNIT_TEST",
        source_fingerprint="FIXTURE_SHA",
    )


def test_research_contract_window_yields_explicitly_labeled_assumptions():
    broker=broker_assumptions_for_research_window(contract(),start_msc=1000,end_msc=9000)
    assert broker.tick_size_u6==10_000
    assert broker.stop_level_u6==200_000
    assert broker.profit_to_account_rate==Decimal("1")
    assert "RESEARCH_ONLY" in broker.provenance


def test_evidence_interval_cannot_bridge_unknown_broker_changes():
    with pytest.raises(TickReplayBlocked,match="BROKER_CONTRACT_WINDOW_NOT_COVERED"):
        broker_assumptions_for_research_window(contract(),start_msc=100,end_msc=10001)


def test_official_usage_requires_native_historical_broker_source():
    with pytest.raises(TickReplayBlocked,match="BROKER_HISTORICAL_EVIDENCE_UNVERIFIED"):
        broker_assumptions_for_research_window(
            contract(),start_msc=1000,end_msc=9000,official=True,
        )


def test_even_broker_labeled_contract_cannot_certify_unimplemented_funding():
    with pytest.raises(TickReplayBlocked,match="BLOCKED_HISTORICAL_ROLLOVER_AND_MARGIN_MODEL"):
        broker_assumptions_for_research_window(
            contract(source_kind="BROKER_NATIVE_HISTORICAL"),
            start_msc=1000,end_msc=9000,official=True,
        )


def test_non_account_profit_currency_requires_asof_fx_not_spot_quote():
    with pytest.raises(TickReplayBlocked,match="BLOCKED_HISTORICAL_CURRENCY_CONVERSION"):
        broker_assumptions_for_research_window(
            contract(profit_currency="JPY"),start_msc=1000,end_msc=9000,
        )


def test_immutable_source_hash_must_be_sha256():
    with pytest.raises(TickReplayBlocked,match="UNFROZEN_HISTORICAL_BROKER_SOURCE_SHA256"):
        contract(fee_source_sha256="unverified")


def test_tick_size_enforced_without_optimizing_strategy_stop():
    rows=(tick(1000,99,100),tick(1001,100,101),tick(1002,110,111))
    br=broker_assumptions_for_research_window(contract(),start_msc=1000,end_msc=9000)
    res=replay(rows,signal(stop=95.005),br)
    assert res.trade_count==0
    assert res.rejected==( ("fix","BROKER_TICK_SIZE_MISMATCH"), )


def test_minimum_broker_stop_level_rejects_unsafe_candidate():
    rows=(tick(1000,99,100),tick(1001,100,101),tick(1002,110,111))
    br=broker_assumptions_for_research_window(contract(),start_msc=1000,end_msc=9000)
    res=replay(rows,signal(stop=99.95),br)
    assert res.trade_count==0
    assert res.rejected==( ("fix","BROKER_MIN_STOP_DISTANCE"), )


def test_valid_broker_tick_size_and_stop_allow_research_only_execution():
    rows=(tick(1000,99,100),tick(1001,100,101),tick(1002,110,111))
    br=broker_assumptions_for_research_window(contract(),start_msc=1000,end_msc=9000)
    res=replay(rows,signal(stop=95,target=110),br)
    assert res.trade_count==1
    assert res.state=="ENGINE_PROVISIONAL_NOT_BACKTEST_ACCEPTED"


def test_official_source_gate_does_not_accept_missing_broker_execution_rules():
    bro=BrokerAssumptions(
        symbol="XAUUSDm",account_currency="USD",profit_currency="USD",
        contract_units_per_lot=Decimal("100"),
        profit_to_account_rate=Decimal("1"),
        min_lot=Decimal(".01"),max_lot=Decimal("10"),
        lot_step=Decimal(".01"),margin_account_per_lot=Decimal("100"),
        commission_account_per_lot_per_side=Decimal("0"),
        swap_account_per_lot_per_day=Decimal("0"),
        provenance="UNIT_TEST",
    )
    with pytest.raises(TickReplayBlocked,match="BROKER_EXECUTION_RULES_UNVERIFIED"):
        run_tick_replay(
            [tick(1000,99,100)],(signal(),),
            broker=bro,policy=TickReplayPolicy(
                starting_equity=Decimal("1000"),risk_fraction=Decimal("0.01"),
                latency_ms=0,slippage_u6=0,max_tick_gap_ms=2000,
            ),source_status="BROKER_TICK_PARITY_VERIFIED",
            source_provenance="SYNTHETIC_TEST",source_fingerprint="test",
        )
