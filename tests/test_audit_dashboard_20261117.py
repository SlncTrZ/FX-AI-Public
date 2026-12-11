"""Broker-inert regressions for DASH-01..05."""
from contextlib import contextmanager
import socket
from types import SimpleNamespace
import pytest
from forex_ai.dashboard import control, owner_controls, strategy_controls

@pytest.fixture(autouse=True)
def deny_network(monkeypatch):
    def denied(*a, **k):
        raise AssertionError('network forbidden')
    monkeypatch.setattr(socket, 'socket', denied)

@pytest.mark.parametrize('revision', [None, '', 123, 'x' * 129])
def test_direct_arm_requires_observed_revision(monkeypatch, revision):
    monkeypatch.setattr(control, 'arm_preflight', lambda: control.ArmCheck('DEMO', True, ()))
    monkeypatch.setattr(control, '_update_control', lambda *a, **k: {'armed': True})
    with pytest.raises(control.ControlDenied, match='INVALID_REVISION'):
        control.change_control('arm', {'confirmation': 'ARM', 'revision': revision})

def test_direct_arm_ack_and_persistence_share_config_lock(monkeypatch, tmp_path):
    events = []
    @contextmanager
    def lock(*a, **k):
        events.append('lock')
        yield
        events.append('unlock')
    def ack(**k):
        assert events == ['lock']
        assert k['expected_revision'] == 'reviewed'
        events.append('ack')
    def persist(*a, **k):
        assert events == ['lock', 'ack']
        events.append('persist')
        return {'armed': True}
    monkeypatch.setattr(strategy_controls, 'strategy_mode_lock', lock)
    monkeypatch.setattr(owner_controls, 'evaluate_arm_worker_ack_fence', ack)
    monkeypatch.setattr(control, 'arm_preflight', lambda: control.ArmCheck('DEMO', True, ()))
    monkeypatch.setattr(control, '_update_control', persist)
    monkeypatch.setattr(control, 'load_runtime_config', lambda: SimpleNamespace(db_path=tmp_path/'fake.db'))
    assert control.change_control('arm', {'confirmation':'ARM', 'revision':'reviewed'})['armed']
    assert events == ['lock', 'ack', 'persist', 'unlock']

@pytest.mark.parametrize('broken', [False, True])
def test_trade_history_availability_is_explicit(monkeypatch, tmp_path, broken):
    import sqlite3
    from forex_ai.dashboard import server
    from forex_ai.journal.db import initialize
    from forex_ai.risk import account_guard
    db = tmp_path/'history.db'
    initialize(db)
    con = sqlite3.connect(db)
    con.row_factory = sqlite3.Row
    if broken:
        con.execute('DROP TABLE mt5_account_deals')
        con.commit()
    else:
        con.execute('INSERT INTO mt5_account_deal_coverage(login,server,currency,start_epoch,end_epoch) VALUES(42,"fixture","EUR",1700000000,1700100000)')
        con.commit()
    @contextmanager
    def database():
        yield con
    identity = {'login': 42, 'server':'fixture', 'currency':'EUR'}
    monkeypatch.setattr(server, '_db', database)
    monkeypatch.setattr(account_guard, 'load_bound_fingerprint', lambda: account_guard.account_fingerprint(identity))
    monkeypatch.setattr(server, 'account_matches', lambda x: True)
    monkeypatch.setattr(server.LIVE_ACCOUNT, 'snapshot', lambda: {'state':'LIVE','bound':True,'identity':identity})
    result = server.read_equity_history()
    assert result['trade_history']['state'] == ('UNAVAILABLE' if broken else 'AVAILABLE')
    assert result['trades'] == []
    con.close()


def test_arm_blocks_config_writer_until_persist_finishes(monkeypatch, tmp_path):
    import threading
    from forex_ai.strategy.config import bundled_strategy_snapshot
    active = tmp_path/'strategy.yaml'
    active.write_bytes(bundled_strategy_snapshot().source_path.read_bytes())
    entered, attempted, changed = threading.Event(), threading.Event(), threading.Event()
    def writer():
        assert entered.wait(5)
        attempted.set()
        with strategy_controls.strategy_mode_lock(active, exclusive=True):
            changed.set()
    def ack(**kwargs):
        entered.set()
        assert attempted.wait(5)
        assert not changed.wait(.15)
    def persist(*args):
        assert not changed.is_set()
        return {'armed': True}
    monkeypatch.setattr(owner_controls, 'evaluate_arm_worker_ack_fence', ack)
    thread = threading.Thread(target=writer)
    thread.start()
    try:
        result = owner_controls.revision_atomic_arm({'revision':'reviewed'},path=active,executor=persist)
        assert result['armed']
    finally:
        thread.join(5)
    assert not thread.is_alive() and changed.is_set()


@pytest.mark.parametrize('blocker', [(409,'STRATEGY_REVISION_CONFLICT'), (409,'STRATEGY_CONFIG_PENDING_WORKER_ACK')])
def test_rejected_revision_never_persists(monkeypatch, tmp_path, blocker):
    @contextmanager
    def lock(*a, **k):
        yield
    monkeypatch.setattr(strategy_controls, 'strategy_mode_lock', lock)
    monkeypatch.setattr(owner_controls, 'evaluate_arm_worker_ack_fence', lambda **k: blocker)
    monkeypatch.setattr(control, 'load_runtime_config', lambda: SimpleNamespace(db_path=tmp_path/'fake.db'))
    monkeypatch.setattr(control, '_update_control', lambda *a, **k: pytest.fail('persisted rejected ARM'))
    monkeypatch.setattr(control, 'arm_preflight', lambda: pytest.fail('broker preflight after rejection'))
    with pytest.raises(control.ControlDenied, match=blocker[1]):
        control.change_control('arm',{'confirmation':'ARM','revision':'old'})


@pytest.mark.parametrize('action,confirmation', [('kill','EMERGENCY STOP'),('disarm','DISARM')])
def test_emergency_bypasses_config_lock_and_ack(monkeypatch, action, confirmation):
    monkeypatch.setattr(strategy_controls, 'strategy_mode_lock', lambda *a,**k: pytest.fail('emergency locked'))
    monkeypatch.setattr(owner_controls, 'evaluate_arm_worker_ack_fence', lambda **k: pytest.fail('emergency fenced'))
    monkeypatch.setattr(control, '_update_control', lambda operation, **k: {'action':operation})
    assert control.change_control(action, {'confirmation':confirmation,'revision':'stale'})['action'] == action


def test_actual_arm_rejects_revision_changed_after_owner_review(monkeypatch, tmp_path):
    from forex_ai.strategy.config import bundled_strategy_snapshot, load_strategy_snapshot
    from forex_ai.journal.db import initialize
    from forex_ai.journal.integration_repository import TradingControlState, save_trading_control, load_trading_control
    import sqlite3
    import yaml
    active = tmp_path/'strategy.yaml'
    active.write_bytes(bundled_strategy_snapshot().source_path.read_bytes())
    db = tmp_path/'control.db'
    initialize(db)
    save_trading_control(db, TradingControlState(armed=False, kill_switch=False, reason='fixture'))
    monkeypatch.setenv('FOREX_AI_STRATEGY_CONFIG',str(active))
    monkeypatch.setattr(control,'load_runtime_config',lambda:SimpleNamespace(db_path=db))
    monkeypatch.setattr(control,'arm_preflight',lambda:control.ArmCheck('DEMO',True,()))
    reviewed = load_strategy_snapshot(active)
    for worker in strategy_controls.WORKERS:
        strategy_controls.record_strategy_applied(db, reviewed, worker=worker)
    raw = yaml.safe_load(active.read_text())
    sid = next(iter(raw['strategies']))
    raw['strategies'][sid]['run_mode'] = 'trade' if raw['strategies'][sid]['run_mode']=='shadow' else 'shadow'
    with strategy_controls.strategy_mode_lock(active,exclusive=True):
        active.write_text(yaml.safe_dump(raw))
    latest = load_strategy_snapshot(active)
    for worker in strategy_controls.WORKERS:
        strategy_controls.record_strategy_applied(db, latest, worker=worker)
    with pytest.raises(control.ControlDenied,match='STRATEGY_REVISION_CONFLICT'):
        control.change_control('arm',{'confirmation':'ARM','revision':reviewed.fingerprint})
    assert not load_trading_control(db).armed
    with sqlite3.connect(db) as con:
        assert con.execute("SELECT count(*) FROM audit_events WHERE event_type='OPERATOR_TRADING_CONTROL'").fetchone()[0] == 0
    assert control.change_control('arm',{'confirmation':'ARM','revision':latest.fingerprint})['armed']
    assert load_trading_control(db).armed


def test_ranking_discloses_type_aggregation(tmp_path):
    from forex_ai.dashboard.strategy_ranking import read_strategy_ranking
    from forex_ai.journal.db import initialize
    db = tmp_path/'ranking.db'
    initialize(db)
    result = read_strategy_ranking(db, account={'login':42,'server':'fixture','currency':'EUR'})
    assert result['aggregation_scope'] == 'STRATEGY_TYPE'
    assert result['instance_statistics_available'] is False


def test_worker_fence_missing_revision_denied_before_read(monkeypatch):
    monkeypatch.setattr(strategy_controls, 'read_strategy_controls', lambda **k: pytest.fail('must not read'))
    assert owner_controls.evaluate_arm_worker_ack_fence() == (400, 'INVALID_REVISION')
