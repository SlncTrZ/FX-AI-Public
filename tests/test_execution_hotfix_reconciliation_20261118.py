"""Execution hotfix regression: positive UNSENT proof, current risk/admission and account fences.

All fixtures are disposable SQLite. No network, MT5, or live order methods.
"""
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal as D

from forex_ai.execution.state import ExecutionState
from forex_ai.journal.db import session
from forex_ai.journal.integration_repository import (
    latest_approved_risk_result,
    load_fill_risk_blockers,
    persist_execution_broker_event,
    persist_fill_risk_reconciliation,
    persist_risk_result,
)
from forex_ai.journal.missed_tracker import persist_admissibility_decision
from tests.test_gate3_execution import NOW, armed_service, approved_risk_result


def _ghost_blocker(db, intent_id):
    return persist_fill_risk_reconciliation(
        db,
        account_fingerprint="fixture-account",
        intent_id=intent_id,
        approved_loss=None,
        actual_loss=None,
        timestamp_utc=NOW,
        evidence={"source": "test: pre-send reconciliation, no broker SEND"},
    )


def test_never_dispatched_ghost_blocker_never_vetoes_account(tmp_path):
    service, db = armed_service(tmp_path)
    service.bound_account_fingerprint = "fixture-account"
    item = service.create_intent(approved_risk_result(), now_utc=NOW)
    assert _ghost_blocker(db, item.intent_id) == "ACTUAL_FILL_RISK_UNAVAILABLE"
    # G1 (2026-11-21): the intent never dispatched (RISK_APPROVED, no
    # dispatch receipt), so its ghost fill-risk row cannot veto new entries
    # -- no unsent proof is needed to clear it.
    assert load_fill_risk_blockers(db, account_fingerprint="fixture-account") == ()
    rejected = service.reject_before_dispatch(
        item.intent_id, reason="AI_SAFETY_GATE_CONTROL_EXPIRED", now_utc=NOW
    )
    assert rejected.state is ExecutionState.REJECTED
    # The rejection + unsent proof change nothing for this row under G1;
    # the historical evidence itself is never deleted.
    assert load_fill_risk_blockers(db, account_fingerprint="fixture-account") == ()
    with session(db) as con:
        assert con.execute("SELECT COUNT(*) FROM execution_fill_risk_v1").fetchone()[0] == 1
        assert con.execute("SELECT COUNT(*) FROM execution_fill_risk_dispatch_v1").fetchone()[0] == 0
        assert con.execute("SELECT COUNT(*) FROM execution_broker_events_v1 WHERE phase='SEND'").fetchone()[0] == 0


def test_reconciliation_of_proven_unsent_rejection_does_not_invent_fill_risk(tmp_path):
    service, db = armed_service(tmp_path)
    service.bound_account_fingerprint = "fixture-account"
    item = service.create_intent(approved_risk_result(), now_utc=NOW)
    service.reject_before_dispatch(item.intent_id, reason="PRE_SEND_REJECTED", now_utc=NOW)
    service.reconcile(
        item.intent_id, now_utc=NOW, observed_at_utc=NOW,
        observed_account_fingerprint="fixture-account",
        orders=(), deals=(), positions=(), pending_orders=(),
    )
    with session(db) as con:
        assert con.execute("SELECT COUNT(*) FROM execution_fill_risk_v1").fetchone()[0] == 0
    assert load_fill_risk_blockers(db, account_fingerprint="fixture-account") == ()


def test_unsent_proof_never_hides_contradictory_broker_send(tmp_path):
    service, db = armed_service(tmp_path)
    service.bound_account_fingerprint = "fixture-account"
    item = service.create_intent(approved_risk_result(), now_utc=NOW)
    _ghost_blocker(db, item.intent_id)
    service.reject_before_dispatch(item.intent_id, reason="PRE_SEND_REJECTED", now_utc=NOW)
    assert load_fill_risk_blockers(db, account_fingerprint="fixture-account") == ()
    # A bare SEND-phase event, with the intent still REJECTED and no dispatch
    # receipt, does not re-arm the fence under G1: the fence keys on dispatch
    # state/receipt, not on broker-event rows alone.
    persist_execution_broker_event(
        db, intent_id=item.intent_id, timestamp_utc=NOW + timedelta(seconds=1),
        phase="SEND", request={"test": True}, response={"retcode": 10012},
        outcome_class="UNKNOWN",
    )
    assert load_fill_risk_blockers(db, account_fingerprint="fixture-account") == ()
    # Once reconcile observes the broker send and moves the intent to a
    # dispatched state, the contradictory send is NOT hidden: the SEND
    # transition invalidates the zero-send proof, so the row blocks again.
    with session(db) as con:
        con.execute("UPDATE order_intents_v1 SET state='SEND_STARTED' WHERE intent_id=?", (item.intent_id,))
        con.execute(
            """INSERT INTO execution_transitions_v1(intent_id,timestamp_utc,from_state,to_state,reason,payload_json)
               VALUES(?,?,?,?,?,?)""",
            (item.intent_id, (NOW + timedelta(seconds=2)).isoformat(), "REJECTED", "SEND_STARTED",
             "test: broker send observed", "{}"),
        )
    assert load_fill_risk_blockers(db, account_fingerprint="fixture-account") == (
        (item.intent_id, "ACTUAL_FILL_RISK_UNAVAILABLE"),
    )


def test_unproven_legacy_rejected_intent_no_longer_vetoes_when_never_dispatched(tmp_path):
    service, db = armed_service(tmp_path)
    item = service.create_intent(approved_risk_result(), now_utc=NOW)
    with session(db) as con:
        con.execute("UPDATE order_intents_v1 SET state='REJECTED' WHERE intent_id=?", (item.intent_id,))
    _ghost_blocker(db, item.intent_id)
    # G1 (2026-11-21): a never-dispatched intent has zero fill exposure, so
    # its ghost fill-risk row cannot veto the account -- proof or no proof.
    assert load_fill_risk_blockers(db, account_fingerprint="fixture-account") == ()
    # The fail-closed side survives: a fill-risk row whose intent row is
    # missing entirely (orphan) still blocks the account.
    assert _ghost_blocker(db, "intent-orphan") == "ACTUAL_FILL_RISK_UNAVAILABLE"
    assert load_fill_risk_blockers(db, account_fingerprint="fixture-account") == (
        ("intent-orphan", "ACTUAL_FILL_RISK_UNAVAILABLE"),
    )


def test_public_execution_denial_keeps_safe_root_cause_only():
    from tests.test_request_rejection_lifecycle import load_worker
    worker = load_worker()
    assert worker._public_execution_guard_reason(
        "ACTUAL_FILL_RISK_RECONCILIATION_REQUIRED:ACTUAL_FILL_RISK_UNAVAILABLE"
    ) == "ACTUAL_FILL_RISK_RECONCILIATION_REQUIRED:ACTUAL_FILL_RISK_UNAVAILABLE"
    assert worker._public_execution_guard_reason(
        "ACTUAL_FILL_RISK_RECONCILIATION_REQUIRED:untrusted_detail"
    ) == "ACTUAL_FILL_RISK_RECONCILIATION_REQUIRED"
    assert worker._public_execution_guard_reason(
        "account identity check failed: secret-profile-field"
    ) == "EXECUTION_GUARD_BLOCKED"


def test_unsent_proof_is_immutable_and_a_later_send_state_restores_blocker(tmp_path):
    import sqlite3
    import pytest
    service, db = armed_service(tmp_path)
    service.bound_account_fingerprint = "fixture-account"
    item = service.create_intent(approved_risk_result(), now_utc=NOW)
    _ghost_blocker(db, item.intent_id)
    service.reject_before_dispatch(item.intent_id, reason="PRE_SEND_REJECTED", now_utc=NOW)
    with pytest.raises(sqlite3.IntegrityError, match="UNSENT_REJECTION_PROOF_IMMUTABLE"):
        with session(db) as con:
            con.execute("DELETE FROM execution_unsent_rejection_proofs_v1")
    with pytest.raises(sqlite3.IntegrityError, match="UNSENT_REJECTION_PROOF_IMMUTABLE"):
        with session(db) as con:
            con.execute("UPDATE execution_unsent_rejection_proofs_v1 SET rejected_at_utc='2027-01-01'")
    with session(db) as con:
        con.execute("UPDATE order_intents_v1 SET state='SEND_STARTED' WHERE intent_id=?", (item.intent_id,))
    assert load_fill_risk_blockers(db, account_fingerprint="fixture-account") == (
        (item.intent_id, "ACTUAL_FILL_RISK_UNAVAILABLE"),
    )


def test_immutable_dispatch_approval_is_not_a_send_and_requires_unsent_proof(tmp_path):
    service, db = armed_service(tmp_path)
    service.bound_account_fingerprint = "fixture-account"
    item = service.create_intent(approved_risk_result(), now_utc=NOW)
    with session(db) as con:
        con.execute("""INSERT INTO execution_fill_risk_dispatch_v1
            (account_fingerprint,intent_id,reservation_id,timestamp_utc,approved_loss,risk_result_json)
            VALUES(?,?,?,?,?,?)""", (
                "fixture-account", item.intent_id, "reservation-1",
                NOW.isoformat(), "10", "{}",
            ))
    _ghost_blocker(db, item.intent_id)
    assert load_fill_risk_blockers(db, account_fingerprint="fixture-account")
    service.reject_before_dispatch(item.intent_id, reason="CONTROLLER_FAILED_BEFORE_SEND", now_utc=NOW)
    assert load_fill_risk_blockers(db, account_fingerprint="fixture-account") == ()


def test_same_timestamp_newest_denial_wins_idempotency_order(tmp_path):
    _service, db = armed_service(tmp_path)
    approved = approved_risk_result()
    persist_risk_result(db, approved, created_at_utc=NOW)
    denied = replace(approved, approved=False,
        safety_snapshot_fingerprint="new_same_timestamp",
        reason_codes=("PORTFOLIO_SLOT_CLAIMED",))
    persist_risk_result(db, denied, created_at_utc=NOW)
    assert latest_approved_risk_result(db, now_utc=NOW) is None


def test_latest_risk_denial_supersedes_still_valid_older_approval(tmp_path):
    _service, db = armed_service(tmp_path)
    good = approved_risk_result()
    persist_risk_result(db, good, created_at_utc=NOW)
    assert latest_approved_risk_result(db, now_utc=NOW + timedelta(seconds=2)) == good

    rejected = replace(good, approved=False,
        safety_snapshot_fingerprint="new_safety_snapshot",
        reason_codes=("RESERVATION_IDENTITY_MISMATCH",))
    persist_risk_result(db, rejected, created_at_utc=NOW + timedelta(seconds=1))
    assert latest_approved_risk_result(db, now_utc=NOW + timedelta(seconds=2)) is None


def test_latest_admission_denial_fences_approved_risk_until_fresh_admission(tmp_path):
    _service, db = armed_service(tmp_path)
    good = approved_risk_result()
    persist_risk_result(db, good, created_at_utc=NOW)
    persist_admissibility_decision(
        db, decision_id="admiss-" + good.candidate_id,
        candidate_id=good.candidate_id, run_mode="trade", admissible=False,
        reason="PASS2_CONFIDENCE_LOW", decision_time_utc=NOW + timedelta(seconds=1),
        policy_hash="test", arbitration_status="REJECTED_PASS2",
    )
    assert latest_approved_risk_result(db, now_utc=NOW + timedelta(seconds=2)) is None
    # Approval is usable only after an actual newer admission, not simply a
    # stale/unchanged risk approval being returned again.
    persist_admissibility_decision(
        db, decision_id="admiss-" + good.candidate_id,
        candidate_id=good.candidate_id, run_mode="trade", admissible=True,
        reason="APPROVED", decision_time_utc=NOW + timedelta(seconds=3),
        policy_hash="test", arbitration_status="APPROVED",
    )
    assert latest_approved_risk_result(db, now_utc=NOW + timedelta(seconds=3)) == good


def test_reconcile_preflight_passed_unsent_intent_writes_no_fill_risk(tmp_path):
    """Regression 2026-11-19: reconcile() on a PREFLIGHT_PASSED intent with no
    dispatch receipt must not manufacture an ACTUAL_FILL_RISK_UNAVAILABLE row.
    Live, that row fenced the whole account forever (intent-8648ecd8, 1622
    evidence rows, one per 15s reconcile tick) because the gate only excuses
    it for a REJECTED intent with an unsent proof."""
    from forex_ai.execution.mt5 import order_check_passed

    service, db = armed_service(tmp_path)
    service.bound_account_fingerprint = "fixture-account"
    item = service.create_intent(approved_risk_result(), now_utc=NOW)
    service.preflight(
        item.intent_id, now_utc=NOW, request={},
        check=lambda _: {"retcode": 0}, is_passed=order_check_passed,
    )
    assert service.repository.get(item.intent_id).state is ExecutionState.PREFLIGHT_PASSED
    # Reconcile ticks exactly as scripts/reconcile_execution.py does every 15s.
    for _ in range(2):
        service.reconcile(
            item.intent_id, now_utc=NOW, observed_at_utc=NOW,
            observed_account_fingerprint="fixture-account",
            orders=(), deals=(), positions=(), pending_orders=(),
        )
    with session(db) as con:
        assert con.execute("SELECT COUNT(*) FROM execution_fill_risk_v1").fetchone()[0] == 0
        assert con.execute("SELECT COUNT(*) FROM execution_fill_risk_evidence_v1").fetchone()[0] == 0
    assert load_fill_risk_blockers(db, account_fingerprint="fixture-account") == ()


def test_reconcile_presend_states_write_no_fill_risk(tmp_path):
    """INTENT_CREATED and RISK_APPROVED are pre-send too: same guard, same
    no-row outcome. Mirrors the lifecycle guard in record_guarded_readback."""
    from forex_ai.execution.mt5 import order_check_passed

    service, db = armed_service(tmp_path)
    service.bound_account_fingerprint = "fixture-account"
    item = service.create_intent(approved_risk_result(), now_utc=NOW)
    service.reconcile(
        item.intent_id, now_utc=NOW, observed_at_utc=NOW,
        observed_account_fingerprint="fixture-account",
        orders=(), deals=(), positions=(), pending_orders=(),
    )
    assert service.repository.get(item.intent_id).state is ExecutionState.RISK_APPROVED
    with session(db) as con:
        assert con.execute("SELECT COUNT(*) FROM execution_fill_risk_v1").fetchone()[0] == 0


def test_reconcile_dispatched_intent_still_measures_fill_risk(tmp_path):
    """Guard must not swallow the fail-closed path for intents that DID
    dispatch: after a mock-broker send, reconcile still persists a fill-risk
    row (UNAVAILABLE here: no broker position/deal readback in the fixture)."""
    from forex_ai.execution.mt5 import MT5RetcodeClassifier, order_check_passed
    from tests.test_gate3_execution import constants

    service, db = armed_service(tmp_path)
    service.bound_account_fingerprint = "fixture-account"
    item = service.create_intent(approved_risk_result(), now_utc=NOW)
    request = {"action": 1, "symbol": "EURUSD", "volume": 0.1}
    service.preflight(
        item.intent_id, now_utc=NOW, request=request,
        check=lambda _: {"retcode": 0, "comment": "Done"}, is_passed=order_check_passed,
    )
    sent = service.send_once(
        item.intent_id, now_utc=NOW, request=request,
        send=lambda _: {"retcode": 10009, "order": 701, "deal": 702, "volume": 0.1},
        classify=MT5RetcodeClassifier(constants()).classify,
        fresh_revalidate=lambda _: approved_risk_result(item.candidate_id),
        final_check=lambda _: {"retcode": 0, "comment": "Done"},
        is_final_check_passed=order_check_passed,
    )
    assert sent.state is ExecutionState.ACCEPTED
    service.reconcile(
        item.intent_id, now_utc=NOW, observed_at_utc=NOW,
        observed_account_fingerprint="fixture-account",
        orders=(), deals=(), positions=(), pending_orders=(),
    )
    with session(db) as con:
        rows = con.execute(
            "SELECT intent_id, reason FROM execution_fill_risk_v1"
        ).fetchall()
    assert [(row[0], row[1]) for row in rows] == [
        (item.intent_id, "ACTUAL_FILL_RISK_UNAVAILABLE"),
    ]


def test_approved_candidate_reaches_dispatch_after_preflight_reconcile_tick(tmp_path):
    """End-to-end with a mock broker: a reconcile tick landing on a
    PREFLIGHT_PASSED intent must not block a later approved candidate from
    creating an intent and dispatching (the live 2026-11-19 failure mode)."""
    from forex_ai.execution.mt5 import MT5RetcodeClassifier, order_check_passed
    from tests.test_gate3_execution import constants

    service, db = armed_service(tmp_path)
    service.bound_account_fingerprint = "fixture-account"
    first = service.create_intent(approved_risk_result(), now_utc=NOW)
    service.preflight(
        first.intent_id, now_utc=NOW, request={},
        check=lambda _: {"retcode": 0}, is_passed=order_check_passed,
    )
    service.reconcile(
        first.intent_id, now_utc=NOW, observed_at_utc=NOW,
        observed_account_fingerprint="fixture-account",
        orders=(), deals=(), positions=(), pending_orders=(),
    )
    assert load_fill_risk_blockers(db, account_fingerprint="fixture-account") == ()
    second = service.create_intent(approved_risk_result("candidate-d3"), now_utc=NOW)
    request = {"action": 1, "symbol": "EURUSD", "volume": 0.1}
    service.preflight(
        second.intent_id, now_utc=NOW, request=request,
        check=lambda _: {"retcode": 0, "comment": "Done"}, is_passed=order_check_passed,
    )
    sent = service.send_once(
        second.intent_id, now_utc=NOW, request=request,
        send=lambda _: {"retcode": 10009, "order": 701, "deal": 702, "volume": 0.1},
        classify=MT5RetcodeClassifier(constants()).classify,
        fresh_revalidate=lambda _: approved_risk_result(second.candidate_id),
        final_check=lambda _: {"retcode": 0, "comment": "Done"},
        is_final_check_passed=order_check_passed,
    )
    assert sent.state is ExecutionState.ACCEPTED


def test_market_order_float_drift_sl_dispatches(tmp_path):
    """Regression for the live 2026-11-19 11:56 kill: candidate adaf389 was
    rejected FRESH_STOP_CHANGED because the fresh SL (normalised 3729.234)
    differed from the raw approval SL (3729.2334285714287) by float-repr
    drift only. For market orders fresh is authoritative, so that drift must
    not block dispatch; the broker request carries the fresh normalised SL.

    Live proof the behaviour is correct: ticket 43543861 (SELL @ 3740.816,
    raw SL 3746.69404 vs normalised 3746.695) dispatched under the hot-patch
    and closed TP 13:37:09 +51.3 USC."""
    from forex_ai.execution.mt5 import MT5RetcodeClassifier, order_check_passed
    from tests.test_gate3_execution import constants

    service, _db = armed_service(tmp_path)
    service.bound_account_fingerprint = "fixture-account"
    approval = replace(
        approved_risk_result("candidate-drift"),
        executable_entry=D("3735.0"),
        stop_loss=D("3729.2334285714287"),
        take_profit=D("3745.0"),
    )
    item = service.create_intent(approval, now_utc=NOW)
    request = {"action": 1, "symbol": "EURUSD", "volume": 0.1}
    service.preflight(
        item.intent_id, now_utc=NOW, request=request,
        check=lambda _: {"retcode": 0, "comment": "Done"}, is_passed=order_check_passed,
    )
    sent_requests = []

    def capture_send(request):
        sent_requests.append(dict(request))
        return {"retcode": 10009, "order": 701, "deal": 702, "volume": 0.1}

    # Fresh evaluation normalises the SL to the broker grid; nothing else moves.
    fresh = replace(approval, stop_loss=D("3729.234"))
    sent = service.send_once(
        item.intent_id, now_utc=NOW, request=request,
        send=capture_send,
        classify=MT5RetcodeClassifier(constants()).classify,
        fresh_revalidate=lambda _: fresh,
        final_check=lambda _: {"retcode": 0, "comment": "Done"},
        is_final_check_passed=order_check_passed,
        is_market_request=True,
    )
    assert sent.state is ExecutionState.ACCEPTED
    assert sent.last_reason != "FRESH_STOP_CHANGED"
    assert len(sent_requests) == 1
    assert sent_requests[0]["sl"] == 3729.234


def test_limit_order_real_sl_change_still_rejected(tmp_path):
    """The market-order exemption must not leak into limit orders: a real SL
    move (1.0900 -> 1.0800, far beyond float-repr drift) still rejects with
    FRESH_STOP_CHANGED and the broker send is never attempted."""
    from forex_ai.execution.mt5 import MT5RetcodeClassifier, order_check_passed
    from tests.test_gate3_execution import constants

    service, _db = armed_service(tmp_path)
    service.bound_account_fingerprint = "fixture-account"
    item = service.create_intent(approved_risk_result("candidate-drift"), now_utc=NOW)
    request = {"action": 1, "symbol": "EURUSD", "volume": 0.1}
    service.preflight(
        item.intent_id, now_utc=NOW, request=request,
        check=lambda _: {"retcode": 0, "comment": "Done"}, is_passed=order_check_passed,
    )
    sent = {"called": False}

    def should_not_send(_):
        sent["called"] = True
        return {"retcode": 10009}

    fresh = replace(approved_risk_result(item.candidate_id), stop_loss=D("1.0800"))
    result = service.send_once(
        item.intent_id, now_utc=NOW, request=request,
        send=should_not_send,
        classify=MT5RetcodeClassifier(constants()).classify,
        fresh_revalidate=lambda _: fresh,
        final_check=lambda _: {"retcode": 0, "comment": "Done"},
        is_final_check_passed=order_check_passed,
        is_market_request=False,
    )
    assert result.state is ExecutionState.REJECTED
    assert result.last_reason == "FRESH_STOP_CHANGED"
    assert not sent["called"]


def test_market_order_float_drift_sl_dispatches_sell(tmp_path):
    """SELL mirror of test_market_order_float_drift_sl_dispatches, using the
    live ticket 43543861 geometry (SELL @ 3740.816, raw SL 3746.69404 vs
    normalised 3746.695, TP 3732.272). The shared fixture only seeds BUY
    reservations, so this test seeds its own SELL candidate + reservation
    in the same shape as execution_fixture.seed_execution_candidates."""
    from forex_ai.execution.mt5 import MT5RetcodeClassifier, order_check_passed
    from forex_ai.journal.integration_repository import persist_candidate
    from forex_ai.strategy.contracts import CandidateEnvelope
    from tests.test_gate3_execution import constants

    service, db = armed_service(tmp_path)
    service.bound_account_fingerprint = "fixture-account"
    snapshot = service.strategy_snapshot
    sid = next(s for s in snapshot.strategies if snapshot.can_trade(s))
    cid = "candidate-drift-sell"
    cfg = snapshot.config_for(sid)
    persist_candidate(db, CandidateEnvelope(
        cid, cid, sid, cfg.version.version, "EURUSD", "SELL", 3740.816, 3746.69404, 3732.272,
        NOW, int(NOW.timestamp() * 1000), NOW + timedelta(days=365), "fixture", "fixture",
        strategy_config_fingerprint=cfg.fingerprint,
        decision_timeframe=cfg.parameters["decision_timeframe"],
        instance_id=cfg.instance_id))
    with session(db) as con:
        con.execute("""INSERT INTO risk_reservations_v1(
            reservation_id,account_fingerprint,account_currency,opportunity_id,candidate_id,
            idempotency_key,strategy_id,canonical_symbol,broker_symbol,side,correlation_group,
            volume,risk_amount,margin_required,state,created_at_utc,updated_at_utc,
            lease_expires_at_utc,lease_expires_epoch_ms,conversion_metadata_json,payload_json)
            VALUES(?, 'fixture-account','USD',?,?,?,?,'EURUSD','EURUSD','SELL','fixture',
                   '0.10','10','20','PENDING',?,?,?,?, '{}','{}')""",
            (cid, cid, cid, cid, sid, NOW.isoformat(), NOW.isoformat(),
             (NOW + timedelta(days=365)).isoformat(), int((NOW + timedelta(days=365)).timestamp() * 1000)))
    approval = replace(
        approved_risk_result(cid),
        side="SELL",
        executable_entry=D("3740.816"),
        stop_loss=D("3746.69404"),
        take_profit=D("3732.272"),
    )
    item = service.create_intent(approval, now_utc=NOW)
    request = {"action": 1, "symbol": "EURUSD", "volume": 0.1}
    service.preflight(
        item.intent_id, now_utc=NOW, request=request,
        check=lambda _: {"retcode": 0, "comment": "Done"}, is_passed=order_check_passed,
    )
    sent_requests = []

    def capture_send(request):
        sent_requests.append(dict(request))
        return {"retcode": 10009, "order": 701, "deal": 702, "volume": 0.1}

    fresh = replace(approval, stop_loss=D("3746.695"))
    sent = service.send_once(
        item.intent_id, now_utc=NOW, request=request,
        send=capture_send,
        classify=MT5RetcodeClassifier(constants()).classify,
        fresh_revalidate=lambda _: fresh,
        final_check=lambda _: {"retcode": 0, "comment": "Done"},
        is_final_check_passed=order_check_passed,
        is_market_request=True,
    )
    assert sent.state is ExecutionState.ACCEPTED
    assert sent.last_reason != "FRESH_STOP_CHANGED"
    assert len(sent_requests) == 1
    assert sent_requests[0]["sl"] == 3746.695
