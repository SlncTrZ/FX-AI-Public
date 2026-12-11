from datetime import datetime, timedelta, timezone
from forex_ai.journal.db import initialize,session
from forex_ai.journal.integration_repository import persist_candidate
from forex_ai.advisory.d3_history import D3EvaluationQueue
from forex_ai.strategy.contracts import CandidateEnvelope
from forex_ai.runtime.observation_worker import ObservationWorker

def prepare(tmp_path):
    db=tmp_path/"db";initialize(db);t=datetime(2026,11,2,tzinfo=timezone.utc)
    c=CandidateEnvelope("c","c","supertrend_volume_m5","2","XAUUSDm","BUY",100,90,110,t,int(t.timestamp()*1000),t+timedelta(hours=1),"e","m")
    persist_candidate(db,c)
    rid=D3EvaluationQueue(db,model_id="model").enqueue(c,evaluation_window="initial",policy_hash="p",now_utc=t)
    return db,t,rid

def test_claim_exclusive_restart_and_recovery(tmp_path):
    db,t,rid=prepare(tmp_path)
    a=ObservationWorker(db,client=None,model_id="model")
    b=ObservationWorker(db,client=None,model_id="model")
    assert a.claim(t)[0]==rid
    assert b.claim(t) is None
    assert b.claim(t+timedelta(seconds=61))[0]==rid
    assert a.claim(t+timedelta(seconds=62)) is None

def test_no_history_terminal_job_not_replayed(tmp_path):
    db,t,rid=prepare(tmp_path)
    worker=ObservationWorker(db,client=None,model_id="model")
    assert worker.run_once(t)==rid
    assert ObservationWorker(db,client=None,model_id="model").run_once(t+timedelta(seconds=61)) is None
    with session(db) as con:
        assert con.execute("SELECT status FROM observation_jobs_v1").fetchone()[0]=="DONE"

def test_model_identity_does_not_claim_other_model(tmp_path):
    db,t,rid=prepare(tmp_path)
    assert ObservationWorker(db,client=None,model_id="other").claim(t) is None

def test_scheduler_repairs_missing_queue_and_deduplicates(tmp_path):
    from forex_ai.runtime.observation_schedule import schedule_candidates
    db,t,rid=prepare(tmp_path)
    assert schedule_candidates(db,now=t,model_id="model",interval_seconds=300,batch_size=10)==1
    assert schedule_candidates(db,now=t,model_id="model",interval_seconds=300,batch_size=10)==0
    assert schedule_candidates(db,now=t+timedelta(seconds=300),model_id="model",interval_seconds=300,batch_size=10)==1
