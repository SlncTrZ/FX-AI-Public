import json
from types import SimpleNamespace

import pytest

from tests.test_signal_wall_observer import Client, Clock, SYMBOLS, audit_by_symbol, observer
from tests.test_decision_provider_burst import _provider
from forex_ai.journal.db import initialize, session
from forex_ai.market import strategy_conditions as conditions


@pytest.fixture
def research(tmp_path, monkeypatch):
    db = tmp_path / 'wall.db'
    initialize(db)
    clock = Clock()
    monkeypatch.setattr(observer, 'monotonic', lambda: clock().timestamp())
    monkeypatch.setattr(observer, 'load_strategy_snapshot', lambda **kw: SimpleNamespace(strategies={}))
    monkeypatch.setattr(conditions, 'catalog_conditions', lambda: {})
    original = observer.build_wall

    def wall(*args, **kwargs):
        result = original(*args, **kwargs)
        result['timeframes'][1]['cells'][6]['state'] = 'BULL'
        return result

    monkeypatch.setattr(observer, 'build_wall', wall)
    calls = []

    def post(state, questions, *, timeout_override):
        calls.append((json.loads(state)['symbol'], timeout_override))
        clock.forward(timeout_override)
        return {}

    provider = _provider()
    monkeypatch.setattr(provider, '_post_questions', post)

    def run(budget=240, timeout=20, model=provider):
        monkeypatch.setenv('FOREX_AI_SIGNAL_WALL_RESEARCH_BUDGET_SECONDS', str(budget))
        monkeypatch.setenv('FOREX_AI_SIGNAL_WALL_REVIEW_TIMEOUT_SECONDS', str(timeout))
        observer.run(client=Client(clock), db_path=db, provider=model, clock=clock)
        return calls

    return db, run


def receipts(db, event):
    with session(db) as conn:
        return [json.loads(row[0]) for row in conn.execute(
            'SELECT payload_json FROM audit_events WHERE event_type=? ORDER BY id', (event,))]


def test_slow_xau_review_does_not_starve_btc_review(research, monkeypatch):
    db, run = research
    order = []
    def sweep(*args, **kwargs):
        order.append(len(receipts(db, 'SIGNAL_WALL_D3_REVIEW')))
    monkeypatch.setattr(observer, 'observe_all', sweep)
    assert run() == [(symbol, 20) for symbol in SYMBOLS]
    assert order == [2, 2]


def test_budget_exhausted_writes_skip_receipt_and_keeps_walls(research):
    db, run = research
    assert run(21.5) == [(SYMBOLS[0], 20), (SYMBOLS[1], 1.5)]
    skipped = receipts(db, 'SIGNAL_WALL_RESEARCH_SKIPPED')
    assert [r['symbol'] for r in skipped] == list(SYMBOLS)
    assert all(r['diagnostic_only'] and r['reason'] == 'BUDGET_EXHAUSTED' for r in skipped)
    assert set(audit_by_symbol(db)) == set(SYMBOLS)


@pytest.mark.parametrize('timeout,expected', [(0, 1), (99, 60), ('nan', 20)])
def test_review_timeout_override_is_passed_and_clamped(research, timeout, expected):
    _, run = research
    calls = []
    class Model:
        fingerprint = 'fixture'
        def decide_questions_with_meta(self, *, state, questions, timeout_override):
            calls.append(timeout_override)
            return {}, {}
    run(timeout=timeout, model=Model())
    assert calls == [expected, expected]


def test_non_gate_exception_records_failure_receipt(research, monkeypatch):
    db, run = research
    def fail(*args, **kwargs):
        raise RuntimeError('private detail')
    monkeypatch.setattr(observer, 'observe_all', fail)
    run()
    failed = receipts(db, 'SIGNAL_WALL_RESEARCH_FAILED')
    assert [r['symbol'] for r in failed] == list(SYMBOLS)
    assert 'private detail' not in str(failed)


def test_budget_zero_persists_walls_and_snapshots_without_review(research):
    db, run = research
    assert run(0) == []
    assert set(audit_by_symbol(db)) == set(SYMBOLS)
    assert [r['symbol'] for r in receipts(db, conditions.SNAPSHOT_EVENT)] == list(SYMBOLS)


def test_missing_provider_skips_research(research, monkeypatch):
    _, run = research
    monkeypatch.setattr(observer, 'observe_review', lambda *a, **kw: pytest.fail('unexpected review'))
    run(model=None)


def test_legacy_provider_without_timeout_keyword(research):
    _, run = research
    calls = []

    class Legacy:
        fingerprint = 'legacy'

        def decide_questions(self, *, state, questions):
            calls.append(json.loads(state)['symbol'])
            return {}

    run(model=Legacy())
    assert calls == list(SYMBOLS)


def test_condition_sweep_rechecks_remaining_before_each_call(research, monkeypatch):
    db, run = research
    spec = conditions.ConditionSpec(instrument='XAUUSD', timeframe='M15')
    monkeypatch.setattr(conditions, 'catalog_conditions', lambda: {'gold': spec})
    evaluate = conditions.evaluate_conditions

    def eligible(*args, **kwargs):
        return {**evaluate(*args, **kwargs), 'eligible_for_d3': True}

    monkeypatch.setattr(conditions, 'evaluate_conditions', eligible)
    assert run(46) == [(SYMBOLS[0], 20), (SYMBOLS[1], 20), (SYMBOLS[0], 6)]
    assert [r['symbol'] for r in receipts(db, 'SIGNAL_WALL_RESEARCH_SKIPPED')] == list(SYMBOLS)
