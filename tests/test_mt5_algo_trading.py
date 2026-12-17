"""Focused offline tests for AI-MT5-01 platform-aware Algo Trading control."""
from __future__ import annotations

import json
import types
from collections.abc import Callable
from types import SimpleNamespace
from typing import Any

import pytest

from forex_ai.dashboard.error_messages import describe_error
from forex_ai.dashboard.setup_v2 import (
    SetupDenied,
    _ensure_mt5_algo_trading,
    set_mt5_algo_trading_from_owner,
)
from forex_ai.mt5 import algo_trading

TERMINAL_PATH = r"C:\Program Files\MetaTrader 5\terminal64.exe"


class _FakeKvmClient:
    def __init__(self, *, allowed: bool = False, tradeapi_disabled: bool = False,
                 connected: bool = True, path: str = TERMINAL_PATH,
                 engine: str = "external", transport_name: str = "external-rpyc"):
        self.config = SimpleNamespace(mt5_engine=engine)
        self._transport = SimpleNamespace(name=transport_name)
        self.terminal = {
            "trade_allowed": allowed,
            "tradeapi_disabled": tradeapi_disabled,
            "connected": connected,
            "path": path,
            "build": 6411,
            "name": "MetaTrader 5",
            "company": "Test",
        }
        self.account = {"login": 12345, "server": "Demo-Server", "currency": "USD",
                        "trade_allowed": True, "trade_expert": True}
        self.reads = 0
        self.pending_reads: list[bool] | None = None

    def terminal_info(self):
        self.reads += 1
        state = dict(self.terminal)
        if self.pending_reads:
            state["trade_allowed"] = self.pending_reads.pop(0)
        return state

    def account_info(self):
        return dict(self.account)


def test_build_remote_program_is_valid_python_and_contains_no_secret_fields():
    compile(algo_trading._WIN32_REMOTE_SOURCE, "<mt5-algo-remote>", "exec")
    program = algo_trading._build_remote_program({
        "action": "toggle", "terminal_path": TERMINAL_PATH, "handle": 42, "pid": 7,
        "expected_trade_allowed": False, "desired": True,
        "expected_session": ["12345", "Demo-Server", "USD"],
    })
    compile(program, "<mt5-algo-program>", "eval")
    for marker in ("MetaQuotes::MetaTrader::5.00", "account_info", "expected_trade_allowed",
                   "GetForegroundWindow", "GetAsyncKeyState", "KEYBOARD_BUSY", "keybd_event"):
        assert marker in algo_trading._WIN32_REMOTE_SOURCE
    assert "MetaQuotes::MetaTrader::5::Main" not in algo_trading._WIN32_REMOTE_SOURCE
    assert "password" not in program.lower()


def test_kvm_external_owner_toggle_on_off_uses_existing_connection_and_exact_target(monkeypatch):
    client = _FakeKvmClient(allowed=False)
    discovered: list[tuple[object, str]] = []
    sent: list[dict] = []

    def fake_discover(conn, path):
        discovered.append((conn, path))
        return algo_trading.Win32Target(handle=4242, pid=99)

    def fake_send(conn, target, **kwargs):
        sent.append({"conn": conn, "target": target, **kwargs})
        conn.terminal["trade_allowed"] = kwargs["desired"]

    monkeypatch.setattr(algo_trading, "_discover_win32_target", fake_discover)
    monkeypatch.setattr(algo_trading, "_send_win32_toggle", fake_send)

    before_account = dict(client.account)
    on = set_mt5_algo_trading_from_owner({"enabled": True}, client=client)
    assert on == {"algo_trading": True, "changed": True}
    assert discovered == [(client, TERMINAL_PATH)]
    assert sent[0]["target"] == algo_trading.Win32Target(4242, 99)
    assert sent[0]["expected_trade_allowed"] is False
    assert sent[0]["desired"] is True
    assert sent[0]["session"] == algo_trading.AccountSession("12345", "Demo-Server", "USD")
    assert client.account == before_account

    off = set_mt5_algo_trading_from_owner({"enabled": False}, client=client)
    assert off == {"algo_trading": False, "changed": True}
    assert len(sent) == 2
    assert sent[1]["expected_trade_allowed"] is True
    assert sent[1]["desired"] is False

    unchanged = set_mt5_algo_trading_from_owner({"enabled": False}, client=client)
    assert unchanged == {"algo_trading": False, "changed": False}
    assert len(sent) == 2


def test_kvm_readback_is_bounded_and_fails_closed_without_blind_retry(monkeypatch):
    client = _FakeKvmClient(allowed=False)
    sent: list[dict] = []
    sleeps: list[float] = []

    monkeypatch.setattr(algo_trading, "_discover_win32_target",
                        lambda conn, path: algo_trading.Win32Target(10, 20))
    monkeypatch.setattr(algo_trading, "_send_win32_toggle",
                        lambda conn, target, **kw: sent.append(kw))

    with pytest.raises(algo_trading.AlgoTradingError, match="MT5_ALGO_TRADING_TOGGLE_FAILED") as exc:
        algo_trading.toggle_algo_trading(client, True, readback_attempts=3, readback_interval=0.1,
                                         sleep=sleeps.append)
    assert exc.value.status == 409
    assert len(sent) == 1
    assert sleeps == [0.1, 0.1]


def test_kvm_readback_can_observe_delayed_terminal_change(monkeypatch):
    client = _FakeKvmClient(allowed=False)
    client.pending_reads = [False, False, True]  # initial read False, then readback False -> True
    sleeps: list[float] = []
    monkeypatch.setattr(algo_trading, "_discover_win32_target",
                        lambda conn, path: algo_trading.Win32Target(10, 20))
    monkeypatch.setattr(algo_trading, "_send_win32_toggle", lambda conn, target, **kw: None)

    after, changed = algo_trading.toggle_algo_trading(
        client, True, readback_attempts=4, readback_interval=0.1, sleep=sleeps.append,
    )
    assert (after, changed) == (True, True)
    assert sleeps == [0.1]


@pytest.mark.parametrize(("mutate", "expected"), [
    (lambda c: c.terminal.update(tradeapi_disabled=True), "MT5_ALGO_TRADING_API_DISABLED"),
    (lambda c: c.terminal.update(connected=False), "MT5_ALGO_TRADING_TERMINAL_DISCONNECTED"),
    (lambda c: c.terminal.update(path=""), "MT5_ALGO_TRADING_TARGET_UNAVAILABLE"),
    (lambda c: (setattr(c, "_transport", SimpleNamespace(name="unknown")),
                setattr(c, "config", SimpleNamespace(mt5_engine="unknown"))),
     "MT5_ALGO_TRADING_TARGET_UNSUPPORTED"),
])
def test_kvm_preconditions_fail_closed_before_driver_action(monkeypatch, mutate, expected):
    client = _FakeKvmClient(allowed=False)
    mutate(client)
    called: list[str] = []
    monkeypatch.setattr(algo_trading, "_discover_win32_target",
                        lambda conn, path: called.append("discover") or algo_trading.Win32Target(1, 2))
    with pytest.raises(algo_trading.AlgoTradingError, match=expected):
        algo_trading.toggle_algo_trading(client, True)
    assert called == []

    with pytest.raises(SetupDenied, match=expected):
        set_mt5_algo_trading_from_owner({"enabled": True}, client=client)


def test_kvm_session_change_during_readback_fails_closed(monkeypatch):
    client = _FakeKvmClient(allowed=False)

    def fake_send(conn, target, **kw):
        conn.terminal["trade_allowed"] = True
        conn.account["login"] = 99999

    monkeypatch.setattr(algo_trading, "_discover_win32_target",
                        lambda conn, path: algo_trading.Win32Target(10, 20))
    monkeypatch.setattr(algo_trading, "_send_win32_toggle", fake_send)
    with pytest.raises(algo_trading.AlgoTradingError, match="MT5_ALGO_TRADING_SESSION_CHANGED"):
        algo_trading.toggle_algo_trading(client, True, readback_attempts=2, sleep=lambda _s: None)


def test_driver_discovery_response_maps_explicit_diagnostics():
    def client_for(response):
        return SimpleNamespace(
            _transport=SimpleNamespace(name="external-rpyc", eval=lambda code: json.dumps(response)),
            config=SimpleNamespace(mt5_engine="external"),
        )

    target = algo_trading._discover_win32_target(
        client_for({"ok": True, "window": {"handle": 55, "pid": 66}}), TERMINAL_PATH)
    assert target == algo_trading.Win32Target(55, 66)

    for code, expected in (
        ("TARGET_NOT_FOUND", "MT5_ALGO_TRADING_TARGET_UNAVAILABLE"),
        ("TARGET_PATH_UNAVAILABLE", "MT5_ALGO_TRADING_TARGET_UNAVAILABLE"),
        ("TARGET_AMBIGUOUS", "MT5_ALGO_TRADING_TARGET_AMBIGUOUS"),
        ("UNSUPPORTED_PLATFORM", "MT5_ALGO_TRADING_TARGET_UNSUPPORTED"),
        ("SOMETHING_ELSE", "MT5_ALGO_TRADING_DRIVER_UNAVAILABLE"),
    ):
        with pytest.raises(algo_trading.AlgoTradingError, match=expected):
            algo_trading._discover_win32_target(client_for({"ok": False, "code": code}), TERMINAL_PATH)


def test_win32_toggle_response_maps_focus_and_race_diagnostics():
    target = algo_trading.Win32Target(55, 66)
    session = algo_trading.AccountSession("12345", "Demo-Server", "USD")

    def client_for(response):
        return SimpleNamespace(
            _transport=SimpleNamespace(name="external-rpyc", eval=lambda code: json.dumps(response)),
            config=SimpleNamespace(mt5_engine="external"),
        )

    cases = (
        ("FOCUS_FAILED", "MT5_ALGO_TRADING_FOCUS_FAILED"),
        ("STATE_CHANGED", "MT5_ALGO_TRADING_STATE_CHANGED"),
        ("TRADEAPI_DISABLED", "MT5_ALGO_TRADING_API_DISABLED"),
        ("SESSION_CHANGED", "MT5_ALGO_TRADING_SESSION_CHANGED"),
        ("TARGET_CHANGED", "MT5_ALGO_TRADING_TARGET_CHANGED"),
    )
    for code, expected in cases:
        with pytest.raises(algo_trading.AlgoTradingError, match=expected):
            algo_trading._send_win32_toggle(
                client_for({"ok": False, "code": code}), target,
                terminal_path=TERMINAL_PATH, expected_trade_allowed=False,
                desired=True, session=session,
            )
    # A successful remote send is accepted only with explicit sent=true.
    algo_trading._send_win32_toggle(
        client_for({"ok": True, "sent": True}), target,
        terminal_path=TERMINAL_PATH, expected_trade_allowed=False,
        desired=True, session=session,
    )


def test_docker_backend_preserves_exact_target_and_explicit_failures(monkeypatch):
    client = _FakeKvmClient(allowed=False, engine="docker", transport_name="docker-rpyc",
                            path=r"C:\Program Files\MetaTrader 5\terminal64.exe")
    calls: list[list[str]] = []
    monkeypatch.setattr(algo_trading, "_local_os_name", lambda: "posix")
    monkeypatch.setattr(algo_trading.shutil, "which", lambda name: "/usr/bin/docker" if name == "docker" else None)
    monkeypatch.setenv("FOREX_AI_MT5_CONTAINER_NAME", "forex-mt5-demo")

    def fake_run(cmd, **kwargs):
        calls.append(list(cmd))
        client.terminal["trade_allowed"] = True
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(algo_trading.subprocess, "run", fake_run)
    assert set_mt5_algo_trading_from_owner({"enabled": True}, client=client) == {
        "algo_trading": True, "changed": True,
    }
    assert calls[0][:6] == ["docker", "exec", "-e", "DISPLAY=:0", "forex-mt5-demo", "sh"]
    script = calls[0][-1]
    assert "--class '^terminal64\\.exe$'" in script
    assert 'name "."' not in script
    assert "xdotool getwindowfocus" in script

    # Non-zero target ambiguity is explicit and never retried.
    client.terminal["trade_allowed"] = False
    monkeypatch.setattr(algo_trading.subprocess, "run",
                        lambda cmd, **kwargs: SimpleNamespace(returncode=22, stdout="", stderr=""))
    with pytest.raises(algo_trading.AlgoTradingError, match="MT5_ALGO_TRADING_TARGET_AMBIGUOUS"):
        algo_trading.toggle_algo_trading(client, True)
    with pytest.raises(SetupDenied, match="MT5_ALGO_TRADING_TARGET_AMBIGUOUS"):
        set_mt5_algo_trading_from_owner({"enabled": True}, client=client)

    # Docker mode is unsupported on Windows and fails closed without subprocess.
    client2 = _FakeKvmClient(allowed=False, engine="docker", transport_name="docker-rpyc")
    monkeypatch.setattr(algo_trading, "_local_os_name", lambda: "nt")
    with pytest.raises(algo_trading.AlgoTradingError, match="MT5_ALGO_TRADING_TARGET_UNSUPPORTED"):
        algo_trading.toggle_algo_trading(client2, True)


def test_existing_trusted_rpyc_eval_is_used_and_bad_response_fails_closed():
    seen: list[str] = []

    def fake_eval(code):
        seen.append(code)
        return "not-json"

    client = SimpleNamespace(
        _transport=SimpleNamespace(name="external-rpyc", eval=fake_eval),
        config=SimpleNamespace(mt5_engine="external"),
    )
    with pytest.raises(algo_trading.AlgoTradingError, match="MT5_ALGO_TRADING_DRIVER_UNAVAILABLE"):
        algo_trading._evaluate_trusted_driver(client, {"action": "discover", "terminal_path": TERMINAL_PATH})
    assert len(seen) == 1
    assert "__import__('json')" in seen[0]

    no_connection = SimpleNamespace(_transport=SimpleNamespace(name="external-rpyc"),
                                    config=SimpleNamespace(mt5_engine="external"))
    with pytest.raises(algo_trading.AlgoTradingError, match="MT5_ALGO_TRADING_DRIVER_UNAVAILABLE"):
        algo_trading._evaluate_trusted_driver(no_connection, {"action": "discover", "terminal_path": TERMINAL_PATH})


def test_ensure_after_bind_or_switch_returns_observed_truth_and_never_raises(monkeypatch):
    client = _FakeKvmClient(allowed=False)
    sent: list[dict] = []
    monkeypatch.setattr(algo_trading, "_discover_win32_target",
                        lambda conn, path: algo_trading.Win32Target(10, 20))
    monkeypatch.setattr(algo_trading, "_send_win32_toggle",
                        lambda conn, target, **kw: sent.append(kw))
    # External/native BIND/SWITCH never auto-toggles without explicit Owner intent.
    assert _ensure_mt5_algo_trading(client) is False
    assert sent == []
    client.terminal["trade_allowed"] = True
    assert _ensure_mt5_algo_trading(client) is True
    # Explicit legacy enable_fn seam is preserved for focused callers/tests.
    client.terminal["trade_allowed"] = False
    assert _ensure_mt5_algo_trading(
        client, enable_fn=lambda: client.terminal.update(trade_allowed=True)
    ) is True
    # Missing terminal_info remains unknown, not inferred as ON or OFF.
    assert _ensure_mt5_algo_trading(SimpleNamespace()) is None


def test_new_algo_trading_error_messages_are_not_generic_fallback():
    codes = (
        "MT5_ALGO_TRADING_TARGET_UNSUPPORTED", "MT5_ALGO_TRADING_TARGET_UNAVAILABLE",
        "MT5_ALGO_TRADING_TARGET_AMBIGUOUS", "MT5_ALGO_TRADING_TARGET_CHANGED",
        "MT5_ALGO_TRADING_FOCUS_FAILED", "MT5_ALGO_TRADING_SESSION_UNAVAILABLE",
        "MT5_ALGO_TRADING_SESSION_CHANGED", "MT5_ALGO_TRADING_STATE_CHANGED",
        "MT5_ALGO_TRADING_API_DISABLED", "MT5_ALGO_TRADING_TERMINAL_DISCONNECTED",
        "MT5_ALGO_TRADING_DRIVER_UNAVAILABLE", "MT5_ALGO_TRADING_KEYBOARD_BUSY",
        "MT5_ALGO_TRADING_BUSY",
    )
    generic = describe_error("UNKNOWN_XYZ")
    for code in codes:
        message = describe_error(code)
        assert message and message != generic, code


class _FakeMt5:
    def __init__(self, allowed: bool = False, *, path: str = r"C:\Program Files\MetaTrader 5"):
        self.terminal = {
            "trade_allowed": allowed, "tradeapi_disabled": False, "connected": True,
            "path": path, "build": 6411,
        }
        self.account = {"login": 12345, "server": "Demo-Server", "currency": "USD"}
        self.terminal_calls = 0
        self.account_calls = 0
        self.on_terminal = None

    def terminal_info(self):
        self.terminal_calls += 1
        if self.on_terminal is not None:
            self.on_terminal(self.terminal_calls)
        return SimpleNamespace(**self.terminal)

    def account_info(self):
        self.account_calls += 1
        return SimpleNamespace(**self.account)


class _FakeWin32Api:
    def __init__(self, *, mt5: _FakeMt5, windows: dict[int, dict], paths: dict[int, str]):
        self.mt5 = mt5
        self.windows = windows
        self.paths = paths
        self.foreground = 0
        self.keys: dict[int, bool] = {}
        self.sent = 0
        self.set_foreground_calls: list[int] = []
        self.focus_works = True
        self.on_focus: Callable[[], None] | None = None
        self.sleeps: list[float] = []
        self.api = {
            "enumerate_windows": self._enumerate,
            "is_window": lambda hwnd: hwnd in self.windows,
            "is_visible": lambda hwnd: bool(self.windows.get(hwnd, {}).get("visible")),
            "is_iconic": lambda hwnd: bool(self.windows.get(hwnd, {}).get("iconic")),
            "window_pid": lambda hwnd: int(self.windows.get(hwnd, {}).get("pid", 0)),
            "window_class": lambda hwnd: self.windows.get(hwnd, {}).get("class", ""),
            "process_path": lambda pid: self.paths.get(int(pid), ""),
            "foreground_window": lambda: self.foreground,
            "set_foreground": self._set_foreground,
            "bring_to_top": lambda hwnd: True,
            "restore_window": self._restore,
            "key_pressed": lambda vk: bool(self.keys.get(int(vk), False)),
            "send_hotkey": self._send_hotkey,
            "sleep": self.sleeps.append,
            "mt5": mt5,
        }

    def _enumerate(self, callback):
        for hwnd in list(self.windows):
            callback(hwnd, 0)

    def _set_foreground(self, hwnd):
        self.set_foreground_calls.append(hwnd)
        if self.focus_works:
            self.foreground = hwnd
            if self.on_focus is not None:
                self.on_focus()
        return self.focus_works

    def _restore(self, hwnd):
        if hwnd in self.windows:
            self.windows[hwnd]["iconic"] = False
        return True

    def _send_hotkey(self):
        self.sent += 1

    def run(self, payload: dict[str, Any]) -> Any:
        namespace: dict[str, Any] = {}
        module_code = compile(
            algo_trading._WIN32_REMOTE_SOURCE, "<mt5-algo-remote>", "exec",
        )
        types.FunctionType(module_code, namespace)()
        return namespace["_run"](payload, self.api)


def _win32_fixture(*, allowed: bool = False, path: str = r"C:\Program Files\MetaTrader 5"):
    mt5 = _FakeMt5(allowed, path=path)
    exe = r"C:\Program Files\MetaTrader 5\terminal64.exe"
    windows = {
        100: {"pid": 1000, "visible": True, "iconic": False,
              "class": "MetaQuotes::MetaTrader::5.00"},
    }
    paths = {1000: exe}
    api = _FakeWin32Api(mt5=mt5, windows=windows, paths=paths)
    toggle_payload = {
        "action": "toggle", "terminal_path": path, "handle": 100, "pid": 1000,
        "expected_trade_allowed": allowed, "desired": True,
        "expected_session": ["12345", "Demo-Server", "USD"],
    }
    return api, mt5, toggle_payload


def test_real_win32_program_discovers_directory_path_and_exact_class_only():
    api, _mt5, payload = _win32_fixture()
    # Old/wrong class and different executable path are ignored.
    api.windows[101] = {"pid": 1001, "visible": True, "iconic": False,
                        "class": "MetaQuotes::MetaTrader::5::Main"}
    api.windows[102] = {"pid": 1002, "visible": True, "iconic": False,
                        "class": "MetaQuotes::MetaTrader::5.00"}
    api.paths[1001] = r"C:\Program Files\MetaTrader 5\terminal64.exe"
    api.paths[1002] = r"C:\Other\terminal64.exe"
    discovered = api.run({"action": "discover", "terminal_path": payload["terminal_path"]})
    assert discovered == {"ok": True, "window": {"handle": 100, "pid": 1000}}
    # Path already pointing at terminal64.exe resolves to the same executable.
    assert api.run({"action": "discover", "terminal_path": api.paths[1000]}) == discovered
    assert api.run({"action": "discover", "terminal_path": ""})["code"] == "TARGET_PATH_UNAVAILABLE"

    api.windows[103] = {"pid": 1003, "visible": True, "iconic": False,
                        "class": "MetaQuotes::MetaTrader::5.00"}
    api.paths[1003] = api.paths[1000]
    assert api.run({"action": "discover", "terminal_path": payload["terminal_path"]}) == {
        "ok": False, "code": "TARGET_AMBIGUOUS",
    }


def test_real_win32_program_toggle_rechecks_after_focus_and_sends_once():
    api, mt5, payload = _win32_fixture()
    result = api.run(payload)
    assert result == {"ok": True, "sent": True}
    assert api.sent == 1
    assert api.foreground == 100
    assert mt5.terminal_calls >= 2 and mt5.account_calls >= 2


@pytest.mark.parametrize(("mutate", "expected"), [
    (lambda api, mt5: mt5.terminal.update(trade_allowed=True), "STATE_CHANGED"),
    (lambda api, mt5: mt5.terminal.update(tradeapi_disabled=True), "TRADEAPI_DISABLED"),
    (lambda api, mt5: mt5.account.update(login=99999), "SESSION_CHANGED"),
    (lambda api, mt5: mt5.terminal.update(path=r"C:\Other\MT5"), "TARGET_CHANGED"),
    (lambda api, mt5: mt5.terminal.update(connected=False), "TERMINAL_DISCONNECTED"),
])
def test_real_win32_program_aborts_if_state_or_identity_changes_after_focus(mutate, expected):
    api, mt5, payload = _win32_fixture()
    api.on_focus = lambda: mutate(api, mt5)
    result = api.run(payload)
    assert result == {"ok": False, "code": expected}
    assert api.sent == 0


def test_real_win32_program_rejects_busy_keyboard_focus_and_target_races():
    # A different window handle than the one passed from discovery is a race.
    api, _mt5, payload = _win32_fixture()
    api.windows[101] = {"pid": 1001, "visible": True, "iconic": False,
                        "class": "MetaQuotes::MetaTrader::5.00"}
    api.paths[1001] = api.paths[1000]
    # Now ambiguous before any focus/hotkey.
    assert api.run(payload) == {"ok": False, "code": "TARGET_AMBIGUOUS"}
    assert api.sent == 0
    api.windows.pop(101)
    # Only another matching window exists, so the discovered handle is stale.
    api.windows[101] = api.windows.pop(100)
    api.windows[101]["pid"] = 1000
    assert api.run(payload) == {"ok": False, "code": "TARGET_CHANGED"}
    assert api.sent == 0

    api, _mt5, payload = _win32_fixture()
    api.keys[0x11] = True  # Control held before focus.
    assert api.run(payload) == {"ok": False, "code": "KEYBOARD_BUSY"}
    assert api.sent == 0 and api.set_foreground_calls == []

    api, _mt5, payload = _win32_fixture()
    api.keys.clear()
    api.on_focus = lambda: api.keys.update({0x45: True})  # E held during focus.
    assert api.run(payload) == {"ok": False, "code": "KEYBOARD_BUSY"}
    assert api.sent == 0

    api, _mt5, payload = _win32_fixture()
    api.focus_works = False
    assert api.run(payload) == {"ok": False, "code": "FOCUS_FAILED"}
    assert api.sent == 0
    assert len(api.sleeps) == 20

    api, _mt5, payload = _win32_fixture()

    def add_second(**_kwargs):
        api.windows[101] = {"pid": 1001, "visible": True, "iconic": True,
                            "class": "MetaQuotes::MetaTrader::5.00"}
        api.paths[1001] = api.paths[1000]

    api.on_focus = add_second
    assert api.run(payload) == {"ok": False, "code": "TARGET_AMBIGUOUS"}
    assert api.sent == 0


def test_supported_transports_use_exact_names_and_eval_only_where_supported():
    calls: list[str] = []

    def fake_eval(code):
        calls.append("eval")
        return json.dumps({"ok": True, "window": {"handle": 1, "pid": 2}})

    external_client = SimpleNamespace(
        _transport=SimpleNamespace(name="external-rpyc", eval=fake_eval),
        _external_conn=SimpleNamespace(eval=fake_eval),
        config=SimpleNamespace(mt5_engine="external"),
    )
    assert algo_trading._discover_win32_target(external_client, TERMINAL_PATH) == algo_trading.Win32Target(1, 2)
    assert calls == ["eval"]

    native_calls: list[str] = []

    def native_eval(code):
        native_calls.append(code)
        return json.dumps({"ok": True, "window": {"handle": 3, "pid": 4}})

    native_client = SimpleNamespace(
        _transport=SimpleNamespace(name="windows-native", eval=native_eval),
        config=SimpleNamespace(mt5_engine="native"),
    )
    assert algo_trading._discover_win32_target(native_client, TERMINAL_PATH) == algo_trading.Win32Target(3, 4)
    assert len(native_calls) == 1

    docker_client = SimpleNamespace(
        _transport=SimpleNamespace(name="docker-rpyc", eval=lambda code: (_ for _ in ()).throw(AssertionError())),
        config=SimpleNamespace(mt5_engine="docker"),
    )
    assert algo_trading._driver_kind(docker_client) == "docker"
    with pytest.raises(algo_trading.AlgoTradingError, match="MT5_ALGO_TRADING_DRIVER_UNAVAILABLE"):
        algo_trading._evaluate_trusted_driver(docker_client, {"action": "discover", "terminal_path": TERMINAL_PATH})

    unknown_client = SimpleNamespace(
        _transport=SimpleNamespace(name="other-transport", eval=native_eval),
        config=SimpleNamespace(mt5_engine="external"),
    )
    with pytest.raises(algo_trading.AlgoTradingError, match="MT5_ALGO_TRADING_TARGET_UNSUPPORTED"):
        algo_trading._driver_kind(unknown_client)


def test_concurrent_toggle_is_rejected_explicitly():
    client = _FakeKvmClient(allowed=False)
    assert algo_trading._TOGGLE_LOCK.acquire(blocking=False)
    try:
        with pytest.raises(algo_trading.AlgoTradingError, match="MT5_ALGO_TRADING_BUSY") as exc:
            algo_trading.toggle_algo_trading(client, True)
        assert exc.value.status == 409
    finally:
        algo_trading._TOGGLE_LOCK.release()


@pytest.mark.parametrize(("field", "value", "reason"), [
    ("connected", False, "MT5_ALGO_TRADING_TERMINAL_DISCONNECTED"),
    ("connected", None, "MT5_TERMINAL_INFO_UNAVAILABLE"),
    ("tradeapi_disabled", None, "MT5_TERMINAL_INFO_UNAVAILABLE"),
    ("tradeapi_disabled", True, "MT5_ALGO_TRADING_API_DISABLED"),
])
def test_enable_cannot_report_success_on_invalid_terminal_readback(field, value, reason):
    client = _FakeKvmClient()
    calls = []

    def toggle():
        calls.append(True)
        client.terminal.update(trade_allowed=True, **{field: value})

    for _ in range(2):  # first readback, then already-ON idempotent request
        with pytest.raises(algo_trading.AlgoTradingError, match=reason):
            algo_trading.toggle_algo_trading(client, True, toggle_fn=toggle)
        assert calls == [True]

    assert algo_trading.toggle_algo_trading(
        client, False, toggle_fn=lambda: client.terminal.update(trade_allowed=False),
    ) == (False, True)
