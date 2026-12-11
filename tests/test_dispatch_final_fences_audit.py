"""Exercise actual final-send fences, 2026-11-11 10:00."""
from contextlib import nullcontext
from unittest.mock import patch
import sqlite3
import pytest
from test_gate3_execution import armed_service, approved_risk_result, NOW
from forex_ai.integration.execution import ExecutionDisarmed
from forex_ai.execution.controller import SendOutcome
from forex_ai.journal.db import session


@pytest.mark.parametrize('failure,reason', [('missing','RESERVATION_REQUIRED'),('locked','DISPATCH_CLAIM_UNAVAILABLE'),('changed','STRATEGY_PARAMETERS_CHANGED')])
def test_final_dispatch_never_invokes_send(tmp_path, failure, reason):
    svc, db = armed_service(tmp_path)
    item = svc.create_intent(approved_risk_result(), now_utc=NOW)
    svc.preflight(item.intent_id, now_utc=NOW, request={}, check=lambda _: {}, is_passed=lambda _: True)
    calls = []

    def final_check(_):
        with session(db) as con:
            if failure == 'missing':
                con.execute('DELETE FROM risk_reservations_v1 WHERE candidate_id=?', (item.candidate_id,))
            elif failure == 'changed':
                con.execute("UPDATE candidate_decisions SET strategy_config_fingerprint='old' WHERE candidate_id=?", (item.candidate_id,))
        return {}

    guard = patch('forex_ai.execution.claims.claim_dispatch', side_effect=sqlite3.OperationalError('locked')) if failure == 'locked' else nullcontext()
    with guard:
        try:
            result = svc.send_once(item.intent_id, now_utc=NOW, request={}, send=lambda _: calls.append('send'),
                classify=lambda _: SendOutcome(accepted=False), fresh_revalidate=lambda _: approved_risk_result(),
                final_check=final_check, is_final_check_passed=lambda _: True)
            assert result.last_reason == reason
        except ExecutionDisarmed as exc:
            assert str(exc) == reason
    assert calls == []
