"""The real guarded ENTRY path must persist lifecycle evidence on the canonical risk ledger."""
from __future__ import annotations

from dataclasses import replace
from decimal import Decimal as D

import pytest

from forex_ai.execution.claims import list_mutations_for_intent, load_lifecycle_record
from forex_ai.execution.mt5 import MT5RetcodeClassifier, order_check_passed, intent_comment
from forex_ai.execution.state import ExecutionState
from forex_ai.journal.db import session
from forex_ai.mt5.contracts import BrokerDeal, BrokerPosition
from forex_ai.risk.reservations import RiskReservationStore
from tests.test_gate3_execution import NOW, armed_service, approved_risk_result, constants, contract


def prepared(tmp_path):
    service,db=armed_service(tmp_path)
    service.bound_account_fingerprint="fixture-account"
    risk=approved_risk_result()
    item=service.create_intent(risk,now_utc=NOW)
    request={"action":1,"symbol":"EURUSD","volume":0.1}
    service.preflight(item.intent_id,now_utc=NOW,request=request,
                      check=lambda req:{"retcode":0},is_passed=order_check_passed)
    return service,db,item,risk,request


@pytest.mark.parametrize("mode,expected",[("accepted","ACK_ACCEPTED"),("timeout","UNKNOWN"),("rejected","REJECTED")])
def test_production_entry_records_before_network_without_duplicate_risk(tmp_path,mode,expected):
    service,db,item,risk,request=prepared(tmp_path)
    seen=[]
    def send(req):
        mutations=list_mutations_for_intent(db,item.intent_id)
        seen.append([m.state.value for m in mutations])
        assert service.repository.get(item.intent_id).state is ExecutionState.SEND_STARTED
        if mode=="timeout":raise TimeoutError("fixture timeout")
        return {"retcode":10006 if mode=="rejected" else 10009,"order":701}
    result=service.send_once(item.intent_id,now_utc=NOW,request=request,send=send,
        classify=MT5RetcodeClassifier(constants()).classify,fresh_revalidate=lambda _:risk,
        final_check=lambda req:{"retcode":0},is_final_check_passed=order_check_passed)
    assert seen==[["SEND_STARTED"]]
    mutations=list_mutations_for_intent(db,item.intent_id)
    assert len(mutations)==1 and mutations[0].state.value==expected
    anchor=load_lifecycle_record(db,item.intent_id)
    assert anchor.original_entry==item.entry and anchor.original_stop_loss==item.stop_loss
    assert anchor.account_fingerprint=="fixture-account"
    assert anchor.lifecycle_state==result.state.value
    with session(db) as con:
        assert con.execute("SELECT count(*) FROM execution_risk_reservations_v1").fetchone()[0]==0
    canonical=RiskReservationStore(db).get_reservation(item.candidate_id)
    assert canonical.state.value==("RELEASED" if mode=="rejected" else "INFLIGHT")


def test_entry_readback_updates_same_mutation_and_original_r_without_second_send(tmp_path):
    service,db,item,risk,request=prepared(tmp_path)
    calls=[]
    service.send_once(item.intent_id,now_utc=NOW,request=request,
        send=lambda req:(calls.append(req) or {"retcode":10009,"order":701}),
        classify=MT5RetcodeClassifier(constants()).classify,fresh_revalidate=lambda _:risk,
        final_check=lambda req:{"retcode":0},is_final_check_passed=order_check_passed)
    comment=intent_comment(item.intent_id)
    deal=BrokerDeal(ticket=702,order=701,position_id=703,symbol=item.symbol,volume=0.1,price=1.1,
                    time_msc=int(NOW.timestamp()*1000),entry=0,comment=comment)
    position=BrokerPosition(ticket=703,symbol=item.symbol,side="BUY",volume=0.1,price_open=1.1,
                            price_current=1.1,sl=1.09,tp=1.12,comment=comment)
    result=service.reconcile(item.intent_id,deals=(deal,),positions=(position,),contract=contract())
    assert result.intent.state is ExecutionState.RECONCILED
    mutations=list_mutations_for_intent(db,item.intent_id)
    assert len(mutations)==1 and mutations[0].state.value=="RECONCILED"
    anchor=load_lifecycle_record(db,item.intent_id)
    assert anchor.protection_verified and anchor.original_risk_distance==D("0.01")
    assert RiskReservationStore(db).get_reservation(item.candidate_id).state.value=="OPEN"
    assert len(calls)==1
    # A second worker loaded the old pre-send object before the first completed.
    try:service._reject_before_send(item,"REQUEST_CONSTRUCTION_REJECTED")
    except Exception:pass
    assert service.repository.get(item.intent_id).state is ExecutionState.RECONCILED
    assert RiskReservationStore(db).get_reservation(item.candidate_id).state.value=="OPEN"


def test_two_guarded_workers_never_overwrite_winner_with_stale_rejection(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    from forex_ai.integration.execution import GuardedExecutionService
    first,db,item,risk,request=prepared(tmp_path)
    second=GuardedExecutionService(db_path=db,execution_enabled=True,identity_guard=lambda:None,
        strategy_snapshot=first.strategy_snapshot,bound_account_fingerprint="fixture-account")
    barrier=Barrier(2);calls=[]
    def final_check(req):barrier.wait(timeout=8);return {"retcode":0}
    def run(service):
        try:
            return service.send_once(item.intent_id,now_utc=NOW,request=request,
                send=lambda req:(calls.append(1) or {"retcode":10009,"order":701}),
                classify=MT5RetcodeClassifier(constants()).classify,fresh_revalidate=lambda _:risk,
                final_check=final_check,is_final_check_passed=order_check_passed)
        except Exception as exc:return type(exc).__name__
    with ThreadPoolExecutor(max_workers=2) as executor:
        results=list(executor.map(run,(first,second)))
    assert calls==[1],results
    assert first.repository.get(item.intent_id).state is ExecutionState.ACCEPTED
    assert RiskReservationStore(db).get_reservation(item.candidate_id).state.value=="INFLIGHT"
    assert [m.state.value for m in list_mutations_for_intent(db,item.intent_id)]==["ACK_ACCEPTED"]


def test_process_exit_boundary_after_network_ack_never_blindly_resends(tmp_path,monkeypatch):
    import forex_ai.execution.lifecycle as lifecycle
    service,db,item,risk,request=prepared(tmp_path);calls=[]
    original=lifecycle.cas_transition_mutation
    class Crash(BaseException):pass
    def fault(*a,**kw):
        if str(kw.get("target_state"))=="ACK_ACCEPTED":raise Crash()
        return original(*a,**kw)
    monkeypatch.setattr(lifecycle,"cas_transition_mutation",fault)
    def dispatch():
        return service.send_once(item.intent_id,now_utc=NOW,request=request,
            send=lambda req:(calls.append(1) or {"retcode":10009,"order":701}),
            classify=MT5RetcodeClassifier(constants()).classify,fresh_revalidate=lambda _:risk,
            final_check=lambda req:{"retcode":0},is_final_check_passed=order_check_passed)
    with pytest.raises(Crash):dispatch()
    assert service.repository.get(item.intent_id).state is ExecutionState.ACCEPTED
    assert list_mutations_for_intent(db,item.intent_id)[0].state.value=="SEND_STARTED"
    monkeypatch.setattr(lifecycle,"cas_transition_mutation",original)
    try:dispatch()
    except Exception:pass
    assert calls==[1]
    assert RiskReservationStore(db).get_reservation(item.candidate_id).state.value=="INFLIGHT"


def test_readback_cannot_mutate_foreign_account_intent(tmp_path):
    service,db,item,risk,request=prepared(tmp_path)
    service.send_once(item.intent_id,now_utc=NOW,request=request,send=lambda req:{"retcode":10009,"order":701},
        classify=MT5RetcodeClassifier(constants()).classify,fresh_revalidate=lambda _:risk,
        final_check=lambda req:{"retcode":0},is_final_check_passed=order_check_passed)
    before=service.repository.get(item.intent_id)
    service.bound_account_fingerprint="other-account"
    with pytest.raises(Exception,match="ACCOUNT_MISMATCH"):
        service.reconcile(item.intent_id,contract=contract())
    assert service.repository.get(item.intent_id)==before


def test_entry_cancel_close_and_recovery_share_dispatch_lock(tmp_path):
    from forex_ai.execution.lifecycle import DurableExecutionLifecycle
    from forex_ai.execution.close_service import GuardedCloseService
    service,db,*_=prepared(tmp_path)
    lifecycle=DurableExecutionLifecycle(db_path=db,account_fingerprint="fixture-account")
    close=GuardedCloseService(db_path=db,execution_enabled=False,identity_guard=lambda:None)
    assert lifecycle.lock_path==service.controller.lock_path==close.lock_path
