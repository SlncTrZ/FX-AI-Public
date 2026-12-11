"""PR4 Tests — D3 History Retrieval As-of, Anti-Future Leakage, and Durable Evaluation Queue.
Wing: test | Topic: d3_history_pr4 | Updated: 2026-11-02 15:30
"""
from __future__ import annotations

import json
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

import pytest

from forex_ai.advisory.d3_history import (
    D3EvaluationQueue,
    D3HistoryRetriever,
    HistoricalCase,
    RetrievalResult,
)
from forex_ai.config import load_risk_profile
from forex_ai.integration.engine import DecisionOrchestrator, StrategyBinding
from forex_ai.journal.db import initialize, session
from forex_ai.journal.integration_repository import SafetySnapshot
from forex_ai.journal.missed_tracker import (
    MissedSetup,
    MissedSetupStatus,
    SimulationPolicy,
    persist_missed_setup,
)
from forex_ai.mt5.contracts import SymbolContract
from forex_ai.risk.broker_engine import AccountSnapshot, RiskContext, TickSnapshot
from forex_ai.strategy.config import RunMode
from forex_ai.strategy.contracts import (
    CandidateEnvelope,
    DecisionEvidence,
    MarketSnapshot,
    StrategyConfig,
    StrategyResult,
    StrategyVersion,
    TimeframeSnapshot,
)

UTC = timezone.utc
DECISION_TIME = datetime(2026, 11, 2, 12, 0, tzinfo=UTC)


def _make_cand(candidate_id: str, symbol: str = "XAUUSDm", now: datetime = DECISION_TIME) -> CandidateEnvelope:
    return CandidateEnvelope(
        candidate_id=candidate_id,
        correlation_id=f"corr-{candidate_id}",
        strategy_id="supertrend_volume_m5",
        strategy_version="2.0.0",
        symbol=symbol,
        side="BUY",
        reference_entry=2750.0,
        stop_loss=2740.0,
        take_profit=2765.0,
        generated_at_utc=now,
        market_time_msc=int(now.timestamp() * 1000),
        expires_at_utc=now + timedelta(hours=1),
        evidence_hash="ev-hash",
        market_snapshot_fingerprint="mkt-fp",
        strategy_config_fingerprint="cfg-fp",
    )


def test_d3_history_retrieval_as_of_anti_future_leakage(tmp_path: Path):
    """Retriever strictly enforces outcome_known_at <= decision_time, completely eliminating future leakage."""
    db_path = tmp_path / "journal.db"
    initialize(db_path)

    policy = SimulationPolicy()
    pol_hash = policy.policy_hash()

    # Case 1: Known in PAST (outcome known at 10:00 <= 12:00) -> MUST RETRIEVE
    t_past = DECISION_TIME - timedelta(hours=3)
    t_past_closed = DECISION_TIME - timedelta(hours=2)
    s1 = MissedSetup(
        candidate_id="cand-past-001", simulation_policy_hash=pol_hash,
        strategy_id="supertrend_volume_m5", symbol="XAUUSDm", side="BUY",
        status=MissedSetupStatus.TP_HIT, reason="OBSERVE_MODE",
        reference_entry=2740.0, stop_loss=2730.0, take_profit=2755.0,
        generated_at_utc=t_past, expires_at_utc=t_past + timedelta(hours=1),
        entered_at_utc=t_past + timedelta(minutes=1), closed_at_utc=t_past_closed,
        outcome_known_at_utc=t_past_closed, realized_r=1.5, pnl_net=15.0,
    )

    # Case 2: Known in PAST loss (outcome known at 11:00 <= 12:00) -> MUST RETRIEVE
    t_past_loss = DECISION_TIME - timedelta(hours=2)
    t_past_loss_closed = DECISION_TIME - timedelta(hours=1)
    s2 = MissedSetup(
        candidate_id="cand-past-002", simulation_policy_hash=pol_hash,
        strategy_id="supertrend_volume_m5", symbol="XAUUSDm", side="BUY",
        status=MissedSetupStatus.SL_HIT, reason="OBSERVE_MODE",
        reference_entry=2745.0, stop_loss=2735.0, take_profit=2760.0,
        generated_at_utc=t_past_loss, expires_at_utc=t_past_loss + timedelta(hours=1),
        entered_at_utc=t_past_loss + timedelta(minutes=1), closed_at_utc=t_past_loss_closed,
        outcome_known_at_utc=t_past_loss_closed, realized_r=-1.0, pnl_net=-10.0,
    )

    # Case 3: Known in FUTURE (outcome known at 14:00 > 12:00) -> MUST BE EXCLUDED!
    t_fut_gen = DECISION_TIME - timedelta(minutes=30)
    t_fut_closed = DECISION_TIME + timedelta(hours=2)
    s3 = MissedSetup(
        candidate_id="cand-future-003", simulation_policy_hash=pol_hash,
        strategy_id="supertrend_volume_m5", symbol="XAUUSDm", side="BUY",
        status=MissedSetupStatus.TP_HIT, reason="OBSERVE_MODE",
        reference_entry=2748.0, stop_loss=2738.0, take_profit=2763.0,
        generated_at_utc=t_fut_gen, expires_at_utc=t_fut_gen + timedelta(hours=3),
        entered_at_utc=t_fut_gen + timedelta(minutes=1), closed_at_utc=t_fut_closed,
        outcome_known_at_utc=t_fut_closed, realized_r=1.5, pnl_net=15.0,
    )

    # Case 4: Generated in FUTURE (generated at 13:00 > 12:00) -> MUST BE EXCLUDED!
    t_fut_gen2 = DECISION_TIME + timedelta(hours=1)
    s4 = MissedSetup(
        candidate_id="cand-future-004", simulation_policy_hash=pol_hash,
        strategy_id="supertrend_volume_m5", symbol="XAUUSDm", side="BUY",
        status=MissedSetupStatus.TP_HIT, reason="OBSERVE_MODE",
        reference_entry=2755.0, stop_loss=2745.0, take_profit=2770.0,
        generated_at_utc=t_fut_gen2, expires_at_utc=t_fut_gen2 + timedelta(hours=1),
        entered_at_utc=t_fut_gen2 + timedelta(minutes=1), closed_at_utc=t_fut_gen2 + timedelta(minutes=30),
        outcome_known_at_utc=t_fut_gen2 + timedelta(minutes=30), realized_r=1.5, pnl_net=15.0,
    )

    cases = (
        s1, s2, s3, s4,
        replace(s2, candidate_id="ambiguous", status=MissedSetupStatus.AMBIGUOUS),
        replace(s2, candidate_id="unsized", realized_r=None, pnl_net=None),
        replace(s2, candidate_id="other-side", side="SELL"),
        replace(s2, candidate_id="other-config"),
        replace(s2, candidate_id="other-strategy", strategy_id="range_liquidity_trap"),
    )
    # Persist setups along with their foreign keys.
    with session(db_path) as con:
        for s in cases:
            con.execute(
                """INSERT INTO candidate_decisions(
                    candidate_id, correlation_id, strategy_id, strategy_version,
                    strategy_config_fingerprint, symbol, side, generated_at_utc,
                    expires_at_utc, evidence_hash, market_snapshot_fingerprint, payload_json
                ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(candidate_id) DO NOTHING""",
                (s.candidate_id, f"corr-{s.candidate_id}", s.strategy_id, "2.0.0", "other" if s.candidate_id == "other-config" else "cfg-fp", s.symbol, s.side,
                 s.generated_at_utc.isoformat(), s.expires_at_utc.isoformat(), "ev", "mkt", "{}"),
            )
    for s in cases:
        persist_missed_setup(db_path, s)

    retriever = D3HistoryRetriever(db_path)
    current_cand = _make_cand("cand-current-999", symbol="XAUUSDm", now=DECISION_TIME)

    # Execute as-of retrieval at DECISION_TIME (12:00)
    retrieval = retriever.retrieve_as_of(
        candidate=current_cand,
        as_of_time=DECISION_TIME,
        min_cases=2,
        max_cases=10,
    )

    assert retrieval.status == "SUCCESS"
    assert retrieval.total_found == 2
    retrieved_ids = set(retrieval.candidate_ids)

    # Past setups MUST be present
    assert "cand-past-001" in retrieved_ids
    assert "cand-past-002" in retrieved_ids

    # Future setups MUST NOT be present
    assert "cand-future-003" not in retrieved_ids
    assert "cand-future-004" not in retrieved_ids

    # Both winner and loser preserved
    assert len(retrieval.winning_cases) == 1
    assert len(retrieval.losing_cases) == 1
    assert retrieval.winning_cases[0].realized_r == 1.5
    assert retrieval.losing_cases[0].realized_r == -1.0


def test_d3_history_retrieval_no_comparable_history(tmp_path: Path):
    """When no past cases exist for the symbol, return status NO_COMPARABLE_HISTORY."""
    db_path = tmp_path / "journal.db"
    initialize(db_path)

    retriever = D3HistoryRetriever(db_path)
    cand = _make_cand("cand-btc-001", symbol="BTCUSDm", now=DECISION_TIME)

    retrieval = retriever.retrieve_as_of(
        candidate=cand,
        as_of_time=DECISION_TIME,
        min_cases=2,
    )

    assert retrieval.status == "NO_COMPARABLE_HISTORY"
    assert retrieval.total_found == 0
    assert len(retrieval.all_cases) == 0


def test_d3_evaluation_queue_enqueue_idempotency(tmp_path: Path):
    """D3EvaluationQueue.enqueue is idempotent for identical candidate and evaluation window."""
    db_path = tmp_path / "journal.db"
    initialize(db_path)

    queue = D3EvaluationQueue(db_path, model_id="deepseek-reasoner-d3")
    cand = _make_cand("cand-q-001")

    with session(db_path) as con:
        con.execute(
            """INSERT INTO candidate_decisions(
                candidate_id, correlation_id, strategy_id, strategy_version,
                strategy_config_fingerprint, symbol, side, generated_at_utc,
                expires_at_utc, evidence_hash, market_snapshot_fingerprint, payload_json
            ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(candidate_id) DO NOTHING""",
            (cand.candidate_id, cand.correlation_id, cand.strategy_id, cand.strategy_version,
             cand.strategy_config_fingerprint, cand.symbol, cand.side,
             cand.generated_at_utc.isoformat(), cand.expires_at_utc.isoformat(),
             cand.evidence_hash, cand.market_snapshot_fingerprint, "{}"),
        )

    # First enqueue
    req_id1 = queue.enqueue(cand, evaluation_window="W1", policy_hash="p1", now_utc=DECISION_TIME)
    # Second enqueue with same candidate, window, and policy
    req_id2 = queue.enqueue(cand, evaluation_window="W1", policy_hash="p1", now_utc=DECISION_TIME + timedelta(seconds=1))

    assert req_id1 == req_id2

    # Exactly 1 row in queue table
    with session(db_path) as con:
        rows = con.execute("SELECT * FROM d3_requests_queue_v1 WHERE candidate_id='cand-q-001'").fetchall()
        assert len(rows) == 1
        assert rows[0]["status"] == "QUEUED"


def test_d3_evaluation_queue_caching_and_latency_separation(tmp_path: Path):
    """D3 evaluation separates queue_lag, retrieval_latency, inference_latency and caches results."""
    db_path = tmp_path / "journal.db"
    initialize(db_path)

    # Seed 2 historical setups
    policy = SimulationPolicy()
    pol_hash = policy.policy_hash()
    t_past = DECISION_TIME - timedelta(hours=2)

    with session(db_path) as con:
        for cid, r in (("cand-h1", 1.5), ("cand-h2", -1.0)):
            con.execute(
                """INSERT INTO candidate_decisions(
                    candidate_id, correlation_id, strategy_id, strategy_version,
                    strategy_config_fingerprint, symbol, side, generated_at_utc,
                    expires_at_utc, evidence_hash, market_snapshot_fingerprint, payload_json
                ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(candidate_id) DO NOTHING""",
                (cid, f"corr-{cid}", "supertrend_volume_m5", "2.0.0", "cfg-fp", "XAUUSDm", "BUY",
                 t_past.isoformat(), t_past.isoformat(), "ev", "mkt", "{}"),
            )
    for cid, r in (("cand-h1", 1.5), ("cand-h2", -1.0)):
        persist_missed_setup(db_path, MissedSetup(
            candidate_id=cid, simulation_policy_hash=pol_hash, strategy_id="supertrend_volume_m5",
            symbol="XAUUSDm", side="BUY", status=MissedSetupStatus.TP_HIT if r > 0 else MissedSetupStatus.SL_HIT,
            reason="OBSERVE_MODE", reference_entry=2740.0, stop_loss=2730.0, take_profit=2755.0,
            generated_at_utc=t_past, expires_at_utc=t_past + timedelta(hours=1),
            outcome_known_at_utc=t_past + timedelta(minutes=30), realized_r=r, pnl_net=r * 10,
        ))

    queue = D3EvaluationQueue(db_path, model_id="deepseek-reasoner-d3")
    cand = _make_cand("cand-eval-001")

    with session(db_path) as con:
        con.execute(
            """INSERT INTO candidate_decisions(
                candidate_id, correlation_id, strategy_id, strategy_version,
                strategy_config_fingerprint, symbol, side, generated_at_utc,
                expires_at_utc, evidence_hash, market_snapshot_fingerprint, payload_json
            ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(candidate_id) DO NOTHING""",
            (cand.candidate_id, cand.correlation_id, cand.strategy_id, cand.strategy_version,
             cand.strategy_config_fingerprint, cand.symbol, cand.side,
             cand.generated_at_utc.isoformat(), cand.expires_at_utc.isoformat(),
             cand.evidence_hash, cand.market_snapshot_fingerprint, "{}"),
        )

    # Enqueue at 12:00
    req_id = queue.enqueue(cand, evaluation_window="W1", policy_hash="p1", now_utc=DECISION_TIME)

    # Process 2 seconds later (simulating queue lag)
    eval_time = DECISION_TIME + timedelta(seconds=2)
    client_calls = 0

    def mock_client(payload):
        nonlocal client_calls
        client_calls += 1
        return {"action": "NO_CHANGE", "risk_multiplier": 1.0, "confidence": 0.85, "reason": "STRONG_EDGE"}

    res1 = queue.process_request(req_id, cand, now_utc=eval_time, client_fn=mock_client)

    assert client_calls == 1
    assert res1.status == "COMPLETED"
    assert res1.suggested_action == "NO_CHANGE"
    assert res1.confidence == 0.85
    assert res1.fallback_used is False
    assert res1.queue_lag_ms >= 2000  # 2s lag
    assert res1.retrieval_latency_ms >= 0
    assert res1.inference_latency_ms >= 0

    # Process second time with same inputs -> must hit cache!
    req_id2 = queue.enqueue(cand, evaluation_window="W2", policy_hash="p1", now_utc=eval_time)
    res2 = queue.process_request(req_id2, cand, now_utc=eval_time, client_fn=mock_client)

    assert client_calls == 1, "Client must NOT be called on cache hit"
    assert res2.status == "COMPLETED"
    assert res2.reason == "STRONG_EDGE"
    assert res2.inference_latency_ms == 0


def test_d3_evaluation_queue_fallback_on_error(tmp_path: Path):
    """When inference client fails or times out, queue safely falls back with VETO (fail-closed)."""
    db_path = tmp_path / "journal.db"
    initialize(db_path)

    # Seed 2 historical setups
    policy = SimulationPolicy()
    pol_hash = policy.policy_hash()
    t_past = DECISION_TIME - timedelta(hours=2)

    with session(db_path) as con:
        for cid, r in (("cand-fb1", 1.5), ("cand-fb2", -1.0)):
            con.execute(
                """INSERT INTO candidate_decisions(
                    candidate_id, correlation_id, strategy_id, strategy_version,
                    strategy_config_fingerprint, symbol, side, generated_at_utc,
                    expires_at_utc, evidence_hash, market_snapshot_fingerprint, payload_json
                ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(candidate_id) DO NOTHING""",
                (cid, f"corr-{cid}", "supertrend_volume_m5", "2.0.0", "cfg-fp", "XAUUSDm", "BUY",
                 t_past.isoformat(), t_past.isoformat(), "ev", "mkt", "{}"),
            )
    for cid, r in (("cand-fb1", 1.5), ("cand-fb2", -1.0)):
        persist_missed_setup(db_path, MissedSetup(
            candidate_id=cid, simulation_policy_hash=pol_hash, strategy_id="supertrend_volume_m5",
            symbol="XAUUSDm", side="BUY", status=MissedSetupStatus.TP_HIT if r > 0 else MissedSetupStatus.SL_HIT,
            reason="OBSERVE_MODE", reference_entry=2740.0, stop_loss=2730.0, take_profit=2755.0,
            generated_at_utc=t_past, expires_at_utc=t_past + timedelta(hours=1),
            outcome_known_at_utc=t_past + timedelta(minutes=30), realized_r=r, pnl_net=r * 10,
        ))

    queue = D3EvaluationQueue(db_path)
    cand = _make_cand("cand-fail-001")

    with session(db_path) as con:
        con.execute(
            """INSERT INTO candidate_decisions(
                candidate_id, correlation_id, strategy_id, strategy_version,
                strategy_config_fingerprint, symbol, side, generated_at_utc,
                expires_at_utc, evidence_hash, market_snapshot_fingerprint, payload_json
            ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(candidate_id) DO NOTHING""",
            (cand.candidate_id, cand.correlation_id, cand.strategy_id, cand.strategy_version,
             cand.strategy_config_fingerprint, cand.symbol, cand.side,
             cand.generated_at_utc.isoformat(), cand.expires_at_utc.isoformat(),
             cand.evidence_hash, cand.market_snapshot_fingerprint, "{}"),
        )

    req_id = queue.enqueue(cand, evaluation_window="W1", policy_hash="p1", now_utc=DECISION_TIME)

    def failing_client(payload):
        raise TimeoutError("D3_PROVIDER_TIMEOUT_5000MS")

    res = queue.process_request(req_id, cand, now_utc=DECISION_TIME, client_fn=failing_client)

    assert res.status == "FALLBACK"
    assert res.fallback_used is True
    assert res.suggested_action == "VETO"
    assert res.suggested_multiplier == 0.0
    assert "TimeoutError" in res.reason


def test_d3_observe_strategy_cannot_execute_broker_order(tmp_path: Path):
    """An observe strategy evaluated by D3 can never generate a broker order (invariant enforcement)."""
    db_path = tmp_path / "journal.db"
    from dataclasses import replace
    from test_integration_phase import _PINNED_FP
    from forex_ai.strategy.contracts import Candle
    db_path = tmp_path / "d3_obs.db"
    initialize(db_path)

    bar = Candle(DECISION_TIME - timedelta(minutes=15), 2749.0, 2751.0, 2748.5, 2750.0, 100.0)
    market = MarketSnapshot(
        symbol="XAUUSDm", captured_at_utc=DECISION_TIME, market_time_msc=int(DECISION_TIME.timestamp() * 1000),
        bid=2750.00, ask=2750.30, timeframes={"M5": TimeframeSnapshot("M5", (bar,)), "M15": TimeframeSnapshot("M15", (bar,))},
        metadata={"canonical_symbol": "XAUUSD", "broker_symbol": "XAUUSDm"},
    )
    cfg = StrategyConfig(StrategyVersion("supertrend_volume_m5", "2.0.0"), {"decision_timeframe": "M15"}, symbols=("XAUUSD",), package_fingerprint=_PINNED_FP, preset_fingerprint=_PINNED_FP)
    cand = replace(_make_cand("cand-d3-obs-001"), decision_timeframe="M15", canonical_symbol="XAUUSD", market_snapshot_fingerprint=market.decision_fingerprint, strategy_config_fingerprint=cfg.fingerprint)
    result = StrategyResult(cand, None, DecisionEvidence(("SETUP_FOUND",), {}), ())

    # Observe mode binding
    binding = StrategyBinding(
        evaluate=lambda m, c, n: result,
        config=cfg,
        run_mode=RunMode.OBSERVE,
    )

    orchestrator = DecisionOrchestrator(
        db_path=db_path,
        risk_profile=load_risk_profile(),
        strategies=(binding,),
    )
    contract = SymbolContract(
        symbol="XAUUSDm", digits=2, point=0.01, trade_tick_size=0.01, trade_contract_size=100.0,
        volume_min=0.01, volume_max=100.0, volume_step=0.01,
    )
    account = AccountSnapshot(
        login=1, server="demo", currency="USD", balance=1000, equity=1000,
        margin=0, margin_free=1000, leverage=100, captured_at_utc=DECISION_TIME,
    )
    tick = TickSnapshot(symbol="XAUUSDm", bid=2750.00, ask=2750.30, time_msc=int(DECISION_TIME.timestamp() * 1000), captured_at_utc=DECISION_TIME)
    safety = SafetySnapshot(account_fingerprint="a" * 64, contracts_fingerprint="b" * 64, reconciled=True, captured_at_utc=DECISION_TIME)
    risk_ctx = RiskContext(Decimal("1000"), (), "XAU")

    decisions = orchestrator.scan(
        market, account=account, contract=contract, tick=tick, safety=safety, risk_context=risk_ctx,
        calc_profit=lambda s, sym, v, e, sl: Decimal("10"), calc_margin=lambda s, sym, v, e: Decimal("50"),
        now_utc=DECISION_TIME,
    )

    assert len(decisions) == 1
    d = decisions[0]
    assert d.executable is False
    assert d.risk_result is None
    assert "NOT_EXECUTED_RUN_MODE" in d.blocked_reasons

    # Check that observe candidate is in missed_setups_v1 and NOT in order_intents_v1
    with session(db_path) as con:
        intents = con.execute("SELECT * FROM order_intents_v1 WHERE candidate_id='cand-d3-obs-001'").fetchall()
        assert len(intents) == 0, "Observe strategy must NEVER generate order intent in order_intents_v1"

        missed = con.execute("SELECT * FROM missed_setups_v1 WHERE candidate_id='cand-d3-obs-001'").fetchone()
        assert missed is not None
        assert missed["status"] == "WAITING_ENTRY"
