import hashlib
from datetime import UTC, datetime

import pytest

from forex_ai.advisory.decision_provider import UniversalDecisionProvider
from forex_ai.journal.db import initialize, log_audit_event
from forex_ai.market.decision_market_evidence import EVENT, SCHEMA_VERSION
from forex_ai.market.strategy_conditions import SNAPSHOT_EVENT, compact_condition_market
from scripts.check_advisory_prompt_budget import encode, freeze, run


def fixture(journal):
    now = datetime(2026, 12, 3, tzinfo=UTC).isoformat()
    bar = {'closed_utc': now, 'open': 100, 'high': 102, 'low': 99, 'close': 101,
           'ema20': 100.0254321, 'ema50': 99, 'ema200': 96}
    market = {'schema_version': SCHEMA_VERSION, 'symbol': 'XAUUSDm', 'diagnostic_only': True,
              'timeframes': {tf: {'status': 'FRESH', 'bars': [bar] * 20, 'atr14': 2.31} for tf in ('M5', 'M15', 'H1')}}
    market['fingerprint'] = hashlib.sha256(encode(market)).hexdigest()
    evidence = {'strategy_id': 'test', 'side': 'BUY', 'timeframe': 'M15', 'match_ratio': .6,
                'checks': [{'id': i} for i in range(5)], 'evidence_fingerprint': 'fixture', 'eligible_for_d3': True}
    initialize(journal)
    log_audit_event(journal, event_type=EVENT, source='fixture', entity_id=market['fingerprint'], payload=market)
    log_audit_event(journal, event_type=SNAPSHOT_EVENT, source='fixture', payload={
        'symbol': market['symbol'], 'observed_at': now, 'rows': [evidence], 'market_evidence_ref': market['fingerprint'],
    })
    return market


class ScriptedProvider(UniversalDecisionProvider):
    """Deterministic stand-in; never performs a network call and records sample order."""

    def __init__(self, *, baseline_choices=('BULLISH',), compact_choice='BULLISH',
                 compact_tokens=4000, baseline_tokens=9000):
        super().__init__(endpoint='https://fixture.invalid', api_key='fixture', model='d3:2b-128k')
        self._baseline_choices = list(baseline_choices)
        self._compact_choice = compact_choice
        self._compact_tokens = compact_tokens
        self._baseline_tokens = baseline_tokens
        self.samples = []

    def decide_questions_with_meta(self, state='', questions=None, **kwargs):
        compact = 'bar_columns' in state
        self.samples.append(compact)
        if compact:
            assert questions is not None and 'bar_columns' in questions['signal']['instructions']
            choice, count = self._compact_choice, self._compact_tokens
        else:
            index = sum(not item for item in self.samples) - 1
            choice = self._baseline_choices[min(index, len(self._baseline_choices) - 1)]
            count = self._baseline_tokens
        return {'answers': {'signal': {'choice': choice, 'confidence': .95}}}, {
            'model': self.model, 'input_tokens': count,
        }


def replay(tmp_path, provider, **kwargs):
    db = tmp_path / 'origin.db'
    fixture(db)
    return run(freeze(db, 1), provider, max_cases=1, **kwargs)


def test_receipt_pins_evaluation_policy_and_case_identity(tmp_path):
    result = replay(tmp_path, ScriptedProvider())
    case = result['results'][0]
    assert case['symbol'] == 'XAUUSDm'
    assert case['as_of']
    assert case['baseline']['evaluation_policy'] == 'continuous-d3-v3'
    assert case['compact']['evaluation_policy'] == 'continuous-d3-v4-compact-context5'
    assert case['baseline_repeat_consistent'] is True
    assert result['repeat_baseline'] == 1
    assert result['baseline_repeat_consistent'] is True
    assert result['choice_agreement_count'] == 1
    assert result['confirmation_agreement_count'] == 1
    assert result['choice_and_confirmation_agreement_count'] == 1
    assert result['verdict'] == 'PASS'


@pytest.mark.parametrize(('compact_count', 'verdict'), [(4000, 'PASS'), (4001, 'FAIL')])
def test_stable_reference_repeats_keep_existing_cap_rules(tmp_path, compact_count, verdict):
    provider = ScriptedProvider(compact_tokens=compact_count)
    result = replay(tmp_path, provider, repeat_baseline=2)
    assert provider.samples.count(False) == 2  # a real second sample, not an audit-cache replay
    assert result['repeat_baseline'] == 2
    assert result['requests'] == 3
    assert result['baseline_repeat_consistent'] is True
    assert result['verdict'] == verdict


@pytest.mark.parametrize('choices', [('BULLISH', 'MIXED'), ('MIXED', 'BULLISH')])
def test_unstable_reference_is_inconclusive_and_never_pass(tmp_path, choices):
    provider = ScriptedProvider(baseline_choices=choices)
    result = replay(tmp_path, provider, repeat_baseline=2)
    case = result['results'][0]
    assert case['baseline']['choice'] == choices[0]
    assert case['baseline_repeat_consistent'] is False
    assert result['baseline_repeat_consistent'] is False
    assert result['choice_agreement_count'] == int(choices[0] == 'BULLISH')
    assert result['verdict'] == 'INCONCLUSIVE'


def test_repeat_without_usage_is_retained_and_cannot_pass(tmp_path):
    class MissingRepeatUsage(ScriptedProvider):
        def decide_questions_with_meta(self, *args, **kwargs):
            doc, meta = super().decide_questions_with_meta(*args, **kwargs)
            if self.samples == [False, False]:
                meta.pop('input_tokens')
            return doc, meta

    result = replay(tmp_path, MissingRepeatUsage(), repeat_baseline=2)
    assert result['verdict'] == 'INCONCLUSIVE'
    assert [r['input_tokens'] for r in result['results'][0]['baseline_samples']] == [9000, None]


@pytest.mark.parametrize('repeat_baseline', [0, 4])
def test_repeat_baseline_bounds_are_enforced(tmp_path, repeat_baseline):
    db = tmp_path / 'origin.db'
    fixture(db)
    with pytest.raises(ValueError):
        run(freeze(db, 1), ScriptedProvider(), max_cases=1, repeat_baseline=repeat_baseline)


@pytest.mark.parametrize(('compact_count', 'same_direction', 'verdict'), [
    (4000, True, 'PASS'), (4001, True, 'FAIL'), (3000, False, 'FAIL'), (None, True, 'INCONCLUSIVE'),
])
def test_budget_requires_measured_tokens_and_decision_agreement(tmp_path, compact_count, same_direction, verdict):
    db = tmp_path / 'origin.db'
    original = fixture(db)
    before = db.read_bytes()
    corpus = freeze(db, 1)
    assert db.read_bytes() == before
    assert corpus['cases'][0]['market'] == original
    packed = compact_condition_market(original, 'M15')
    restored = [dict(zip(packed['bar_columns'], row, strict=True)) for row in packed['timeframes']['M15']['bars']]
    assert restored == [{k: v for k, v in bar.items() if k != 'closed_utc'}
                        for bar in original['timeframes']['M15']['bars']]
    assert 'bars' not in packed['timeframes']['H1']
    assert len(packed['timeframes']['H1']['recent_bars']) == 5

    class Provider(UniversalDecisionProvider):
        def decide_questions_with_meta(self, state='', questions=None, **kwargs):
            compact = 'bar_columns' in state
            if compact:
                assert questions is not None and 'bar_columns' in questions['signal']['instructions']
            count = compact_count if compact else 9000
            choice = 'BEARISH' if compact and not same_direction else 'BULLISH'
            return {'answers': {'signal': {'choice': choice, 'confidence': .95}}}, {
                'model': self.model, 'input_tokens': count,
            }

    result = run(corpus, Provider(endpoint='https://fixture.invalid', api_key='fixture', model='d3:2b-128k'),
                 max_cases=1)
    assert result['verdict'] == verdict
    assert result['requests'] == 2
    assert result['max_baseline_input_tokens'] == 9000
    assert result['max_compact_input_tokens'] == compact_count
    assert db.read_bytes() == before
