import json
from pathlib import Path
import subprocess
import sys
import venv

import pytest

from scripts import first_install as fi


@pytest.fixture(scope='module')
def probe_env(tmp_path_factory):
    root = tmp_path_factory.mktemp('probe')
    builder = venv.EnvBuilder(with_pip=False)
    builder.create(root)
    context = builder.ensure_directories(root)
    site = Path(context.lib_path)
    # No socket, terminal or external package; evaluate the actual probe expressions.
    (site / 'rpyc.py').write_text('''
from types import SimpleNamespace
class Connection:
    def __enter__(self):
        self.ns = {}
        return self
    def __exit__(self, *args): pass
    def execute(self, code): exec(code, self.ns)
    def eval(self, code): return eval(code, self.ns)
def connect(host, port):
    assert (host, port) == ('127.0.0.1', 18812)
    return Connection()
classic = SimpleNamespace(connect=connect)
''', encoding='utf-8')
    return Path(context.env_exe), site


@pytest.mark.parametrize('initialize,version,terminal,account,expected', [
    (False, (500,), True, True, 'MT5_IPC_UNAVAILABLE'),
    (True, None, True, True, 'MT5_IPC_UNAVAILABLE'),
    (True, (500,), None, True, 'MT5_IPC_UNAVAILABLE'),
    (True, (500,), False, True, 'MT5_ACCOUNT_LOGIN_PENDING'),
    (True, (500,), True, False, 'MT5_ACCOUNT_LOGIN_PENDING'),
    (True, (500,), True, True, 'MT5_READY'),
])
def test_probe_in_runtime_venv(probe_env, initialize, version, terminal, account, expected, monkeypatch, capfd):
    python, site = probe_env
    monkeypatch.setenv('MT5_PASSWORD', 'fake-password-marker')
    (site / 'MetaTrader5.py').write_text(f'''
from types import SimpleNamespace
import os
assert 'MT5_PASSWORD' not in os.environ
print('fake-private-record')
def initialize(*, timeout): return {initialize!r}
def last_error(): return (-10003, 'fake-private-record')
def version(): return {version!r}
def terminal_info(): return None if {terminal!r} is None else SimpleNamespace(connected={terminal!r})
def account_info(): return SimpleNamespace(login=123) if {account!r} else None
''', encoding='utf-8')
    assert fi._mt5_ipc_status(python) == expected
    assert capfd.readouterr() == ('', '')


def test_explicit_authorization_error(probe_env):
    python, site = probe_env
    (site / 'MetaTrader5.py').write_text(
        'def initialize(*, timeout): return False\ndef last_error(): return (-6, "private")\n',
        encoding='utf-8')
    assert fi._mt5_ipc_status(python) == 'MT5_ACCOUNT_AUTH_FAILED'


@pytest.mark.parametrize('ipc_status,component', [('MT5_IPC_UNAVAILABLE', 'failed'),
    ('MT5_ACCOUNT_LOGIN_PENDING', 'unavailable'), ('MT5_ACCOUNT_AUTH_FAILED', 'failed'), ('MT5_READY', 'ok')])
def test_container_bootstrap_open_port(tmp_path, monkeypatch, ipc_status, component):
    python = tmp_path / 'managed-python'
    monkeypatch.setattr(fi.shutil, 'which', lambda _: 'docker')
    monkeypatch.setattr(fi.subprocess, 'run', lambda *a, **kw: subprocess.CompletedProcess([], 0))
    monkeypatch.setattr(fi, '_tcp_port_open', lambda *a, **kw: True)
    def ipc(interpreter):
        assert interpreter == python
        return ipc_status
    monkeypatch.setattr(fi, '_mt5_ipc_status', ipc)
    result = fi.provision_mt5(source_root=tmp_path, config_dir=tmp_path, runtime_python=python, os_name='posix')
    assert result['status'] == ipc_status
    assert result['tcp_port_open']
    assert fi._bootstrap_component_state('mt5', result) == component


def test_bounded_probe_timeout(monkeypatch):
    def timeout(cmd, **kwargs):
        assert kwargs['timeout'] == 10
        raise subprocess.TimeoutExpired(cmd, kwargs['timeout'])
    monkeypatch.setattr(fi.subprocess, 'run', timeout)
    assert fi._mt5_ipc_status(Path('runtime-python')) == 'MT5_IPC_UNAVAILABLE'


@pytest.mark.parametrize('layout', [False, True])
def test_bootstrap_cli_selects_seal_interpreter(layout, monkeypatch, capsys):
    def bootstrap(**opts):
        assert opts['seal_in_venv'] is layout
        return {'status': 'OPERATIONAL'}
    monkeypatch.setattr(fi, 'bootstrap', bootstrap)
    monkeypatch.setattr(sys, 'argv', ['installer', 'bootstrap', '--source-root', 'src',
                        '--app-root', 'app', '--runtime-venv', 'env'] + (['--release-layout'] if layout else []))
    with pytest.raises(SystemExit) as exit_info:
        fi.main()
    assert exit_info.value.code == 0
    assert json.loads(capsys.readouterr().out)['status'] == 'OPERATIONAL'


def test_systemd_user_env_populates_xdg_and_dbus_on_posix(tmp_path, monkeypatch):
    bus_dir = tmp_path / 'run-user'
    bus_dir.mkdir()
    (bus_dir / 'bus').write_text('', encoding='utf-8')
    monkeypatch.setenv('XDG_RUNTIME_DIR', str(bus_dir))
    monkeypatch.delenv('DBUS_SESSION_BUS_ADDRESS', raising=False)
    env = fi._systemd_user_env(os_name='posix')
    assert env['XDG_RUNTIME_DIR'] == str(bus_dir)
    assert env['DBUS_SESSION_BUS_ADDRESS'] == f'unix:path={bus_dir}/bus'


def test_provision_mt5_custom_port_and_docker_unreachable_detail(tmp_path, monkeypatch):
    monkeypatch.setattr(fi.shutil, 'which', lambda _: 'docker')
    monkeypatch.setenv('FOREX_AI_MT5_PORT', '18816')
    monkeypatch.setenv('FOREX_AI_MT5_CONTAINER_NAME', 'forex-mt5-demo')
    monkeypatch.setenv('FOREX_AI_MT5_VOLUME', 'forex-mt5-demo-vol')
    monkeypatch.setattr(
        fi.subprocess, 'run',
        lambda *a, **kw: subprocess.CompletedProcess([], 4, '', 'DOCKER_DAEMON_UNREACHABLE: no docker'),
    )
    res = fi.provision_mt5(source_root=tmp_path, config_dir=tmp_path, os_name='posix')
    assert res['status'] == 'MT5_START_FAILED'
    assert res['detail'] == 'DOCKER_DAEMON_UNREACHABLE'

    monkeypatch.setattr(fi.subprocess, 'run', lambda *a, **kw: subprocess.CompletedProcess([], 0, '', ''))
    seen_ports = []
    monkeypatch.setattr(fi, '_tcp_port_open', lambda host, port, timeout=1.0: seen_ports.append(port) or True)
    seen_ipc = []
    monkeypatch.setattr(fi, '_mt5_ipc_status', lambda py, **kw: seen_ipc.append(kw) or 'MT5_READY')
    res_ok = fi.provision_mt5(source_root=tmp_path, config_dir=tmp_path, runtime_python=tmp_path / 'py', os_name='posix')
    assert res_ok['status'] == 'MT5_READY'
    assert res_ok['container'] == 'forex-mt5-demo'
    assert res_ok['volume'] == 'forex-mt5-demo-vol'
    assert seen_ports == [18816]
    assert seen_ipc == [{'port': 18816}]


def test_provision_venv_reports_actionable_ubuntu_error(tmp_path, monkeypatch):
    def fail_venv(cmd, **kw):
        raise subprocess.CalledProcessError(1, cmd)
    monkeypatch.setattr(fi.subprocess, 'run', fail_venv)
    with pytest.raises(RuntimeError, match='VENV_CREATION_FAILED.*python3.12-venv'):
        fi.provision_venv(source_root=tmp_path, runtime_venv=tmp_path / 'venv')

