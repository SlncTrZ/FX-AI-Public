"""Platform-aware MT5 terminal Algo Trading toggle under existing trusted clients.

Wing: mt5 | Topic: algo_trading | Updated: 2026-12-16 19:37

The helper never creates a second MT5/RPyC session.  Docker/Wine keeps the
targeted ``xdotool`` path inside the configured ``forex-mt5`` container.
External RPyC (including a KVM Windows terminal) and native Windows control run
inside the already trusted MT5 session, verify the exact terminal window class
(``MetaQuotes::MetaTrader::5.00``) belonging to the terminal executable resolved
from ``terminal_info().path`` (directory or exe), re-check terminal/account
identity and focus immediately before sending Ctrl+E, reject busy keyboard
state, and read back with a bounded poll.  BIND/SWITCH never auto-toggle an
external/native terminal; only an explicit Owner request does that.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

DEFAULT_CONTAINER = "forex-mt5"
CONTAINER_ENV = "FOREX_AI_MT5_CONTAINER_NAME"
_CONTAINER_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}")
READBACK_ATTEMPTS = 8
READBACK_INTERVAL_SECONDS = 0.15
DOCKER_TIMEOUT_SECONDS = 8
WIN32_MAIN_CLASS = "MetaQuotes::MetaTrader::5.00"
_TOGGLE_LOCK = threading.Lock()


class AlgoTradingError(RuntimeError):
    """Fail-closed diagnostic raised by the Algo Trading helper."""

    def __init__(self, reason: str, status: int = 409):
        super().__init__(reason)
        self.reason = reason
        self.status = status


@dataclass(frozen=True)
class TerminalState:
    trade_allowed: bool | None
    tradeapi_disabled: bool | None
    connected: bool | None
    path: str
    build: int | None
    name: str
    company: str

    def target_matches(self, other: TerminalState) -> bool:
        if self.path and self.path != other.path:
            return False
        return not (
            self.build is not None
            and self.build != other.build
        )


@dataclass(frozen=True)
class AccountSession:
    login: str
    server: str
    currency: str

    def as_tuple(self) -> tuple[str, str, str]:
        return (self.login, self.server, self.currency)


@dataclass(frozen=True)
class Win32Target:
    handle: int
    pid: int


def _local_os_name() -> str:
    return os.name


def _field(value: Any, name: str) -> Any:
    if isinstance(value, Mapping):
        return value.get(name)
    return getattr(value, name, None)


def _terminal_info(conn: Any) -> Any | None:
    try:
        getter = getattr(conn, "terminal_info", None)
        if not callable(getter):
            mt5_module = getattr(conn, "mt5", None) or getattr(conn, "_mt5", None)
            getter = getattr(mt5_module, "terminal_info", None)
        if not callable(getter):
            return None
        return getter()
    except Exception as exc:
        if (isinstance(exc, (AttributeError, EOFError, LookupError, OSError,
                             RuntimeError, TypeError, ValueError))
                or type(exc).__module__.startswith("rpyc")):
            return None
        raise


def _pick_bool(value: Any) -> bool | None:
    return value if isinstance(value, bool) else None


def read_terminal_state(conn: Any) -> TerminalState | None:
    """Read one validated terminal state snapshot, or None if unavailable."""
    raw = _terminal_info(conn)
    if raw is None:
        return None
    trade_allowed = _pick_bool(_field(raw, "trade_allowed"))
    if trade_allowed is None:
        return None
    raw_path = _field(raw, "path")
    path = raw_path.strip().strip('"') if isinstance(raw_path, str) else ""
    raw_build = _field(raw, "build")
    build = raw_build if type(raw_build) is int else None
    name = _field(raw, "name")
    company = _field(raw, "company")
    return TerminalState(
        trade_allowed=trade_allowed,
        tradeapi_disabled=_pick_bool(_field(raw, "tradeapi_disabled")),
        connected=_pick_bool(_field(raw, "connected")),
        path=path,
        build=build,
        name=name.strip() if isinstance(name, str) else "",
        company=company.strip() if isinstance(company, str) else "",
    )


def read_terminal_trade_allowed(conn: Any) -> bool | None:
    state = read_terminal_state(conn)
    return None if state is None else state.trade_allowed


def _read_account_session(conn: Any, *, required: bool) -> AccountSession | None:
    getter = getattr(conn, "account_info", None)
    if not callable(getter):
        if required:
            raise AlgoTradingError("MT5_ALGO_TRADING_SESSION_UNAVAILABLE", 503)
        return None
    try:
        raw = getter()
    except Exception as exc:
        if required:
            raise AlgoTradingError("MT5_ALGO_TRADING_SESSION_UNAVAILABLE", 503) from exc
        return None
    if raw is None:
        if required:
            raise AlgoTradingError("MT5_ALGO_TRADING_SESSION_UNAVAILABLE", 503)
        return None
    login = _field(raw, "login")
    server = _field(raw, "server")
    currency = _field(raw, "currency")
    login_text = str(login) if login not in (None, "") else ""
    server_text = server.strip() if isinstance(server, str) else ""
    currency_text = currency.strip() if isinstance(currency, str) else ""
    if not login_text or not server_text or not currency_text:
        if required:
            raise AlgoTradingError("MT5_ALGO_TRADING_SESSION_UNAVAILABLE", 503)
        return None
    return AccountSession(login_text, server_text, currency_text)


def _transport_name(conn: Any) -> str | None:
    transport = getattr(conn, "_transport", None)
    name = getattr(transport, "name", None)
    return name if isinstance(name, str) and name else None


def _driver_kind(conn: Any) -> str:
    transport = getattr(conn, "_transport", None)
    name = _transport_name(conn)
    if name in ("external-rpyc", "windows-native"):
        return "win32"
    if name == "docker-rpyc":
        return "docker"
    if transport is not None and name is not None:
        raise AlgoTradingError("MT5_ALGO_TRADING_TARGET_UNSUPPORTED", 409)
    if getattr(conn, "_external_conn", None) is not None:
        return "win32"
    config = getattr(conn, "config", None)
    engine = str(getattr(config, "mt5_engine", "") or "").strip().lower()
    if engine == "external" or engine == "native":
        return "win32"
    if engine == "docker" or engine == "wine":
        return "docker"
    raise AlgoTradingError("MT5_ALGO_TRADING_TARGET_UNSUPPORTED", 409)


# Executed inside the already connected Windows Python/RPyC bridge process.
# Only stdlib modules and the already loaded MetaTrader5 package are used.
_WIN32_REMOTE_SOURCE = r'''
def _expected_executable(raw_path, ntpath):
    if not isinstance(raw_path, str):
        return ""
    path = raw_path.strip().strip('"')
    if not path:
        return ""
    normalized = ntpath.normpath(path)
    base = ntpath.basename(normalized)
    if base.lower() == "terminal64.exe":
        exe = normalized
    elif ntpath.splitext(base)[1].lower() == ".exe":
        exe = normalized
    else:
        exe = ntpath.join(normalized, "terminal64.exe")
    return ntpath.normcase(ntpath.normpath(exe))


def _normalize_terminal_path(raw_path, ntpath):
    if not isinstance(raw_path, str):
        return ""
    value = raw_path.strip().strip('"')
    if not value:
        return ""
    return ntpath.normcase(ntpath.normpath(value))


def _load_win32_api():
    import ctypes
    from ctypes import wintypes

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    EnumProc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    user32.EnumWindows.argtypes = [EnumProc, wintypes.LPARAM]
    user32.EnumWindows.restype = wintypes.BOOL
    user32.IsWindow.argtypes = [wintypes.HWND]
    user32.IsWindow.restype = wintypes.BOOL
    user32.IsWindowVisible.argtypes = [wintypes.HWND]
    user32.IsWindowVisible.restype = wintypes.BOOL
    user32.IsIconic.argtypes = [wintypes.HWND]
    user32.IsIconic.restype = wintypes.BOOL
    user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    user32.GetWindowThreadProcessId.restype = wintypes.DWORD
    user32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    user32.GetClassNameW.restype = ctypes.c_int
    user32.GetForegroundWindow.argtypes = []
    user32.GetForegroundWindow.restype = wintypes.HWND
    user32.SetForegroundWindow.argtypes = [wintypes.HWND]
    user32.SetForegroundWindow.restype = wintypes.BOOL
    user32.BringWindowToTop.argtypes = [wintypes.HWND]
    user32.BringWindowToTop.restype = wintypes.BOOL
    user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
    user32.ShowWindow.restype = wintypes.BOOL
    user32.GetAsyncKeyState.argtypes = [ctypes.c_int]
    user32.GetAsyncKeyState.restype = ctypes.c_short
    user32.keybd_event.argtypes = [wintypes.BYTE, wintypes.BYTE, wintypes.DWORD, ctypes.c_size_t]
    user32.keybd_event.restype = None
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL
    kernel32.QueryFullProcessImageNameW.argtypes = [
        wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD)
    ]
    kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL

    def handle_int(value):
        if isinstance(value, int):
            return value
        return int(ctypes.cast(value, ctypes.c_void_p).value or 0)

    def enum_windows(callback):
        def wrapped(hwnd, lparam):
            try:
                return 1 if callback(handle_int(hwnd), int(lparam)) else 0
            except Exception:
                return 1
        user32.EnumWindows(EnumProc(wrapped), 0)

    def window_pid(hwnd):
        pid = wintypes.DWORD(0)
        user32.GetWindowThreadProcessId(wintypes.HWND(handle_int(hwnd)), ctypes.byref(pid))
        return int(pid.value)

    def process_path(pid):
        handle = kernel32.OpenProcess(0x1000, False, int(pid))
        if not handle:
            return ""
        try:
            buffer = ctypes.create_unicode_buffer(32768)
            size = wintypes.DWORD(len(buffer))
            if not kernel32.QueryFullProcessImageNameW(handle, 0, buffer, ctypes.byref(size)):
                return ""
            return buffer.value
        finally:
            kernel32.CloseHandle(handle)

    def window_class(hwnd):
        buffer = ctypes.create_unicode_buffer(256)
        length = user32.GetClassNameW(wintypes.HWND(handle_int(hwnd)), buffer, len(buffer))
        return buffer.value[:length] if length > 0 else ""

    def key_pressed(vk):
        return bool(int(user32.GetAsyncKeyState(int(vk))) & 0x8000)

    def send_hotkey():
        VK_CONTROL = 0x11
        VK_E = 0x45
        KEYUP = 0x0002
        try:
            user32.keybd_event(VK_CONTROL, 0, 0, 0)
            user32.keybd_event(VK_E, 0, 0, 0)
        finally:
            try:
                user32.keybd_event(VK_E, 0, KEYUP, 0)
            finally:
                user32.keybd_event(VK_CONTROL, 0, KEYUP, 0)

    return {
        "enumerate_windows": enum_windows,
        "is_window": lambda hwnd: bool(user32.IsWindow(wintypes.HWND(handle_int(hwnd)))),
        "is_visible": lambda hwnd: bool(user32.IsWindowVisible(wintypes.HWND(handle_int(hwnd)))),
        "is_iconic": lambda hwnd: bool(user32.IsIconic(wintypes.HWND(handle_int(hwnd)))),
        "window_pid": window_pid,
        "window_class": window_class,
        "process_path": process_path,
        "foreground_window": lambda: handle_int(user32.GetForegroundWindow()),
        "set_foreground": lambda hwnd: bool(user32.SetForegroundWindow(wintypes.HWND(handle_int(hwnd)))),
        "bring_to_top": lambda hwnd: bool(user32.BringWindowToTop(wintypes.HWND(handle_int(hwnd)))),
        "restore_window": lambda hwnd: bool(user32.ShowWindow(wintypes.HWND(handle_int(hwnd)), 9)),
        "key_pressed": key_pressed,
        "send_hotkey": send_hotkey,
        "sleep": time.sleep,
        "mt5": None,
    }


def _run(payload, api=None):
    import ntpath
    import os
    import time

    if api is None:
        if os.name != "nt":
            return {"ok": False, "code": "UNSUPPORTED_PLATFORM"}
        api = _load_win32_api()

    expected_path = _expected_executable(payload.get("terminal_path"), ntpath)
    if not expected_path:
        return {"ok": False, "code": "TARGET_PATH_UNAVAILABLE"}
    expected_raw_terminal = _normalize_terminal_path(payload.get("terminal_path"), ntpath)
    MAIN_CLASS = "MetaQuotes::MetaTrader::5.00"

    def norm(value):
        return ntpath.normcase(ntpath.normpath(str(value)))

    def find_targets():
        rows = []

        def callback(hwnd, _lparam):
            try:
                if not api["is_visible"](hwnd):
                    return True
                pid = int(api["window_pid"](hwnd) or 0)
                if pid <= 0:
                    return True
                exe = api["process_path"](pid)
                if not exe or norm(exe) != expected_path:
                    return True
                if api["window_class"](hwnd) != MAIN_CLASS:
                    return True
                rows.append({"handle": int(hwnd), "pid": pid})
            except Exception:
                pass
            return True

        api["enumerate_windows"](callback)
        return rows

    def unique_target():
        rows = find_targets()
        if not rows:
            return None, "TARGET_NOT_FOUND"
        if len(rows) > 1:
            return None, "TARGET_AMBIGUOUS"
        if rows[0]["handle"] <= 0 or rows[0]["pid"] <= 0:
            return None, "TARGET_INVALID"
        return rows[0], None

    action = payload.get("action")
    if action == "discover":
        target, error = unique_target()
        if error:
            return {"ok": False, "code": error}
        return {"ok": True, "window": target}
    if action != "toggle":
        return {"ok": False, "code": "ACTION_UNKNOWN"}

    target, error = unique_target()
    if error:
        return {"ok": False, "code": error}
    expected_handle = payload.get("handle")
    expected_pid = payload.get("pid")
    if (type(expected_handle) is not int or type(expected_pid) is not int
            or int(target["handle"]) != expected_handle
            or int(target["pid"]) != expected_pid):
        return {"ok": False, "code": "TARGET_CHANGED"}
    handle = int(target["handle"])
    pid = int(target["pid"])

    def target_ok():
        if handle <= 0 or pid <= 0:
            return False
        if not api["is_window"](handle) or not api["is_visible"](handle):
            return False
        if int(api["window_pid"](handle) or 0) != pid:
            return False
        exe = api["process_path"](pid)
        if not exe or norm(exe) != expected_path:
            return False
        if api["window_class"](handle) != MAIN_CLASS:
            return False
        return True

    def foreground_ok():
        return int(api["foreground_window"]() or 0) == handle

    def keyboard_busy():
        for vk in (0x11, 0x12, 0x10, 0x5B, 0x5C, 0x45):
            if api["key_pressed"](vk):
                return True
        return False

    mt5_module = api.get("mt5")
    if mt5_module is None:
        try:
            import MetaTrader5 as mt5_module
        except Exception:
            return {"ok": False, "code": "STATE_RECHECK_UNAVAILABLE"}

    def check_state():
        try:
            terminal = mt5_module.terminal_info()
            account = mt5_module.account_info()
        except Exception:
            return "STATE_RECHECK_UNAVAILABLE"
        if terminal is None or account is None:
            return "STATE_RECHECK_UNAVAILABLE"
        reported_path = getattr(terminal, "path", None)
        if _normalize_terminal_path(reported_path, ntpath) != expected_raw_terminal:
            return "TARGET_CHANGED"
        if getattr(terminal, "trade_allowed", None) is not payload.get("expected_trade_allowed"):
            return "STATE_CHANGED"
        if payload.get("desired") is True and getattr(terminal, "tradeapi_disabled", None) is not False:
            return "TRADEAPI_DISABLED"
        if getattr(terminal, "connected", None) is False or (
                payload.get("desired") is True and getattr(terminal, "connected", None) is not True
        ):
            return "TERMINAL_DISCONNECTED"
        session = [
            str(getattr(account, "login", "") or ""),
            str(getattr(account, "server", "") or ""),
            str(getattr(account, "currency", "") or ""),
        ]
        expected_session = payload.get("expected_session")
        if (not isinstance(expected_session, list) or len(expected_session) != 3
                or session != expected_session):
            return "SESSION_CHANGED"
        return None

    if not target_ok():
        return {"ok": False, "code": "TARGET_CHANGED"}
    if keyboard_busy():
        return {"ok": False, "code": "KEYBOARD_BUSY"}
    state_error = check_state()
    if state_error:
        return {"ok": False, "code": state_error}

    if api["is_iconic"](handle):
        api["restore_window"](handle)
    api["bring_to_top"](handle)
    api["set_foreground"](handle)
    focused = False
    for _ in range(20):
        if foreground_ok():
            focused = True
            break
        api["sleep"](0.05)
    if not focused or not foreground_ok():
        return {"ok": False, "code": "FOCUS_FAILED"}

    # Re-check target uniqueness and foreground after focus, then re-check
    # terminal/account identity immediately before the hotkey.
    refreshed, error = unique_target()
    if error:
        return {"ok": False, "code": error}
    if int(refreshed["handle"]) != handle or int(refreshed["pid"]) != pid:
        return {"ok": False, "code": "TARGET_CHANGED"}
    if not target_ok() or not foreground_ok():
        return {"ok": False, "code": "TARGET_CHANGED"}
    if keyboard_busy():
        return {"ok": False, "code": "KEYBOARD_BUSY"}
    state_error = check_state()
    if state_error:
        return {"ok": False, "code": state_error}
    if not target_ok() or not foreground_ok():
        return {"ok": False, "code": "TARGET_CHANGED"}
    if keyboard_busy():
        return {"ok": False, "code": "KEYBOARD_BUSY"}
    api["send_hotkey"]()
    return {"ok": True, "sent": True}
'''


def _build_remote_program(payload: Mapping[str, Any]) -> str:
    program = (
        f"PAYLOAD = {dict(payload)!r}\n"
        + _WIN32_REMOTE_SOURCE
        + "\nresult = _run(PAYLOAD)\n"
    )
    return (
        "(lambda __ns: (exec(" + repr(program) + ", __ns), "
        "__import__('json').dumps(__ns['result']))[1])({})"
    )


def _evaluate_trusted_driver(client: Any, payload: Mapping[str, Any]) -> dict[str, Any]:
    code = _build_remote_program(payload)
    transport: Any = getattr(client, "_transport", None)
    transport_name = _transport_name(client)
    try:
        if transport_name == "external-rpyc":
            external: Any = getattr(client, "_external_conn", None)
            if callable(getattr(external, "eval", None)):
                raw = external.eval(code)
            elif callable(getattr(transport, "eval", None)):
                raw = transport.eval(code)
            else:
                raise AlgoTradingError("MT5_ALGO_TRADING_DRIVER_UNAVAILABLE", 503)
        elif transport_name == "windows-native":
            if not callable(getattr(transport, "eval", None)):
                raise AlgoTradingError("MT5_ALGO_TRADING_DRIVER_UNAVAILABLE", 503)
            raw = transport.eval(code)
        else:
            raise AlgoTradingError("MT5_ALGO_TRADING_DRIVER_UNAVAILABLE", 503)
    except AlgoTradingError:
        raise
    except Exception as exc:
        raise AlgoTradingError("MT5_ALGO_TRADING_DRIVER_UNAVAILABLE", 503) from exc
    if not isinstance(raw, str):
        raise AlgoTradingError("MT5_ALGO_TRADING_DRIVER_UNAVAILABLE", 503)
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError) as exc:
        raise AlgoTradingError("MT5_ALGO_TRADING_DRIVER_UNAVAILABLE", 503) from exc
    if not isinstance(parsed, dict):
        raise AlgoTradingError("MT5_ALGO_TRADING_DRIVER_UNAVAILABLE", 503)
    return parsed


def _discover_win32_target(client: Any, terminal_path: str) -> Win32Target:
    response = _evaluate_trusted_driver(client, {
        "action": "discover",
        "terminal_path": terminal_path,
    })
    if response.get("ok") is True:
        window = response.get("window")
        if not isinstance(window, Mapping):
            raise AlgoTradingError("MT5_ALGO_TRADING_DRIVER_UNAVAILABLE", 503)
        handle = window.get("handle")
        pid = window.get("pid")
        if (not isinstance(handle, int) or isinstance(handle, bool)
                or not isinstance(pid, int) or isinstance(pid, bool)):
            raise AlgoTradingError("MT5_ALGO_TRADING_TARGET_UNAVAILABLE", 409)
        if handle <= 0 or pid <= 0:
            raise AlgoTradingError("MT5_ALGO_TRADING_TARGET_UNAVAILABLE", 409)
        return Win32Target(handle=handle, pid=pid)
    code = response.get("code")
    if code == "UNSUPPORTED_PLATFORM":
        raise AlgoTradingError("MT5_ALGO_TRADING_TARGET_UNSUPPORTED", 409)
    if code == "TARGET_PATH_UNAVAILABLE":
        raise AlgoTradingError("MT5_ALGO_TRADING_TARGET_UNAVAILABLE", 409)
    if code == "TARGET_NOT_FOUND":
        raise AlgoTradingError("MT5_ALGO_TRADING_TARGET_UNAVAILABLE", 409)
    if code == "TARGET_AMBIGUOUS":
        raise AlgoTradingError("MT5_ALGO_TRADING_TARGET_AMBIGUOUS", 409)
    if code == "TARGET_CHANGED":
        raise AlgoTradingError("MT5_ALGO_TRADING_TARGET_CHANGED", 409)
    raise AlgoTradingError("MT5_ALGO_TRADING_DRIVER_UNAVAILABLE", 503)


def _send_win32_toggle(
    client: Any,
    target: Win32Target,
    *,
    terminal_path: str,
    expected_trade_allowed: bool,
    desired: bool,
    session: AccountSession,
) -> None:
    response = _evaluate_trusted_driver(client, {
        "action": "toggle",
        "terminal_path": terminal_path,
        "handle": target.handle,
        "pid": target.pid,
        "expected_trade_allowed": expected_trade_allowed,
        "desired": desired,
        "expected_session": list(session.as_tuple()),
    })
    if response.get("ok") is True and response.get("sent") is True:
        return
    code = response.get("code")
    mapping = {
        "UNSUPPORTED_PLATFORM": ("MT5_ALGO_TRADING_TARGET_UNSUPPORTED", 409),
        "STATE_CHANGED": ("MT5_ALGO_TRADING_STATE_CHANGED", 409),
        "TRADEAPI_DISABLED": ("MT5_ALGO_TRADING_API_DISABLED", 409),
        "SESSION_CHANGED": ("MT5_ALGO_TRADING_SESSION_CHANGED", 409),
        "TARGET_CHANGED": ("MT5_ALGO_TRADING_TARGET_CHANGED", 409),
        "FOCUS_FAILED": ("MT5_ALGO_TRADING_FOCUS_FAILED", 409),
        "KEYBOARD_BUSY": ("MT5_ALGO_TRADING_KEYBOARD_BUSY", 409),
        "TERMINAL_DISCONNECTED": ("MT5_ALGO_TRADING_TERMINAL_DISCONNECTED", 503),
        "TARGET_NOT_FOUND": ("MT5_ALGO_TRADING_TARGET_UNAVAILABLE", 409),
        "TARGET_AMBIGUOUS": ("MT5_ALGO_TRADING_TARGET_AMBIGUOUS", 409),
    }
    reason, status = mapping.get(str(code), ("MT5_ALGO_TRADING_DRIVER_UNAVAILABLE", 503))
    raise AlgoTradingError(reason, status)


_DOCKER_TOGGLE_SCRIPT = r'''
ids=$(xdotool search --onlyvisible --class '^terminal64\.exe$' 2>/dev/null | sort -u || true)
count=$(printf '%s\n' "$ids" | grep -c . || true)
[ "$count" -eq 0 ] && exit 21
[ "$count" -ne 1 ] && exit 22
wid=$ids
xdotool windowfocus "$wid" 2>/dev/null || exit 23
i=0
while [ "$i" -lt 10 ]; do
  [ "$(xdotool getwindowfocus 2>/dev/null)" = "$wid" ] && break
  sleep 0.05
  i=$((i+1))
done
[ "$(xdotool getwindowfocus 2>/dev/null)" = "$wid" ] || exit 23
xdotool key --clearmodifiers ctrl+e 2>/dev/null || exit 24
exit 0
'''


def _docker_container_name() -> str:
    raw = os.environ.get(CONTAINER_ENV, DEFAULT_CONTAINER).strip()
    if not raw or not _CONTAINER_RE.fullmatch(raw):
        raise AlgoTradingError("MT5_ALGO_TRADING_TARGET_UNSUPPORTED", 409)
    return raw


def _toggle_mt5_docker(container: str) -> None:
    if not shutil.which("docker"):
        raise AlgoTradingError("MT5_ALGO_TRADING_DRIVER_UNAVAILABLE", 503)
    try:
        completed = subprocess.run(
            ["docker", "exec", "-e", "DISPLAY=:0", container, "sh", "-c", _DOCKER_TOGGLE_SCRIPT],
            capture_output=True,
            text=True,
            timeout=DOCKER_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise AlgoTradingError("MT5_ALGO_TRADING_DRIVER_UNAVAILABLE", 503) from exc
    if completed.returncode == 0:
        return
    mapping = {
        21: ("MT5_ALGO_TRADING_TARGET_UNAVAILABLE", 409),
        22: ("MT5_ALGO_TRADING_TARGET_AMBIGUOUS", 409),
        23: ("MT5_ALGO_TRADING_FOCUS_FAILED", 409),
        24: ("MT5_ALGO_TRADING_TOGGLE_FAILED", 409),
    }
    reason, status = mapping.get(completed.returncode, ("MT5_ALGO_TRADING_DRIVER_UNAVAILABLE", 503))
    raise AlgoTradingError(reason, status)


def _require_enable_evidence(state: TerminalState) -> None:
    if state.tradeapi_disabled is True:
        raise AlgoTradingError("MT5_ALGO_TRADING_API_DISABLED", 409)
    if state.connected is False:
        raise AlgoTradingError("MT5_ALGO_TRADING_TERMINAL_DISCONNECTED", 503)
    if state.connected is not True or state.tradeapi_disabled is not False:
        raise AlgoTradingError("MT5_TERMINAL_INFO_UNAVAILABLE", 503)


def _toggle_algo_trading_locked(
    conn: Any,
    desired: bool,
    *,
    toggle_fn: Callable[[], None] | None = None,
    readback_attempts: int = READBACK_ATTEMPTS,
    readback_interval: float = READBACK_INTERVAL_SECONDS,
    sleep: Callable[[float], None] = time.sleep,
) -> tuple[bool, bool]:
    if not isinstance(desired, bool):
        raise AlgoTradingError("ALGO_TRADING_TARGET_REQUIRED", 400)
    before = read_terminal_state(conn)
    if before is None or before.trade_allowed is None:
        raise AlgoTradingError("MT5_TERMINAL_INFO_UNAVAILABLE", 503)
    current = before.trade_allowed
    if desired:
        _require_enable_evidence(before)
    if current == desired:
        return current, False

    kind: str | None = None
    target: Win32Target | None = None
    container: str | None = None
    if toggle_fn is None:
        kind = _driver_kind(conn)
        if kind == "docker":
            if _local_os_name() == "nt":
                raise AlgoTradingError("MT5_ALGO_TRADING_TARGET_UNSUPPORTED", 409)
            container = _docker_container_name()
    session_before = _read_account_session(conn, required=(kind == "win32"))
    if kind == "win32":
        if not before.path:
            raise AlgoTradingError("MT5_ALGO_TRADING_TARGET_UNAVAILABLE", 409)
        if session_before is None:
            raise AlgoTradingError("MT5_ALGO_TRADING_SESSION_UNAVAILABLE", 503)
        target = _discover_win32_target(conn, before.path)

    try:
        if toggle_fn is not None:
            toggle_fn()
        elif kind == "win32":
            assert target is not None and session_before is not None
            _send_win32_toggle(
                conn, target,
                terminal_path=before.path,
                expected_trade_allowed=current,
                desired=desired,
                session=session_before,
            )
        else:
            assert container is not None
            _toggle_mt5_docker(container)
    except AlgoTradingError:
        raise
    except Exception as exc:
        raise AlgoTradingError("MT5_ALGO_TRADING_DRIVER_UNAVAILABLE", 503) from exc

    attempts = min(20, max(1, int(readback_attempts)))
    for attempt in range(attempts):
        state = read_terminal_state(conn)
        if state is not None and state.trade_allowed is not None:
            if not before.target_matches(state):
                raise AlgoTradingError("MT5_ALGO_TRADING_TARGET_CHANGED", 409)
            if session_before is not None:
                session_after = _read_account_session(conn, required=True)
                if session_after != session_before:
                    raise AlgoTradingError("MT5_ALGO_TRADING_SESSION_CHANGED", 409)
            if state.trade_allowed == desired:
                if desired:
                    _require_enable_evidence(state)
                return state.trade_allowed, True
        if attempt + 1 < attempts:
            sleep(max(0.0, readback_interval))
    raise AlgoTradingError("MT5_ALGO_TRADING_TOGGLE_FAILED", 409)


def toggle_algo_trading(
    conn: Any,
    desired: bool,
    *,
    toggle_fn: Callable[[], None] | None = None,
    readback_attempts: int = READBACK_ATTEMPTS,
    readback_interval: float = READBACK_INTERVAL_SECONDS,
    sleep: Callable[[float], None] = time.sleep,
) -> tuple[bool, bool]:
    """Set terminal Algo Trading to ``desired`` and verify bounded readback.

    Returns ``(observed_trade_allowed, changed)``.  Concurrent toggles in this
    process fail closed with ``MT5_ALGO_TRADING_BUSY``; the remote Win32 driver
    also aborts on state/identity/focus/keyboard races before sending Ctrl+E.
    """
    if not _TOGGLE_LOCK.acquire(blocking=False):
        raise AlgoTradingError("MT5_ALGO_TRADING_BUSY", 409)
    try:
        return _toggle_algo_trading_locked(
            conn, desired, toggle_fn=toggle_fn,
            readback_attempts=readback_attempts,
            readback_interval=readback_interval,
            sleep=sleep,
        )
    finally:
        _TOGGLE_LOCK.release()


def ensure_algo_trading_on(
    conn: Any,
    *,
    toggle_fn: Callable[[], None] | None = None,
    readback_attempts: int = READBACK_ATTEMPTS,
    readback_interval: float = READBACK_INTERVAL_SECONDS,
    sleep: Callable[[float], None] = time.sleep,
) -> bool | None:
    """Best-effort ensure ON after bind/switch while preserving observed truth.

    External/native terminals are never auto-toggled here: BIND/SWITCH has no
    Owner intent to change Algo Trading, so the observed state is returned and
    the Owner must use the explicit toggle endpoint.  Legacy Docker/Wine
    behavior is preserved.  Never claims success without a valid readback.
    """
    state = read_terminal_state(conn)
    if state is None or state.trade_allowed is None:
        return None
    if state.trade_allowed is True:
        return True
    if toggle_fn is None:
        try:
            kind = _driver_kind(conn)
        except AlgoTradingError:
            return state.trade_allowed
        if kind != "docker":
            return state.trade_allowed
    try:
        after, _changed = toggle_algo_trading(
            conn, True,
            toggle_fn=toggle_fn,
            readback_attempts=readback_attempts,
            readback_interval=readback_interval,
            sleep=sleep,
        )
        return after
    except AlgoTradingError:
        state = read_terminal_state(conn)
        return None if state is None else state.trade_allowed
