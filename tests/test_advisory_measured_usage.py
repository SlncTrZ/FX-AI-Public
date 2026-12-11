import json
from datetime import UTC, datetime

import httpx
import pytest

from forex_ai.advisory.decision_provider import UniversalDecisionProvider
from forex_ai.advisory.usage import provider_usage
from forex_ai.journal.db import initialize, session
from forex_ai.market.strategy_conditions import review_conditions


@pytest.mark.parametrize(('protocol', 'reported', 'expected'), [
    ('openai_chat', {'usage': {'prompt_tokens': 123, 'completion_tokens': 0, 'cost_usd': .001}}, (123, 0, .001)),
    ('ollama_chat', {'prompt_eval_count': 99, 'eval_count': 7}, (99, 7, None)),
    ('decision_v1', {'usage': {'input_tokens': True, 'output_tokens': -3, 'cost_usd': '0'}}, (None, None, None)),
    ('decision_v1', {}, (None, None, None)),
])
def test_no_usage_count_is_inferred(protocol, reported, expected):
    measured = provider_usage(reported, protocol=protocol)
    assert tuple(measured[k] for k in ('input_tokens', 'output_tokens', 'cost_usd')) == expected
    assert measured['usage_source'] == ('PROVIDER_UNREPORTED' if expected == (None, None, None) else 'PROVIDER_REPORTED')


def test_condition_audit_persists_only_actual_successful_provider_measurement(tmp_path, monkeypatch):
    db = tmp_path / 'usage.db'
    initialize(db)
    now = datetime(2026, 12, 3, tzinfo=UTC)
    calls = []

    def request(req):
        calls.append(req.url.host)
        if len(calls) == 1:
            return httpx.Response(503)
        return httpx.Response(200, json={
            'results': {'signal': {'choice': 'BULLISH', 'confidence': .9, 'probabilities': {'BULLISH': .9, 'BEARISH': .1}}},
            'usage': {'input_tokens': 4175, 'output_tokens': 48},
        })

    real_client = httpx.Client
    monkeypatch.setattr(httpx, 'Client', lambda **kw: real_client(transport=httpx.MockTransport(request), **kw))
    fallback = UniversalDecisionProvider(endpoint='https://fallback.invalid', model='d3:2b', api_key='fake')
    primary = UniversalDecisionProvider(endpoint='https://primary.invalid', model='d3:4b', api_key='fake',
        fallback_providers=(fallback,))
    evidence = {'symbol': 'XAUUSD', 'strategy_id': 'test', 'side': 'BUY', 'timeframe': 'M15', 'match_ratio': .8,
        'checks': [], 'evidence_fingerprint': 'fixture', 'eligible_for_d3': True}
    result = review_conditions(db, evidence=evidence, provider=primary, now_utc=now)
    assert result['status'] == 'REVIEWED'
    assert result['input_tokens'] == 4175 and result['output_tokens'] == 48
    assert result['cost_usd'] is None and result['usage_source'] == 'PROVIDER_REPORTED'
    assert result['used_model'] == 'd3:2b' and result['confirmed_for_trading'] is False
    assert review_conditions(db, evidence=evidence, provider=primary, now_utc=now) == result
    assert calls == ['primary.invalid', 'fallback.invalid']
    with session(db) as con:
        events = con.execute("SELECT payload_json FROM audit_events WHERE event_type='STRATEGY_CONDITION_REVIEW'").fetchall()
    assert [json.loads(row[0]) for row in events] == [result]
