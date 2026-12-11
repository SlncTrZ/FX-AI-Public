"""Historical confidence bounds and missing evidence, 2026-11-07 02:00."""
from datetime import datetime, timedelta, timezone
import json

from forex_ai.dashboard.execution_workflow import read_execution_workflow
from forex_ai.journal.db import initialize, session


def test_history_is_bounded_chronological_read_only_and_preserves_missing(tmp_path):
    now = datetime(2026, 11, 6, 12, tzinfo=timezone.utc)
    db = tmp_path / 'history.db'
    initialize(db)
    with session(db) as con:
        for index in range(55):
            stamp = (now - timedelta(minutes=55-index)).isoformat()
            candidate = f'c{index:02}'
            con.execute('INSERT INTO candidate_decisions VALUES(?,?,?,?,?,?,?,?,?,?,?,?)',
                        (candidate, 'corr', 'test', '1', 'cfg', 'EURUSD', 'BUY', stamp, stamp, 'e', 'm', '{}'))
            con.execute('''INSERT INTO missed_setups_v1(candidate_id,simulation_policy_hash,strategy_id,
                symbol,side,status,reason,reference_entry,stop_loss,take_profit,generated_at_utc,
                expires_at_utc,cost_assumptions_json,payload_json) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)''',
                (candidate, 'policy', 'test', 'EURUSD', 'BUY', 'WAITING_ENTRY', 'shadow', 1.1, 1, 1.2,
                 stamp, stamp, '{}', json.dumps({'account_identity_fingerprint':'a'})))
    before = db.read_bytes()
    points = read_execution_workflow(db, cohort='a', now=now)['confidence_history']
    assert len(points) == 50
    assert [p['candidate_id'] for p in points] == [f'c{i:02}' for i in range(5, 55)]
    assert all(p['confidence'] is None and p['threshold'] is None for p in points)
    assert db.read_bytes() == before
