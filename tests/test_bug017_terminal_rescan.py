import json
from datetime import timedelta
from decimal import Decimal as D

from forex_ai.execution.rejection import reject_unsent_entry
from forex_ai.execution.state import ExecutionState, OrderIntent
from forex_ai.journal.db import session
from forex_ai.journal.integration_repository import SQLiteIntentRepository
from tests.test_p1_reservation_rescan import NOW, _fixture, _journal, _scan

def test_rejected_intent_remains_terminal_after_reservation_released(tmp_path):
    db,orch,_,args=_fixture(tmp_path)
    first=_scan(orch,args)
    risk=first.risk_result
    candidate=first.strategy_result.candidate
    assert first.executable and first.reservation_id and risk and candidate
    it=OrderIntent(intent_id='synthetic-unsent',candidate_id=candidate.candidate_id,
        idempotency_key='synthetic-intent-key',symbol=candidate.symbol,side=candidate.side,
        volume=risk.normalized_volume,entry=risk.executable_entry,stop_loss=risk.stop_loss,
        take_profit=risk.take_profit,state=ExecutionState.PREFLIGHT_PASSED,created_at_utc=NOW,
        filled_volume=D('0'))
    SQLiteIntentRepository(db).save(it)
    out=reject_unsent_entry(db,intent_id=it.intent_id,account_fingerprint=args['account'].identity_fingerprint,
        reason='FRESH_RISK_REJECTED',now_utc=NOW+timedelta(seconds=2))
    assert out.state is ExecutionState.REJECTED
    before=_journal(db)
    assert before[2][0][1]=='RELEASED'
    again=_scan(orch,args,seconds=3)
    assert not again.executable and again.reservation_id is None and _journal(db)==before
    assert again.blocked_reasons==('TERMINAL_INTENT_ALREADY_RECORDED',)
    with session(db) as con:
        obj=json.loads(con.execute("select payload_json from audit_events where event_type='TERMINAL_INTENT_RESCAN_SKIPPED'").fetchone()[0])
        assert obj['intent_state']=='REJECTED'
        assert obj['intent_id']=='synthetic-unsent'
        assert 'reservation_id' not in obj and 'reservation_state' not in obj
        assert obj['prior_admission_preserved'] is True
        assert con.execute("select count(*) from audit_events where event_type='ACTIVE_RESERVATION_RESCAN_SKIPPED'").fetchone()[0] == 0
        assert obj['duplicate_execution_authority'] is False
        assert con.execute("select count(*) from execution_broker_events_v1 where phase='SEND'").fetchone()[0]==0
        assert con.execute("select count(*) from execution_unsent_rejection_proofs_v1").fetchone()[0]==1
