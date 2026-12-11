"""Offline regressions for audited configuration/session/data boundaries."""
from datetime import datetime, timezone
from pathlib import Path
import socket

import pytest


@pytest.fixture(autouse=True)
def offline_sandbox(tmp_path, monkeypatch):
    for key in tuple(__import__('os').environ):
        if key.startswith(('FOREX_AI_', 'MT5_', 'OPENAI_', 'ANTHROPIC_')):
            monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(Path, 'home', classmethod(lambda cls: tmp_path))
    def denied(*args, **kwargs):
        raise AssertionError('network forbidden in remediation tests')
    monkeypatch.setattr(socket, 'create_connection', denied)
    monkeypatch.setattr(socket.socket, 'connect', denied)


@pytest.mark.parametrize('value', ['"false"', '"off"', '"0"', '[]', '0', 'null'])
def test_execution_permission_requires_yaml_boolean(tmp_path, value):
    from forex_ai.config import load_execution_enabled
    path = tmp_path / 'risk.yaml'
    path.write_text('execution_enabled: ' + value, encoding='utf-8')
    with pytest.raises(ValueError, match='INVALID_EXECUTION_PERMISSION'):
        load_execution_enabled(path)


@pytest.mark.parametrize('loader,filename', [('load_runtime_config', 'app.yaml'), ('load_risk_config', 'risk.yaml'), ('load_llm_config', 'llm.yaml'), ('load_risk_profile', 'risk.yaml')])
@pytest.mark.parametrize('explicit_root', [False, True])
def test_core_loaders_share_resolver(tmp_path, monkeypatch, loader, filename, explicit_root):
    import forex_ai.config as cfg
    persistent = tmp_path / '.config' / 'forex-ai'
    persistent.mkdir(parents=True)
    (persistent / filename).write_text('marker: persistent\nmode: OBSERVE\n', encoding='utf-8')
    selected = []
    def read(path):
        selected.append(path)
        raise FileNotFoundError(str(path))
    monkeypatch.setattr(cfg, '_load_yaml', read)
    expected = persistent / filename
    if explicit_root:
        root = tmp_path / 'explicit-missing'
        monkeypatch.setenv('FOREX_AI_PROJECT_ROOT', str(root))
        expected = root / 'config' / filename
    with pytest.raises(FileNotFoundError):
        getattr(cfg, loader)()
    assert selected == [expected]


@pytest.mark.parametrize('session', [
    {'timezone': 'Not/AZone'}, {'windows': [{'start': '25:00', 'end': '10:00'}]},
    {'days': ['noday']}, {'windows': 'wrong'}, {'windows': [{}]},
    {'typo': True}, {'days': 'mon'}, {'windows': [{'start': '10:00', 'end': '10:00'}]},
])
def test_compile_rejects_invalid_session(session, tmp_path):
    from forex_ai.strategy.config import _compile
    raw = {'schema_version': 3, 'strategies': {'one': {
        'strategy_type': 'ichimoku_mtf', 'version': '3.0.0', 'parameters': {}, 'session': session}}}
    with pytest.raises(ValueError):
        _compile(raw, source_path=tmp_path / 'strategy.yaml')

