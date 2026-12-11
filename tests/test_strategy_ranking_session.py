"""Session boundaries must never import pre-reset shadow setups."""
from datetime import timedelta
import json
import pytest

from forex_ai.journal.missed_tracker import MissedSetupStatus

from forex_ai.dashboard.strategy_ranking import read_strategy_ranking
from forex_ai.journal.db import initialize, session
from test_strategy_ranking import NOW, A, add, ACCOUNT, ACCOUNT_FINGERPRINT


def reset(db, at, *, fingerprint=ACCOUNT_FINGERPRINT, currency='USD', payload=None):
    if payload is None:
        payload = {'account_identity_fingerprint': fingerprint,
                   'account_currency': currency, 'session_id': 'reset-1'}
    with session(db) as con:
        con.execute(
            'INSERT INTO audit_events(timestamp_utc,epoch_ms,event_type,source,entity_id,payload_json) '
            'VALUES(?,?,?,?,?,?)',
            (at.isoformat(), int(at.timestamp()*1000), 'SESSION_RESET', 'dashboard',
             '123', json.dumps(payload)))


def entry(db, key, generated, entered, pnl=10):
    setup = add(db, key, A, pnl)
    with session(db) as con:
        con.execute('UPDATE missed_setups_v1 SET generated_at_utc=?,entered_at_utc=? WHERE candidate_id=?',
                    (generated.isoformat(), entered.isoformat(), setup.candidate_id))
    return setup


def strategy(result):
    return next(row for row in result['strategies'] if row['strategy_id'] == A)


@pytest.mark.parametrize('state,bound,expected', [('LIVE', True, ACCOUNT), ('STALE', True, None), ('LIVE', False, None)])
def test_status_exposes_only_current_bound_live_identity(tmp_path, monkeypatch, state, bound, expected):
    from types import SimpleNamespace
    from forex_ai.dashboard import server
    db = tmp_path/'status.db'
    initialize(db)
    monkeypatch.setattr(server, 'load_runtime_config', lambda: SimpleNamespace(db_path=db))
    monkeypatch.setattr(server, 'assess_runtime_health', lambda *a, **k: SimpleNamespace(
        healthy=True, reasons=[], latest_heartbeat_state=None, latest_heartbeat_age_seconds=None,
        db_integrity='ok', free_bytes=0, unresolved_execution_intents=0))
    monkeypatch.setattr(server, 'read_services', lambda: [])
    monkeypatch.setattr(server, 'load_execution_enabled', lambda: False)
    monkeypatch.setattr(server, '_risk_summary', lambda: {})
    monkeypatch.setattr(server.LIVE_ACCOUNT, 'snapshot', lambda: {
        'state': state, 'bound': bound, 'mode': 'DEMO', 'age_seconds': 0, 'identity': ACCOUNT,
        'session_pnl_state': 'UNAVAILABLE', 'session_pnl_reason': 'BROKER_SESSION_DEALS_UNAVAILABLE'})
    status = server.read_status()
    assert status['account']['identity'] == expected
    assert status['metrics']['session_pnl_state'] == 'UNAVAILABLE'
    assert status['metrics']['session_pnl_reason'] == 'BROKER_SESSION_DEALS_UNAVAILABLE'


@pytest.mark.parametrize('connect_result,expected', [
    (False, 'MT5_CONNECT_FALSE'),
    (RuntimeError('secret credential/account details'), 'MT5_CONNECT_EXCEPTION'),
])
def test_bound_ranking_reports_current_connect_failure_without_snapshot(
        tmp_path, monkeypatch, caplog, connect_result, expected):
    from types import SimpleNamespace
    from forex_ai.dashboard import strategy_ranking
    import forex_ai.mt5.client as mt5

    db = tmp_path/'ranking.db'
    initialize(db)
    cached = read_strategy_ranking(db, now=NOW)
    calls = []

    class Client:
        def __init__(self, cfg): pass
        def connect(self):
            calls.append('connect')
            if isinstance(connect_result, Exception):
                raise connect_result
            return connect_result
        def account_info(self):
            pytest.fail('Disconnected client must not read identity')
        def close(self): calls.append('close')

    monkeypatch.setattr(mt5, 'MT5Client', Client)
    result = strategy_ranking.read_bound_strategy_ranking(SimpleNamespace(db_path=db), now=NOW)
    assert result['identity_reason'] == expected
    assert result['status'] == 'ACCOUNT_IDENTITY_UNAVAILABLE'
    assert result['cohort_fingerprint'] is None
    assert result['strategies'] == cached['strategies']
    assert calls == ['connect', 'close']
    assert 'secret' not in json.dumps(result) + caplog.text
    with session(db) as con:
        assert con.execute("SELECT count(*) FROM audit_events WHERE event_type='STRATEGY_RANKING_SNAPSHOT'").fetchone()[0] == 0


@pytest.mark.parametrize('current,binding_error,expected', [
    (None, None, 'MT5_ACCOUNT_MISSING'),
    ({}, None, 'MT5_ACCOUNT_MALFORMED'),
    ([], None, 'MT5_ACCOUNT_MALFORMED'),
    (dict(ACCOUNT, login=True), None, 'MT5_ACCOUNT_MALFORMED'),
    (dict(ACCOUNT, login='101'), None, 'MT5_ACCOUNT_MALFORMED'),
    (dict(ACCOUNT, login=0), None, 'MT5_ACCOUNT_MALFORMED'),
    (dict(ACCOUNT, server=' '), None, 'MT5_ACCOUNT_MALFORMED'),
    (dict(ACCOUNT, currency=None), None, 'MT5_ACCOUNT_MALFORMED'),
    (RuntimeError('secret account read'), None, 'MT5_ACCOUNT_EXCEPTION'),
    (ACCOUNT, 'ACCOUNT_BINDING_MISSING', 'ACCOUNT_BINDING_MISSING'),
    (ACCOUNT, 'ACCOUNT_BINDING_INVALID', 'ACCOUNT_BINDING_INVALID'),
    (ACCOUNT, 'ACCOUNT_IDENTITY_MISMATCH', 'ACCOUNT_IDENTITY_MISMATCH'),
    (ACCOUNT, 'secret unknown binding reason', 'ACCOUNT_BINDING_ERROR'),
    (ACCOUNT, RuntimeError('secret binding IO'), 'ACCOUNT_BINDING_EXCEPTION'),
])
def test_bound_ranking_sanitizes_account_and_binding_failures(
        tmp_path, monkeypatch, caplog, current, binding_error, expected):
    from types import SimpleNamespace
    from forex_ai.dashboard import strategy_ranking
    import forex_ai.mt5.client as mt5
    import forex_ai.risk.account_guard as guard

    db = tmp_path/'ranking.db'
    initialize(db)
    read_strategy_ranking(db, now=NOW)
    calls = []

    class Client:
        def __init__(self, cfg): pass
        def connect(self):
            calls.append('connect')
            return True
        def account_info(self):
            calls.append('account')
            if isinstance(current, Exception):
                raise current
            return current
        def close(self): calls.append('close')

    def check_binding(account, *, require_binding):
        calls.append('binding')
        assert require_binding is True
        if isinstance(binding_error, Exception):
            raise binding_error
        if binding_error:
            raise guard.AccountBindingError(binding_error)

    monkeypatch.setattr(mt5, 'MT5Client', Client)
    monkeypatch.setattr(guard, 'assert_account_matches', check_binding)
    result = strategy_ranking.read_bound_strategy_ranking(SimpleNamespace(db_path=db), now=NOW)
    assert result['identity_reason'] == expected
    assert result['status'] == 'ACCOUNT_IDENTITY_UNAVAILABLE'
    assert result['cohort_fingerprint'] is None
    assert all(row['closed'] == row['shadow_orders'] == row['pending'] == 0
               for row in result['strategies'])
    assert calls == ['connect', 'account'] + (['binding'] if binding_error else []) + ['close']
    assert 'secret' not in json.dumps(result) + caplog.text


@pytest.mark.parametrize('connected', [True, False])
def test_bound_ranking_close_error_fails_closed_without_masking_primary_reason(
        tmp_path, monkeypatch, caplog, connected):
    from types import SimpleNamespace
    from forex_ai.dashboard import strategy_ranking
    import forex_ai.mt5.client as mt5
    import forex_ai.risk.account_guard as guard

    db = tmp_path/'ranking.db'
    initialize(db)
    entry(db, 'account-a', NOW-timedelta(hours=1), NOW-timedelta(minutes=5), 99)
    calls = []

    class Client:
        def __init__(self, cfg): pass
        def connect(self):
            calls.append('connect')
            return connected
        def account_info(self):
            calls.append('account')
            return ACCOUNT
        def close(self):
            calls.append('close')
            raise RuntimeError('secret close credential/account')

    monkeypatch.setattr(mt5, 'MT5Client', Client)
    monkeypatch.setattr(guard, 'assert_account_matches', lambda *a, **k: None)
    result = strategy_ranking.read_bound_strategy_ranking(SimpleNamespace(db_path=db), now=NOW)
    assert result['identity_reason'] == ('MT5_CLOSE_EXCEPTION' if connected else 'MT5_CONNECT_FALSE')
    assert result['identity_close_reason'] == 'MT5_CLOSE_EXCEPTION'
    assert result['status'] == 'ACCOUNT_IDENTITY_UNAVAILABLE'
    assert result['cohort_fingerprint'] is None
    assert strategy(result)['net_pnl'] is None
    assert calls == ['connect'] + (['account'] if connected else []) + ['close']
    assert 'secret' not in json.dumps(result) + caplog.text


def test_dashboard_reader_supplies_binding_verified_current_account(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from forex_ai.dashboard import strategy_ranking
    from forex_ai.risk.account_guard import bind_account

    db = tmp_path/'ranking.db'
    initialize(db)
    entry(db, 'account-a', NOW-timedelta(hours=1), NOW-timedelta(minutes=5), 99)
    binding = tmp_path/'binding'
    bind_account(ACCOUNT, path=binding)
    import forex_ai.risk.account_guard as guard
    monkeypatch.setattr(guard, 'DEFAULT_FINGERPRINT_PATH', binding)
    calls = []
    class Client:
        def __init__(self, cfg): pass
        def connect(self): return True
        def account_info(self): return ACCOUNT
        def close(self): calls.append('disconnect')
    import forex_ai.mt5.client as mt5
    monkeypatch.setattr(mt5, 'MT5Client', Client)
    result = strategy_ranking.read_bound_strategy_ranking(SimpleNamespace(db_path=db), now=NOW)
    assert strategy(result)['net_pnl'] == 99
    assert result['identity_reason'] is None
    assert result['identity_close_reason'] is None
    assert calls == ['disconnect']
    bind_account(dict(ACCOUNT, server='Other-Server'), path=binding, confirm_overwrite=True)
    unavailable = strategy_ranking.read_bound_strategy_ranking(SimpleNamespace(db_path=db), now=NOW)
    assert strategy(unavailable)['net_pnl'] is None
    assert unavailable['cohort_fingerprint'] is None
    assert calls == ['disconnect', 'disconnect']


@pytest.mark.parametrize('account', [None, {}, {'login': 101, 'currency': 'USD'},
    dict(ACCOUNT, login=True), dict(ACCOUNT, login='101'), dict(ACCOUNT, server=' ')])
def test_missing_authority_is_explicitly_unavailable_even_after_cached_account_snapshot(tmp_path, account):
    db = tmp_path/'ranking.db'
    initialize(db)
    entry(db, 'account-a', NOW-timedelta(hours=1), NOW-timedelta(minutes=5), 99)
    assert strategy(read_strategy_ranking(db, account=ACCOUNT, now=NOW))['net_pnl'] == 99
    result = read_strategy_ranking(db, account=account, now=NOW)
    assert result['status'] == 'ACCOUNT_IDENTITY_UNAVAILABLE'
    assert result['cohort_fingerprint'] is None and result['currency'] is None
    assert all(r['closed'] == r['shadow_orders'] == r['pending'] == 0 for r in result['strategies'])


@pytest.mark.parametrize('account', [dict(ACCOUNT, login=202), dict(ACCOUNT, server='Broker-B'), dict(ACCOUNT, currency='USC')])
def test_each_exact_identity_component_isolates_cached_rankings(tmp_path, account):
    db = tmp_path/'ranking.db'
    initialize(db)
    entry(db, 'account-a', NOW-timedelta(hours=1), NOW-timedelta(minutes=5), 99)
    before = read_strategy_ranking(db, account=ACCOUNT, now=NOW)
    assert strategy(before)['net_pnl'] == 99
    after = read_strategy_ranking(db, account=account, now=NOW)
    assert strategy(after)['net_pnl'] is None
    assert strategy(after)['shadow_orders'] == 0
    assert read_strategy_ranking(db, account=ACCOUNT, now=NOW) == before


def test_bound_b_reset_never_selects_account_a_evidence(tmp_path):
    from forex_ai.mt5.contracts import canonical_fingerprint

    db = tmp_path/'ranking.db'
    initialize(db)
    account_a = {'login': 101, 'server': 'Broker-A', 'currency': 'USD'}
    account_b = {'login': 202, 'server': 'Broker-B', 'currency': 'USD'}
    setup = entry(db, 'account-a-only', NOW-timedelta(hours=1), NOW-timedelta(minutes=5), 99)
    with session(db) as con:
        payload = json.loads(con.execute('SELECT payload_json FROM missed_setups_v1').fetchone()[0])
        payload['account_identity_fingerprint'] = canonical_fingerprint(account_a)
        con.execute('UPDATE missed_setups_v1 SET payload_json=? WHERE candidate_id=?',
                    (json.dumps(payload), setup.candidate_id))
    reset(db, NOW-timedelta(minutes=30), fingerprint=canonical_fingerprint(account_b))

    result = read_strategy_ranking(db, now=NOW, account=account_b)

    assert result['cohort_fingerprint'] == canonical_fingerprint(account_b)
    assert result['session_started_at'] == (NOW-timedelta(minutes=30)).isoformat()
    row = strategy(result)
    assert row['closed'] == row['shadow_orders'] == row['shadow_closed'] == 0
    assert row['net_pnl'] is None and row['rank'] is None


def test_reset_excludes_earlier_setups_even_when_they_enter_and_close_after_reset(tmp_path):

    db = tmp_path/'ranking.db'
    initialize(db)
    boundary = NOW-timedelta(minutes=30)
    entry(db, 'old', boundary-timedelta(seconds=1), boundary+timedelta(seconds=1), 100)
    entry(db, 'new', boundary+timedelta(seconds=1), boundary+timedelta(seconds=2), 3)
    reset(db, boundary)
    row = strategy(read_strategy_ranking(db, account=ACCOUNT, now=NOW))
    assert row['net_pnl'] == 3
    assert row['closed'] == row['shadow_orders'] == row['shadow_closed'] == 1


def test_reset_invalidates_existing_snapshot_inside_refresh_bucket(tmp_path):
    db = tmp_path/'ranking.db'
    initialize(db)
    entry(db, 'old', NOW-timedelta(hours=1), NOW-timedelta(minutes=5))
    before = read_strategy_ranking(db, account=ACCOUNT, now=NOW)
    assert strategy(before)['closed'] == 1
    reset(db, NOW+timedelta(minutes=1))
    after = read_strategy_ranking(db, account=ACCOUNT, now=NOW+timedelta(minutes=2))
    assert strategy(after)['closed'] == strategy(after)['shadow_orders'] == 0
    assert after['session_started_at'] == (NOW+timedelta(minutes=1)).isoformat()
    assert after['session_reset_event_id'] is not None
    assert read_strategy_ranking(db, account=ACCOUNT, now=NOW+timedelta(minutes=3)) == after
    with session(db) as con:
        assert con.execute("SELECT count(*) FROM audit_events WHERE event_type='STRATEGY_RANKING_SNAPSHOT'").fetchone()[0] == 2
        assert con.execute('SELECT count(*) FROM missed_setups_v1').fetchone()[0] == 1


def test_latest_matching_reset_not_other_currency_or_account_or_future(tmp_path):
    db = tmp_path/'ranking.db'
    initialize(db)
    entry(db, 'old', NOW-timedelta(hours=2), NOW-timedelta(minutes=5), 100)
    entry(db, 'middle', NOW-timedelta(minutes=45), NOW-timedelta(minutes=5), 50)
    entry(db, 'current', NOW-timedelta(minutes=20), NOW-timedelta(minutes=5), 3)
    reset(db, NOW-timedelta(hours=1))
    reset(db, NOW-timedelta(minutes=30))
    reset(db, NOW-timedelta(minutes=10), fingerprint='other-server-account')
    reset(db, NOW-timedelta(minutes=9), currency='USC')
    reset(db, NOW+timedelta(minutes=1))
    row = strategy(read_strategy_ranking(db, account=ACCOUNT, now=NOW))
    assert row['net_pnl'] == 3
    assert row['shadow_orders'] == 1


def test_login_only_legacy_reset_is_not_attributed_from_baseline_or_entity(tmp_path):
    db = tmp_path/'ranking.db'
    initialize(db)
    entry(db, 'old', NOW-timedelta(hours=1), NOW-timedelta(minutes=5), 7)
    reset(db, NOW-timedelta(minutes=10), payload={
        'balance': '100', 'baseline': {'at': (NOW-timedelta(minutes=10)).isoformat()}})
    assert strategy(read_strategy_ranking(db, account=ACCOUNT, now=NOW))['net_pnl'] == 7


def test_reset_excludes_pending_setups_and_keeps_exact_boundary(tmp_path):
    db = tmp_path/'ranking.db'
    initialize(db)
    boundary = NOW-timedelta(minutes=30)
    add(db, 'old-pending', A, None, status=MissedSetupStatus.OPEN_SIMULATED)
    entry(db, 'on-boundary', boundary, boundary, 4)
    reset(db, boundary)
    row = strategy(read_strategy_ranking(db, account=ACCOUNT, now=NOW))
    assert row['pending'] == 0
    assert row['closed'] == row['shadow_orders'] == 1
    assert row['net_pnl'] == 4


def test_invalid_cohort_or_timestamps_do_not_become_evidence(tmp_path):
    db = tmp_path/'ranking.db'
    initialize(db)
    entry(db, 'bad-generated', NOW-timedelta(hours=1), NOW-timedelta(minutes=5))
    with session(db) as con:
        con.execute("UPDATE missed_setups_v1 SET generated_at_utc='2026-11-03T10:00:00'")
    result = read_strategy_ranking(db, account=ACCOUNT, now=NOW)
    assert result['cohort_fingerprint'] == ACCOUNT_FINGERPRINT
    assert strategy(result)['closed'] == strategy(result)['shadow_orders'] == 0


@pytest.mark.parametrize('field', ['entered_at_utc', 'closed_at_utc', 'outcome_known_at_utc'])
def test_naive_outcome_timestamps_are_not_counted_as_completed_evidence(tmp_path, field):
    db = tmp_path/'ranking.db'
    initialize(db)
    entry(db, 'current', NOW-timedelta(minutes=20), NOW-timedelta(minutes=5))
    reset(db, NOW-timedelta(minutes=30))
    with session(db) as con:
        con.execute(f'UPDATE missed_setups_v1 SET {field}=?', ('2026-11-03T11:59:59',))
    row = strategy(read_strategy_ranking(db, account=ACCOUNT, now=NOW))
    assert row['shadow_closed'] == 0
    if field != 'entered_at_utc':
        assert row['closed'] == 0


@pytest.mark.parametrize('timestamp,epoch,payload', [
    ('NaN', 1, {'account_currency': 'USD', 'account_identity_fingerprint': 'account-a'}),
    ('2026-11-03T11:50:00', 1, {'account_currency': 'USD', 'account_identity_fingerprint': 'account-a'}),
    ('2026-11-03T11:50:00+00:00', float('inf'), {'account_currency': 'USD', 'account_identity_fingerprint': 'account-a'}),
    ('2026-11-03T11:50:00+00:00', 1, []),
    ('2026-11-03T11:50:00+00:00', 1, {'account_currency': 'USD'}),
])
def test_invalid_reset_events_are_ignored(tmp_path, timestamp, epoch, payload):
    db = tmp_path/'ranking.db'
    initialize(db)
    entry(db, 'old', NOW-timedelta(hours=1), NOW-timedelta(minutes=5), 7)
    with session(db) as con:
        con.execute('INSERT INTO audit_events(timestamp_utc,epoch_ms,event_type,source,payload_json) VALUES(?,?,?,?,?)',
                    (timestamp, epoch, 'SESSION_RESET', 'dashboard', json.dumps(payload)))
    result = read_strategy_ranking(db, account=ACCOUNT, now=NOW)
    assert result['session_started_at'] is None
    assert strategy(result)['net_pnl'] == 7
