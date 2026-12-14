import asyncio
import json
import sqlite3
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest


def test_reconcile_bootstraps_release_and_continues_after_bad_intent(monkeypatch, tmp_path):
    import runpy

    root = Path(__file__).resolve().parents[1]
    monkeypatch.setattr(sys, 'path', list(sys.path))
    script = runpy.run_path(str(root / 'scripts/reconcile_execution.py'))
    assert sys.path[0] == str(root / 'src')
    audit = Mock(side_effect=sqlite3.OperationalError())
    reconcile = script['_reconcile_intents']
    monkeypatch.setitem(reconcile.__globals__, 'log_audit_event', audit)
    items = [SimpleNamespace(intent_id=str(i), symbol='XAUUSD') for i in (1, 2)]
    apply = Mock(side_effect=[ValueError('private'), None])
    errors = reconcile(tmp_path / 'db', items, apply)
    assert [call.args[0] for call in apply.call_args_list] == items
    assert errors == ['1']
    assert audit.call_args.kwargs['event_type'] == 'RECONCILE_INTENT_FAILED'
    assert 'private' not in str(audit.call_args)


@pytest.mark.parametrize('opened,ipc,status', [
    (False, None, 'MT5_PORT_CLOSED'), (True, 'MT5_IPC_UNAVAILABLE', 'MT5_EXTERNAL_UNVERIFIED'),
    (True, 'MT5_READY', 'MT5_READY'),
])
def test_external_mt5_probes_only_configured_endpoint(monkeypatch, tmp_path, opened, ipc, status):
    from scripts import first_install as fi

    monkeypatch.setenv('MT5_ENGINE', ' External ')
    monkeypatch.setenv('MT5_HOST', 'broker.test')
    monkeypatch.setenv('MT5_PORT', '18899')
    monkeypatch.delenv('FOREX_AI_MT5_PORT', raising=False)
    tcp, probe = Mock(return_value=opened), Mock(return_value=ipc)
    monkeypatch.setattr(fi, '_tcp_port_open', tcp)
    monkeypatch.setattr(fi, '_mt5_ipc_status', probe)
    monkeypatch.setattr(fi.subprocess, 'run', lambda *a, **kw: pytest.fail('container started'))
    result = fi.provision_mt5(source_root=tmp_path, config_dir=tmp_path, os_name='posix',
                              runtime_python=tmp_path / 'python')
    tcp.assert_called_once_with('broker.test', 18899, timeout=1.0)
    if opened:
        probe.assert_called_once_with(tmp_path / 'python', host='broker.test', port=18899)
    else:
        probe.assert_not_called()
    assert result['status'] == status
    assert not (tmp_path / 'mt5_ui_password').exists()


@pytest.mark.parametrize('broken', [False, True])
def test_orbital_error_closes_connection(monkeypatch, broken):
    from forex_ai.dashboard import server

    handler = Mock(close_connection=False)
    if broken:
        handler.wfile.write.side_effect = BrokenPipeError()
    monkeypatch.setattr(server, 'read_orbital_state', Mock(side_effect=sqlite3.OperationalError()))
    server.Handler._stream_orbital(handler)
    assert handler.close_connection is True
    handler.wfile.write.assert_called_once_with(b'event: error\ndata: {}\n\n')


def test_experience_db_error_is_redacted(monkeypatch, tmp_path, capsys, caplog):
    from scripts import observe_experience_memory as obs

    monkeypatch.setattr(obs, 'load_runtime_config', lambda: SimpleNamespace(db_path=tmp_path / 'db'))
    monkeypatch.setattr(obs, 'initialize', Mock())
    monkeypatch.setattr(obs, 'scan_recent_experiences', Mock(side_effect=sqlite3.OperationalError('private')))
    assert obs.main() == 1
    out = capsys.readouterr().out
    assert json.loads(out)['error'] == 'OperationalError'
    assert caplog.records and 'private' not in out + caplog.text


@pytest.mark.parametrize('vision', [True, False])
def test_observers_continue_for_broker_symbols(monkeypatch, tmp_path, capsys, caplog, vision):
    from scripts import observe_h1_vision, observe_market_intelligence

    obs = observe_h1_vision if vision else observe_market_intelligence
    symbols = ('XAUUSD.m', 'BTC_USD')
    monkeypatch.setenv('FOREX_AI_MONITOR_SYMBOLS', ','.join(symbols))
    monkeypatch.setattr(obs, 'load_runtime_config', lambda: SimpleNamespace(db_path=tmp_path / 'db'))
    monkeypatch.setattr(obs, 'initialize', Mock())
    client = Mock()
    client.constants.return_value = {'H1': 1}
    client.account_info.return_value = None
    client.symbol_candidates.return_value = symbols
    monkeypatch.setattr(obs, 'MT5Client', lambda _: client)
    monkeypatch.setattr(obs, 'resolve_symbol_strict', lambda name, _: name)
    if vision:
        monkeypatch.setattr(obs.OllamaVision, 'from_environment', Mock())
        monkeypatch.setattr(obs.D3DecisionSafetyGate, 'from_environment', Mock())
        monkeypatch.setattr(obs, 'new_entries_allowed', lambda *_: True)
        monkeypatch.setattr(obs, 'analyze_h1', Mock(side_effect=[sqlite3.Error('private'), {'status': 'OK'}]))
        assert obs.main() == 0
        assert json.loads(capsys.readouterr().out)['states'] == {symbols[0]: 'NO_VALID_H1_REVIEW', symbols[1]: 'OK'}
    else:
        client.bars_universe_bundle.return_value = {s: {'H1': [1]} for s in symbols}
        monkeypatch.setattr(obs.DecisionProvider, 'from_environment', Mock())
        monkeypatch.setattr(obs, 'load_strategy_snapshot', Mock())
        monkeypatch.setattr(obs, 'observe_symbol', Mock(return_value={'market_state': 'ACTIVE', 'reason_code': 'OK'}))
        monkeypatch.setattr(obs, 'build_matrix', Mock(side_effect=ValueError('private')))
        audit = Mock(side_effect=[sqlite3.Error(), None])
        monkeypatch.setattr(obs, 'log_audit_event', audit)
        assert obs.main([]) == 0
        assert [s['reason_code'] for s in json.loads(capsys.readouterr().out)['symbols']] == ['OK', 'OK']
        assert [c.kwargs['symbol'] for c in audit.call_args_list] == list(symbols)
        assert audit.call_args.kwargs['event_type'] == 'SIGNAL_MATRIX_OBSERVATION_FAILED'
        assert audit.call_args.kwargs['payload'] == {'reason': 'ValueError'}
    assert caplog.records and 'private' not in caplog.text


def test_full_provider_guard_has_deadline_without_override(monkeypatch):
    from forex_ai.advisory import decision_provider as dp

    provider = dp.UniversalDecisionProvider(endpoint='https://primary.example', model='d3:2b-128k',
        api_key='k', timeout_seconds=5, total_timeout_budget_seconds=2, max_concurrency=1)
    guard = provider._shed_guard
    assert guard.acquire(blocking=False)
    acquire = guard.acquire
    waits = []

    def bounded(blocking=True, timeout=None):
        if not blocking:
            return acquire(False)
        assert timeout is not None
        waits.append(timeout)
        return False

    monkeypatch.setattr(guard, 'acquire', bounded)
    monkeypatch.setattr(dp, 'time', SimpleNamespace(monotonic=Mock(side_effect=[10, 10.25])))
    with pytest.raises(dp.GateUnavailable, match='D3_PROVIDER_TIMEOUT'):
        provider.decide_questions(state='test')
    assert waits == [1.75]


def test_saturated_provider_times_out_before_a_late_release(monkeypatch):
    import threading
    import time
    from forex_ai.advisory import decision_provider as dp

    provider = dp.UniversalDecisionProvider(endpoint='https://primary.example', model='d3:2b-128k',
        api_key='k', timeout_seconds=5, total_timeout_budget_seconds=1.2, max_concurrency=1)
    monkeypatch.setattr(provider, '_post_questions', lambda *a, **kw: pytest.fail('unexpected outbound call'))
    assert provider._shed_guard.acquire(blocking=False)
    watchdog = threading.Timer(4, provider._shed_guard.release)
    watchdog.start()
    try:
        start = time.monotonic()
        with pytest.raises(dp.GateUnavailable, match='D3_PROVIDER_TIMEOUT'):
            provider.decide_questions(state='test')
        assert 1.0 <= time.monotonic() - start < 3.0
    finally:
        watchdog.cancel()
        watchdog.join()


def test_retry_backoff_does_not_starve_new_alerts(tmp_path, monkeypatch):
    from forex_ai.notifications import worker

    now = 100.0
    monkeypatch.setattr(worker, 'monotonic', lambda: now)
    send = AsyncMock(side_effect=[False, True, False, True])
    spool = worker.NotificationWorker(SimpleNamespace(send_message=send), spool_dir=tmp_path)
    first = tmp_path / 'a.json'
    first.write_text('{}')
    assert asyncio.run(spool.process_spool_once()) == 0
    (tmp_path / 'b.json').write_text('{}')
    assert asyncio.run(spool.process_spool_once(limit=1)) == 1
    assert (spool.archive_dir / 'b.json').exists()
    now += 2
    assert not asyncio.run(spool.process_one(first))
    now += 3
    assert not asyncio.run(spool.process_one(first)) and send.await_count == 3
    now += 1
    assert asyncio.run(spool.process_one(first))
    assert (spool.archive_dir / first.name).exists()
