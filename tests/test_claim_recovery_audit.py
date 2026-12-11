"""Recovery requires durable never-sent evidence, 2026-11-11 10:00."""
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any
import pytest
from forex_ai.execution.claims import claim_dispatch
from forex_ai.execution.state import OrderIntent, ExecutionState
from forex_ai.journal.db import initialize, session
from forex_ai.journal.integration_repository import SQLiteIntentRepository

NOW = datetime(2026,1,1,tzinfo=timezone.utc)

@pytest.mark.parametrize('state,allowed', [(ExecutionState.PREFLIGHT_PASSED,True),(ExecutionState.SEND_STARTED,False),(ExecutionState.UNKNOWN,False)])
def test_recovery_checks_persisted_intent_not_lease_alone(tmp_path,state,allowed):
    from forex_ai.execution.claims import recover_expired_unsent_claim
    db=tmp_path/'recover.db'
    initialize(db)
    repo=SQLiteIntentRepository(db)
    item=OrderIntent(intent_id='i',candidate_id='c',idempotency_key='k',symbol='EURUSD',side='BUY',volume=Decimal('.01'),entry=Decimal('1.1'),stop_loss=Decimal('1.0'),take_profit=Decimal('1.2'),state=state,created_at_utc=NOW)
    repo.save(item)
    args: dict[str, Any]=dict(account_fingerprint='a',candidate_id='c',intent_id='i',idempotency_key='k',worker_id='w',fence_digest='f')
    first=claim_dispatch(db,now_utc=NOW,**args)
    assert first.claim is not None
    assert not recover_expired_unsent_claim(db,first.claim.claim_id,now_utc=NOW)
    assert recover_expired_unsent_claim(db,first.claim.claim_id,now_utc=NOW+timedelta(minutes=5)) is allowed
    assert claim_dispatch(db,now_utc=NOW+timedelta(minutes=5),**args).acquired is allowed
