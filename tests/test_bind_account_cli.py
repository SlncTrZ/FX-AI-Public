"""Account binding CLI safety. Updated: 2026-11-10 10:00."""
import importlib.util
from pathlib import Path
import sys

import pytest


def cli(monkeypatch, args, accounts):
    spec = importlib.util.spec_from_file_location('binding_cli', Path(__file__).parents[1]/'scripts/bind_account.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    writes = []
    class Client:
        def __init__(self, cfg): pass
        def connect(self): return True
        def account_info(self): return accounts.pop(0)
        def close(self): pass
    monkeypatch.setattr(module, 'MT5Client', Client)
    monkeypatch.setattr(module, 'load_runtime_config', lambda: None)
    monkeypatch.setattr(module, 'bind_account', lambda a, **kwargs: writes.append(a) or module.account_fingerprint(a))
    monkeypatch.setattr(sys, 'argv', ['bind_account.py', *args])
    return module, writes


ACCOUNT = dict(login=77, server='demo', currency='USD')


def test_preview_reports_identity_without_write(monkeypatch, capsys):
    m, writes = cli(monkeypatch, [], [ACCOUNT])
    assert m.main() == 0
    assert '"login": 77' in capsys.readouterr().out
    assert writes == []


def test_confirm_requires_expected_fingerprint(monkeypatch):
    m, writes = cli(monkeypatch, ['--confirm'], [ACCOUNT])
    with pytest.raises(SystemExit):
        m.main()
    assert writes == []


def test_confirm_rejects_account_changed_after_preview(monkeypatch):
    from forex_ai.risk.account_guard import account_fingerprint
    m, writes = cli(monkeypatch, ['--confirm', '--expected-fingerprint', account_fingerprint(ACCOUNT)],
                    [dict(ACCOUNT, login=88)])
    assert m.main() == 4
    assert writes == []


def test_confirm_binds_matching_identity(monkeypatch):
    from forex_ai.risk.account_guard import account_fingerprint
    m, writes = cli(monkeypatch, ['--confirm', '--expected-fingerprint', account_fingerprint(ACCOUNT)], [ACCOUNT])
    assert m.main() == 0
    assert writes == [ACCOUNT]
