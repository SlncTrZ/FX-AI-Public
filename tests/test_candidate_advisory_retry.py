"""Bounded advisory recovery without execution, 2026-11-11 09:15."""
from datetime import datetime, timedelta, timezone
from typing import Any
import pytest
from forex_ai.advisory.decision_provider import GateUnavailable
from forex_ai.journal.db import initialize
from forex_ai.strategy.contracts import CandidateEnvelope
from forex_ai.advisory.candidate_advisory import CandidateAdvisoryQueue


def test_unconfigured_provider_retries_on_due_time_and_stops_after_three(tmp_path):
    db = tmp_path / 'retry.db'
    initialize(db)
    now = datetime(2026, 1, 1, tzinfo=timezone.utc)
    candidate = CandidateEnvelope('retry', 'corr', 's', '1', 'XAUUSD', 'BUY',
                                  100, 90, 120, now, 1, now + timedelta(minutes=5), 'ev', 'm')
    queue = CandidateAdvisoryQueue(db)
    queue.enqueue(candidate, evidence={}, now_utc=now)
    queue.run_once(provider=None, now_utc=now)
    result = queue.get('retry')
    assert result is not None
    assert result['attempt_count'] == 1
    assert result['status'] == 'PENDING'
    assert result['next_retry_at_utc'] == (now + timedelta(seconds=10)).isoformat()
    assert queue.run_once(provider=None, now_utc=now + timedelta(seconds=9)) is None
    queue.run_once(provider=None, now_utc=now + timedelta(seconds=10))
    result = queue.get('retry')
    assert result is not None
    assert result['attempt_count'] == 2
    queue.run_once(provider=None, now_utc=now + timedelta(seconds=40))
    result = queue.get('retry')
    assert result is not None
    assert result['status'] == 'UNAVAILABLE'
    assert result['attempt_count'] == 3
    assert queue.run_once(provider=None, now_utc=now + timedelta(hours=1)) is None


def test_transient_timeout_recovers_without_changing_candidate_context(tmp_path):
    db = tmp_path / 'recover.db'
    initialize(db)
    now = datetime(2026, 1, 1, tzinfo=timezone.utc)
    candidate = CandidateEnvelope('recover', 'corr', 's', '1', 'XAUUSD', 'BUY',
                                  100, 90, 120, now, 1, now + timedelta(minutes=5), 'ev', 'm')
    queue = CandidateAdvisoryQueue(db)
    queue.enqueue(candidate, evidence={}, now_utc=now)

    class Provider:
        model_name = fingerprint = 'fixture'
        protocol_name = 'decision_v1'

        def __init__(self):
            self.states = []

        def decide_questions(self, state, questions):
            self.states.append(state)
            if len(self.states) == 1:
                raise TimeoutError('private transport details')
            return {'action': {'choice': 'insufficient', 'confidence': 0.7}}

    provider: Any = Provider()
    queue.run_once(provider=provider, now_utc=now)
    pending = queue.get('recover')
    assert pending is not None
    assert pending['status'] == 'PENDING'
    assert pending['confidence'] is None
    assert 'private' not in str(pending)
    queue.run_once(provider=provider, now_utc=now + timedelta(seconds=10))
    completed = queue.get('recover')
    assert completed is not None
    assert completed['status'] == 'COMPLETED'
    assert completed['attempt_count'] == 2
    assert completed['confidence'] == 0.7
    assert completed['next_retry_at_utc'] is None
    assert provider.states[0] == provider.states[1]


@pytest.mark.parametrize('reason,status', [
    ('D3_PROVIDER_TIMEOUT', 'PENDING'),
    ('D3_PROVIDER_RATE_LIMITED', 'PENDING'),
    ('D3_PROVIDER_UNAVAILABLE', 'PENDING'),
    ('D3_PROVIDER_AUTH_ERROR', 'UNAVAILABLE'),
    ('D3_INVALID_RESPONSE', 'UNAVAILABLE'),
])
def test_only_transient_provider_failures_are_retried(tmp_path, reason, status):
    db = tmp_path / 'failure.db'
    initialize(db)
    now = datetime(2026, 1, 1, tzinfo=timezone.utc)
    candidate = CandidateEnvelope('failure', 'corr', 's', '1', 'XAUUSD', 'BUY',
                                  100, 90, 120, now, 1, now, 'ev', 'm')
    queue = CandidateAdvisoryQueue(db)
    queue.enqueue(candidate, evidence={}, now_utc=now)

    class Provider:
        model_name = fingerprint = 'fixture'
        protocol_name = 'decision_v1'

        def decide_questions(self, state, questions):
            raise GateUnavailable(reason)

    provider: Any = Provider()
    queue.run_once(provider=provider, now_utc=now)
    result = queue.get('failure')
    assert result is not None
    assert result['status'] == status
    assert result['confidence'] is None
