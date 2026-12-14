"""Offline installer/release regressions. Never launch processes or services."""
import importlib.util
import json
from pathlib import Path
import socket
import sqlite3
import subprocess
import sys
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]


def load(name):
    spec = importlib.util.spec_from_file_location('remediation_' + name, ROOT / 'scripts' / (name + '.py'))
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    for key in list(__import__('os').environ):
        if key.startswith(('FOREX_AI_', 'MT5_', 'TELEGRAM_')):
            monkeypatch.delenv(key)
    for key in ('HOME', 'USERPROFILE', 'LOCALAPPDATA', 'APPDATA', 'XDG_CONFIG_HOME', 'XDG_DATA_HOME'):
        monkeypatch.setenv(key, str(tmp_path))
    def denied(*args, **kwargs):
        raise AssertionError('External process/network forbidden')
    monkeypatch.setattr(subprocess, 'run', denied)
    monkeypatch.setattr(subprocess, 'Popen', denied)
    monkeypatch.setattr(socket.socket, 'connect', denied)


def test_database_child_failure_does_not_create_fallback(tmp_path, monkeypatch):
    installer = load('first_install')
    monkeypatch.setattr(subprocess, 'run', lambda *a, **k: SimpleNamespace(returncode=1, stdout='', stderr='broken migration'))
    db = tmp_path / 'forex.db'
    with pytest.raises(RuntimeError, match='DATABASE_INITIALIZATION_FAILED'):
        installer._initialize_database_with_venv(db_path=db, runtime_python=tmp_path / 'python', source_root=ROOT)
    assert not db.exists()


@pytest.mark.parametrize('existing', [False, True])
def test_initializer_uses_authoritative_schema_preserves_operator_state(tmp_path, monkeypatch, existing):
    installer = load('first_install')
    from forex_ai.journal.db import SCHEMA_VERSION, initialize
    db = tmp_path / 'forex.db'
    if existing:
        initialize(db)
        with sqlite3.connect(db) as con:
            con.execute("INSERT INTO trading_control_state(singleton,armed,kill_switch,maintenance_mode,updated_at_utc,reason) VALUES(1,1,0,0,'now','OPERATOR')")
    def child(argv, **kwargs):
        # Execute only the installer's DB snippet in-process, never an interpreter/service.
        from contextlib import redirect_stdout
        import io
        monkeypatch.setattr(sys, 'argv', ['-c', str(db)])
        out = io.StringIO()
        try:
            with redirect_stdout(out):
                exec(argv[2], {})
        except Exception as exc:
            return SimpleNamespace(returncode=1, stdout=out.getvalue(), stderr=str(exc))
        return SimpleNamespace(returncode=0, stdout=out.getvalue(), stderr='')
    monkeypatch.setattr(subprocess, 'run', child)
    result = installer._initialize_database_with_venv(db_path=db, runtime_python=tmp_path / 'python', source_root=ROOT)
    assert result['schema_version'] == SCHEMA_VERSION
    with sqlite3.connect(db) as con:
        assert con.execute('SELECT armed,kill_switch,reason FROM trading_control_state').fetchone() == ((1,0,'OPERATOR') if existing else (0,1,'INSTALLER_SAFE_DEFAULT'))
        assert not con.execute("SELECT 1 FROM sqlite_master WHERE name='controls'").fetchone()


@pytest.mark.parametrize('armed,kill', [(1, 0), (0, 1)])
def test_status_reads_runtime_controls_not_legacy_decoy(tmp_path, monkeypatch, armed, kill):
    installer = load('first_install')
    from forex_ai.journal.db import initialize
    app = tmp_path / 'app'
    (app / 'data').mkdir(parents=True)
    (app / 'config').mkdir()
    for name in installer.SEED_CONFIG_FILES:
        (app / 'config' / name).touch()
    db = app / 'data/forex.db'
    initialize(db)
    with sqlite3.connect(db) as con:
        con.execute("INSERT INTO trading_control_state(singleton,armed,kill_switch,maintenance_mode,updated_at_utc,reason) VALUES(1,?,?,0,'now','OPERATOR')", (armed, kill))
        con.execute('CREATE TABLE controls(id INTEGER,armed INTEGER,kill_switch INTEGER,mode TEXT)')
        con.execute("INSERT INTO controls VALUES(1,0,1,'OBSERVE')")
    monkeypatch.setattr(installer, '_validate_managed_venv', lambda v: tmp_path / 'python')
    result = installer.status(app_root=app, runtime_venv=tmp_path)
    assert result['controls']['armed'] == armed
    assert result['controls']['kill_switch'] == kill
    assert result['controls']['source'] == 'trading_control_state'
    assert result['safe_controls_observed'] is (armed == 0 and kill == 1)
    assert 'mode' not in result['controls']


def test_missing_authoritative_controls_is_incomplete_not_sql_error(tmp_path, monkeypatch):
    installer = load('first_install')
    (tmp_path / 'data').mkdir()
    with sqlite3.connect(tmp_path / 'data/forex.db') as con:
        con.execute('CREATE TABLE unrelated(x)')
    monkeypatch.setattr(installer, '_validate_managed_venv', lambda v: tmp_path / 'python')
    result = installer.status(app_root=tmp_path, runtime_venv=tmp_path)
    assert result['status'] == 'INCOMPLETE'
    assert not result['safe_controls_observed']


def test_verify_observes_safe_controls_without_claiming_enforcement(tmp_path, monkeypatch):
    installer = load('first_install')
    monkeypatch.setattr(installer, 'status', lambda **k: {'status': 'HEALTHY', 'controls': {'armed': 0, 'kill_switch': 1}, 'safe_controls_observed': True})
    monkeypatch.setattr(installer, '_validate_managed_venv', lambda v: tmp_path / 'python')
    monkeypatch.setattr(installer, 'provision_telethon', lambda **k: {'status': 'TELETHON_AUTHORIZED'})
    monkeypatch.setattr(installer, '_tcp_port_open', lambda *a, **k: True)
    monkeypatch.setattr(installer, '_mt5_ipc_status', lambda _: 'MT5_READY')
    monkeypatch.setattr(installer, '_read_dashboard_token', lambda **k: None)
    monkeypatch.setattr(installer, '_probe_loopback_http', lambda *a, **k: {'ok': True})
    result = installer.verify(source_root=ROOT, app_root=tmp_path, runtime_venv=tmp_path, os_name='nt')
    assert result['status'] == 'VERIFIED'
    assert result['safe_controls_observed'] is True
    assert result['safe_controls_enforced'] is False


@pytest.mark.parametrize('failure', ['disable', 'active', 'enabled', 'unknown', 'reload', 'none'])
def test_systemd_requires_successful_disable_and_explicit_readback(tmp_path, monkeypatch, failure):
    installer = load('first_install')
    units = tmp_path / 'units'
    units.mkdir()
    unit = installer.DISABLED_EXECUTION_UNITS[0]
    (units / unit).write_text('[Service]\nExecStart=fixture\n')
    calls = []
    monkeypatch.setattr(installer.shutil, 'which', lambda name: 'fixture-systemctl')
    def run(argv, **kwargs):
        calls.append(argv)
        command = argv[2]
        rc, out = 0, ''
        if command == 'daemon-reload' and failure == 'reload':
            rc = 1
        if command == 'disable' and failure == 'disable':
            rc = 1
        if command == 'is-enabled':
            rc, out = (0, 'enabled') if failure == 'enabled' else (1, 'disabled')
        if command == 'is-active':
            rc, out = (0, 'active') if failure == 'active' else (3, 'inactive')
        if command.startswith('is-') and failure == 'unknown':
            rc, out = 1, ''
        return SimpleNamespace(returncode=rc, stdout=out, stderr='fixture')
    monkeypatch.setattr(subprocess, 'run', run)
    result = installer.provision_systemd(units_dir=units, systemd_user_dir=tmp_path / 'systemd')
    if failure == 'none':
        assert result['status'] == 'SYSTEMD_PROVISIONED'
        assert set(result['disabled_execution_units']) == set(installer.DISABLED_EXECUTION_UNITS)
        assert not result['failed_units']
    else:
        assert result['status'] != 'SYSTEMD_PROVISIONED'
        assert unit not in result['disabled_execution_units']
        assert result['failed_units']
    if failure != 'reload':
        assert any(a[2] == 'is-enabled' for a in calls)
        assert any(a[2] == 'is-active' for a in calls)


def test_windows_translates_rendered_paths_with_spaces_and_inline_env(tmp_path):
    installer = load('first_install')
    from pathlib import PureWindowsPath
    python = PureWindowsPath('C:/User Name/runtime/Scripts/python.exe')
    current = PureWindowsPath('C:/User Name/apps/forex-ai/current')
    template = ('[Service]\nExecStart=/usr/bin/env FOREX_AI_EXECUTION_ENABLED=0 '
                '%h/.venvs/forex-ai-runtime/bin/python %h/apps/forex-ai/current/scripts/run_observe.py --label "two words"\n')
    rendered = installer._render_unit_content(template, runtime_python=python, app_current=current)
    unit = tmp_path / 'unit.service'
    unit.write_text(rendered)
    command = installer._translate_exec_start(installer._parse_unit_file(unit)['Service.ExecStart'])
    assert command is not None
    assert subprocess.list2cmdline([str(python)]) in command
    assert 'FOREX_AI_EXECUTION_ENABLED' in command
    assert 'two words' in command
    assert installer._translate_exec_start('C:/evil/tool.exe script.py') is None


def test_windows_provision_keeps_repeated_environment_and_env_files(tmp_path, monkeypatch):
    installer = load('first_install')
    units = tmp_path / 'units'
    units.mkdir()
    env = tmp_path / 'execution.env'
    env.write_text('FOREX_AI_EXECUTION_ENABLED=0\nPATH_VALUE="C:\\User Name\\data"\n')
    unit = installer.SAFE_ENABLE_SERVICES[0]
    (units / unit).write_text('[Service]\nEnvironment=FIRST=1\nEnvironment=SECOND=two\n'
                             f'EnvironmentFile="{env}"\n'
                             'ExecStart=%h/.venvs/forex-ai-runtime/bin/python %h/apps/forex-ai/current/scripts/run_observe.py\n')
    manager = installer.WindowsServiceManager(os_name='nt')
    monkeypatch.setattr(manager, 'available', lambda: True)
    calls = []
    monkeypatch.setattr(manager, '_run', lambda argv: (calls.append(argv) or SimpleNamespace(returncode=0, stdout='', stderr='')))
    target = tmp_path / 'tasks'
    result = manager.provision(units_dir=units, receipt_dir=target)
    assert unit in result['enabled_units']
    wrappers = list(target.glob('*.py'))
    assert len(wrappers) == 1
    text = wrappers[0].read_text()
    assert 'FIRST' in text and 'SECOND' in text and 'execution.env' in text
    assert any(str(wrappers[0]) in arg for call in calls for arg in call)
    task_command = next(call[call.index('/TR') + 1] for call in calls if '/TR' in call)
    assert 'scripts/run_observe.py' in task_command
    import runpy
    import os
    observed = {}
    def fake_script(path, **kwargs):
        observed.update({key: os.environ.get(key) for key in ('FIRST', 'SECOND', 'PATH_VALUE', 'FOREX_AI_EXECUTION_ENABLED')})
        observed['script'] = path
    monkeypatch.setattr(runpy, 'run_path', fake_script)
    monkeypatch.setattr(sys, 'argv', [])
    monkeypatch.setattr(sys, 'path', sys.path.copy())
    exec(compile(text, str(wrappers[0]), 'exec'), {})
    assert observed['FIRST'] == '1' and observed['SECOND'] == 'two'
    assert observed['PATH_VALUE'] == 'C:\\User Name\\data'
    assert observed['FOREX_AI_EXECUTION_ENABLED'] == '0'
    assert observed['script'].endswith('scripts/run_observe.py')


def release_fixture(base):
    root, venv = base / 'release', base / 'venv'
    for name in ('scripts', 'src/forex_ai', 'config', 'deploy', 'dashboard/ui/dist/assets'):
        (root / name).mkdir(parents=True)
    package = venv / 'Lib/site-packages/forex_ai'
    package.mkdir(parents=True)
    (root / 'src/forex_ai/example.py').write_text('VALUE = 1\n')
    (package / 'example.py').write_text('VALUE = 1\n')
    release_id = 'v1:' + 'a' * 40
    (root / 'release_manifest.json').write_text(json.dumps({'release_tag': 'v1', 'git_sha': 'a' * 40,
        'release_fingerprint': 'fingerprint', 'release_timestamp_utc': '2026-11-14T00:00:00Z'}))
    ui = root / 'dashboard/ui/dist'
    (ui / 'index.html').write_text('index')
    (ui / 'assets/main.js').write_text(release_id)
    (ui / 'build-integrity.json').write_text(json.dumps({'release_id': release_id}))
    return root, venv


def test_seal_upgrades_only_valid_legacy_installer_bundle(tmp_path):
    release = load('release_bundle')
    from forex_ai.release_identity import artifact_hash, bundle_fingerprint
    import hashlib
    root, venv = release_fixture(tmp_path)
    ui = root / 'dashboard/ui/dist'
    legacy = {'schema_version': 1, 'release_id': 'v1:' + 'a' * 40, 'release_tag': 'v1', 'git_sha': 'a' * 40,
              'frontend_sha256': artifact_hash(ui, mutable_ui_config=True),
              'frontend_index_sha256': hashlib.sha256((ui / 'index.html').read_bytes()).hexdigest()}
    legacy['bundle_fingerprint'] = bundle_fingerprint(legacy)
    (root / 'release_bundle.json').write_text(json.dumps(legacy))
    (root / 'owner_manifest.json').write_text(json.dumps({'release_tag': 'v1', 'backend_release': 'v1', 'monitor_release': 'v1'}))
    bundle = release.seal(root, venv)
    assert {'release_fingerprint', 'artifacts', 'python_sha256'} <= bundle.keys()
    assert release.verify_artifacts(root, venv) == bundle
    (root / 'scripts/tamper.py').write_text('tampered')
    with pytest.raises(RuntimeError):
        release.seal(root, venv)


def test_install_emits_complete_sealable_bundle(tmp_path, monkeypatch):
    installer, release = load('first_install'), load('release_bundle')
    source, venv = release_fixture(tmp_path / 'source')
    for name in installer.SEED_CONFIG_FILES:
        (source / 'config' / name).write_text('fixture: true\n')
    monkeypatch.setattr(installer, '_validate_managed_venv', lambda v: tmp_path / 'runtime/Scripts/python.exe')
    monkeypatch.setattr(installer, '_initialize_database_with_venv', lambda **k: {'schema_version': 17, 'database_initialized': True})
    app = tmp_path / 'installed'
    import builtins
    real_import = builtins.__import__
    def standalone_import(name, *args, **kwargs):
        if name == 'scripts.release_bundle':
            raise ModuleNotFoundError('scripts namespace is not installed')
        return real_import(name, *args, **kwargs)
    monkeypatch.setattr(builtins, '__import__', standalone_import)
    installer.install(source_root=source, app_root=app, runtime_venv=venv)
    bundle = json.loads((app / 'release_bundle.json').read_text())
    assert {'release_fingerprint', 'artifacts', 'python_sha256'} <= bundle.keys()
    assert release.seal(app, venv) == bundle
    assert release.verify_artifacts(app, venv) == bundle


@pytest.mark.parametrize('failure', ['spawn', 'empty', 'json', 'mismatch'])
def test_database_invalid_child_readback_fails_closed(tmp_path, monkeypatch, failure):
    installer = load('first_install')
    def child(*args, **kwargs):
        if failure == 'spawn':
            raise OSError('fixture runtime missing')
        out = {'empty': '', 'json': 'not json', 'mismatch': '{"schema_version": 16, "expected_schema": 17}'}[failure]
        return SimpleNamespace(returncode=0, stdout=out, stderr='')
    monkeypatch.setattr(subprocess, 'run', child)
    with pytest.raises(RuntimeError, match='DATABASE_INITIALIZATION_FAILED'):
        installer._initialize_database_with_venv(db_path=tmp_path / 'forex.db', runtime_python=tmp_path / 'python', source_root=ROOT)


def test_legacy_bundle_identity_mismatch_is_not_resealed(tmp_path):
    release = load('release_bundle')
    from forex_ai.release_identity import artifact_hash, bundle_fingerprint
    import hashlib
    root, venv = release_fixture(tmp_path)
    ui = root / 'dashboard/ui/dist'
    legacy = {'schema_version': 1, 'release_id': 'other:' + 'b' * 40, 'release_tag': 'other', 'git_sha': 'b' * 40,
              'frontend_sha256': artifact_hash(ui, mutable_ui_config=True),
              'frontend_index_sha256': hashlib.sha256((ui / 'index.html').read_bytes()).hexdigest()}
    legacy['bundle_fingerprint'] = bundle_fingerprint(legacy)
    path = root / 'release_bundle.json'
    path.write_text(json.dumps(legacy))
    before = path.read_bytes()
    with pytest.raises(RuntimeError):
        release.seal(root, venv)
    assert path.read_bytes() == before


def test_installed_bundle_update_and_rollback_offline(tmp_path, monkeypatch):
    release = load('release_bundle')
    installer = load('first_install')
    from forex_ai.journal.db import initialize
    monkeypatch.setattr(installer, '_validate_managed_venv', lambda v: tmp_path / 'runtime/Scripts/python.exe')
    monkeypatch.setattr(installer, '_initialize_database_with_venv', lambda **k: {'schema_version': 17, 'database_initialized': True})
    paths = []
    for index in (1, 2):
        source, venv = release_fixture(tmp_path / f'source{index}')
        manifest = json.loads((source / 'release_manifest.json').read_text())
        manifest['release_tag'] = f'v0.0.{index}'
        manifest['database_schema_version'] = 17
        (source / 'release_manifest.json').write_text(json.dumps(manifest))
        rid = manifest['release_tag'] + ':' + manifest['git_sha']
        (source / 'dashboard/ui/dist/build-integrity.json').write_text(json.dumps({'release_id': rid}))
        (source / 'dashboard/ui/dist/assets/main.js').write_text(rid)
        for name in installer.SEED_CONFIG_FILES:
            (source / 'config' / name).write_text('fixture: true\n')
        app = tmp_path / f'app{index}'
        installer.install(source_root=source, app_root=app, runtime_venv=venv)
        paths.append({'core': str(app), 'owner': str(app), 'monitor': str(app), 'venv': str(venv)})
    class OfflineRuntime(release.Runtime):
        def paths(self): return self.current.copy()
        def switch(self, value): self.current = value.copy()
        def active(self, kind): return [release.DASHBOARD, release.OWNER] if kind == 'service' else []
        def assert_unit_paths(self, *args): pass
        def start_times(self, *args): return {}
        def install_entry_fence(self): pass
        def lift_entry_fence(self): pass
        def drain(self, *args): pass
        def check_journal(self, *args): pass
        def preserve_ui_config(self, *args): pass
        def stop_services(self, *args): pass
        def restart(self, *args): pass
        def resume(self, *args): pass
        def verify(self, selected, *args):
            assert self.paths() == selected
            return release.verify_artifacts(Path(selected['core']), Path(selected['venv']))
    db = tmp_path / 'journal.db'
    initialize(db)
    runtime = OfflineRuntime(tmp_path, tmp_path / 'aliases', tmp_path / 'venv', db, os_name='nt', control=object())
    runtime.current = paths[0]
    assert runtime.change(paths[1], rollback=False)['release_tag'] == 'v0.0.2'
    assert runtime.paths() == paths[1]
    assert runtime.change(None, rollback=True)['release_tag'] == 'v0.0.1'
    assert runtime.paths() == paths[0]
    assert not runtime.marker.exists()


def test_systemd_unavailable_makes_no_disabled_claim(tmp_path, monkeypatch):
    installer = load('first_install')
    units = tmp_path / 'units'
    units.mkdir()
    monkeypatch.setattr(installer.shutil, 'which', lambda name: None)
    result = installer.provision_systemd(units_dir=units, systemd_user_dir=tmp_path / 'systemd')
    assert result['status'] == 'SYSTEMD_UNAVAILABLE'
    assert result.get('disabled_execution_units', result.get('disabled_units')) == []


def test_verify_incomplete_bundle_reports_explicit_error(tmp_path):
    release = load('release_bundle')
    from forex_ai.release_identity import artifact_hash, bundle_fingerprint
    import hashlib
    root, venv = release_fixture(tmp_path)
    ui = root / 'dashboard/ui/dist'
    legacy = {'schema_version': 1, 'release_id': 'v1:' + 'a' * 40, 'release_tag': 'v1', 'git_sha': 'a' * 40,
              'frontend_sha256': artifact_hash(ui, mutable_ui_config=True),
              'frontend_index_sha256': hashlib.sha256((ui / 'index.html').read_bytes()).hexdigest()}
    legacy['bundle_fingerprint'] = bundle_fingerprint(legacy)
    (root / 'release_bundle.json').write_text(json.dumps(legacy))
    (root / 'owner_manifest.json').write_text(json.dumps({'release_tag': 'v1', 'backend_release': 'v1', 'monitor_release': 'v1'}))
    with pytest.raises(RuntimeError, match='RELEASE_BUNDLE_INCOMPLETE'):
        release.verify_artifacts(root, venv)

