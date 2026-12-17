"""Candidate-linked execution stage evidence, 2026-11-07 00:20."""
import json
from dataclasses import replace
from datetime import timedelta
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
        ('owner', 'passed'), ('fresh', 'passed'), ('fresh_reservation', 'passed')]
    assert all(event['candidate_id'] == item.candidate_id for event in events)
    assert events[1]["details"]["fresh_risk_evidence"]["evaluation"] == "NOT_AVAILABLE"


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
                    reason_codes=("MIN_VOLUME_EXCEEDS_RISK", "PER_TRADE_RISK_LIMIT"),
                    fresh_risk_evidence={"schema": "fxai.fresh-risk.v1", "fresh_projected_loss": "78.38",
                                         "risk_veto_triggers": ["HARD_PER_TRADE_CEILING"]})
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
    assert events[-1]['details']['fresh_risk_evidence'] == fresh.fresh_risk_evidence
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
    assert [(e['stage'], e['status']) for e in events][-2:] == [
        ('fresh', 'passed'), ('fresh_reservation', 'passed')]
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


@pytest.mark.parametrize(("mode", "reason", "excess"), [
    ("cap", "PER_TRADE_RISK_LIMIT", "0.01"),
    ("wrong_account", "CAPACITY_ACCOUNT_MISMATCH", None),
    ("wrong_currency", "CAPACITY_ACCOUNT_MISMATCH", None),
    ("stale", "CAPACITY_EVIDENCE_STALE", None),
    ("wrong_profile", "CAPACITY_RISK_PROFILE_MISMATCH", None),
    ("unavailable", "CAPACITY_EVIDENCE_UNAVAILABLE", None),
    ("private_exception", "RESERVATION_REASON_UNAVAILABLE", None),
])
def test_fresh_pricing_pass_is_not_successful_reservation(tmp_path, mode, reason, excess):
    from forex_ai.risk.exposure_capacity import CapacityEvidence

    service, db = armed_service(tmp_path)
    item = service.create_intent(approved_risk_result(), now_utc=NOW)
    service.preflight(item.intent_id, now_utc=NOW, request={},
                      check=lambda _: {'retcode': 0}, is_passed=order_check_passed)
    fresh = replace(approved_risk_result(item.candidate_id),
                    projected_loss_account_currency=Decimal("10.01"),
                    risk_budget=Decimal("20"))
    capacity = CapacityEvidence(
        account_fingerprint="private-other-account" if mode == "wrong_account" else "fixture-account",
        currency="EUR" if mode == "wrong_currency" else "USD",
        captured_at=NOW - timedelta(seconds=1),
        expires_at=NOW if mode == "stale" else NOW + timedelta(seconds=30),
        profile_fingerprint="wrong" if mode == "wrong_profile" else fresh.risk_profile_fingerprint,
        equity=Decimal("1000"), total_budget=Decimal("100"), correlated_budget=Decimal("100"),
        max_orders=10, margin_free=Decimal("1000"), min_margin_reserve=Decimal("100"),
        hard_trade_budget=Decimal("10"), exposures=(),
    )

    def snapshot():
        if mode == "private_exception":
            raise ValueError("secret external error not for telemetry")
        return None if mode == "unavailable" else capacity

    sends = []
    result = service.send_once(
        item.intent_id, now_utc=NOW, request={}, send=lambda payload: sends.append(payload),
        classify=MT5RetcodeClassifier(constants()).classify, fresh_revalidate=lambda _: fresh,
        final_check=lambda _: {'retcode': 0}, is_final_check_passed=order_check_passed,
        is_market_request=True, fresh_capacity=snapshot,
    )
    assert result.state is ExecutionState.REJECTED and not sends
    assert result.last_reason == ("secret external error not for telemetry" if mode == "private_exception" else reason)
    with session(db) as con:
        events = [json.loads(row[0]) for row in con.execute(
            "SELECT payload_json FROM audit_events WHERE event_type='EXECUTION_STAGE_DECISION' "
            "AND entity_id=? ORDER BY id", (item.intent_id,))]
    engine, reservation = events[-2:]
    assert (engine["stage"], engine["status"]) == ("fresh", "passed")
    assert reservation["stage"] == "fresh_reservation" and reservation["status"] == "blocked"
    assert reservation["reason"] == reason
    assert reservation["details"]["capacity_hard_cap_excess"] == excess
    assert "private-other-account" not in str(events) and "secret external error" not in str(events)


def test_candidate_expires_while_refreshing_without_send(tmp_path, monkeypatch):
    service, db = armed_service(tmp_path)
    item = service.create_intent(approved_risk_result(), now_utc=NOW)
    service.preflight(item.intent_id, now_utc=NOW, request={},
                      check=lambda _: {'retcode': 0}, is_passed=order_check_passed)
    expiry = NOW + timedelta(seconds=10)
    monotonic_values = iter((0, 1, 11))
    monkeypatch.setattr(service, "_candidate_expiry", lambda _: expiry)
    monkeypatch.setattr("forex_ai.integration.execution.monotonic", lambda: next(monotonic_values))
    sends = []
    result = service.send_once(
        item.intent_id, now_utc=NOW, request={}, send=lambda payload: sends.append(payload),
        classify=MT5RetcodeClassifier(constants()).classify,
        fresh_revalidate=lambda _: approved_risk_result(item.candidate_id),
        final_check=lambda _: {'retcode': 0}, is_final_check_passed=order_check_passed,
    )
    assert result.state is ExecutionState.REJECTED and result.last_reason == "CANDIDATE_EXPIRED"
    assert not sends
    with session(db) as con:
        event = json.loads(con.execute(
            "SELECT payload_json FROM audit_events WHERE event_type='EXECUTION_STAGE_DECISION' "
            "AND entity_id=? ORDER BY id DESC LIMIT 1", (item.intent_id,),
        ).fetchone()[0])
    assert (event["stage"], event["status"], event["reason"]) == ("fresh", "blocked", "CANDIDATE_EXPIRED")


def test_new_reservation_audit_failure_does_not_change_send(tmp_path, monkeypatch):
    service, _ = armed_service(tmp_path)
    item = service.create_intent(approved_risk_result(), now_utc=NOW)
    service.preflight(item.intent_id, now_utc=NOW, request={},
                      check=lambda _: {'retcode': 0}, is_passed=order_check_passed)
    original = service._audit_execution_stage

    def audit(intent, stage, status, **details):
        if stage == "fresh_reservation":
            raise RuntimeError("fixture audit failure")
        return original(intent, stage, status, **details)

    monkeypatch.setattr(service, "_audit_execution_stage", audit)
    sends = []

    def send(payload):
        sends.append(payload)
        return {'retcode': 10009, 'order': 701, 'volume': 0.1}

    result = service.send_once(
        item.intent_id, now_utc=NOW, request={}, send=send,
        classify=MT5RetcodeClassifier(constants()).classify,
        fresh_revalidate=lambda _: approved_risk_result(item.candidate_id),
        final_check=lambda _: {'retcode': 0}, is_final_check_passed=order_check_passed,
    )
    assert result.state is ExecutionState.ACCEPTED and len(sends) == 1
