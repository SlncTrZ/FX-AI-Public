"""Isolated audit regressions: temporary SQLite only; no broker or providers."""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from forex_ai.journal.db import initialize, session
from forex_ai.macro.two_pass import MacroFlowStore, evaluate_macro_pass2_suitability

UTC = timezone.utc
NOW = datetime(2026, 11, 14, tzinfo=UTC)

@pytest.fixture(autouse=True)
def deny_network(monkeypatch):
    import socket
    def denied(*args, **kwargs):
        raise AssertionError("network forbidden")
    monkeypatch.setattr(socket.socket, "connect", denied)
    monkeypatch.setattr(socket, "create_connection", denied)


def worker_context(tmp_path):
    from forex_ai.strategy.contracts import CandidateEnvelope
    from forex_ai.journal.integration_repository import persist_candidate
    from forex_ai.advisory.d3_history import D3EvaluationQueue
    from forex_ai.runtime.observation_worker import ObservationWorker
    db = tmp_path / "worker.sqlite"
    initialize(db)
    candidate = CandidateEnvelope("c", "c", "supertrend_volume_m5", "2", "XAUUSDm", "BUY",
        100, 90, 110, NOW, int(NOW.timestamp()*1000), NOW + timedelta(hours=1), "e", "m")
    persist_candidate(db, candidate)
    queue = D3EvaluationQueue(db, model_id="model")
    rid = queue.enqueue(candidate, evaluation_window="initial", policy_hash="p", now_utc=NOW)
    worker = ObservationWorker(db, client=None, model_id="model")
    return db, candidate, queue, rid, worker


def test_work1_completion_after_lease_cannot_publish(tmp_path, monkeypatch):
    from forex_ai.advisory.d3_history import FencingError
    db, candidate, queue, rid, worker = worker_context(tmp_path)
    _, token = worker.claim(NOW)
    clock = [0.0]
    monkeypatch.setattr("forex_ai.advisory.d3_history.time.perf_counter", lambda: clock[0])
    queue.retriever = SimpleNamespace(retrieve_as_of=lambda **kw: SimpleNamespace(
        status="SUCCESS", retrieval_latency_ms=0, candidate_ids=(), winning_cases=(), losing_cases=(), all_cases=()))
    def client(payload):
        clock[0] = 61.0
        return dict(action="NO_CHANGE", risk_multiplier=1, confidence=.8)
    with pytest.raises(FencingError):
        queue.process_request(rid, candidate, now_utc=NOW, client_fn=client, fencing_token=token)
    with session(db) as con:
        assert con.execute("SELECT status FROM d3_requests_queue_v1").fetchone()[0] == "QUEUED"
        assert con.execute("SELECT COUNT(*) FROM d3_cache_v1").fetchone()[0] == 0


@pytest.mark.parametrize("status, lease", [("DONE", 60), ("RUNNING", None)])
def test_work1_requires_active_leased_job(tmp_path, status, lease):
    from forex_ai.advisory.d3_history import FencingError, D3EvaluationResult
    db, candidate, queue, rid, worker = worker_context(tmp_path)
    claimed = worker.claim(NOW)
    assert claimed is not None
    _, token = claimed
    with session(db) as con:
        con.execute("UPDATE observation_jobs_v1 SET status=?,lease_until=?", (
            status, (NOW+timedelta(seconds=lease)).isoformat() if lease else None))
    result = D3EvaluationResult(rid, "c", "NO_HISTORY", "NO_CHANGE", 1, 0, "test", "model", (), 0, 0, 0, None, False)
    with pytest.raises(FencingError):
        queue._update_queue_status(rid, result, NOW, fencing_token=token)


def test_work2_expiry_cannot_overwrite_reclaimed_completion(tmp_path, monkeypatch):
    from forex_ai.runtime import observation_worker as module
    db, candidate, queue, rid, worker = worker_context(tmp_path)
    with session(db) as con:
        con.execute("UPDATE candidate_decisions SET expires_at_utc=?", ((NOW-timedelta(seconds=1)).isoformat(),))
    original = module.load_candidate
    def reclaim(db_path, cid):
        from dataclasses import replace
        loaded = replace(original(db_path, cid), expires_at_utc=NOW-timedelta(seconds=1))
        with session(db) as con:
            con.execute("UPDATE observation_jobs_v1 SET owner='new-owner',status='DONE'")
            con.execute("UPDATE d3_requests_queue_v1 SET status='COMPLETED'")
        return loaded
    monkeypatch.setattr(module, "load_candidate", reclaim)
    worker.run_once(NOW)
    with session(db) as con:
        assert con.execute("SELECT status FROM d3_requests_queue_v1").fetchone()[0] == "COMPLETED"


def test_journal1_disjoint_windows_do_not_certify_gap(tmp_path):
    from forex_ai.journal.repository import upsert_mt5_deals
    from forex_ai.runtime.cashflow_drawdown import covered_deal_scope, CashflowReconciliationPending
    db = tmp_path / "coverage.sqlite"
    initialize(db)
    identity = (123, "test", "USD")
    start = int(NOW.timestamp())
    for window in [(start, start+300), (start+900, start+1200)]:
        upsert_mt5_deals(db, [], account_identity=identity, history_window=window)
    with session(db) as con:
        with pytest.raises(CashflowReconciliationPending):
            covered_deal_scope(con, identity, week_start=NOW, captured_at_utc=NOW+timedelta(seconds=1200))
    upsert_mt5_deals(db, [], account_identity=identity, history_window=(start+300, start+900))
    with session(db) as con:
        assert covered_deal_scope(con, identity, week_start=NOW, captured_at_utc=NOW+timedelta(seconds=1200)) == identity


@pytest.mark.parametrize("cost", [None, 0.0, .0123])
def test_cost1_measured_cache_preserves_nullable_cost(tmp_path, cost):
    db, candidate, queue, rid, worker = worker_context(tmp_path)
    queue.retriever = SimpleNamespace(retrieve_as_of=lambda **kw: SimpleNamespace(
        status="SUCCESS", retrieval_latency_ms=0, candidate_ids=(), winning_cases=(), losing_cases=(), all_cases=()))
    response = dict(action="NO_CHANGE", risk_multiplier=1, confidence=.8, cost_usd=cost)
    result = queue.process_request(rid, candidate, now_utc=NOW, client_fn=lambda payload: response)
    assert result.cost_usd == cost
    cached = queue.process_request(rid, candidate, now_utc=NOW, client_fn=lambda payload: pytest.fail("cache miss"))
    assert cached.cost_usd == cost
    queue._save_cache("direct", "model", response, NOW, cost, 0)
    with session(db) as con:
        assert con.execute("SELECT measured_cost_usd FROM d3_cache_v1 WHERE cache_key='direct'").fetchone()[0] == cost


def macro_context(tmp_path):
    db = tmp_path / "journal.sqlite"
    initialize(db)
    store = MacroFlowStore(db)
    flow = store.record_pass1_asset(news_id="news", asset="XAUUSD", published_at_utc=NOW,
        ingested_at_utc=NOW, headline="test", source_title="test", direction="BUY",
        impact_score=.9, direction_confidence=.9, status="REVIEWED", passed=True,
        reason="PASS1_APPROVED", model_fingerprint="model", latency_ms=0)
    store.record_pass2_decision(macro_flow_id=flow, candidate_id="candidate", candles_sha256="bars",
        snapshot_fingerprint="snap", verdict="SUITABLE", confidence=.8, status="REVIEWED",
        passed=True, reason="PASS2_APPROVED", model_fingerprint="model", payload_hash="payload",
        latency_ms=0, now_utc=NOW)
    candidate = SimpleNamespace(candidate_id="candidate", symbol="XAUUSD", market_snapshot_fingerprint="snap",
        side="BUY", reference_entry=100, stop_loss=90, take_profit=120)
    evidence = dict(news_id="news", macro_flow_id=flow, candles_sha256="bars")
    return db, candidate, evidence


@pytest.mark.parametrize("offset, expected", [(-61, False), (-60, True), (0, True), (1, False), (3600, False)])
def test_macro2_freshness_rejects_future(offset, expected):
    from forex_ai.macro.models import FreshnessPolicy
    assert FreshnessPolicy(ttl_seconds=60).is_fresh(NOW + timedelta(seconds=offset), NOW) is expected


def test_macro1_cache_rechecks_current_policy(tmp_path):
    db, candidate, evidence = macro_context(tmp_path)
    provider = SimpleNamespace(fingerprint="model")
    result = evaluate_macro_pass2_suitability(db_path=db, candidate=candidate, evidence_values=evidence,
        provider=provider, now_utc=NOW, min_confidence=.85)
    assert result["passed"] is False
    assert result["reason"] == "PASS2_CONFIDENCE_LOW"
    import json
    with session(db) as con:
        saved = con.execute("SELECT pass2_passed,pass2_reason FROM macro_flows_v2 WHERE candidate_id='candidate'").fetchone()
        assert tuple(saved) == (0, "PASS2_CONFIDENCE_LOW")
        audits = con.execute("SELECT COUNT(*) FROM audit_events WHERE event_type='MACRO_PASS2_DECISION'").fetchone()[0]
        last = con.execute("SELECT payload_json FROM audit_events WHERE event_type='MACRO_PASS2_DECISION' ORDER BY id DESC LIMIT 1").fetchone()[0]
        assert json.loads(last)["min_confidence"] == .85
    # Rechecking unchanged policy must not write another audit or requery the provider.
    again = evaluate_macro_pass2_suitability(db_path=db, candidate=candidate, evidence_values=evidence,
        provider=provider, now_utc=NOW, min_confidence=.85)
    assert again["passed"] is False
    with session(db) as con:
        assert con.execute("SELECT COUNT(*) FROM audit_events WHERE event_type='MACRO_PASS2_DECISION'").fetchone()[0] == audits
    # The 0.50 policy must promote previously cached 0.80 evidence exactly once.
    approved = evaluate_macro_pass2_suitability(db_path=db, candidate=candidate, evidence_values=evidence,
        provider=provider, now_utc=NOW, min_confidence=.50)
    assert approved["passed"] is True and approved["reason"] == "PASS2_APPROVED"
    with session(db) as con:
        assert con.execute("SELECT pass2_passed FROM macro_flows_v2 WHERE candidate_id='candidate'").fetchone()[0] == 1
        assert con.execute("SELECT COUNT(*) FROM audit_events WHERE event_type='MACRO_PASS2_DECISION'").fetchone()[0] == audits + 1
        last = con.execute("SELECT payload_json FROM audit_events WHERE event_type='MACRO_PASS2_DECISION' ORDER BY id DESC LIMIT 1").fetchone()[0]
        assert json.loads(last)["min_confidence"] == .50
    changed = SimpleNamespace(fingerprint="new-model", decide_questions=lambda **kw: {
        "suitability": {"choice": "NOT_SUITABLE", "confidence": .9}})
    result = evaluate_macro_pass2_suitability(db_path=db, candidate=candidate, evidence_values=evidence,
        provider=changed, now_utc=NOW)
    assert result["passed"] is False
    assert result["model_fingerprint"] == "new-model"
    result = evaluate_macro_pass2_suitability(db_path=db, candidate=candidate, evidence_values=evidence,
        provider=None, now_utc=NOW)
    assert result["passed"] is False
