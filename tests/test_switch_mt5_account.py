"""Regression tests for scripts.switch_mt5_account — BUG-003 fail-closed reset.

Updated: 2026-12-03 10:20
"""
from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
import types
from pathlib import Path
from types import SimpleNamespace

import pytest

import scripts.switch_mt5_account as switch_mod
from forex_ai.journal.integration_repository import (
    TradingControlState,
    load_trading_control,
    save_trading_control,
)

BASE_ENV_LINES = (
    "MT5_LOGIN=11111111",
    "MT5_SERVER=Old-Server",
    "FOREX_AI_EXECUTION_ENABLED=0",
    "FOREX_AI_SYMBOL_MAP='[]'",
)


class _FakeSymbol:
    def __init__(self, name: str) -> None:
        self.name = name


_UNSET = object()


class _FakeMT5:
    def __init__(self, *, terminal_info: object | None = None) -> None:
        self._terminal_info = terminal_info
        self.account = SimpleNamespace(
            login=22222222,
            server="New-Server",
            currency="USD",
            balance=10000.0,
            equity=10000.0,
        )

    def initialize(self) -> bool:
        return True

    def account_info(self) -> SimpleNamespace:
        return self.account

    def positions_get(self) -> tuple:
        return ()

    def orders_get(self) -> tuple:
        return ()

    def terminal_info(self) -> object | None:
        return self._terminal_info

    def symbols_get(self) -> list[_FakeSymbol]:
        return [_FakeSymbol("XAUUSD"), _FakeSymbol("EURUSD"), _FakeSymbol("BTCUSD")]


def _install_env(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    *,
    terminal_info: object = _UNSET,
    env_lines: tuple[str, ...] = BASE_ENV_LINES,
    stop_fails: bool = False,
    units: tuple[tuple[str, str], ...] = (("forex-ai-observe.service", "active"),),
) -> SimpleNamespace:
    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    db_path = data_dir / "runtime.db"
    switch_mod.initialize(db_path)
    save_trading_control(db_path, TradingControlState(kill_switch=False, reason="TEST_CONTROL"))

    cfg_dir = tmp_path / ".config" / "forex-ai"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    env_file = cfg_dir / "execution.env"
    env_file.write_text("\n".join(env_lines) + "\n", encoding="utf-8")

    if terminal_info is _UNSET:
        terminal_info = SimpleNamespace(trade_allowed=True)
    mt5 = _FakeMT5(terminal_info=terminal_info)
    connection = SimpleNamespace(
        _config={},
        modules=SimpleNamespace(MetaTrader5=mt5),
        close=lambda: None,
    )
    fake_rpyc = types.ModuleType("rpyc")
    monkeypatch.setattr(fake_rpyc, 'classic', SimpleNamespace(connect=lambda host, port: connection), raising=False)
    monkeypatch.setitem(sys.modules, "rpyc", fake_rpyc)

    commands: list[list[str]] = []

    def fake_run(cmd, **kwargs):
        commands.append(list(cmd))
        if stop_fails and list(cmd[:3]) == ["systemctl", "--user", "stop"]:
            raise subprocess.CalledProcessError(1, cmd)
        return SimpleNamespace(returncode=0)

    def fake_check_output(cmd, **kwargs):
        commands.append(list(cmd))
        return json.dumps([{"unit": name, "active": state} for name, state in units])

    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.setattr(subprocess, "check_output", fake_check_output)
    monkeypatch.setattr(switch_mod.time, "sleep", lambda _seconds: None)
    monkeypatch.setenv("FOREX_AI_CONFIG_DIR", str(cfg_dir))
    monkeypatch.setattr(switch_mod, "load_runtime_config", lambda: SimpleNamespace(
        db_path=db_path, symbols=("XAUUSD", "EURUSD"),
    ))
    monkeypatch.setattr(switch_mod, "DEFAULT_FINGERPRINT_PATH", cfg_dir / "account_fingerprint")
    monkeypatch.setattr(switch_mod, "bind_account", lambda identity, *, path, **kwargs: str(path))
    monkeypatch.setattr(switch_mod, "account_matches", lambda identity, *, path, **kwargs: True)

    return SimpleNamespace(db_path=db_path, env_file=env_file, mt5=mt5, commands=commands)


def _control_state(db_path: Path) -> tuple[int, str]:
    with sqlite3.connect(db_path) as con:
        row = con.execute("SELECT armed, reason FROM trading_control_state WHERE singleton=1").fetchone()
    return int(row[0]), str(row[1])


def _audit_count(db_path: Path, event_type: str) -> int:
    with sqlite3.connect(db_path) as con:
        row = con.execute("SELECT COUNT(*) FROM audit_events WHERE event_type=?", (event_type,)).fetchone()
    return int(row[0])


def _forbid(monkeypatch: pytest.MonkeyPatch) -> None:
    def _raise(*args, **kwargs):
        raise AssertionError("unexpected call")

    monkeypatch.setattr(switch_mod, "arm_preflight", _raise)
    monkeypatch.setattr(switch_mod, "change_control", _raise)


def test_default_call_does_not_arm_or_write_ack(monkeypatch, tmp_path):
    _install_env(monkeypatch, tmp_path)
    _forbid(monkeypatch)

    result = switch_mod.switch_account()

    assert result["armed"] is False
    armed, reason = _control_state(tmp_path / "data" / "runtime.db")
    assert armed == 0
    assert reason == "ACCOUNT_SWITCH_RESET"
    assert _audit_count(tmp_path / "data" / "runtime.db", "STRATEGY_CONFIG_APPLIED") == 0
    assert not hasattr(switch_mod, "record_strategy_applied")


def test_reset_preserves_protection_and_only_restores_previously_running_units(monkeypatch, tmp_path):
    services = ("forex-ai-observe.service", "forex-ai-manual-watchdog.service")
    timer = "forex-ai-db-backup.timer"
    env = _install_env(monkeypatch, tmp_path, terminal_info=SimpleNamespace(trade_allowed=False), units=(
        *((unit, "active") for unit in (*services, timer)),
        ("forex-ai-execute-pending.timer", "inactive"),
        ("forex-ai-owner-gateway.service", "deactivating"),
    ))
    save_trading_control(env.db_path, TradingControlState(maintenance_mode=True, reason="OPERATOR_KILL"))
    _forbid(monkeypatch)

    assert not switch_mod.switch_account()["armed"]

    control = load_trading_control(env.db_path)
    assert (control.armed, control.kill_switch, control.maintenance_mode, control.reason) == (
        False, True, True, "OPERATOR_KILL",
    )
    assert not any(cmd[0] == "docker" for cmd in env.commands)
    started = {unit for cmd in env.commands if cmd[:3] == ["systemctl", "--user", "start"] for unit in cmd[3:]}
    assert started == {*services, timer}


def test_explicit_arm_cannot_clear_old_kill_or_maintenance(monkeypatch, tmp_path):
    env = _install_env(monkeypatch, tmp_path)
    save_trading_control(env.db_path, TradingControlState(maintenance_mode=True, reason="OPERATOR_KILL"))
    _forbid(monkeypatch)

    with pytest.raises(RuntimeError, match="ACCOUNT_SWITCH_ARM_BLOCKED_BY_PRESERVED_CONTROL"):
        switch_mod.switch_account(arm=True)

    control = load_trading_control(env.db_path)
    assert not control.armed and control.kill_switch and control.maintenance_mode


def test_ambiguous_broker_alias_refuses_before_stopping_or_writing(monkeypatch, tmp_path):
    env = _install_env(monkeypatch, tmp_path)
    monkeypatch.setattr(env.mt5, "symbols_get", lambda: [
        _FakeSymbol(name) for name in ("XAUUSDm", "XAUUSDc", "EURUSD")
    ])
    before = env.env_file.read_bytes(), env.db_path.read_bytes()

    with pytest.raises(RuntimeError, match="MT5_SYMBOL_MAPPING_UNRESOLVED:XAUUSD"):
        switch_mod.switch_account()

    assert not env.commands
    assert (env.env_file.read_bytes(), env.db_path.read_bytes()) == before


def test_reviewed_account_mapping_disambiguates_and_preserves_other_accounts(monkeypatch, tmp_path):
    entries = [
        {"login": 22222222, "server": "New-Server", "currency": "USD", "symbols": {"XAUUSD": "XAUUSDm"}},
        {"login": 11111111, "server": "Old-Server", "currency": "USD", "symbols": {"XAUUSD": "XAUUSDc"}},
    ]
    env = _install_env(monkeypatch, tmp_path, env_lines=(
        *BASE_ENV_LINES[:-1], f"FOREX_AI_SYMBOL_MAP='{json.dumps(entries)}'",
    ))
    monkeypatch.setattr(env.mt5, "symbols_get", lambda: [
        _FakeSymbol(name) for name in ("XAUUSDc", "XAUUSDm", "EURUSDm", "BTCUSDT")
    ])

    switch_mod.switch_account()

    line = next(line for line in env.env_file.read_text().splitlines() if line.startswith("FOREX_AI_SYMBOL_MAP="))
    persisted = {entry["login"]: entry for entry in json.loads(line.partition("=")[2][1:-1])}
    assert persisted[22222222]["symbols"] == {"XAUUSD": "XAUUSDm", "EURUSD": "EURUSDm"}
    assert persisted[11111111] == entries[1]


def test_terminal_info_none_raises_before_env_update(monkeypatch, tmp_path):
    env = _install_env(monkeypatch, tmp_path, terminal_info=None)
    before = env.env_file.read_text(encoding="utf-8")

    with pytest.raises(RuntimeError, match="MT5_TERMINAL_INFO_UNAVAILABLE"):
        switch_mod.switch_account()

    assert env.env_file.read_text(encoding="utf-8") == before
    assert "MT5_SERVER=New-Server" not in env.env_file.read_text(encoding="utf-8")


@pytest.mark.parametrize('method', ['orders_get', 'positions_get'])
def test_unavailable_exposure_keeps_env_and_journal(monkeypatch, tmp_path, method):
    env = _install_env(monkeypatch, tmp_path)
    before = env.env_file.read_bytes(), env.db_path.read_bytes()
    monkeypatch.setattr(env.mt5, method, lambda: None)
    with pytest.raises(RuntimeError, match='UNAVAILABLE'):
        switch_mod.switch_account()
    assert (env.env_file.read_bytes(), env.db_path.read_bytes()) == before
    assert not env.commands


@pytest.mark.parametrize('second', [None, ('new-position',)])
def test_exposure_rechecked_after_stop_before_env_or_reset(monkeypatch, tmp_path, second):
    env = _install_env(monkeypatch, tmp_path)
    reads = iter([(), second])
    monkeypatch.setattr(env.mt5, 'positions_get', lambda: next(reads))
    before = env.env_file.read_bytes(), env.db_path.read_bytes()
    with pytest.raises(RuntimeError, match='POSITIONS'):
        switch_mod.switch_account()
    assert any(cmd[:3] == ['systemctl', '--user', 'stop'] for cmd in env.commands)
    assert (env.env_file.read_bytes(), env.db_path.read_bytes()) == before


def test_execution_enabled_zero_is_preserved(monkeypatch, tmp_path):
    env = _install_env(monkeypatch, tmp_path)
    _forbid(monkeypatch)

    switch_mod.switch_account()

    text = env.env_file.read_text(encoding="utf-8")
    assert "FOREX_AI_EXECUTION_ENABLED=0" in text
    assert "FOREX_AI_EXECUTION_ENABLED=1" not in text
    assert "MT5_LOGIN=22222222" in text
    assert "MT5_SERVER=New-Server" in text


def test_missing_execution_enabled_line_is_not_added(monkeypatch, tmp_path):
    env = _install_env(
        monkeypatch,
        tmp_path,
        env_lines=("MT5_LOGIN=11111111", "MT5_SERVER=Old-Server"),
    )
    _forbid(monkeypatch)

    switch_mod.switch_account()

    assert "FOREX_AI_EXECUTION_ENABLED" not in env.env_file.read_text(encoding="utf-8")


def test_stop_failure_keeps_database(monkeypatch, tmp_path):
    env = _install_env(monkeypatch, tmp_path, stop_fails=True)
    _forbid(monkeypatch)

    before = env.env_file.read_bytes(), env.db_path.read_bytes()
    with pytest.raises(RuntimeError, match="SYSTEMD_STOP_UNITS_FAILED"):
        switch_mod.switch_account()

    assert (env.env_file.read_bytes(), env.db_path.read_bytes()) == before


def test_no_active_units_continues_to_reset(monkeypatch, tmp_path):
    env = _install_env(monkeypatch, tmp_path)
    _forbid(monkeypatch)
    monkeypatch.setattr(switch_mod.subprocess, "check_output", lambda cmd, **kwargs: json.dumps(
        [{"unit": "forex-ai-observe.service", "active": "inactive"}]
    ))

    switch_mod.switch_account()

    assert not any(cmd[:3] in (["systemctl", "--user", "stop"], ["systemctl", "--user", "start"])
                   for cmd in env.commands)
    assert _control_state(env.db_path)[1] == "ACCOUNT_SWITCH_RESET"


@pytest.mark.parametrize('both_ack', [False, True])
def test_arm_requires_started_workers_and_matching_db_receipts(monkeypatch, tmp_path, both_ack):
    import shutil

    from forex_ai.dashboard import control, strategy_controls
    from forex_ai.strategy.config import load_strategy_snapshot

    env = _install_env(monkeypatch, tmp_path, units=(
        ('forex-ai-candidate-scan.timer', 'active'),
        ('forex-ai-execute-pending.timer', 'active'),
    ))
    active = tmp_path / 'strategy.yaml'
    shutil.copyfile(Path(__file__).resolve().parents[1] / 'config/strategy.yaml', active)
    monkeypatch.setenv('FOREX_AI_STRATEGY_CONFIG', str(active))
    monkeypatch.setenv('FOREX_AI_DB_PATH', str(env.db_path))
    for name in ('risk.yaml', 'app.yaml'):
        shutil.copyfile(Path(__file__).resolve().parents[1] / 'config' / name, env.env_file.with_name(name))
    # Only health/broker readiness is simulated; change_control and its atomic ACK fence are real.
    def ready():
        return SimpleNamespace(ready=True, reasons=(), account_type='DEMO')

    monkeypatch.setattr(control, 'arm_preflight', ready)
    monkeypatch.setattr(switch_mod, 'arm_preflight', ready)
    run = subprocess.run

    def simulate_workers(cmd, **kwargs):
        result = run(cmd, **kwargs)
        if cmd[:3] == ['systemctl', '--user', 'start'] and 'forex-ai-candidate-scan.timer' in cmd:
            assert _control_state(env.db_path)[0] == 0
            snap = load_strategy_snapshot(active)
            strategy_controls.record_strategy_applied(env.db_path, snap, worker='candidate_scanner')
            if both_ack and 'forex-ai-execute-pending.timer' in cmd:
                strategy_controls.record_strategy_applied(env.db_path, snap, worker='execution_worker')
        return result

    monkeypatch.setattr(subprocess, 'run', simulate_workers)
    if both_ack:
        assert switch_mod.switch_account(arm=True)['armed']
        assert _control_state(env.db_path)[0] == 1
    else:
        with pytest.raises(RuntimeError, match='ACK'):
            switch_mod.switch_account(arm=True)
        assert _control_state(env.db_path)[0] == 0


def test_cli_arm_flag_forwards_arm_true(monkeypatch, capsys):
    seen: list[bool] = []
    monkeypatch.setattr(sys, "argv", ["switch_mt5_account.py", "--arm"])
    monkeypatch.setattr(
        switch_mod, "switch_account", lambda *, arm: seen.append(arm) or {"armed": True}
    )

    switch_mod.main()

    out = capsys.readouterr().out
    assert seen == [True]
    assert '"armed": true' in out


def test_cli_no_arm_is_deprecated_noop(monkeypatch, capsys):
    seen: list[bool] = []
    monkeypatch.setattr(sys, "argv", ["switch_mt5_account.py", "--no-arm"])
    monkeypatch.setattr(switch_mod, "switch_account", lambda *, arm: seen.append(arm) or {"armed": False})

    switch_mod.main()

    assert seen == [False]
    assert "deprecated" in capsys.readouterr().out
