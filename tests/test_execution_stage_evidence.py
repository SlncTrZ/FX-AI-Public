"""Candidate-linked execution stage evidence, 2026-11-07 00:20."""
import json
from dataclasses import replace
from decimal import Decimal
import pytest

from test_gate3_execution import (
    NOW, armed_service, approved_risk_result, constants,
    order_check_passed, MT5RetcodeClassifier,
)
from forex_ai.execution.state import ExecutionState
from forex_ai.journal.db import session


def test_successful_send_records_owner_and_fresh_risk_evidence(tmp_path):
    service, db = armed_service(tmp_path)
    item = service.create_intent(approved_risk_result(), now_utc=NOW)
    service.preflight(item.intent_id, now_utc=NOW, request={},
                      check=lambda _: {'retcode': 0}, is_passed=order_check_passed)
    service.send_once(item.intent_id, now_utc=NOW, request={},
                      send=lambda _: {'retcode': 10009, 'order': 701, 'volume': 0.1},
                      classify=MT5RetcodeClassifier(constants()).classify,
                      fresh_revalidate=lambda _: approved_risk_result(item.candidate_id),
                      final_check=lambda _: {'retcode': 0},
                      is_final_check_passed=order_check_passed)
    with session(db) as con:
        rows = con.execute("SELECT payload_json FROM audit_events WHERE event_type='EXECUTION_STAGE_DECISION' AND entity_id=? ORDER BY id", (item.intent_id,)).fetchall()
    events = [json.loads(row[0]) for row in rows]
    assert [(event['stage'], event['status']) for event in events] == [
        ('owner', 'passed'), ('fresh', 'passed')]
    assert all(event['candidate_id'] == item.candidate_id for event in events)


def test_fresh_risk_exception_records_unknown_not_passed(tmp_path):
    service, db = armed_service(tmp_path)
    item = service.create_intent(approved_risk_result(), now_utc=NOW)
    service.preflight(item.intent_id, now_utc=NOW, request={},
                      check=lambda _: {'retcode': 0}, is_passed=order_check_passed)
    sends = []
    def unavailable(_):
        raise RuntimeError('private diagnostic must not enter telemetry')
    service.send_once(item.intent_id, now_utc=NOW, request={},
                      send=lambda payload: sends.append(payload),
                      classify=MT5RetcodeClassifier(constants()).classify,
                      fresh_revalidate=unavailable,
                      final_check=lambda _: {'retcode': 0},
                      is_final_check_passed=order_check_passed)
    with session(db) as con:
        rows = con.execute("SELECT payload_json FROM audit_events WHERE event_type='EXECUTION_STAGE_DECISION' AND entity_id=? ORDER BY id", (item.intent_id,)).fetchall()
    events = [json.loads(row[0]) for row in rows]
    assert [(event['stage'], event['status']) for event in events] == [
        ('owner', 'passed'), ('fresh', 'unknown')]
    assert not sends
    assert 'private diagnostic' not in str(events)


def test_fresh_risk_rejection_records_blocked_and_never_sends(tmp_path):
    service, db = armed_service(tmp_path)
    item = service.create_intent(approved_risk_result(), now_utc=NOW)
    service.preflight(item.intent_id, now_utc=NOW, request={},
                      check=lambda _: {'retcode': 0}, is_passed=order_check_passed)
    fresh = replace(approved_risk_result(item.candidate_id), expires_at_utc=NOW)
    sends = []
    service.send_once(item.intent_id, now_utc=NOW, request={},
                      send=lambda payload: sends.append(payload),
                      classify=MT5RetcodeClassifier(constants()).classify,
                      fresh_revalidate=lambda _: fresh,
                      final_check=lambda _: {'retcode': 0},
                      is_final_check_passed=order_check_passed)
    with session(db) as con:
        rows = con.execute("SELECT payload_json FROM audit_events WHERE event_type='EXECUTION_STAGE_DECISION' AND entity_id=? ORDER BY id", (item.intent_id,)).fetchall()
    events = [json.loads(row[0]) for row in rows]
    assert events[-1]['stage'] == 'fresh'
    assert events[-1]['status'] == 'blocked'
    assert not sends


def test_fresh_risk_rejection_persists_reason_and_reason_codes(tmp_path):
    # Regression (2026-11-19): a fresh-stage rejection must persist its reason
    # and the engine reason_codes in the EXECUTION_STAGE_DECISION payload, so a
    # later FRESH_RISK_REJECTED (e.g. intent-9) is diagnosable from the audit row.
    service, db = armed_service(tmp_path)
    item = service.create_intent(approved_risk_result(), now_utc=NOW)
    service.preflight(item.intent_id, now_utc=NOW, request={},
                      check=lambda _: {'retcode': 0}, is_passed=order_check_passed)
    fresh = replace(approved_risk_result(item.candidate_id), approved=False,
                    reason_codes=("MIN_VOLUME_EXCEEDS_RISK", "PER_TRADE_RISK_LIMIT"))
    sends = []
    service.send_once(item.intent_id, now_utc=NOW, request={},
                      send=lambda payload: sends.append(payload),
                      classify=MT5RetcodeClassifier(constants()).classify,
                      fresh_revalidate=lambda _: fresh,
                      final_check=lambda _: {'retcode': 0},
                      is_final_check_passed=order_check_passed)
    with session(db) as con:
        rows = con.execute("SELECT payload_json FROM audit_events WHERE event_type='EXECUTION_STAGE_DECISION' AND entity_id=? ORDER BY id", (item.intent_id,)).fetchall()
    events = [json.loads(row[0]) for row in rows]
    assert events[-1]['stage'] == 'fresh'
    assert events[-1]['status'] == 'blocked'
    assert events[-1]['reason'] == 'FRESH_RISK_REJECTED'
    assert events[-1]['details']['reason_codes'] == ["MIN_VOLUME_EXCEEDS_RISK", "PER_TRADE_RISK_LIMIT"]
    assert not sends


def test_fresh_volume_drift_records_passed_and_sends(tmp_path):
    # Under SSOT-02 / Runtime Policy, approved lot is immutable at fresh
    # dispatch: a changed volume is rejected (FRESH_VOLUME_CHANGED), while
    # same-volume fresh market repricing within reserved envelope passes.
    service, db = armed_service(tmp_path)
    item = service.create_intent(approved_risk_result(), now_utc=NOW)
    service.preflight(item.intent_id, now_utc=NOW, request={},
                      check=lambda _: {'retcode': 0}, is_passed=order_check_passed)
    drifted = replace(approved_risk_result(item.candidate_id), normalized_volume=Decimal('0.09'))
    sends = []

    def capture_send(payload):
        sends.append(payload)
        return {'retcode': 10009}

    rejected = service.send_once(item.intent_id, now_utc=NOW, request={},
                                 send=capture_send,
                                 classify=MT5RetcodeClassifier(constants()).classify,
                                 fresh_revalidate=lambda _: drifted,
                                 final_check=lambda _: {'retcode': 0},
                                 is_final_check_passed=order_check_passed,
                                 is_market_request=True)
    assert rejected.state is ExecutionState.REJECTED
    assert rejected.last_reason == 'FRESH_VOLUME_CHANGED'
    assert len(sends) == 0

    item2 = service.create_intent(approved_risk_result('candidate-d3'), now_utc=NOW)
    service.preflight(item2.intent_id, now_utc=NOW, request={},
                      check=lambda _: {'retcode': 0}, is_passed=order_check_passed)
    repriced = replace(approved_risk_result(item2.candidate_id), executable_entry=Decimal('1.1005'))
    result = service.send_once(item2.intent_id, now_utc=NOW, request={},
                               send=capture_send,
                               classify=MT5RetcodeClassifier(constants()).classify,
                               fresh_revalidate=lambda _: repriced,
                               final_check=lambda _: {'retcode': 0},
                               is_final_check_passed=order_check_passed,
                               is_market_request=True)
    with session(db) as con:
        rows = con.execute("SELECT payload_json FROM audit_events WHERE event_type='EXECUTION_STAGE_DECISION' AND entity_id=? ORDER BY id", (item2.intent_id,)).fetchall()
    events = [json.loads(row[0]) for row in rows]
    assert events[-1]['stage'] == 'fresh'
    assert events[-1]['status'] == 'passed'
    assert len(sends) == 1
    assert result.state is ExecutionState.ACCEPTED


def test_owner_guard_failure_records_blocked_without_sending(tmp_path):
    from forex_ai.integration.execution import ExecutionDisarmed

    service, db = armed_service(tmp_path)
    item = service.create_intent(approved_risk_result(), now_utc=NOW)
    service.preflight(item.intent_id, now_utc=NOW, request={},
                      check=lambda _: {'retcode': 0}, is_passed=order_check_passed)
    service.execution_enabled = False
    sends = []
    with pytest.raises(ExecutionDisarmed):
        service.send_once(item.intent_id, now_utc=NOW, request={},
                          send=lambda payload: sends.append(payload),
                          classify=MT5RetcodeClassifier(constants()).classify,
                          fresh_revalidate=lambda _: approved_risk_result(item.candidate_id),
                          final_check=lambda _: {'retcode': 0},
                          is_final_check_passed=order_check_passed)
    with session(db) as con:
        row = con.execute("SELECT payload_json FROM audit_events WHERE event_type='EXECUTION_STAGE_DECISION' AND entity_id=? ORDER BY id DESC LIMIT 1", (item.intent_id,)).fetchone()
    assert row is not None
    event = json.loads(row[0])
    assert (event['stage'], event['status']) == ('owner', 'blocked')
    assert not sends


def test_owner_race_after_final_check_overrides_earlier_pass(tmp_path):
    from forex_ai.integration.execution import ExecutionDisarmed
    service, db = armed_service(tmp_path)
    item = service.create_intent(approved_risk_result(), now_utc=NOW)
    service.preflight(item.intent_id, now_utc=NOW, request={},
                      check=lambda _: {'retcode': 0}, is_passed=order_check_passed)
    sends = []
    def disarm(_):
        service.execution_enabled = False
        return {'retcode': 0}
    try:
        service.send_once(item.intent_id, now_utc=NOW, request={},
                          send=lambda payload: sends.append(payload),
                          classify=MT5RetcodeClassifier(constants()).classify,
                          fresh_revalidate=lambda _: approved_risk_result(item.candidate_id),
                          final_check=disarm, is_final_check_passed=order_check_passed)
    except ExecutionDisarmed:
        pass
    with session(db) as con:
        events = [json.loads(row[0]) for row in con.execute(
            "SELECT payload_json FROM audit_events WHERE event_type='EXECUTION_STAGE_DECISION' AND entity_id=? ORDER BY id", (item.intent_id,))]
    assert [e['status'] for e in events if e['stage'] == 'owner'][-1] == 'blocked'
    assert not sends
