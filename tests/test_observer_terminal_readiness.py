"""Read-only observer refreshes terminal evidence without execution workers."""
from types import SimpleNamespace
from unittest.mock import Mock
from typing import cast
from forex_ai.config import RuntimeConfig
from forex_ai.journal.db import initialize, session
from forex_ai.runtime import observer
import pytest


@pytest.mark.parametrize('terminal_fails', [False, True])
def test_observer_records_terminal_readiness_before_not_ready_return(tmp_path, monkeypatch, terminal_fails):
    db = tmp_path / 'observer.db'
    initialize(db)
    client = Mock()
    client.terminal_info.return_value = {'connected': True, 'trade_allowed': False,
                                         'tradeapi_disabled': False}
    if terminal_fails:
        client.terminal_info.side_effect = OSError('offline')
    outcome = SimpleNamespace(raw_account={'trade_allowed': True, 'trade_expert': True},
                              broker_state=None, ready=False, safety=None,
                              state=SimpleNamespace(value='BLOCKED'), reason='OBSERVE')
    coordinator = Mock()
    coordinator.sync_once.return_value = outcome
    coordinator.backoff.delay.return_value = 1
    monkeypatch.setattr(observer, 'MT5Client', lambda cfg: client)
    monkeypatch.setattr(observer, 'MT5ResyncCoordinator', lambda **kw: coordinator)
    monkeypatch.setattr(observer, 'ensure_disk_headroom', lambda *a, **kw: None)
    monkeypatch.setattr(observer, 'prune_database_records', lambda *a: None)
    monkeypatch.setattr(observer.signal, 'signal', lambda *a: None)
    monkeypatch.setattr(observer, 'account_matches', lambda account: True)
    monkeypatch.setattr(observer.time, 'sleep', Mock(side_effect=RuntimeError('end loop')))
    import pytest
    with pytest.raises(RuntimeError, match='end loop'):
        observer.run_observer(cast(RuntimeConfig, SimpleNamespace(db_path=db, symbols=('XAUUSD',), poll_seconds=1)))
    with session(db) as con:
        row = con.execute("SELECT payload_json,source FROM audit_events WHERE event_type='EXECUTION_TERMINAL_READINESS'").fetchone()
    assert row is not None
    import json
    payload = json.loads(row['payload_json'])
    assert payload['connected'] is (None if terminal_fails else True)
    assert payload['trade_allowed'] is (None if terminal_fails else False)
    assert payload['account_bound'] is True
    assert row['source'] == 'observer'
    client.order_send.assert_not_called()
    coordinator.close.assert_called_once()
