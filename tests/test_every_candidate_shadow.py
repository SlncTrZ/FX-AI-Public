import pytest
from dataclasses import replace
from datetime import timedelta

from forex_ai.integration.engine import DecisionOrchestrator, StrategyBinding
from forex_ai.journal.db import initialize, session
from forex_ai.journal.integration_repository import SQLiteIntentRepository
from forex_ai.journal.missed_tracker import load_missed_setup
from forex_ai.risk.broker_engine import RiskContext
from forex_ai.strategy.contracts import Candle, MarketSnapshot, StrategyConfig, StrategyVersion, TimeframeSnapshot
from forex_ai.strategy.config import RunMode

from test_integration_phase import (
    D, NOW, _account, _calc_margin, _calc_profit, _contract, _intent,
    _fixture_strategy, _profile, _safety, _tick,
)


@pytest.mark.parametrize("mode", [RunMode.TRADE, RunMode.SHADOW, RunMode.OBSERVE])
@pytest.mark.parametrize("strategy_id", ["fixture", "another_strategy"])
def test_candidate_shadow_survives_advisory_queue_failure(tmp_path, monkeypatch, mode, strategy_id):
    db = tmp_path / "journal.db"
    initialize(db)
    cfg = StrategyConfig(
        StrategyVersion(strategy_id, "1"),
        {"sizing_mode": "risk_budget", "proposed_risk_pct": "1", "decision_timeframe": "M5"},
        symbols=("EURUSD",),
    )
    orchestrator = DecisionOrchestrator(
        db_path=db, risk_profile=_profile(),
        strategies=(StrategyBinding(_fixture_strategy, cfg, run_mode=mode),),
    )

    def unavailable(*args, **kwargs):
        raise RuntimeError("ADVISORY_QUEUE_UNAVAILABLE")

    monkeypatch.setattr("forex_ai.integration.engine.CandidateAdvisoryQueue.enqueue", unavailable)
    with pytest.raises(RuntimeError, match="ADVISORY_QUEUE_UNAVAILABLE"):
        orchestrator.scan(
            MarketSnapshot("EURUSD", NOW, int(NOW.timestamp()*1000), 1.0999, 1.1, {"M5": TimeframeSnapshot("M5", (Candle(NOW - timedelta(minutes=5), 1.099, 1.101, 1.098, 1.1, 100),))}),
            account=_account(), contract=_contract(), tick=_tick(), safety=_safety(),
            risk_context=RiskContext(daily_reference_equity=D("10000"), weekly_reference_equity=D("10000")),
            calc_profit=_calc_profit, calc_margin=_calc_margin, now_utc=NOW,
        )
    with session(db) as con:
        candidates = con.execute("SELECT candidate_id FROM candidate_decisions").fetchall()
        shadows = con.execute("SELECT candidate_id, reason FROM missed_setups_v1").fetchall()
        assert len(candidates) == 1
        assert len(shadows) == 1
        assert shadows[0]["candidate_id"] == candidates[0]["candidate_id"]
        assert shadows[0]["reason"] == "CANDIDATE_GENERATED"
        assert con.execute("SELECT count(*) FROM mt5_deals").fetchone()[0] == 0


@pytest.mark.parametrize("mode", [RunMode.TRADE, RunMode.SHADOW, RunMode.OBSERVE])
def test_shadow_outcome_is_independent_of_live_intent_and_rescan(tmp_path, mode):
    db = tmp_path / "journal.db"
    initialize(db)
    from test_integration_phase import _PINNED_FP
    cfg = StrategyConfig(
        StrategyVersion("fixture", "1"),
        {"sizing_mode": "risk_budget", "proposed_risk_pct": "1", "decision_timeframe": "M5"},
        symbols=("EURUSD",),
        package_fingerprint=_PINNED_FP,
        preset_fingerprint=_PINNED_FP,
    )
    orchestrator = DecisionOrchestrator(
        db_path=db, risk_profile=_profile(),
        strategies=(StrategyBinding(_fixture_strategy, cfg, run_mode=mode),),
    )
    market = MarketSnapshot("EURUSD", NOW, int(NOW.timestamp()*1000), 1.0999, 1.1, {"M5": TimeframeSnapshot("M5", (Candle(NOW - timedelta(minutes=5), 1.099, 1.101, 1.098, 1.1, 100),))})
    def scan():
        return orchestrator.scan(
            market, account=_account(), contract=_contract(), tick=_tick(), safety=_safety(),
            risk_context=RiskContext(daily_reference_equity=D("10000"), weekly_reference_equity=D("10000")),
            calc_profit=_calc_profit, calc_margin=_calc_margin, now_utc=NOW,
        )

    decision = scan()[0]
    candidate = decision.strategy_result.candidate
    assert candidate is not None
    # A live intent for the same signal must not suppress its simulation.
    repo = SQLiteIntentRepository(db)
    live = replace(_intent(), candidate_id=candidate.candidate_id)
    repo.save(live)
    tracker = orchestrator.missed_tracker
    tracker.on_tick("EURUSD", bid=1.0999, ask=1.1, time_utc=NOW + timedelta(seconds=1))
    tracker.on_tick("EURUSD", bid=1.1201, ask=1.1202, time_utc=NOW + timedelta(seconds=2))
    before = load_missed_setup(db, candidate.candidate_id, tracker.policy_hash)
    assert before is not None
    assert before.status.value == "TP_HIT"
    scan()
    after = load_missed_setup(db, candidate.candidate_id, tracker.policy_hash)
    assert after is not None
    assert after.status == before.status
    assert after.hypothetical_exit == before.hypothetical_exit
    assert repo.get(live.intent_id) == live
    with session(db) as con:
        assert con.execute("SELECT count(*) FROM missed_setups_v1").fetchone()[0] == 1
        assert con.execute("SELECT count(*) FROM mt5_deals").fetchone()[0] == 0


def test_minimum_lot_scan_rejects_over_budget_and_reserves_nothing(tmp_path):
    # Capped min-lot (2026-11-19): $100 equity at 1% risk gives a $1 budget
    # but the 0.01-lot loss is $10, so the scan must reject with
    # MIN_VOLUME_EXCEEDS_RISK + PER_TRADE_RISK_LIMIT and reserve nothing.
    # The old uncapped design approved this and reserved the $10 actual loss.
    from tests.execution_fixture import certified_test_config
    db = tmp_path / "minimum.db"
    initialize(db)
    cfg = certified_test_config(
        db, sid="fixture", version="1", symbol="EURUSD", decision_timeframe="M5",
        parameters={"sizing_mode": "risk_budget", "proposed_risk_pct": "1", "decision_timeframe": "M5"},
        now=NOW,
    )
    orchestrator = DecisionOrchestrator(
        db_path=db, risk_profile=_profile(),
        strategies=(StrategyBinding(_fixture_strategy, cfg, run_mode=RunMode.TRADE),),
    )
    account = _account().model_copy(update={"equity": 100.0, "balance": 100.0, "margin_free": 100.0})
    decision = orchestrator.scan(
        MarketSnapshot("EURUSD", NOW, int(NOW.timestamp()*1000), 1.0999, 1.1, {"M5": TimeframeSnapshot("M5", (Candle(NOW - timedelta(minutes=5), 1.099, 1.101, 1.098, 1.1, 100),))}),
        account=account, contract=_contract(), tick=_tick(), safety=_safety(),
        risk_context=RiskContext(daily_reference_equity=D("100"), weekly_reference_equity=D("100"), level_reference_equity=D("100")),
        calc_profit=_calc_profit, calc_margin=_calc_margin, now_utc=NOW,
    )[0]
    risk = decision.risk_result
    assert risk is not None and not risk.approved, decision
    assert not risk.minimum_lot_applied
    assert risk.normalized_volume == D("0")
    assert risk.risk_budget == D("1")
    assert risk.projected_loss_account_currency == D("0")
    assert "MIN_VOLUME_EXCEEDS_RISK" in risk.reason_codes
    assert "PER_TRADE_RISK_LIMIT" in risk.reason_codes
    assert decision.reservation_id is None
    with session(db) as con:
        assert con.execute("SELECT count(*) FROM risk_reservations_v1").fetchone()[0] == 0
        assert con.execute("SELECT count(*) FROM mt5_deals").fetchone()[0] == 0


@pytest.mark.parametrize('mode', [RunMode.OBSERVE, RunMode.SHADOW])
def test_runtime_capture_preserves_unavailable_source_lifecycle(tmp_path, mode):
    from forex_ai.strategy.contracts import DecisionEvidence
    db = tmp_path / "source.db"
    initialize(db)
    def source_strategy(market, config, now):
        result = _fixture_strategy(market, config, now)
        return replace(result, evidence=DecisionEvidence(('LAB_SOURCE_TRANSLATION',), {
            'simulation_unavailable_reason': 'LAB_MANAGEMENT_LIFECYCLE_REQUIRED',
            'entry_kind': 'LIMIT', 'source_sha256': 'a'*64,
        }))
    config = StrategyConfig(StrategyVersion('fixture', '1'), {
        'sizing_mode': 'risk_budget', 'proposed_risk_pct': '1', 'decision_timeframe': 'M5',
    }, symbols=('EURUSD',))
    orchestrator = DecisionOrchestrator(db_path=db, risk_profile=_profile(),
        strategies=(StrategyBinding(source_strategy, config, run_mode=mode),))
    result = orchestrator.scan(
        MarketSnapshot('EURUSD', NOW, int(NOW.timestamp()*1000), 1.0999, 1.1, {'M5': TimeframeSnapshot('M5', (Candle(NOW - timedelta(minutes=5), 1.099, 1.101, 1.098, 1.1, 100),))}),
        account=_account(), contract=_contract(), tick=_tick(), safety=_safety(),
        risk_context=RiskContext(), calc_profit=_calc_profit, calc_margin=_calc_margin,
        now_utc=NOW)[0]
    tracker = orchestrator.missed_tracker
    candidate = result.strategy_result.candidate
    tracker.on_tick('EURUSD', bid=1.0999, ask=1.1, time_utc=NOW+timedelta(seconds=1))
    shadow = load_missed_setup(db, candidate.candidate_id, tracker.policy_hash)
    assert shadow.hypothetical_entry is None
    assert shadow.payload['simulation_unavailable_reason'] == 'LAB_MANAGEMENT_LIFECYCLE_REQUIRED'
    assert shadow.payload['entry_kind'] == 'LIMIT'
    with session(db) as con:
        assert con.execute('SELECT count(*) FROM shadow_trades_v3').fetchone()[0] == 0
