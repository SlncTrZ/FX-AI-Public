"""F23: real worker/builders/journal reject unsent requests without releasing sent risk."""
from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timezone
from decimal import Decimal as D
import importlib.util
from pathlib import Path
from types import SimpleNamespace

import pytest

from forex_ai.execution.claims import claim_dispatch, cas_transition_claim, ensure_claims_schema
from forex_ai.execution.mt5 import MT5RetcodeClassifier, order_check_passed
from forex_ai.execution.state import ExecutionState
from forex_ai.integration.adapters import candidate_input
from forex_ai.journal.db import session
from forex_ai.journal.integration_repository import load_candidate
from forex_ai.mt5.contracts import TickSnapshot
from forex_ai.risk.reservations import RiskReservationStore
from tests.test_gate3_execution import NOW, armed_service, approved_risk_result, constants, contract


def load_worker():
    path=Path(__file__).resolve().parents[1]/"scripts/execute_pending.py"
    spec=importlib.util.spec_from_file_location("request_rejection_worker",path)
    worker=importlib.util.module_from_spec(spec)
    spec.loader.exec_module(worker)
    return worker


def configure_worker(tmp_path, monkeypatch, *, geometry="collapsed", check_retcode=0):
    worker=load_worker()
    service,db=armed_service(tmp_path)
    service.bound_account_fingerprint="fixture-account"
    risk=approved_risk_result()
    broker_contract=contract()
    if geometry=="collapsed":
        # The real tick adapter collapses a sub-tick SL onto the executable entry.
        candidate=load_candidate(db,risk.candidate_id)
        raw=replace(candidate,stop_loss=1.099999,reference_entry=1.1)
        adapted=candidate_input(raw,now_utc=NOW,contract=broker_contract)
        assert adapted.stop_loss==D("1.099999")
        # The adapter preserves the immutable signal. Simulate a stale,
        # already-malformed approved intent to test the execution-time fence:
        # a collapsed SL must never reach order_check/order_send.
        risk=replace(risk,stop_loss=D("1.1"))
    elif geometry=="tick_drift":
        broker_contract=broker_contract.model_copy(update={"trade_tick_size":0.03})
    elif geometry=="missing_filling":
        broker_contract=broker_contract.model_copy(update={"filling_mode":None})
    calls={"checks":0,"sends":0,"closed":0}
    raw_account={"login":7,"server":"fixture","currency":"USD","trade_mode":0,"trade_allowed":True,"trade_expert":True}
    class Clock:
        @staticmethod
        def now(tz):return NOW
    class Client:
        def __init__(self,cfg):pass
        def account_info(self):return raw_account
        def terminal_info(self):return {"connected":True,"trade_allowed":True,"tradeapi_disabled":False}
        def execution_constants(self):return constants()
        def order_check(self,request):
            calls["checks"]+=1;return {"retcode":check_retcode}
        def order_send(self,request):
            calls["sends"]+=1;raise AssertionError("rejected request reached broker")
    class Coordinator:
        def __init__(self,**kwargs):pass
        def sync_once(self,**kwargs):
            tick=TickSnapshot(symbol="EURUSD",bid=1.0999,ask=1.1,time_msc=int(NOW.timestamp()*1000),captured_at_utc=NOW)
            broker=SimpleNamespace(account=SimpleNamespace(identity_fingerprint="fixture-account",captured_at_utc=NOW),
                contracts=(broker_contract,),ticks=(tick,),recent_orders=(),recent_deals=(),positions=(),
                pending_orders=(),reconciled_at_utc=NOW)
            return SimpleNamespace(ready=True,broker_state=broker,safety=object(),raw_account=raw_account,
                                   symbol_mapping={"EURUSD":"EURUSD"},reason="")
        def close(self):calls["closed"]+=1
    monkeypatch.setattr(worker,"datetime",Clock)
    monkeypatch.setattr(worker,"load_runtime_config",lambda:SimpleNamespace(db_path=db,symbols=("EURUSD",)))
    monkeypatch.setattr(worker,"load_execution_enabled",lambda:True)
    monkeypatch.setattr(worker,"load_strategy_snapshot",lambda **kw:service.strategy_snapshot)
    monkeypatch.setattr(worker,"required_raw_bars",lambda *a,**kw:80)
    monkeypatch.setattr(worker,"compute_history_requirements",lambda *a,**kw:{})
    monkeypatch.setattr(worker,"record_strategy_applied",lambda *a,**kw:None)
    monkeypatch.setattr(worker,"record_terminal_readiness",lambda *a,**kw:None)
    monkeypatch.setattr(worker,"execution_blockers",lambda *a,**kw:())
    monkeypatch.setattr(worker,"account_matches",lambda *a:True)
    monkeypatch.setattr(worker,"assert_account_matches",lambda *a,**kw:None)
    monkeypatch.setattr(worker,"latest_approved_risk_result",lambda *a,**kw:risk)
    monkeypatch.setattr(worker,"MT5Client",Client)
    monkeypatch.setattr(worker,"MT5ResyncCoordinator",Coordinator)
    monkeypatch.setattr(worker,"GuardedExecutionService",lambda **kw:service)
    # D3 is retrospective in Observation Worker; no synchronous provider exists here.
    return worker,service,db,risk,calls


@pytest.mark.parametrize("geometry",["collapsed","tick_drift","missing_filling"])
def test_actual_worker_rejects_builder_failure_and_releases_unsent_reservation(tmp_path,monkeypatch,geometry):
    worker,service,db,risk,calls=configure_worker(tmp_path,monkeypatch,geometry=geometry)
    assert worker.main.__wrapped__()==6
    item=service.repository.all()[0]
    assert item.state is ExecutionState.REJECTED
    assert item.last_reason=="REQUEST_CONSTRUCTION_REJECTED"
    reservation=RiskReservationStore(db).get_reservation(risk.candidate_id)
    assert reservation.state.value=="RELEASED"
    assert calls=={"checks":0,"sends":0,"closed":1}
    assert worker.main.__wrapped__()==6
    assert service.repository.get(item.intent_id)==item
    assert calls["sends"]==calls["checks"]==0


def test_initial_order_check_rejection_also_releases_unsent_budget(tmp_path,monkeypatch):
    worker,service,db,risk,calls=configure_worker(tmp_path,monkeypatch,geometry="valid",check_retcode=10016)
    assert worker.main.__wrapped__()==6
    assert RiskReservationStore(db).get_reservation(risk.candidate_id).state.value=="RELEASED"
    assert calls=={"checks":1,"sends":0,"closed":1}


@pytest.mark.parametrize("state",[ExecutionState.SEND_STARTED,ExecutionState.UNKNOWN,ExecutionState.ACCEPTED])
def test_stale_pre_send_rejection_cannot_overwrite_a_sent_intent_or_release_its_risk(tmp_path,state):
    service,db=armed_service(tmp_path)
    stale=service.create_intent(approved_risk_result(),now_utc=NOW)
    latest=replace(stale,state=state,broker_order_ticket=123 if state is ExecutionState.ACCEPTED else None)
    service.repository.save(latest)
    store=RiskReservationStore(db)
    store.mark_inflight(stale.candidate_id,account_fingerprint="fixture-account",now_utc=NOW)
    # A losing worker still holds RISK_APPROVED, but stored broker truth has advanced.
    try:service._reject_before_send(stale,"REQUEST_CONSTRUCTION_REJECTED")
    except Exception:pass
    assert service.repository.get(stale.intent_id)==latest
    assert store.get_reservation(stale.candidate_id).state.value=="INFLIGHT"


def test_foreign_dispatch_claim_is_not_released_by_request_failure(tmp_path):
    service,db=armed_service(tmp_path)
    stale=service.create_intent(approved_risk_result(),now_utc=NOW)
    claim=claim_dispatch(db,account_fingerprint="fixture-account",candidate_id=stale.candidate_id,
        intent_id="winning-intent",idempotency_key="winner",worker_id="other",fence_digest="fixture",now_utc=NOW).claim
    cas_transition_claim(db,claim.claim_id,expected_states=("CLAIMED",),target_state="SEND_STARTED",now_utc=NOW)
    store=RiskReservationStore(db)
    store.mark_inflight(stale.candidate_id,account_fingerprint="fixture-account",now_utc=NOW)
    try:service._reject_before_send(stale,"REQUEST_CONSTRUCTION_REJECTED")
    except Exception:pass
    assert store.get_reservation(stale.candidate_id).state.value=="INFLIGHT"


def test_rejection_transaction_rolls_back_if_budget_release_write_fails(tmp_path):
    service,db=armed_service(tmp_path)
    item=service.create_intent(approved_risk_result(),now_utc=NOW)
    with session(db) as con:
        con.execute("CREATE TRIGGER reject_release BEFORE UPDATE OF state ON risk_reservations_v1 "
                    "WHEN NEW.state='RELEASED' BEGIN SELECT RAISE(ABORT,'injected write failure'); END")
    with pytest.raises(Exception,match="injected write failure"):
        service._reject_before_send(item,"REQUEST_CONSTRUCTION_REJECTED")
    assert service.repository.get(item.intent_id)==item
    assert RiskReservationStore(db).get_reservation(item.candidate_id).state.value=="PENDING"


def test_unexpected_builder_error_is_visible_but_does_not_leak_unused_capacity(tmp_path,monkeypatch,capsys):
    worker,service,db,risk,calls=configure_worker(tmp_path,monkeypatch,geometry="valid")
    def fail(*args,**kwargs):raise ValueError("fixture-detail-not-for-diagnostics")
    monkeypatch.setattr(worker,"build_smart_trade_request",fail)
    assert worker.main.__wrapped__()==7
    assert service.repository.all()[0].state is ExecutionState.REJECTED
    assert RiskReservationStore(db).get_reservation(risk.candidate_id).state.value=="RELEASED"
    output=capsys.readouterr().out
    assert "REQUEST_CONSTRUCTION_ERROR" in output and "fixture-detail-not-for-diagnostics" not in output
    assert calls["sends"]==calls["checks"]==0


def test_wrong_bound_account_cannot_reject_foreign_unsent_intent(tmp_path):
    service,db=armed_service(tmp_path)
    item=service.create_intent(approved_risk_result(),now_utc=NOW)
    service.bound_account_fingerprint="wrong-account"
    with pytest.raises(Exception,match="ACCOUNT_MISMATCH"):
        service.reject_before_dispatch(item.intent_id,reason="REQUEST_CONSTRUCTION_REJECTED",now_utc=NOW)
    assert service.repository.get(item.intent_id)==item
    assert RiskReservationStore(db).get_reservation(item.candidate_id).state.value=="PENDING"


def test_pending_entry_mutation_with_foreign_account_is_not_compensated(tmp_path):
    from forex_ai.execution.claims import create_mutation
    service,db=armed_service(tmp_path)
    item=service.create_intent(approved_risk_result(),now_utc=NOW)
    create_mutation(db,intent_id=item.intent_id,account_fingerprint="wrong-account",operation_type="ENTRY",
        idempotency_key="foreign-fixture",request_payload={},now_utc=NOW)
    with pytest.raises(Exception,match="ACCOUNT_MISMATCH"):
        service.reject_before_dispatch(item.intent_id,reason="REQUEST_CONSTRUCTION_REJECTED",now_utc=NOW)
    assert service.repository.get(item.intent_id)==item
    assert RiskReservationStore(db).get_reservation(item.candidate_id).state.value=="PENDING"
