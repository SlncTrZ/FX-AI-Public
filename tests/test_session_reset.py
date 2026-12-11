from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import json
import sqlite3
from types import SimpleNamespace
from uuid import uuid4

import pytest

from forex_ai.dashboard import control, live_account, strategy_controls
from forex_ai.journal.db import initialize
from forex_ai.mt5.contracts import canonical_fingerprint

UTC = timezone.utc
ACCOUNT = dict(login=123, server='test-server', currency='USD', balance=100, equity=100)


@pytest.fixture
def reset_env(tmp_path, monkeypatch):
    db = tmp_path / 'test.db'
    initialize(db)
    cfg = SimpleNamespace(db_path=db)
    monkeypatch.setattr(control, 'load_runtime_config', lambda: cfg)
    monkeypatch.setattr(live_account, 'load_runtime_config', lambda: cfg)
    state = SimpleNamespace(account=dict(ACCOUNT), positions=[], orders=[], closed=0, fenced=False)

    @contextmanager
    def fence(*args, **kwargs):
        assert kwargs['exclusive'] is True
        state.fenced = True
        try:
            yield
        finally:
            state.fenced = False

    class Client:
        def __init__(self, cfg): pass
        def connect(self):
            assert state.fenced
            return True
        def account_info(self): return dict(state.account)
        def positions(self): return state.positions
        def active_orders(self): return state.orders
        def close(self): state.closed += 1

    monkeypatch.setattr(strategy_controls, 'strategy_mode_lock', fence)
    monkeypatch.setattr(control, 'MT5Client', Client)
    monkeypatch.setattr(control, 'assert_account_matches', lambda raw, **kwargs: None)
    return db, state


def reset(request_id=None, expected_account=None):
    return control.change_control('reset_session', {
        'confirmation': 'RESET SESSION', 'request_id': request_id or str(uuid4()),
        'expected_account': expected_account if expected_account is not None else {
            k: ACCOUNT[k] for k in ('login', 'server', 'currency')},
    })


def test_displayed_account_must_match_fresh_bound_account_before_reset(reset_env):
    db, state = reset_env
    state.account['login'] = 456
    with pytest.raises(control.ControlDenied, match='EXPECTED_ACCOUNT_MISMATCH'):
        reset()
    assert events(db) == []
    assert state.closed == 1
    assert not state.fenced
    with sqlite3.connect(db) as con:
        assert con.execute('SELECT count(*) FROM order_intents_v1').fetchone()[0] == 0
        assert con.execute('SELECT count(*) FROM trading_control_state').fetchone()[0] == 0
    state.account = dict(ACCOUNT)
    assert live_account.get_session_start_time(db, account=ACCOUNT) == live_account.SESSION_START_TIME
    assert live_account.get_session_start_time(db, account={**ACCOUNT, 'login': 456}) == live_account.SESSION_START_TIME


def test_reset_result_identifies_exact_account(reset_env):
    assert reset()['account_identity'] == {k: ACCOUNT[k] for k in ('login', 'server', 'currency')}


def test_expected_identity_checked_before_returning_cached_success(reset_env):
    db, state = reset_env
    request = str(uuid4())
    reset(request)
    before = events(db)
    wrong_display = {k: ACCOUNT[k] for k in ('login', 'server', 'currency')}
    wrong_display['login'] = 456
    with pytest.raises(control.ControlDenied, match='EXPECTED_ACCOUNT_MISMATCH'):
        reset(request, expected_account=wrong_display)
    assert events(db) == before
    assert state.closed == 2


def events(db):
    with sqlite3.connect(db) as con:
        return con.execute("SELECT timestamp_utc,event_type,payload_json FROM audit_events ORDER BY id").fetchall()


def test_reset_is_atomic_idempotent_exact_scope(reset_env):
    db, state = reset_env
    request = str(uuid4())
    first = reset(request)
    state.account['balance'] = 200
    assert reset(request) == first
    rows = events(db)
    assert [r[1] for r in rows] == ['LEVEL_BASELINE_RESET', 'SESSION_RESET']
    payload = json.loads(rows[1][2])
    fingerprint = canonical_fingerprint({k: ACCOUNT[k] for k in ('login', 'server', 'currency')})
    assert payload['account_identity_fingerprint'] == fingerprint
    assert payload['account_currency'] == 'USD'
    assert payload['session_id'] == payload['request_id'] == request
    assert rows[0][0] == rows[1][0] == payload['baseline']['at'] == first['reset_at']
    assert first['base_v0'] == 100
    state.account['server'] = 'other-server'
    with pytest.raises(control.ControlDenied, match='EXPECTED_ACCOUNT_MISMATCH'):
        reset(request)
    assert events(db) == rows
    assert state.closed == 3


@pytest.mark.parametrize('field,value', [('login', 456), ('server', 'other-server'), ('currency', 'USC')])
def test_expected_identity_field_mismatch_never_writes(reset_env, field, value):
    db, state = reset_env
    expected = {k: ACCOUNT[k] for k in ('login', 'server', 'currency')}
    expected[field] = value
    with pytest.raises(control.ControlDenied, match='EXPECTED_ACCOUNT_MISMATCH'):
        reset(expected_account=expected)
    assert events(db) == []


@pytest.mark.parametrize('expected', [
    None, {}, [], '123',
    {'server': 'test-server', 'currency': 'USD'},
    {'login': 123, 'currency': 'USD'},
    {'login': 123, 'server': 'test-server'},
    {'login': '123', 'server': 'test-server', 'currency': 'USD'},
    {'login': True, 'server': 'test-server', 'currency': 'USD'},
    {'login': 123.0, 'server': 'test-server', 'currency': 'USD'},
    {'login': 0, 'server': 'test-server', 'currency': 'USD'},
    {'login': -1, 'server': 'test-server', 'currency': 'USD'},
    {'login': 123, 'server': '', 'currency': 'USD'},
    {'login': 123, 'server': 'test-server', 'currency': None},
    {'login': 123, 'server': 'test-server', 'currency': ''},
    {'login': 123, 'server': 42, 'currency': 'USD'},
    {'login': 123, 'server': 'test-server', 'currency': 42},
    {'login': 123, 'server': 'test-server', 'currency': 'USD', 'balance': 100},
])
def test_invalid_expected_identity_rejected_before_broker(reset_env, monkeypatch, expected):
    db, state = reset_env
    monkeypatch.setattr(control, '_reset_session_and_baseline', lambda *a: pytest.fail('broker touched'))
    payload = {'confirmation': 'RESET SESSION', 'request_id': str(uuid4()), 'expected_account': expected}
    with pytest.raises(control.ControlDenied, match='INVALID_EXPECTED_ACCOUNT') as denied:
        control.change_control('reset_session', payload)
    assert denied.value.status == 400
    assert state.closed == 0
    assert events(db) == []


def test_missing_expected_identity_rejected_before_broker(reset_env, monkeypatch):
    db, state = reset_env
    monkeypatch.setattr(control, '_reset_session_and_baseline', lambda *a: pytest.fail('broker touched'))
    with pytest.raises(control.ControlDenied, match='INVALID_EXPECTED_ACCOUNT'):
        control.change_control('reset_session', {'confirmation': 'RESET SESSION', 'request_id': str(uuid4())})
    assert events(db) == []


@pytest.mark.parametrize('field,value', [('positions', [{}]), ('orders', [{}]), ('positions', None), ('orders', None)])
def test_exposure_failure_never_writes(reset_env, field, value):
    db, state = reset_env
    setattr(state, field, value)
    with pytest.raises(control.ControlDenied):
        reset()
    assert events(db) == []
    assert state.closed == 1


def test_persisted_boundary_is_exact_and_older_than_start(reset_env, monkeypatch):
    db, state = reset_env
    result = reset()
    boundary = datetime.fromisoformat(result['reset_at'])
    monkeypatch.setattr(live_account, 'SESSION_START_TIME', boundary + timedelta(days=30))
    assert live_account.get_session_start_time(db, account=ACCOUNT) == boundary
    assert live_account.get_session_start_time(db, account={**ACCOUNT, 'server': 'other'}) == live_account.SESSION_START_TIME
    assert live_account.get_session_start_time(db) == live_account.SESSION_START_TIME


def test_financial_snapshot_uses_old_exact_session(reset_env, monkeypatch):
    db, state = reset_env
    result = reset()
    boundary = datetime.fromisoformat(result['reset_at'])
    observed = boundary + timedelta(days=30)
    monkeypatch.setattr(live_account, 'account_matches', lambda raw: True)
    monkeypatch.setattr(live_account, 'resolve_initial_deposit_v0', lambda *a, **kw: (100, 'AUDIT'))
    calls = []
    class Broker:
        def account_info(self): return ACCOUNT
        def history_deals(self, start, end):
            calls.append((start, end))
            return [dict(symbol='XAUUSD', profit=5)]
        def positions(self): return []
    snapshot = live_account.broker_financial_snapshot(Broker(), observed)
    assert snapshot['identity'] == {k: ACCOUNT[k] for k in ('login', 'server', 'currency')}
    assert snapshot['realized_pnl_session'] == 5
    assert calls[-1] == (boundary.timestamp(), observed.timestamp())


def test_session_history_unavailable_preserves_live_financials(reset_env, monkeypatch):
    reset()
    boundary = live_account.get_session_start_time(account=ACCOUNT)
    monkeypatch.setattr(live_account, 'account_matches', lambda raw: True)
    monkeypatch.setattr(live_account, 'resolve_initial_deposit_v0', lambda *a, **kw: (100, 'AUDIT'))

    class Broker:
        def __init__(self): self.calls = 0
        def account_info(self): return dict(ACCOUNT)
        def history_deals(self, start, end):
            self.calls += 1
            return [dict(symbol='XAUUSD', profit=5)] if self.calls == 1 else None
        def positions(self): return []

    snapshot = live_account.broker_financial_snapshot(Broker(), boundary + timedelta(days=1))
    assert snapshot['balance'] == snapshot['equity'] == 100
    assert snapshot['realized_pnl_utc_day'] == 5
    assert snapshot['realized_pnl_session'] is None
    assert snapshot['session_pnl_state'] == 'UNAVAILABLE'
    assert snapshot['session_pnl_reason'] == 'BROKER_SESSION_DEALS_UNAVAILABLE'


def test_inflight_approval_blocks_reset_under_fence(reset_env):
    db, state = reset_env
    with sqlite3.connect(db) as con:
        con.execute("""INSERT INTO order_intents_v1 VALUES
            ('intent','candidate','key','XAUUSD','BUY','1','1','1','1',
             'PREFLIGHT_PASSED','2026-01-01',NULL,NULL,'0',NULL,'2026-01-01')""")
    with pytest.raises(control.ControlDenied, match='SESSION_RESET_EXECUTION_IN_FLIGHT'):
        reset()
    assert events(db) == []


def test_binding_failure_closes_and_never_writes(reset_env, monkeypatch):
    db, state = reset_env
    def deny(*a, **kw):
        assert kw['require_binding'] is True
        raise RuntimeError('binding unavailable')
    monkeypatch.setattr(control, 'assert_account_matches', deny)
    with pytest.raises(control.ControlDenied, match='SESSION_RESET_VERIFICATION_FAILED'):
        reset()
    assert not events(db)
    assert state.closed == 1


def test_audit_failure_rolls_back_baseline(reset_env):
    db, state = reset_env
    with sqlite3.connect(db) as con:
        con.execute("""CREATE TRIGGER fail_session BEFORE INSERT ON audit_events
            WHEN NEW.event_type='SESSION_RESET' BEGIN SELECT RAISE(ABORT,'audit unavailable'); END""")
    with pytest.raises(control.ControlDenied, match='SESSION_RESET_VERIFICATION_FAILED'):
        reset()
    assert not events(db)


def test_corrupt_session_read_is_not_silently_ignored(reset_env):
    db, state = reset_env
    with sqlite3.connect(db) as con:
        con.execute("INSERT INTO audit_events(timestamp_utc,epoch_ms,event_type,source,payload_json) VALUES(?,0,'SESSION_RESET','test','invalid')", (datetime.now(UTC).isoformat(),))
    with pytest.raises(json.JSONDecodeError):
        live_account.get_session_start_time(db, account=ACCOUNT)


def test_request_id_required_before_broker(monkeypatch):
    monkeypatch.setattr(control, '_reset_session_and_baseline', lambda *a: pytest.fail('broker touched'))
    for value in (None, '', 'not-a-uuid', 42):
        with pytest.raises(control.ControlDenied, match='INVALID_RESET_REQUEST_ID'):
            control.change_control('reset_session', {'confirmation': 'RESET SESSION', 'request_id': value})
