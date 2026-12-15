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


def test_retry_waits_after_long_timeout(tmp_path):
    db = tmp_path / "late.db"
    initialize(db)
    now = datetime(2026, 1, 1, tzinfo=timezone.utc)
    candidate = CandidateEnvelope("late", "corr", "s", "1", "XAUUSD", "BUY",
                                  100, 90, 120, now, 1, now + timedelta(minutes=5), "ev", "m")
    queue = CandidateAdvisoryQueue(db)
    queue.enqueue(candidate, evidence={}, now_utc=now)

    class Provider:
        protocol_name = "decision_v1"
        def decide_questions(self, state, questions):
            raise GateUnavailable("D3_PROVIDER_TIMEOUT")

    provider: Any = Provider()
    finish = now + timedelta(seconds=45)
    queue.run_once(provider=provider, now_utc=now, clock=lambda: finish)
    result = queue.get("late")
    assert result is not None
    assert result["assessed_at_utc"] == finish.isoformat()
    assert result["next_retry_at_utc"] == (finish + timedelta(seconds=10)).isoformat()
    assert queue.run_once(provider=provider, now_utc=finish) is None


@pytest.mark.parametrize("outcome", ["success", "auth", "timeout", "no_route", "client"])
def test_candidate_prefilters_chain_without_replaying_failed_chain(tmp_path, monkeypatch, outcome):
    from forex_ai.advisory.decision_provider import UniversalDecisionProvider

    db = tmp_path / "chain.db"
    initialize(db)
    now = datetime(2026, 1, 1, tzinfo=timezone.utc)
    candidate = CandidateEnvelope("chain", "corr", "s", "1", "XAUUSD", "BUY",
                                  100, 90, 120, now, 1, now + timedelta(minutes=5), "ev", "m")
    queue = CandidateAdvisoryQueue(db)
    queue.enqueue(candidate, evidence={}, now_utc=now)
    calls = []

    def fake_post(self, state, questions, *, timeout_override):
        calls.append(self.model)
        assert 0 < timeout_override <= 8
        if outcome == "client":
            import httpx
            from forex_ai.advisory.decision_provider import _classify_http_status
            _classify_http_status(httpx.Response(422))
        if outcome == "auth":
            raise GateUnavailable("D3_PROVIDER_AUTH_ERROR")
        if outcome == "timeout":
            raise GateUnavailable("D3_PROVIDER_TIMEOUT")
        return {"action": {"choice": "support", "confidence": .76}}

    monkeypatch.setattr(UniversalDecisionProvider, "_post_questions", fake_post)
    incompatible = UniversalDecisionProvider(endpoint="https://skip.invalid", model="skip",
                                             protocol="systemone_v1", api_key="fake")
    compatible = UniversalDecisionProvider(endpoint="https://valid.invalid", model="valid", api_key="fake")
    routes = (incompatible,) if outcome == "no_route" else (incompatible, compatible)
    provider = UniversalDecisionProvider(endpoint="https://primary.invalid", model="primary",
                                         protocol="systemone_v1", api_key="fake",
                                         fallback_providers=routes, total_timeout_budget_seconds=8)
    queue.run_once(provider=provider, now_utc=now)
    result = queue.get("chain")
    assert result is not None
    assert calls == ([] if outcome == "no_route" else ["valid"])
    if outcome == "success":
        assert result["status"] == "COMPLETED" and result["confidence"] == .76
        assert result["fallback_used"] and result["model_name"] == "valid"
        assert result["model_fingerprint"] == compatible.fingerprint
        assert result["protocol"] == "decision_v1"
        assert result["fallback_reason"] == "CONFIDENCE_PROVENANCE_UNAVAILABLE"
    else:
        assert result["confidence"] is None
        assert result["status"] == ("PENDING" if outcome == "timeout" else "UNAVAILABLE")


def test_fallback_timeout_override_never_exceeds_budget_on_float_tick(tmp_path, monkeypatch):
    from forex_ai.advisory import decision_provider as dp
    from forex_ai.advisory.decision_provider import UniversalDecisionProvider

    db = tmp_path / "float_tick.db"
    initialize(db)
    now = datetime(2026, 1, 1, tzinfo=timezone.utc)
    candidate = CandidateEnvelope("tick", "corr", "s", "1", "XAUUSD", "BUY",
                                  100, 90, 120, now, 1, now + timedelta(minutes=5), "ev", "m")
    queue = CandidateAdvisoryQueue(db)
    queue.enqueue(candidate, evidence={}, now_utc=now)
    # On Windows, coarse monotonic ticks like 120.002 make (t + 8.0) - t == 8.000000000000014.
    monkeypatch.setattr(dp.time, "monotonic", lambda: 120.002)
    seen = []

    def fake_post(self, state, questions, *, timeout_override):
        seen.append(timeout_override)
        assert 0 < timeout_override <= 8
        return {"action": {"choice": "support", "confidence": .76}}

    monkeypatch.setattr(UniversalDecisionProvider, "_post_questions", fake_post)
    compatible = UniversalDecisionProvider(endpoint="https://valid.invalid", model="valid", api_key="fake")
    provider = UniversalDecisionProvider(endpoint="https://primary.invalid", model="primary",
                                         protocol="systemone_v1", api_key="fake",
                                         fallback_providers=(compatible,), total_timeout_budget_seconds=8)
    queue.run_once(provider=provider, now_utc=now)
    result = queue.get("tick")
    assert result is not None and result["status"] == "COMPLETED"
    assert seen == [8.0]
