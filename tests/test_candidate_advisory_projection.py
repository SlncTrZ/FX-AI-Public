"""Candidate advisory projection without execution authority, 2026-11-11 08:25."""
from datetime import datetime, timezone
import json
import pytest

from forex_ai.dashboard.execution_workflow import read_execution_workflow
from forex_ai.journal.db import initialize, session


def test_observe_candidate_advisory_projects_without_order_intent(tmp_path):
    now = datetime(2026, 11, 11, 1, tzinfo=timezone.utc)
    stamp = now.isoformat()
    db = tmp_path / 'advisory.db'
    initialize(db)
    with session(db) as con:
        con.execute('INSERT INTO candidate_decisions VALUES(?,?,?,?,?,?,?,?,?,?,?,?)',
                    ('c', 'corr', 'test', '1', 'cfg', 'EURUSD', 'BUY', stamp, stamp, 'e', 'm', '{}'))
        con.execute('''INSERT INTO missed_setups_v1(candidate_id,simulation_policy_hash,strategy_id,
            symbol,side,status,reason,reference_entry,stop_loss,take_profit,generated_at_utc,
            expires_at_utc,cost_assumptions_json,payload_json) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)''',
                    ('c', 'policy', 'test', 'EURUSD', 'BUY', 'WAITING_ENTRY', 'shadow', 1.1, 1, 1.2,
                     stamp, stamp, '{}', json.dumps({'account_identity_fingerprint': 'a'})))
        con.execute('''INSERT INTO audit_events(timestamp_utc,epoch_ms,event_type,source,entity_id,payload_json)
            VALUES(?,?,?,?,?,?)''', (stamp, 0, 'CANDIDATE_ADVISORY_ASSESSMENT', 'candidate_advisory', 'c',
            json.dumps({'candidate_id': 'c', 'status': 'COMPLETED', 'confidence': 0.67,
                        'threshold': 0.8, 'decision': 'OPPOSE', 'reason': 'CANDIDATE_ASSESSED',
                        'model_name': 'fixture-model', 'assessed_at_utc': stamp})))
    before = db.read_bytes()
    result = read_execution_workflow(db, cohort='a', now=now)
    assert result['confidence_history'][0]['confidence'] == 0.67
    assert result['confidence_history'][0]['assessment_status'] == 'COMPLETED'
    assert result['confidence_history'][0]['reason'] == 'CANDIDATE_ASSESSED'
    assert result['confidence_history'][0]['model_name'] == 'fixture-model'
    assert result['confidence_history'][0]['assessed_at_utc'] == stamp
    assert result['ai']['confidence'] == 0.67
    assert result['stages'][6]['status'] == 'passed'
    assert result['stages'][4]['status'] == 'unknown'
    assert result['send_observed'] is False
    assert db.read_bytes() == before


@pytest.mark.parametrize('status', ['PENDING', 'UNAVAILABLE'])
def test_incomplete_advisory_never_publishes_embedded_confidence(tmp_path, status):
    from forex_ai.dashboard.execution_workflow import _candidate_advisory
    import sqlite3

    now = datetime(2026, 11, 11, 1, tzinfo=timezone.utc)
    db = tmp_path / 'status.db'
    initialize(db)
    with session(db) as con:
        con.execute('''INSERT INTO audit_events(timestamp_utc,epoch_ms,event_type,source,entity_id,payload_json)
            VALUES(?,?,?,?,?,?)''', (now.isoformat(), 0, 'CANDIDATE_ADVISORY_ASSESSMENT',
            'candidate_advisory', 'c', json.dumps({'candidate_id': 'c', 'status': status,
                                                 'confidence': 0.99, 'threshold': 0.8})))
    with sqlite3.connect(db) as con:
        result = _candidate_advisory(con, 'c', now)
        assert result is not None
        assert result['assessment_status'] == status
        assert result['confidence'] is None
        assert result['threshold'] is None
        assert _candidate_advisory(con, 'other', now) is None
