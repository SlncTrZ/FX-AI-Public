from datetime import datetime, timezone
import json

from forex_ai.journal.db import initialize, session
from forex_ai.dashboard.execution_workflow import read_execution_workflow

NOW = datetime(2026, 11, 6, 12, tzinfo=timezone.utc)


def test_empty_projection_is_read_only_and_never_claims_send(tmp_path):
    db = tmp_path / 'journal.db'
    initialize(db)
    before = db.read_bytes()
    result = read_execution_workflow(db, cohort='a', now=NOW)
    assert result['candidate'] is None
    assert result['send_observed'] is False
    assert db.read_bytes() == before


def test_candidate_requires_matching_cohort_and_send_event_not_fence(tmp_path):
    db = tmp_path / 'journal.db'
    initialize(db)
    with session(db) as con:
        con.execute("INSERT INTO candidate_decisions VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                    ('c', 'corr', 'supertrend_volume', '1', 'cfg', 'EURUSD', 'BUY',
                     NOW.isoformat(), NOW.isoformat(), 'e', 'm', '{}'))
        con.execute("INSERT INTO missed_setups_v1(candidate_id,simulation_policy_hash,strategy_id,symbol,side,status,reason,reference_entry,stop_loss,take_profit,generated_at_utc,expires_at_utc,cost_assumptions_json,payload_json) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    ('c', 'policy', 'supertrend_volume', 'EURUSD', 'BUY', 'WAITING_ENTRY', 'shadow', 1.1, 1, 1.2,
                     NOW.isoformat(), NOW.isoformat(), '{}', json.dumps({'account_identity_fingerprint':'a'})))
        con.execute("INSERT INTO order_intents_v1 VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    ('i','c','key','EURUSD','BUY','0.1','1.1','1','1.2','SEND_STARTED',NOW.isoformat(),None,None,'0',None,NOW.isoformat()))
    assert read_execution_workflow(db, cohort='b', now=NOW)['candidate'] is None
    result = read_execution_workflow(db, cohort='a', now=NOW)
    assert result['candidate']['candidate_id'] == 'c'
    assert result['candidate']['side'] == 'BUY'
    assert result['candidate']['entry'] is None
    for payload, expected in [({'reference_entry': 1.1, 'stop_loss': 1.0, 'take_profit': 1.2}, (1.1, 1.0, 1.2)),
                              ({'reference_entry': True, 'stop_loss': -1, 'take_profit': '1.2'}, (None, None, None)),
                              ([], (None, None, None))]:
        with session(db) as con:
            con.execute('UPDATE candidate_decisions SET payload_json=? WHERE candidate_id=?', (json.dumps(payload), 'c'))
        projected = read_execution_workflow(db, cohort='a', now=NOW)['candidate']
        assert tuple(projected[key] for key in ('entry', 'sl', 'tp')) == expected
    assert result['send_observed'] is False
    with session(db) as con:
        for stage in ('owner', 'fresh'):
            con.execute("INSERT INTO audit_events(timestamp_utc,epoch_ms,event_type,source,entity_id,payload_json) VALUES(?,?,?,?,?,?)",
                        (NOW.isoformat(), NOW.timestamp()*1000, 'EXECUTION_STAGE_DECISION', 'guarded_execution', 'i', json.dumps({'candidate_id':'c','stage':stage,'status':'passed'})))
        con.execute("INSERT INTO audit_events(timestamp_utc,epoch_ms,event_type,source,entity_id,payload_json) VALUES(?,?,?,?,?,?)",
                    (NOW.isoformat(), NOW.timestamp()*1000, 'AI_SAFETY_GATE_DECISION', 'ollama_safety_gate', 'i', json.dumps({'candidate_id':'c','decision':'BLOCK','confidence':0.42,'threshold':0.8})))
        con.execute("INSERT INTO execution_broker_events_v1(intent_id,timestamp_utc,phase,request_sha256,outcome_class,payload_json) VALUES(?,?,?,?,?,?)",
                    ('i',NOW.isoformat(),'SEND','hash','UNKNOWN','{}'))
    projected = read_execution_workflow(db, cohort='a', now=NOW)
    assert projected['send_observed'] is True
    assert projected['stages'][5]['status'] == 'passed'
    assert projected['stages'][7]['status'] == 'passed'
    assert projected['stages'][6]['status'] == 'passed'
    assert projected['ai'] == {'confidence':0.42, 'threshold':0.8}
    assert projected['confidence_history'][0]['candidate_id'] == 'c'
    assert projected['confidence_history'][0]['confidence'] == 0.42
    assert read_execution_workflow(db, cohort='b', now=NOW)['confidence_history'] == []
    with session(db) as con:
        con.execute("INSERT INTO audit_events(timestamp_utc,epoch_ms,event_type,source,entity_id,payload_json) VALUES(?,?,?,?,?,?)",
                    (NOW.isoformat(), NOW.timestamp()*1000, 'AI_SAFETY_GATE_DECISION', 'ollama_safety_gate', 'i', json.dumps({'candidate_id':'other','decision':'ALLOW','confidence':0.99,'threshold':0.1})))
    assert read_execution_workflow(db, cohort='a', now=NOW)['ai'] == {'confidence':0.42, 'threshold':0.8}
    with session(db) as con:
        con.execute("INSERT INTO audit_events(timestamp_utc,epoch_ms,event_type,source,entity_id,payload_json) VALUES(?,?,?,?,?,?)",
                    (NOW.isoformat(), NOW.timestamp()*1000, 'AI_SAFETY_GATE_DECISION', 'ollama_safety_gate', 'i', json.dumps({'candidate_id':'c','decision':'UNAVAILABLE'})))
    unavailable = read_execution_workflow(db, cohort='a', now=NOW)
    assert unavailable['ai'] == {'confidence':None, 'threshold':None}
    assert unavailable['stages'][6]['status'] == 'unknown'
    assert unavailable['confidence_history'][0]['confidence'] is None
    with session(db) as con:
        con.execute("INSERT INTO execution_broker_events_v1(intent_id,timestamp_utc,phase,request_sha256,outcome_class,payload_json) VALUES(?,?,?,?,?,?)",
                    ('i',NOW.isoformat(),'FINAL_PREFLIGHT','hash','EXCEPTION','{}'))
    assert read_execution_workflow(db, cohort='a', now=NOW)['stages'][8]['status'] == 'unknown'


def test_missing_journal_is_unknown_without_creating_a_file(tmp_path):
    db = tmp_path / 'missing.db'
    result = read_execution_workflow(db, cohort='a', now=NOW)
    assert result['status'] == 'TELEMETRY_UNAVAILABLE'
    assert result['candidate'] is None
    assert result['send_observed'] is False
    assert not db.exists()


def test_legacy_schema_is_unknown_without_migrating(tmp_path):
    import sqlite3

    db = tmp_path / 'legacy.db'
    with sqlite3.connect(db) as con:
        con.execute('CREATE TABLE legacy (id INTEGER)')
    before = db.read_bytes()
    result = read_execution_workflow(db, cohort='a', now=NOW)
    assert result['status'] == 'TELEMETRY_UNAVAILABLE'
    assert result['send_observed'] is False
    assert db.read_bytes() == before


def test_execution_workflow_projects_admission_and_risk_reasons(tmp_path):
    db = tmp_path / 'reasons.db'
    initialize(db)
    with session(db) as con:
        con.execute("INSERT INTO candidate_decisions VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                    ('c1', 'corr1', 'macro_fundamental_event', '1', 'cfg', 'XAUUSDc', 'BUY',
                     NOW.isoformat(), NOW.isoformat(), 'e', 'm', '{}'))
        con.execute("INSERT INTO missed_setups_v1(candidate_id,simulation_policy_hash,strategy_id,symbol,side,status,reason,reference_entry,stop_loss,take_profit,generated_at_utc,expires_at_utc,cost_assumptions_json,payload_json) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    ('c1', 'policy', 'macro_fundamental_event', 'XAUUSDc', 'BUY', 'OBSERVE_ONLY', 'NOT_EXECUTED_RUN_MODE', 4000.0, 3990.0, 4020.0,
                     NOW.isoformat(), NOW.isoformat(), '{}', json.dumps({'account_identity_fingerprint': 'a'})))
        con.execute("""INSERT INTO admissibility_decisions_v1(
                         decision_id, candidate_id, run_mode, admissible, reason, decision_time_utc, policy_hash, arbitration_status, payload_json
                       ) VALUES(?,?,?,?,?,?,?,?,?)""",
                    ('adm1', 'c1', 'observe', 0, 'NOT_EXECUTED_RUN_MODE', NOW.isoformat(), 'ph1', 'REJECTED_RUN_MODE', '{}'))
        con.execute("""INSERT INTO risk_decisions_v1(
                         candidate_id, created_at_utc, approved, risk_profile_fingerprint, safety_snapshot_fingerprint, expires_at_utc, reason_codes_json, payload_json
                       ) VALUES(?,?,?,?,?,?,?,?)""",
                    ('c1', NOW.isoformat(), 0, 'fp1', 'sfp1', NOW.isoformat(), json.dumps(['DRAWDOWN_LIMIT', 'MIN_VOLUME_EXCEEDS_RISK']), '{}'))
    result = read_execution_workflow(db, cohort='a', now=NOW)
    assert result['admission_reason'] == 'NOT_EXECUTED_RUN_MODE'
    assert result['risk_reasons'] == ['DRAWDOWN_LIMIT', 'MIN_VOLUME_EXCEEDS_RISK']


def test_async_execution_safety_block_is_assessed_not_execution_veto(tmp_path):
    db = tmp_path / "async-workflow.db"
    initialize(db)
    with session(db) as con:
        con.execute("INSERT INTO candidate_decisions VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                    ("async-c", "corr", "fixture", "1", "cfg", "EURUSD", "BUY",
                     NOW.isoformat(), NOW.isoformat(), "e", "m", "{}"))
        con.execute("""INSERT INTO missed_setups_v1(
            candidate_id,simulation_policy_hash,strategy_id,symbol,side,
            status,reason,reference_entry,stop_loss,take_profit,
            generated_at_utc,expires_at_utc,cost_assumptions_json,payload_json)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            ("async-c","policy","fixture","EURUSD","BUY","OBSERVE_ONLY",
             "test",1.1,1.0,1.2,NOW.isoformat(),NOW.isoformat(),"{}",
             json.dumps({"account_identity_fingerprint": "a"})))
        con.execute("INSERT INTO order_intents_v1 VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    ("async-i","async-c","key","EURUSD","BUY","0.1","1.1",
                     "1.0","1.2","REJECTED",NOW.isoformat(),
                     None,None,"0","fixture",NOW.isoformat()))
        event = {
            "candidate_id":"async-c", "decision":"BLOCK", "status":"COMPLETED",
            "confidence":.25,"threshold":.8,"authority":"ADVISORY_ONLY",
            "execution_effect":False,"assessment_phase":"ASYNC_POST_PREFLIGHT",
        }
        con.execute("""INSERT INTO audit_events(
            timestamp_utc,epoch_ms,event_type,source,entity_id,payload_json
            ) VALUES(?,?,?,?,?,?)""",
            (NOW.isoformat(),int(NOW.timestamp()*1000),
             "EXECUTION_SAFETY_ADVISORY_ASSESSMENT",
             "execution_safety_advisory","async-i",json.dumps(event)))
    projected = read_execution_workflow(db,cohort="a",now=NOW)
    assert projected["candidate"]["candidate_id"]=="async-c"
    assert projected["stages"][6]["label"]=="AI ADVISORY"
    assert projected["stages"][6]["status"]=="passed"
    assert projected["ai"]=={"confidence":.25,"threshold":.8}
    assert projected["send_observed"] is False
    assert projected["stages"][9]["status"]!="passed"
    assert projected["confidence_history"][0]["decision"]=="BLOCK"
    assert projected["confidence_history"][0]["assessment_status"]=="COMPLETED"
