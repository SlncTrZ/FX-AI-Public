"""Candidate telemetry is independent of intents, historical cases and authority."""
from datetime import datetime, timedelta, timezone
import json

from forex_ai.journal.db import initialize
from forex_ai.strategy.contracts import CandidateEnvelope


def test_observe_candidate_pending_to_measured_without_intent(tmp_path):
    from forex_ai.advisory import candidate_advisory

    db = tmp_path / "journal.db"
    initialize(db)
    now = datetime(2026, 1, 1, tzinfo=timezone.utc)
    candidate = CandidateEnvelope("observe-c", "corr", "super_nova", "1", "XAUUSD", "BUY",
                                  100, 90, 120, now, 1, now + timedelta(minutes=5), "ev", "market")
    queue = candidate_advisory.CandidateAdvisoryQueue(db)
    queue.enqueue(candidate, evidence={"reason_codes": ["SETUP"]}, now_utc=now)
    queue.enqueue(candidate, evidence={}, now_utc=now)
    pending = queue.get(candidate.candidate_id)
    assert pending["status"] == "PENDING"
    assert pending["confidence"] is None

    class Provider:
        model_name = "test-model"
        protocol_name = "decision_v1"
        fingerprint = "model-fp"

        def decide_questions(self, state, questions):
            payload = json.loads(state)
            assert payload["candidate"]["candidate_id"] == "observe-c"
            assert payload["evidence"]["reason_codes"] == ["SETUP"]
            assert "intent" not in payload
            return {"results": {"action": {"choice": "support", "confidence": 0.91}}}

    assert queue.run_once(provider=Provider(), now_utc=now) == candidate.candidate_id
    result = queue.get(candidate.candidate_id)
    assert result["status"] == "COMPLETED"
    assert result["confidence"] == 0.91
    assert result["threshold"] == 0.8
    assert result["confidence_source"] == "decision_provider.action.confidence"
    assert result["threshold_source"] == "ADVISORY_CONFIDENCE_REFERENCE"
    assert result["authority"] == "ADVISORY_ONLY"
    assert result["model_fingerprint"] == "model-fp"
    assert queue.run_once(provider=Provider(), now_utc=now) is None


def test_scan_enqueues_observe_without_calling_provider(tmp_path):
    from tests.test_run_mode_pr1 import test_observe_candidate_persisted_but_execution_blocked
    from forex_ai.journal.db import session
    test_observe_candidate_persisted_but_execution_blocked(tmp_path)
    with session(tmp_path / "test.db") as con:
        row = con.execute("SELECT payload_json FROM audit_events WHERE event_type='CANDIDATE_ADVISORY_ASSESSMENT' AND entity_id='cand-obs-001'").fetchone()
    assert row is not None
    assert json.loads(row["payload_json"])["status"] == "PENDING"
    with session(tmp_path / "test.db") as con:
        request = json.loads(con.execute("SELECT input_json FROM candidate_advisory_v1").fetchone()[0])
    assert "market_context" in request["evidence"]
    assert request["evidence"]["market_context"]["symbol"] == "XAUUSDm"


def test_worker_script_consumes_candidate_queue(tmp_path, monkeypatch):
    from types import SimpleNamespace
    import sys
    from scripts import run_observation_worker as script
    from forex_ai.advisory.candidate_advisory import CandidateAdvisoryQueue
    db = tmp_path / "worker.db"
    initialize(db)
    now = datetime.now(timezone.utc)
    c = CandidateEnvelope("worker-c", "corr", "s", "1", "XAUUSD", "BUY", 100, 90, 120,
                          now, 1, now, "ev", "market")
    queue = CandidateAdvisoryQueue(db)
    queue.enqueue(c, evidence={}, now_utc=now)

    import httpx
    from forex_ai.advisory.decision_provider import UniversalDecisionProvider
    real_client = httpx.Client

    def respond(request):
        payload = json.loads(request.content)
        assert payload["questions"]["action"]["criteria"]["insufficient"] == "Evidence inadequate"
        assert json.loads(payload["state"])["candidate"]["candidate_id"] == "worker-c"
        return httpx.Response(200, json={"results": {"action": {
            "choice": "insufficient", "confidence": 0.7}}})

    monkeypatch.setattr(httpx, "Client", lambda **kw: real_client(
        **kw, transport=httpx.MockTransport(respond)))
    provider = UniversalDecisionProvider(endpoint="https://decision.example", api_key="test-only")
    monkeypatch.setattr(sys, "argv", ["worker", "--once"])
    monkeypatch.setattr(script, "load_runtime_config", lambda: SimpleNamespace(db_path=db))
    monkeypatch.setattr(script.DecisionProvider, "from_environment", lambda: provider)
    monkeypatch.setattr(script, "schedule_candidates", lambda *a, **kw: None)
    monkeypatch.setattr(script.ObservationWorker, "run_once", lambda self: None)
    assert script.main() == 0
    result = queue.get("worker-c")
    assert result["status"] == "COMPLETED"
    assert result["decision"] == "INSUFFICIENT"
    assert result["confidence"] == 0.7


def test_unavailable_is_not_fabricated_confidence(tmp_path):
    from forex_ai.advisory.candidate_advisory import CandidateAdvisoryQueue
    db = tmp_path / "journal.db"
    initialize(db)
    now = datetime(2026, 1, 1, tzinfo=timezone.utc)
    c = CandidateEnvelope("c", "corr", "s", "1", "XAUUSD", "BUY", 100, 90, 120,
                          now, 1, now, "ev", "market")
    queue = CandidateAdvisoryQueue(db)
    queue.enqueue(c, evidence={}, now_utc=now)
    queue.run_once(provider=None, now_utc=now)
    queue.run_once(provider=None, now_utc=now + timedelta(seconds=10))
    queue.run_once(provider=None, now_utc=now + timedelta(seconds=40))
    result = queue.get("c")
    assert result["status"] == "UNAVAILABLE"
    assert result["confidence"] is None
    assert result["decision"] == "UNAVAILABLE"
    from forex_ai.journal.db import session
    with session(db) as con:
        rows = con.execute("SELECT payload_json FROM audit_events WHERE entity_id='c' ORDER BY id").fetchall()
    assert [json.loads(r["payload_json"])["status"] for r in rows] == ["PENDING", "PENDING", "PENDING", "UNAVAILABLE"]
    assert all(json.loads(r["payload_json"])["candidate_id"] == "c" for r in rows)


def test_adapter_synthesized_confidence_is_not_a_measurement(tmp_path):
    from forex_ai.advisory.candidate_advisory import CandidateAdvisoryQueue
    from forex_ai.advisory.registry import _enrich_uncalibrated_answers
    db = tmp_path / "journal.db"
    initialize(db)
    now = datetime.now(timezone.utc)
    c = CandidateEnvelope("c", "corr", "s", "1", "XAUUSD", "BUY", 100, 90, 120,
                          now, 1, now, "ev", "market")
    queue = CandidateAdvisoryQueue(db)
    queue.enqueue(c, evidence={}, now_utc=now)

    class Provider:
        model_name = protocol_name = fingerprint = "uncalibrated"

        def decide_questions(self, state, questions):
            return _enrich_uncalibrated_answers({"action": {"choice": "support"}}, questions)

    queue.run_once(provider=Provider(), now_utc=now)
    result = queue.get("c")
    assert result["status"] == "UNAVAILABLE"
    assert result["confidence"] is None


def test_oversized_market_context_is_compacted_below_d3_ceiling(tmp_path):
    from forex_ai.advisory.candidate_advisory import CandidateAdvisoryQueue, _compact_advisory_state
    from forex_ai.journal.db import session

    bars = [
        {"time": 1796600000 + i * 300, "open": 3760.1, "high": 3765.2, "low": 3758.4, "close": 3762.5, "tick_volume": 120}
        for i in range(60)
    ]
    evidence = {
        "reason_codes": ["PULLBACK_CONFIRMED"],
        "values": {"ema_fast": 3765.0},
        "market_context": {
            "symbol": "XAUUSDm",
            "bid": 3769.1,
            "ask": 3769.3,
            "closed_bars": {tf: list(bars) for tf in ("H4", "H1", "M30", "M15", "M5")},
        },
    }
    db = tmp_path / "journal.db"
    initialize(db)
    now = datetime.now(timezone.utc)
    c = CandidateEnvelope(
        "big_cand", "corr", "xauusd_h1_trend_pullback", "1.0.0", "XAUUSDm", "BUY",
        3769.188, 3714.764, 3932.461, now, 1, now + timedelta(hours=1), "ev", "market",
        decision_timeframe="H1",
    )
    queue = CandidateAdvisoryQueue(db)
    queue.enqueue(c, evidence=evidence, now_utc=now)

    with session(db) as con:
        stored = con.execute("SELECT input_json FROM candidate_advisory_v1 WHERE candidate_id='big_cand'").fetchone()[0]
    assert len(stored) <= 15000
    parsed = json.loads(stored)
    assert parsed["evidence"]["reason_codes"] == ["PULLBACK_CONFIRMED"]
    assert parsed["evidence"]["values"] == {"ema_fast": 3765.0}
    assert parsed["evidence"]["market_context"]["closed_bars_compacted"] is True
    assert len(parsed["evidence"]["market_context"]["closed_bars"]["H1"]) > 0

    seen_states = []

    class Provider:
        model_name = "d3:2b-128k"
        protocol_name = "decision_v1"
        fingerprint = "fp-1"

        def decide_questions_with_meta(self, *, state, questions):
            seen_states.append(state)
            return {"action": {"choice": "support", "confidence": 0.82}}, {
                "model": self.model_name, "protocol": self.protocol_name, "model_fingerprint": self.fingerprint,
            }

    # Also verify run_once compacts an already-persisted >35KB row.
    huge_raw = json.dumps({"candidate": json.loads(stored)["candidate"], "evidence": evidence})
    assert len(huge_raw) > 30000
    assert len(_compact_advisory_state(huge_raw)) <= 15000
    with session(db) as con:
        con.execute("UPDATE candidate_advisory_v1 SET input_json=? WHERE candidate_id='big_cand'", (huge_raw,))

    queue.run_once(provider=Provider(), now_utc=now)
    assert len(seen_states) == 1 and len(seen_states[0]) <= 15000
    res = queue.get("big_cand")
    assert res["status"] == "COMPLETED"
    assert abs(res["confidence"] - 0.82) < 1e-6
