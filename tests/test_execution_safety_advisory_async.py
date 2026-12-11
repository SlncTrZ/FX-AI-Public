"""Async D3 advisory regression: local SQLite fixtures only; never sends orders."""
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json

import pytest

from forex_ai.advisory.decision_provider import SafetyVerdict, _snapshot
from forex_ai.advisory.execution_safety_advisory import ExecutionSafetyAdvisoryQueue
from forex_ai.journal.db import initialize, session
from tests.test_gate3_execution import intent

UTC = timezone.utc
T = datetime(2026, 9, 3, 8, 0, tzinfo=UTC)


def _queue(tmp_path, *, intent_id="intent-async"):
    db = tmp_path / "async_advisory.db"
    initialize(db)
    q = ExecutionSafetyAdvisoryQueue(db)
    order = intent(intent_id=intent_id)
    return q, db, order


def test_async_safety_verdict_is_telemetry_only_and_enqueue_is_idempotent(tmp_path):
    q, db, order = _queue(tmp_path)
    request = {"action": 1, "symbol": order.symbol, "volume": 0.1,
               "sl": 1.09, "tp": 1.12, "comment": "DO_NOT_PERSIST",
               "magic": 260904, "api_key": "DO_NOT_PERSIST"}
    context = {"strategy_id": "fixture", "bid": 1.1, "ask": 1.1001,
               "spread_points": 10, "password": "DO_NOT_PERSIST"}
    assert q.enqueue(order, request, context=context, now_utc=T) is True
    assert q.enqueue(order, request, context=context, now_utc=T) is False

    with session(db) as con:
        raw = con.execute("SELECT input_json FROM execution_safety_advisory_v1").fetchone()[0]
    assert "DO_NOT_PERSIST" not in raw
    assert "magic" not in raw and "api_key" not in raw
    captured = json.loads(raw)
    assert captured["request"]["sl"] == "1.09"
    assert captured["context"]["captured_at_utc"] == T.isoformat()
    assert captured["intent"]["created_at_utc"] == T.isoformat()

    class RejectingProvider:
        def __call__(self, frozen, frozen_request, *, context=None):
            assert frozen.candidate_id == order.candidate_id
            assert frozen_request["symbol"] == order.symbol
            assert context["strategy_id"] == "fixture"
            return SafetyVerdict(False, "D3_MODEL_REJECT", "test-model", 7500,
                                 "a" * 64, confidence=0.31, threshold=0.8)

    assert q.run_once(provider=RejectingProvider(), now_utc=T + timedelta(seconds=10)) == order.intent_id
    assert q.run_once(provider=RejectingProvider(), now_utc=T + timedelta(seconds=11)) is None
    result = q.get(order.intent_id)
    assert result["status"] == "COMPLETED"
    assert result["decision"] == "BLOCK"
    assert result["confidence"] == .31
    with session(db) as con:
        audits = [json.loads(x[0]) for x in con.execute(
            "SELECT payload_json FROM audit_events WHERE event_type='EXECUTION_SAFETY_ADVISORY_ASSESSMENT'"
        )]
        assert [x["status"] for x in audits] == ["PENDING", "COMPLETED"]
        assert all(x["authority"] == "ADVISORY_ONLY" and x["execution_effect"] is False for x in audits)
        assert con.execute("SELECT COUNT(*) FROM execution_broker_events_v1").fetchone()[0] == 0
        assert con.execute("SELECT COUNT(*) FROM order_intents_v1").fetchone()[0] == 0


def test_async_safety_timeout_retry_does_not_fabricate_authorization(tmp_path):
    q, db, order = _queue(tmp_path)
    assert q.enqueue(order, {}, now_utc=T)
    # An unavailable model is never a deterministic veto or an assumed ALLOW.
    assert q.run_once(provider=None, now_utc=T) == order.intent_id
    assert q.get(order.intent_id)["status"] == "PENDING"
    assert q.run_once(provider=None, now_utc=T + timedelta(seconds=5)) is None
    assert q.run_once(provider=None, now_utc=T + timedelta(seconds=10)) == order.intent_id
    assert q.run_once(provider=None, now_utc=T + timedelta(seconds=40)) == order.intent_id
    assert q.get(order.intent_id)["status"] == "UNAVAILABLE"
    assert q.get(order.intent_id)["confidence"] is None
    with session(db) as con:
        statuses = [json.loads(x[0])["status"] for x in con.execute(
            "SELECT payload_json FROM audit_events WHERE event_type='EXECUTION_SAFETY_ADVISORY_ASSESSMENT' ORDER BY id"
        )]
    assert statuses == ["PENDING", "PENDING", "PENDING", "UNAVAILABLE"]


def test_async_snapshot_uses_capture_time_for_age_not_worker_delay(tmp_path):
    q, db, order = _queue(tmp_path)
    created = order.created_at_utc
    q.enqueue(order, {"symbol": order.symbol}, now_utc=created + timedelta(seconds=4))
    with session(db) as con:
        data = json.loads(con.execute("SELECT input_json FROM execution_safety_advisory_v1").fetchone()[0])
    from types import SimpleNamespace
    frozen = SimpleNamespace(**{**data["intent"], "created_at_utc": created})
    snapshot = _snapshot(frozen, data["request"], data["context"])
    assert snapshot["age_seconds"] == 4


def test_observation_worker_consumes_async_execution_safety_queue(tmp_path, monkeypatch):
    from scripts import run_observation_worker as worker
    from types import SimpleNamespace
    import sys

    q, db, order = _queue(tmp_path)
    q.enqueue(order, {"symbol": order.symbol}, now_utc=T)
    class Provider:
        model = "test-d3"

        def __call__(self, frozen, request, *, context=None):
            return SafetyVerdict(True, "D3_EXECUTE_PASS", "observer-fp", 12, "b"*64,
                                 confidence=.9, threshold=.8)
    monkeypatch.setattr(worker.DecisionProvider, "from_environment", lambda: Provider())
    monkeypatch.setattr(worker, "load_runtime_config", lambda: SimpleNamespace(db_path=db))
    monkeypatch.setattr(worker, "schedule_candidates", lambda *a, **kw: None)
    monkeypatch.setattr(worker.ObservationWorker, "run_once", lambda self: None)
    monkeypatch.setattr(sys, "argv", ["observe", "--once"])
    assert worker.main() == 0
    assert q.get(order.intent_id)["status"] == "COMPLETED"
    assert q.get(order.intent_id)["decision"] == "ALLOW"



def test_execution_send_does_not_wait_for_ai_or_accept_ai_authority(tmp_path):
    """Real GuardedExecutionService path: no AI network/decision on dispatch."""
    from dataclasses import replace
    from forex_ai.execution.mt5 import MT5RetcodeClassifier, order_check_passed
    from forex_ai.execution.state import ExecutionState
    from forex_ai.journal.integration_repository import TradingControlState, save_trading_control
    from tests.test_gate3_execution import approved_risk_result, armed_service, constants

    service, db = armed_service(tmp_path)
    now = datetime.now(UTC)
    save_trading_control(db, TradingControlState(
        armed=True, arm_expires_at_utc=now + timedelta(hours=1),
        kill_switch=False, maintenance_mode=False, reason="TEST_ARM",
    ))
    fresh = __import__("dataclasses").replace(
        approved_risk_result("candidate-d3"),
        expires_at_utc=now + timedelta(minutes=30),
    )
    ai_calls = []
    service.require_safety_gate = False
    service.safety_gate = lambda *_: ai_calls.append("CALLED")
    prepared = service.create_intent(fresh, now_utc=now)
    request = {"action": 1}
    prepared = service.preflight(
        prepared.intent_id, now_utc=now, request=request,
        check=lambda _: {"retcode": 0}, is_passed=order_check_passed,
    )
    assert prepared.state is ExecutionState.PREFLIGHT_PASSED
    calls = []
    outcome = service.send_once(
        prepared.intent_id, now_utc=now, request=request,
        send=lambda _: (calls.append("ORDER_SEND") or {"retcode": 10009, "order": 1001}),
        classify=MT5RetcodeClassifier(constants()).classify,
        fresh_revalidate=lambda _: (calls.append("FRESH_RISK") or fresh),
        final_check=lambda _: {"retcode": 0},
        is_final_check_passed=order_check_passed,
    )
    assert outcome.state is ExecutionState.ACCEPTED
    assert calls == ["FRESH_RISK", "ORDER_SEND"]
    assert ai_calls == []
    with session(db) as con:
        assert con.execute(
            "SELECT COUNT(*) FROM audit_events WHERE event_type='AI_SAFETY_GATE_DECISION'"
        ).fetchone()[0] == 0
