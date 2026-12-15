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


def test_other_model_expires_orphan_without_inference(tmp_path):
    db,t,rid=prepare(tmp_path)
    worker=ObservationWorker(db,client=None,model_id="other")
    assert worker.claim(t+timedelta(hours=2)) is None
    with session(db) as con:
        row=con.execute("SELECT status,model_id FROM d3_requests_queue_v1 WHERE request_id=?", (rid,)).fetchone()
        assert tuple(row)==("EXPIRED","model")


def test_initial_observation_uses_worker_model(monkeypatch):
    from forex_ai.advisory.decision_provider import observation_model_id
    monkeypatch.setenv("FOREX_AI_SAFETY_GATE_MODEL","d3:4b")
    monkeypatch.setenv("DECISION_MODEL_NAME","d3:2b")
    assert observation_model_id()=="d3:2b"


def test_crash_on_final_lease_closes_request_once(tmp_path):
    db,t,rid=prepare(tmp_path)
    worker=ObservationWorker(db,client=None,model_id="model",max_attempts=1)
    other=ObservationWorker(db,client=None,model_id="other",max_attempts=1)
    job=worker.claim(t)
    assert job is not None
    assert worker.claim(t+timedelta(seconds=59)) is None
    assert other.claim(t+timedelta(seconds=60)) is None
    with session(db) as con:
        assert con.execute("SELECT status FROM observation_jobs_v1").fetchone()[0]=="RUNNING"
    assert worker.claim(t+timedelta(seconds=60)) is None
    assert not worker.heartbeat(rid,job[1],t+timedelta(seconds=60))
    assert other.claim(t+timedelta(hours=2)) is None
    assert worker.claim(t+timedelta(hours=2)) is None
    with session(db) as con:
        assert tuple(con.execute("SELECT status,owner,lease_until,attempts FROM observation_jobs_v1").fetchone())==(
            "DEAD",None,None,1)
        assert tuple(con.execute("""SELECT status,completed_at_utc,fallback_reason,response_json
            FROM d3_requests_queue_v1""").fetchone())==(
            "UNAVAILABLE",(t+timedelta(seconds=60)).isoformat(),"ATTEMPTS_EXHAUSTED",None)


def test_result_commit_before_job_ack_is_not_replayed(tmp_path):
    from forex_ai.journal.integration_repository import load_candidate

    db,t,rid=prepare(tmp_path)
    worker=ObservationWorker(db,client=None,model_id="model",max_attempts=1)
    job=worker.claim(t)
    assert job is not None
    candidate=load_candidate(db,"c")
    assert candidate is not None
    queue=D3EvaluationQueue(db,model_id="model")
    result=queue.process_request(rid,candidate,now_utc=t,client_fn=None,fencing_token=job[1])
    assert result.status=="NO_HISTORY"
    with session(db) as con:
        receipt=con.execute("SELECT response_json FROM d3_requests_queue_v1").fetchone()[0]
    assert worker.claim(t+timedelta(seconds=61)) is None
    assert worker.claim(t+timedelta(hours=2)) is None
    with session(db) as con:
        assert tuple(con.execute("SELECT status,attempts,owner FROM observation_jobs_v1").fetchone())==(
            "DONE",1,None)
        assert [tuple(row) for row in con.execute("SELECT status,response_json FROM d3_requests_queue_v1")]==[
            ("NO_HISTORY",receipt)]


def test_uncached_completion_wins_over_stale_ready_job(tmp_path):
    db,t,rid=prepare(tmp_path)
    worker=ObservationWorker(db,client=None,model_id="model")
    assert worker.claim(t) is not None
    with session(db) as con:
        con.execute("UPDATE d3_requests_queue_v1 SET status='COMPLETED',response_json='{}'")
        con.execute("UPDATE observation_jobs_v1 SET status='READY'")
    assert worker.claim(t+timedelta(seconds=61)) is None
    with session(db) as con:
        assert tuple(con.execute("SELECT status,attempts FROM observation_jobs_v1").fetchone())==("DONE",1)


def test_exception_on_final_attempt_is_closed_without_next_poll(tmp_path, monkeypatch):
    db,t,rid=prepare(tmp_path)
    monkeypatch.setattr("forex_ai.runtime.observation_worker.load_candidate",lambda *_: None)
    worker=ObservationWorker(db,client=None,model_id="model",max_attempts=1)
    assert worker.run_once(t)==rid
    with session(db) as con:
        assert con.execute("SELECT status FROM d3_requests_queue_v1").fetchone()[0]=="UNAVAILABLE"
        assert con.execute("SELECT status FROM observation_jobs_v1").fetchone()[0]=="DEAD"


def test_other_worker_repairs_legacy_dead_request_without_inference(tmp_path):
    db,t,rid=prepare(tmp_path)
    worker=ObservationWorker(db,client=None,model_id="model")
    assert worker.claim(t) is not None
    with session(db) as con:
        con.execute("UPDATE observation_jobs_v1 SET status='DEAD',last_error='ATTEMPTS_EXHAUSTED'")
    other=ObservationWorker(db,client=None,model_id="other")
    assert other.claim(t+timedelta(hours=2)) is None
    with session(db) as con:
        assert tuple(con.execute("SELECT status,model_id FROM d3_requests_queue_v1").fetchone())==(
            "UNAVAILABLE","model")
