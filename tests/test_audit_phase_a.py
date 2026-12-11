from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
import pytest
from forex_ai.advisory.d3_history import D3EvaluationQueue, RetrievalResult
from forex_ai.journal.db import initialize
from forex_ai.journal.integration_repository import persist_candidate
from forex_ai.integration.execution import GuardedExecutionService, ExecutionDisarmed
from forex_ai.strategy.contracts import CandidateEnvelope

def test_missing_candidate_cannot_authorize_entry(tmp_path):
    db=tmp_path/"db";initialize(db)
    service=GuardedExecutionService(db_path=db,execution_enabled=True)
    with pytest.raises(ExecutionDisarmed,match="identity unavailable"):
        service._assert_strategy_can_trade("unknown")

def test_missing_client_never_fabricates_inference(tmp_path):
    db=tmp_path/"db";initialize(db)
    t=datetime(2026,11,2,tzinfo=timezone.utc)
    c=CandidateEnvelope("c","c","supertrend_volume_m5","2","XAUUSDm","BUY",100,90,110,t,int(t.timestamp()*1000),t+timedelta(hours=1),"e","m")
    persist_candidate(db,c)
    class Retriever:
        def retrieve_as_of(self,**kw):return RetrievalResult("SUCCESS",t,(),(),2,0)
    q=D3EvaluationQueue(db,retriever=Retriever())
    rid=q.enqueue(c,evaluation_window="w",policy_hash="p",now_utc=t)
    result=q.process_request(rid,c,now_utc=t)
    assert result.status=="UNAVAILABLE"
    assert result.cost_usd is None
    assert result.confidence==0
    assert result.fallback_used

def test_absent_database_is_not_verified(tmp_path):
    from forex_ai.research.reconciliation import reconcile_streams
    result=reconcile_streams(db_path=tmp_path/"absent")
    assert result.audit_pass is None
    assert result.broker_calls_in_observe is None
    assert result.accounting_residuals["residual_usd"] is None
    assert not (tmp_path/"absent").exists()

def test_history_query_uses_actual_schema(tmp_path):
    from forex_ai.advisory.d3_history import D3HistoryRetriever
    db=tmp_path/"db";initialize(db)
    t=datetime(2026,11,2,tzinfo=timezone.utc)
    c=CandidateEnvelope("c","c","supertrend_volume_m5","2","XAUUSDm","BUY",100,90,110,t,int(t.timestamp()*1000),t+timedelta(hours=1),"e","m")
    result=D3HistoryRetriever(db).retrieve_as_of(candidate=c,as_of_time=t)
    assert result.status=="NO_COMPARABLE_HISTORY"

def test_linked_broker_history_respects_known_at(tmp_path):
    import json
    from forex_ai.journal.db import session
    from forex_ai.advisory.d3_history import D3HistoryRetriever
    db=tmp_path/"db";initialize(db)
    t=datetime(2026,11,2,tzinfo=timezone.utc)
    c=CandidateEnvelope("c","c","supertrend_volume_m5","2","XAUUSDm","BUY",100,90,110,t,int(t.timestamp()*1000),t+timedelta(hours=1),"e","m")
    persist_candidate(db,c)
    with session(db) as con:
        con.execute("""INSERT INTO order_intents_v1(intent_id,candidate_id,idempotency_key,symbol,side,volume,entry,stop_loss,take_profit,state,created_at_utc,filled_volume,updated_at_utc,broker_position_ticket)
        VALUES('i','c','k','XAUUSDm','BUY','0.01','100','90','110','FILLED',?,'0.01',?,123)""",(t.isoformat(),t.isoformat()))
        con.execute("""INSERT INTO trades(symbol,open_time,close_time,net_pnl,mt5_position_id,payload_json)
        VALUES('XAUUSDm',?,?,20,123,?)""",(t.isoformat(),(t+timedelta(minutes=5)).isoformat(),json.dumps({"outcome_known_at_utc":(t+timedelta(minutes=10)).isoformat(),"initial_risk_amount":10,"regime":"UPTREND"})))
    retriever=D3HistoryRetriever(db)
    assert retriever.retrieve_as_of(candidate=c,as_of_time=t+timedelta(minutes=6),min_cases=1).total_found==0
    result=retriever.retrieve_as_of(candidate=c,as_of_time=t+timedelta(minutes=11),min_cases=1)
    assert result.winning_cases[0].realized_r==2
    assert result.winning_cases[0].regime=="UPTREND"

def test_missed_restart_rejects_old_and_duplicate_quotes(tmp_path):
    from forex_ai.journal.missed_tracker import MissedSetupTracker, load_missed_setup
    db=tmp_path/"db";initialize(db)
    t=datetime(2026,11,2,tzinfo=timezone.utc)
    c=CandidateEnvelope("c","c","supertrend_volume_m5","2","XAUUSDm","BUY",100,90,110,t,int(t.timestamp()*1000),t+timedelta(hours=1),"e","m")
    tracker=MissedSetupTracker(db);tracker.register_missed_candidate(c,"observe")
    tracker.on_tick("XAUUSDm",bid=100,ask=100,time_utc=t)
    tracker=MissedSetupTracker(db)
    assert tracker.on_tick("XAUUSDm",bid=89,ask=89,time_utc=t-timedelta(minutes=1))==[]
    assert tracker.on_tick("XAUUSDm",bid=100,ask=100,time_utc=t)==[]
    setup=load_missed_setup(db,"c",tracker.policy_hash)
    assert setup.status.value=="OPEN_SIMULATED"
    tracker.on_tick("XAUUSDm",bid=110,ask=110,time_utc=t+timedelta(minutes=1))
    setup=load_missed_setup(db,"c",tracker.policy_hash)
    assert setup.status.value=="TP_HIT"
    assert setup.closed_at_utc>=setup.entered_at_utc

def test_invalid_missed_quote_rejected(tmp_path):
    from forex_ai.journal.missed_tracker import MissedSetupTracker
    db=tmp_path/"db";initialize(db)
    with pytest.raises(ValueError,match="INVALID_MISSED_QUOTE"):
        MissedSetupTracker(db).on_tick("XAUUSDm",bid=float("nan"),ask=100,time_utc=datetime.now(timezone.utc))

def test_missed_cas_rejects_stale_same_status_writer(tmp_path):
    from forex_ai.journal.missed_tracker import MissedSetupTracker,load_missed_setup,update_missed_setup
    db=tmp_path/"db";initialize(db)
    t=datetime(2026,11,2,tzinfo=timezone.utc)
    c=CandidateEnvelope("c","c","supertrend_volume_m5","2","XAUUSDm","BUY",100,90,110,t,int(t.timestamp()*1000),t+timedelta(hours=1),"e","m")
    tracker=MissedSetupTracker(db);tracker.register_missed_candidate(c,"observe")
    a=load_missed_setup(db,"c",tracker.policy_hash)
    b=load_missed_setup(db,"c",tracker.policy_hash)
    a.quote_watermark=t.isoformat()+"|a"
    assert update_missed_setup(db,a,expected_status=a.status)
    b.quote_watermark=t.isoformat()+"|b"
    assert not update_missed_setup(db,b,expected_status=b.status)
