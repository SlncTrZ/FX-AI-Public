"""Persisted candidates must receive advisory assessment, including observe."""
from datetime import datetime, timedelta, timezone
from forex_ai.advisory.candidate_advisory import CandidateAdvisoryQueue
from forex_ai.journal.db import initialize
from forex_ai.journal.integration_repository import persist_candidate
from forex_ai.strategy.contracts import CandidateEnvelope


def test_missing_expired_candidate_is_queued_without_resetting_existing(tmp_path):
    db = tmp_path / 'recovery.db'
    initialize(db)
    now = datetime(2026, 1, 1, tzinfo=timezone.utc)
    candidate = CandidateEnvelope('historical', 'corr', 's', '1', 'XAUUSD', 'BUY',
                                  100, 90, 120, now, 1, now + timedelta(minutes=5), 'ev', 'm')
    persist_candidate(db, candidate)
    queue = CandidateAdvisoryQueue(db)
    assert queue.enqueue_missing(now_utc=now + timedelta(days=1)) == 1
    result = queue.get('historical')
    assert result is not None and result['status'] == 'PENDING'
    assert queue.enqueue_missing(now_utc=now + timedelta(days=2)) == 0
    assert queue.get('historical') == result
