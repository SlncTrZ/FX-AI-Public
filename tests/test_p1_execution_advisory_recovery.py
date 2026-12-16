"""P1 recovery: missing AI audit after real-style journal dispatch.

The broker callback is a local stub; all owner/ARM state is disposable SQLite.
Never infer missing pre-send market facts and never allow D3 to send/block orders.
"""
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import json

import pytest

from forex_ai.advisory.execution_safety_advisory import ExecutionSafetyAdvisoryQueue
from forex_ai.execution.mt5 import MT5RetcodeClassifier, order_check_passed
from forex_ai.execution.state import ExecutionState
from forex_ai.journal.db import session
from forex_ai.journal.integration_repository import TradingControlState, save_trading_control
from tests.test_gate3_execution import armed_service, approved_risk_result, constants

UTC = timezone.utc


def _owner(tmp_path, *, dispatched=True):
    service, db = armed_service(tmp_path)
    now = datetime.now(UTC)
    save_trading_control(db, TradingControlState(
        armed=True, arm_expires_at_utc=now + timedelta(hours=1),
        kill_switch=False, maintenance_mode=False, reason="TEST_ARM",
    ))
    approved = replace(
        approved_risk_result("candidate-d3"),
        expires_at_utc=now + timedelta(minutes=30),
    )
    created = service.create_intent(approved, now_utc=now)
    ready = service.preflight(
        created.intent_id, now_utc=now, request={"action": 1},
        check=lambda _: {"retcode": 0}, is_passed=order_check_passed,
    )
    assert ready.state is ExecutionState.PREFLIGHT_PASSED
    if dispatched:
        completed = service.send_once(
            ready.intent_id, now_utc=now,
            request={"action": 1}, send=lambda _: {"retcode": 10009, "order": 123},
            classify=MT5RetcodeClassifier(constants()).classify,
            fresh_revalidate=lambda _: approved,
            final_check=lambda _: {"retcode": 0},
            is_final_check_passed=order_check_passed,
        )
        assert completed.state is ExecutionState.ACCEPTED
    # SQLiteIntentRepository.save stamps its own wall clock. Measure recovery
    # from the persisted update, not from the start of a potentially slow dispatch.
    with session(db) as con:
        updated_at = con.execute(
            "SELECT updated_at_utc FROM order_intents_v1 WHERE intent_id=?",
            (ready.intent_id,),
        ).fetchone()[0]
    return db, ready.intent_id, datetime.fromisoformat(updated_at)


def _audit(db):
    with session(db) as con:
        return [json.loads(row[0]) for row in con.execute(
            """SELECT payload_json FROM audit_events
               WHERE event_type='EXECUTION_SAFETY_ADVISORY_ASSESSMENT' ORDER BY id"""
        )]


def test_recovery_after_broker_send_captures_gap_without_guessing_model_result(tmp_path):
    db, intent_id, now = _owner(tmp_path)
    queue = ExecutionSafetyAdvisoryQueue(db)
    # Simulates SIGKILL after send/reconciliation, before async enqueue.
    assert queue.get(intent_id) is None
    assert queue.enqueue_missing(now_utc=now + timedelta(seconds=2)) == 0
    assert queue.enqueue_missing(now_utc=now + timedelta(seconds=125)) == 1
    assert queue.enqueue_missing(now_utc=now + timedelta(seconds=128)) == 0
    received = queue.get(intent_id)
    assert received["status"] == "UNAVAILABLE"
    assert received["decision"] == "UNAVAILABLE"
    assert received["confidence"] is None
    assert received["reason_code"] == "ADVISORY_CAPTURE_MISSING_AFTER_SEND_EVENT"
    assert received["broker_send_evidence"] == "SEND_EVENT_RECORDED"
    assert received["assessment_phase"] == "ASYNC_RECOVERY_AUDIT_GAP"
    assert received["authority"] == "ADVISORY_ONLY"
    assert received["execution_effect"] is False

    with session(db) as con:
        raw = con.execute(
            "SELECT input_json FROM execution_safety_advisory_v1 WHERE intent_id=?",
            (intent_id,),
        ).fetchone()[0]
        state = con.execute(
            "SELECT state FROM order_intents_v1 WHERE intent_id=?", (intent_id,),
        ).fetchone()[0]
        send_count = con.execute(
            "SELECT COUNT(*) FROM execution_broker_events_v1 WHERE phase='SEND'"
        ).fetchone()[0]
    snapshot = json.loads(raw)
    assert snapshot["request"] == {}
    assert snapshot["context"]["captured_at_utc"] is None
    assert "bid" not in snapshot["context"] and "ask" not in snapshot["context"]
    assert "account_fingerprint" not in raw and "raw_json" not in raw
    assert state == "ACCEPTED" and send_count == 1
    assert queue.run_once(provider=lambda *_args, **_kwargs: pytest.fail(
        "RECOVERY_SHOULD_NOT_INFER_D3"
    ), now_utc=now + timedelta(minutes=2)) is None
    entries = _audit(db)
    assert len(entries) == 1
    assert entries[0]["snapshot_provenance"] == "PERSISTED_INTENT_ONLY"
    assert entries[0]["broker_send_evidence"] == "SEND_EVENT_RECORDED"
    assert entries[0]["authority"] == "ADVISORY_ONLY"
    assert entries[0]["execution_effect"] is False


def test_recovery_distinguishes_unconfirmed_dispatch_from_broker_send(tmp_path):
    db, intent_id, now = _owner(tmp_path, dispatched=False)
    q = ExecutionSafetyAdvisoryQueue(db)
    assert q.enqueue_missing(now_utc=now) == 0  # Preflight alone never proves SEND.
    with session(db) as con:
        # Journal survived the begin_send durable barrier, but broker outcome
        # was not recorded because the process crashed at the handoff.
        con.execute(
            "UPDATE order_intents_v1 SET state='SEND_STARTED' WHERE intent_id=?",
            (intent_id,),
        )
    assert q.enqueue_missing(now_utc=now + timedelta(seconds=1)) == 0
    assert q.enqueue_missing(now_utc=now + timedelta(seconds=125)) == 1
    record = q.get(intent_id)
    assert record["status"] == "UNAVAILABLE"
    assert record["reason_code"] == "ADVISORY_CAPTURE_MISSING_DISPATCH_UNKNOWN"
    assert record["broker_send_evidence"] == "NOT_VERIFIED"
    assert _audit(db)[0]["broker_send_evidence"] == "NOT_VERIFIED"
    with session(db) as con:
        assert con.execute(
            "SELECT COUNT(*) FROM execution_broker_events_v1 WHERE phase='SEND'"
        ).fetchone()[0] == 0


def test_recovery_failure_is_atomic_and_repeatable_after_journal_recovers(tmp_path, monkeypatch):
    db, intent_id, now = _owner(tmp_path)
    q = ExecutionSafetyAdvisoryQueue(db)

    def refuse_publish(*_args, **_kwargs):
        raise OSError("SIMULATED_DB_PUBLISH_UNAVAILABLE")

    with monkeypatch.context() as ctx:
        ctx.setattr(ExecutionSafetyAdvisoryQueue, "_publish", staticmethod(refuse_publish))
        with pytest.raises(OSError):
            q.enqueue_missing(now_utc=now + timedelta(seconds=125))
    # A failed journal transaction cannot leave an un-audited row.
    assert q.get(intent_id) is None
    assert _audit(db) == []
    assert q.enqueue_missing(now_utc=now + timedelta(seconds=126)) == 1
    assert len(_audit(db)) == 1
    assert q.enqueue_missing(now_utc=now + timedelta(seconds=127)) == 0


def test_already_queued_advisory_keeps_model_verdict_and_skips_recovery(tmp_path):
    db, intent_id, now = _owner(tmp_path)
    q = ExecutionSafetyAdvisoryQueue(db)
    from forex_ai.journal.integration_repository import SQLiteIntentRepository
    intent = SQLiteIntentRepository(db).get(intent_id)
    assert intent is not None
    assert q.enqueue(intent, {"symbol": intent.symbol}, now_utc=now)
    first = q.get(intent_id)
    assert first["status"] == "PENDING"
    assert q.enqueue_missing(now_utc=now + timedelta(minutes=1)) == 0
    assert q.get(intent_id) == first
    assert len(_audit(db)) == 1


def test_observation_worker_recovers_missing_dispatch_audit(tmp_path, monkeypatch):
    from scripts import run_observation_worker as worker
    from types import SimpleNamespace
    import sys

    db, intent_id, now = _owner(tmp_path)
    class StubProvider:
        model = "test-model"
    monkeypatch.setattr(worker.DecisionProvider, "from_environment",
                        lambda: StubProvider())
    monkeypatch.setattr(worker, "load_runtime_config",
                        lambda: SimpleNamespace(db_path=db))
    monkeypatch.setattr(worker, "schedule_candidates", lambda *a, **kw: None)
    monkeypatch.setattr(worker.CandidateAdvisoryQueue, "run_once",
                        lambda self, **kw: None)
    monkeypatch.setattr(worker.MacroPass2AdvisoryQueue, "run_once",
                        lambda self, **kw: None)
    monkeypatch.setattr(worker.ExecutionSafetyAdvisoryQueue, "run_once",
                        lambda self, **kw: None)
    monkeypatch.setattr(worker.ObservationWorker, "run_once",
                        lambda self: None)
    monkeypatch.setattr(sys, "argv", ["observation-worker", "--once"])
    class RecoveryClock:
        @staticmethod
        def now(_tz):
            return now + timedelta(seconds=130)
    monkeypatch.setattr(worker, "datetime", RecoveryClock)
    assert worker.main() == 0
    assert ExecutionSafetyAdvisoryQueue(db).get(intent_id)["status"] == "UNAVAILABLE"
    assert len(_audit(db)) == 1


def test_lease_expiry_recovers_crashed_inference_without_duplicate_audit(tmp_path):
    from tests.test_execution_safety_advisory_async import _queue
    from forex_ai.advisory.decision_provider import SafetyVerdict

    queue, db, intent = _queue(tmp_path, intent_id="lease-crash-p1")
    at = datetime(2026, 9, 3, 8, 0, tzinfo=UTC)
    assert queue.enqueue(intent, {"symbol": intent.symbol}, now_utc=at)
    with session(db) as con:
        con.execute(
            """UPDATE execution_safety_advisory_v1 SET owner=?,lease_until=?
               WHERE intent_id=?""",
            ("dead-worker", (at+timedelta(seconds=120)).isoformat(), intent.intent_id),
        )

    class Provider:
        calls = 0

        def __call__(self, frozen, request, *, context=None):
            self.calls += 1
            return SafetyVerdict(
                False, "MODEL_OPINION_ONLY", "synthetic-provider", 12,
                "d"*64, confidence=.15, threshold=.80,
            )

    provider = Provider()
    assert queue.run_once(provider=provider, now_utc=at+timedelta(seconds=30)) is None
    assert provider.calls == 0
    assert queue.run_once(provider=provider, now_utc=at+timedelta(seconds=121)) == intent.intent_id
    assert provider.calls == 1
    assert queue.get(intent.intent_id)["status"] == "COMPLETED"
    assert queue.get(intent.intent_id)["decision"] == "BLOCK"
    assert queue.run_once(provider=provider, now_utc=at+timedelta(seconds=125)) is None
    assert provider.calls == 1
    records = _audit(db)
    assert [x["status"] for x in records] == ["PENDING", "COMPLETED"]
    assert all(x["execution_effect"] is False for x in records)


def test_late_genuine_capture_upgrades_only_recovered_gap(tmp_path):
    from forex_ai.journal.integration_repository import SQLiteIntentRepository
    from forex_ai.advisory.decision_provider import SafetyVerdict

    db, intent_id, now = _owner(tmp_path)
    q = ExecutionSafetyAdvisoryQueue(db)
    assert q.enqueue_missing(now_utc=now + timedelta(seconds=119)) == 0
    assert q.enqueue_missing(now_utc=now + timedelta(seconds=125)) == 1
    assert q.get(intent_id)["assessment_phase"] == "ASYNC_RECOVERY_AUDIT_GAP"

    frozen = SQLiteIntentRepository(db).get(intent_id)
    assert frozen is not None
    assert q.enqueue(
        frozen, {"symbol": frozen.symbol, "volume": .1},
        context={"bid": 1.1, "ask": 1.1002},
        now_utc=now + timedelta(seconds=130),
        captured_at_utc=frozen.created_at_utc,
    ) is True
    assert q.get(intent_id)["status"] == "PENDING"
    with session(db) as con:
        raw = json.loads(con.execute(
            "SELECT input_json FROM execution_safety_advisory_v1 WHERE intent_id=?",
            (intent_id,),
        ).fetchone()[0])
    assert raw["context"]["captured_at_utc"] == frozen.created_at_utc.isoformat()
    assert raw["context"]["bid"] == "1.1"

    class Provider:
        calls = 0

        def __call__(self, *_args, **_kwargs):
            self.calls += 1
            return SafetyVerdict(
                False, "ADVISORY_OPINION_ONLY", "test-model", 15,
                "c"*64, confidence=.23, threshold=.80,
            )

    provider = Provider()
    assert q.run_once(
        provider=provider, now_utc=now + timedelta(seconds=131)
    ) == intent_id
    assert provider.calls == 1
    assert q.get(intent_id)["status"] == "COMPLETED"
    assert q.get(intent_id)["decision"] == "BLOCK"
    audit = _audit(db)
    assert [x["status"] for x in audit] == [
        "UNAVAILABLE", "PENDING", "COMPLETED",
    ]
    assert all(x["execution_effect"] is False for x in audit)
    assert q.enqueue(frozen, {"symbol": frozen.symbol}, now_utc=now) is False


def test_recovery_waits_for_last_journaled_send_even_if_intent_timestamp_old(tmp_path):
    db, intent_id, _ = _owner(tmp_path)
    q = ExecutionSafetyAdvisoryQueue(db)
    with session(db) as con:
        now = datetime.fromisoformat(con.execute(
            "SELECT timestamp_utc FROM execution_broker_events_v1 "
            "WHERE intent_id=? AND phase='SEND' ORDER BY id DESC LIMIT 1",
            (intent_id,),
        ).fetchone()[0])
        con.execute(
            "UPDATE order_intents_v1 SET updated_at_utc=? WHERE intent_id=?",
            ((now - timedelta(hours=1)).isoformat(), intent_id),
        )
    assert q.enqueue_missing(now_utc=now + timedelta(seconds=20)) == 0
    assert q.enqueue_missing(now_utc=now + timedelta(seconds=125)) == 1
    assert _audit(db)[0]["broker_send_evidence"] == "SEND_EVENT_RECORDED"
