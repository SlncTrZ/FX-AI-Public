"""Initial preflight denial must close through the atomic unsent path."""
from tests.test_gate3_execution import NOW, armed_service, approved_risk_result
from forex_ai.journal.integration_repository import has_proven_unsent_rejection


def test_initial_preflight_denial_records_atomic_unsent_proof(tmp_path):
    service, db = armed_service(tmp_path)
    service.bound_account_fingerprint = "fixture-account"
    intent = service.create_intent(approved_risk_result(), now_utc=NOW)
    result = service.preflight(intent.intent_id, now_utc=NOW, request={},
        check=lambda _: {"retcode": 10016}, is_passed=lambda _: False)
    assert result.state.value == "REJECTED"
    assert has_proven_unsent_rejection(db, account_fingerprint="fixture-account", intent_id=intent.intent_id)
    service.reconcile(intent.intent_id, now_utc=NOW, observed_at_utc=NOW,
        observed_account_fingerprint="fixture-account", orders=(), deals=(),
        positions=(), pending_orders=())
    from forex_ai.journal.integration_repository import load_fill_risk_blockers
    assert load_fill_risk_blockers(db, account_fingerprint="fixture-account") == ()


def test_preflight_rejection_write_failure_rolls_back_terminal_state(tmp_path):
    import pytest
    from forex_ai.journal.db import session
    service, db = armed_service(tmp_path)
    service.bound_account_fingerprint = "fixture-account"
    intent = service.create_intent(approved_risk_result(), now_utc=NOW)
    with session(db) as con:
        con.execute("CREATE TRIGGER reject_proof BEFORE INSERT ON execution_unsent_rejection_proofs_v1 "
                    "BEGIN SELECT RAISE(ABORT,'proof write failed'); END")
    with pytest.raises(Exception, match="proof write failed"):
        service.preflight(intent.intent_id, now_utc=NOW, request={},
            check=lambda _: {"retcode": 10016}, is_passed=lambda _: False)
    assert service.repository.get(intent.intent_id).state.value == "RISK_APPROVED"
    with session(db) as con:
        assert con.execute("SELECT state FROM risk_reservations_v1 WHERE candidate_id=?",
                           (intent.candidate_id,)).fetchone()[0] == "PENDING"
