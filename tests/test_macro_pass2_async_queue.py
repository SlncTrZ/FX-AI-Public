"""Macro Pass2 P0 regression: frozen M5 evidence, async only, CAS and retry.

All tests use disposable SQLite with a fake D3 provider. Never call MT5.
"""
from datetime import datetime, timedelta, timezone
import json

from forex_ai.journal.db import initialize, session
from forex_ai.macro.two_pass import MacroFlowStore
from forex_ai.macro.pass2_advisory_queue import MacroPass2AdvisoryQueue
from forex_ai.strategy.contracts import MarketSnapshot, StrategyConfig, StrategyVersion, TimeframeSnapshot
from tests.test_macro_v2_e2e import _closed_m5_bars, _StubProvider, macro_fundamental_event_v1

UTC = timezone.utc
T = datetime(2026, 11, 11, 10, 0, tzinfo=UTC)


def _setup(tmp_path):
    db = tmp_path / "p0-macro-queue.db"
    initialize(db)
    store = MacroFlowStore(db)
    fid = store.record_pass1_asset(
        news_id="macro-p0-synthetic", asset="XAUUSD",
        published_at_utc=T - timedelta(minutes=10),
        ingested_at_utc=T - timedelta(minutes=9),
        headline="Synthetic macro catalyst", source_title="Synthetic feed",
        direction="BUY", impact_score=.90, direction_confidence=.92,
        status="REVIEWED", passed=True, reason="PASS1_APPROVED",
        model_fingerprint="fixture-pass1", latency_ms=1,
    )
    cfg = StrategyConfig(
        StrategyVersion("xauusd_m5_macro_fundamental_event", "2.0.0"),
        {"closed_m5_bars": 20, "decision_timeframe": "M5"},
        symbols=("XAUUSD",),
    )
    return db, store, fid, cfg


def _evaluate(db, cfg, *, at=T, bid=2705.0, ask=2705.5, bars_end=T):
    snapshot = MarketSnapshot(
        symbol="XAUUSDm", captured_at_utc=at,
        market_time_msc=int(at.timestamp() * 1000),
        bid=bid, ask=ask,
        timeframes={"M5": TimeframeSnapshot("M5", tuple(
            _closed_m5_bars(20, end_time=bars_end)), None)},
        spread_cost=ask - bid, context={"db_path": db},
    )
    outcome = macro_fundamental_event_v1.evaluate(snapshot, cfg, at)
    assert outcome.candidate is not None
    return outcome, snapshot


def _receipt(db, fid):
    with session(db) as con:
        row = con.execute(
            "SELECT candidate_id,snapshot_fingerprint,candles_sha256,seq,pass2_status,stage "
            "FROM macro_flows_v2 WHERE macro_flow_id=?", (fid,),
        ).fetchone()
    return dict(row)


def _enqueue(q, result, at, model="stub-d3-v2"):
    return q.enqueue(
        candidate=result.candidate, evidence=result.evidence.values,
        now_utc=at, provider_fingerprint=model, min_confidence=.5,
    )


def _audit_count(db, event):
    with session(db) as con:
        return con.execute(
            "SELECT COUNT(*) FROM audit_events WHERE event_type=?", (event,),
        ).fetchone()[0]


def test_quote_and_time_changes_do_not_invalidate_closed_bar_fingerprint(tmp_path):
    db, store, fid, cfg = _setup(tmp_path)
    first, market1 = _evaluate(db, cfg)
    row1 = _receipt(db, fid)
    second, market2 = _evaluate(db, cfg, at=T + timedelta(seconds=25),
                                bid=2705.13, ask=2705.63)
    row2 = _receipt(db, fid)
    assert market1.decision_fingerprint != market2.decision_fingerprint
    assert first.candidate.candidate_id == second.candidate.candidate_id
    assert (first.evidence.values["pass2_evidence_fingerprint"]
            == second.evidence.values["pass2_evidence_fingerprint"])
    assert row1 == row2  # No reset of cached review or macro lifecycle on live ticks.
    assert row1["snapshot_fingerprint"] == first.evidence.values["pass2_evidence_fingerprint"]
    assert row1["snapshot_fingerprint"] != market1.decision_fingerprint

    q = MacroPass2AdvisoryQueue(db)
    assert _enqueue(q, first, T)
    assert not _enqueue(q, second, T + timedelta(seconds=25))
    provider = _StubProvider({"suitability": {"choice": "SUITABLE", "confidence": .22}})
    key = q.run_once(provider=provider, now_utc=T + timedelta(seconds=30))
    assert len(provider.calls) == 1
    assert q.get(key)["status"] == "COMPLETED"
    assert _receipt(db, fid)["stage"] == "CANDIDATE_PREPARED"
    assert _receipt(db, fid)["pass2_status"] == "REVIEWED"
    assert not _enqueue(q, second, T + timedelta(seconds=35))
    assert q.run_once(provider=provider, now_utc=T + timedelta(seconds=40)) is None
    assert len(provider.calls) == 1
    assert _audit_count(db, "MACRO_PASS2_DECISION") == 1
    with session(db) as con:
        audit = json.loads(con.execute(
            "SELECT payload_json FROM audit_events WHERE event_type='MACRO_PASS2_DECISION'"
        ).fetchone()[0])
    assert audit["authority"] == "ADVISORY_ONLY"
    assert audit["execution_effect"] is False


def test_new_closed_m5_evidence_replaces_old_pending_and_reviews_once(tmp_path):
    db, store, fid, cfg = _setup(tmp_path)
    first, _ = _evaluate(db, cfg)
    q = MacroPass2AdvisoryQueue(db)
    assert _enqueue(q, first, T)
    old_sem = first.evidence.values["pass2_evidence_fingerprint"]

    next_at = T + timedelta(minutes=6)
    updated, _ = _evaluate(db, cfg, at=next_at, bars_end=T + timedelta(minutes=5))
    assert updated.candidate.candidate_id == first.candidate.candidate_id
    assert updated.evidence.values["pass2_evidence_fingerprint"] != old_sem
    assert _enqueue(q, updated, next_at)
    with session(db) as con:
        statuses = [r[0] for r in con.execute(
            "SELECT status FROM macro_pass2_advisory_queue_v1 ORDER BY enqueued_at_utc")]
    assert statuses == ["SUPERSEDED", "PENDING"]
    provider = _StubProvider({"suitability": {"choice": "NOT_SUITABLE", "confidence": .96}})
    key = q.run_once(provider=provider, now_utc=next_at + timedelta(seconds=5))
    assert q.get(key)["status"] == "COMPLETED"
    assert len(provider.calls) == 1
    assert q.run_once(provider=provider, now_utc=next_at + timedelta(seconds=6)) is None
    assert _audit_count(db, "MACRO_PASS2_DECISION") == 1


def test_stale_model_result_cannot_overwrite_new_candle_or_broker_stage(tmp_path):
    db, store, fid, cfg = _setup(tmp_path)
    first, _ = _evaluate(db, cfg)
    q = MacroPass2AdvisoryQueue(db)
    assert _enqueue(q, first, T)
    class RacingProvider(_StubProvider):
        def decide_questions(self, *, state, questions):
            _evaluate(db, cfg, at=T + timedelta(minutes=6),
                      bars_end=T + timedelta(minutes=5))
            return super().decide_questions(state=state, questions=questions)

    provider = RacingProvider({"suitability": {"choice": "SUITABLE", "confidence": .95}})
    key = q.run_once(provider=provider, now_utc=T + timedelta(seconds=30))
    assert q.get(key)["status"] == "SUPERSEDED"
    assert _receipt(db, fid)["snapshot_fingerprint"] != first.evidence.values["pass2_evidence_fingerprint"]
    assert _receipt(db, fid)["pass2_status"] is None
    assert _audit_count(db, "MACRO_PASS2_DECISION") == 0

    latest, _ = _evaluate(db, cfg, at=T + timedelta(minutes=6, seconds=30),
                          bars_end=T + timedelta(minutes=5))
    assert _enqueue(q, latest, T + timedelta(minutes=6, seconds=30))
    store.update_stage(macro_flow_id=fid, stage="ORDER_SENT",
                       reason="BROKER_SEND_OK", now_utc=T + timedelta(minutes=6, seconds=31))
    second = _StubProvider({"suitability": {"choice": "SUITABLE", "confidence": .15}})
    key2 = q.run_once(provider=second, now_utc=T + timedelta(minutes=6, seconds=32))
    assert q.get(key2)["status"] == "COMPLETED"
    assert _receipt(db, fid)["stage"] == "ORDER_SENT"  # AI audit cannot overwrite execution.


def test_unavailable_provider_retries_bounded_without_execution_authority(tmp_path):
    db, store, fid, cfg = _setup(tmp_path)
    candidate, _ = _evaluate(db, cfg)
    q = MacroPass2AdvisoryQueue(db)
    assert _enqueue(q, candidate, T)
    key = q.run_once(provider=None, now_utc=T)
    assert q.get(key)["status"] == "PENDING"
    assert q.run_once(provider=None, now_utc=T + timedelta(seconds=4)) is None
    assert q.run_once(provider=None, now_utc=T + timedelta(seconds=10)) == key
    assert q.get(key)["status"] == "PENDING"
    assert q.run_once(provider=None, now_utc=T + timedelta(seconds=40)) == key
    assert q.get(key)["status"] == "UNAVAILABLE"
    assert q.run_once(provider=None, now_utc=T + timedelta(seconds=41)) is None
    assert _audit_count(db, "MACRO_PASS2_DECISION") == 0
    with session(db) as con:
        results = [json.loads(x[0]) for x in con.execute(
            "SELECT payload_json FROM audit_events WHERE event_type='MACRO_PASS2_ASYNC_QUEUE' ORDER BY id")]
    assert [r["status"] for r in results] == [
        "PENDING", "PENDING", "PENDING", "UNAVAILABLE"
    ]
    assert all(r["authority"] == "ADVISORY_ONLY" and r["execution_effect"] is False for r in results)


def test_observation_worker_executes_macro_queue_only_on_background_loop(
    tmp_path, monkeypatch,
):
    from scripts import run_observation_worker as worker
    from types import SimpleNamespace
    import sys

    db, store, fid, cfg = _setup(tmp_path)
    candidate, _ = _evaluate(db, cfg)
    q = MacroPass2AdvisoryQueue(db)
    assert _enqueue(q, candidate, T)
    provider = _StubProvider({"suitability": {"choice": "SUITABLE", "confidence": .15}})
    provider.model = "d3-test"
    monkeypatch.setattr(worker.DecisionProvider, "from_environment", lambda: provider)
    monkeypatch.setattr(worker, "load_runtime_config", lambda: SimpleNamespace(db_path=db))
    monkeypatch.setattr(worker, "schedule_candidates", lambda *args, **kwargs: None)
    monkeypatch.setattr(worker.ObservationWorker, "run_once", lambda self: None)
    monkeypatch.setattr(worker.CandidateAdvisoryQueue, "run_once", lambda self, **kw: None)
    monkeypatch.setattr(worker.ExecutionSafetyAdvisoryQueue, "run_once", lambda self, **kw: None)
    monkeypatch.setattr(sys, "argv", ["observe", "--once"])
    # Inject fixture time without altering datetime.fromisoformat in the queue.
    import forex_ai.macro.pass2_advisory_queue as qmod
    original_run_once = qmod.MacroPass2AdvisoryQueue.run_once
    monkeypatch.setattr(
        qmod.MacroPass2AdvisoryQueue, "run_once",
        lambda self, *, provider: original_run_once(
            self, provider=provider, now_utc=T + timedelta(seconds=25)
        ),
    )
    assert worker.main() == 0
    assert _audit_count(db, "MACRO_PASS2_DECISION") == 1, (
        q.get(next(iter(_task_keys(db))))["reason_code"], len(provider.calls)
    )
    assert len(provider.calls) == 1


def _task_keys(db):
    with session(db) as con:
        return [r[0] for r in con.execute("SELECT task_key FROM macro_pass2_advisory_queue_v1")]



def test_model_rotation_does_not_mislabel_a_cached_review(tmp_path):
    db, store, fid, cfg = _setup(tmp_path)
    candidate, _ = _evaluate(db, cfg)
    q = MacroPass2AdvisoryQueue(db)
    assert _enqueue(q, candidate, T, model="d3-old")
    new_model = _StubProvider({"suitability": {"choice": "SUITABLE", "confidence": .84}})
    new_model.fingerprint = "d3-new"
    old_task = q.run_once(provider=new_model, now_utc=T+timedelta(seconds=1))
    assert q.get(old_task)["status"] == "SUPERSEDED"
    assert q.get(old_task)["reason_code"] == "PROVIDER_FINGERPRINT_CHANGED"
    assert len(new_model.calls) == 0
    assert _enqueue(q, candidate, T+timedelta(seconds=2), model="d3-new")
    new_task = q.run_once(provider=new_model, now_utc=T+timedelta(seconds=3))
    assert new_task != old_task
    assert q.get(new_task)["status"] == "COMPLETED"
    assert len(new_model.calls) == 1
    assert _audit_count(db, "MACRO_PASS2_DECISION") == 1
