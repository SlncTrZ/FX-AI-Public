"""IMT5Transport — one explicit transport contract for every MT5 backend (PLAT-M08).

Wing: mt5 | Topic: transport | Updated: 2026-11-12

Fix contract (audit PLAT-M08): the MT5 adapter must not silently pick a
backend. Exactly one transport is selected from the explicit ``mt5_engine``
config value, and a connect failure never retries another engine:

- ``docker``   — Linux DockerRPyC: mt5linux ``MetaTrader5`` over RPyC to the
  ``forex-mt5`` container (loopback 127.0.0.1:18812). Linux only.
- ``wine``     — same mt5linux RPyC mechanism with the direct-Wine engine
  string passed through to ``MetaTrader5``. Linux only.
- ``external`` — managed external RPyC: an already-running RPyC bridge
  (e.g. a terminal host) at ``mt5_host:mt5_port``. Either platform.
- ``native``   — WindowsNativeMT5: the official ``MetaTrader5`` Python
  package talking to a local native terminal (``terminal64.exe``) in
  process. Windows only; needs ``MT5_LOGIN``/``MT5_PASSWORD``/``MT5_SERVER``
  (same names ``mt5_container.sh`` reads) and ``MT5_TERMINAL_PATH``
  (default ``C:\\Program Files\\MetaTrader 5\\terminal64.exe``).

All transports go through the same shared verification above this layer:
``MT5Client.verify_session()`` runs the account fingerprint
(``risk.account_guard``), the symbol contract (``mt5.symbols``) and a
positions/order readback through the client, so Docker, external RPyC and
native prove the same identity, contracts and readback before any order
path runs. Broker reconciliation (``scripts/reconcile_execution.py``)
already reads positions/orders through the same client regardless of
transport.

The Windows sandbox lock (``requirements-windows-sandbox.lock``) pins
``mt5linux`` only; it does NOT include the native ``MetaTrader5`` package.
A Windows production lock must add it before the native transport can
connect — ``WindowsNativeMT5Transport`` reports
``MT5_NATIVE_PACKAGE_UNAVAILABLE`` instead of falling back.
"""

from __future__ import annotations

import io
import os
from abc import ABC, abstractmethod
from contextlib import redirect_stdout
from datetime import datetime
from pathlib import Path
from typing import Any

try:
    import rpyc
except ImportError:  # External RPyC mode needs no local rpyc installation.
    rpyc = None  # type: ignore[assignment]
try:
    from mt5linux import MetaTrader5
except ImportError:  # External/native modes need no local mt5linux installation.
    MetaTrader5 = Any  # type: ignore[misc,assignment]

from forex_ai.config import RuntimeConfig

_UNSET: Any = object()  # Sentinel: "use the module default" vs explicit None ("missing").

#: Default native terminal path on Windows (official MetaTrader 5 install).
DEFAULT_WINDOWS_TERMINAL_PATH = r"C:\Program Files\MetaTrader 5\terminal64.exe"

#: Engines that share the mt5linux RPyC mechanism (Linux only).
MT5LINUX_ENGINES = frozenset({"docker", "wine"})


def _rpyc_timeout_seconds() -> float:
    """RPyC sync request timeout (seconds); tunable for slower Wine 10/11 handshakes."""
    raw = os.environ.get("MT5_RPYC_TIMEOUT_SECONDS", "")
    if not raw.strip():
        return 30.0
    try:
        value = float(raw)
    except ValueError:
        return 30.0
    return max(5.0, min(300.0, value))


def _mt5_init_timeout_ms() -> int | None:
    """Optional MT5 initialize(timeout=...) override in ms; None preserves default call."""
    raw = os.environ.get("MT5_INIT_TIMEOUT_MS", "")
    if not raw.strip():
        return None
    try:
        value = int(raw)
    except ValueError:
        return None
    return max(1000, min(300000, value))


class MT5TransportError(RuntimeError):
    """Fail-closed transport error: the reason is a stable machine code."""

    def __init__(self, reason: str, detail: str = ""):
        super().__init__(f"{reason}: {detail}" if detail else reason)
        self.reason = reason
        self.detail = detail


class IMT5Transport(ABC):
    """One transport contract for every MT5 backend."""

    #: Short stable name used in receipts (``docker-rpyc``/``external-rpyc``/``windows-native``).
    name: str

    def __init__(self, config: RuntimeConfig):
        self.config = config

    @abstractmethod
    def connect(self) -> bool:
        """Establish the MT5 session; True when ``initialize()`` succeeded."""

    @abstractmethod
    def eval(self, code: str) -> Any:
        """Evaluate trusted client-built code against the MT5 module.

        Docker/external evaluate inside the remote Wine process; native
        evaluates in-process against the imported ``MetaTrader5`` module.
        """

    @abstractmethod
    def close(self) -> None:
        """Tear the session down; must never raise."""

    def describe(self) -> dict[str, Any]:
        """Receipt-safe description: identity and endpoints, never secrets."""
        return {
            "transport": self.name,
            "host": self.config.mt5_host,
            "port": self.config.mt5_port,
            "engine": self.config.mt5_engine,
        }


class DockerRPyCTransport(IMT5Transport):
    """Linux mt5linux transport (Docker container or direct Wine engine)."""

    name = "docker-rpyc"

    def __init__(self, config: RuntimeConfig, *, mt5_class: Any = _UNSET):
        super().__init__(config)
        self._mt5_class = MetaTrader5 if mt5_class is _UNSET else mt5_class
        self.mt5: Any | None = None

    def connect(self) -> bool:
        if self._mt5_class is None or self._mt5_class is Any:
            raise MT5TransportError("MT5LINUX_PACKAGE_UNAVAILABLE")
        self.close()
        sink = io.StringIO()
        with redirect_stdout(sink):
            mt5 = self._mt5_class(
                host=self.config.mt5_host,
                port=self.config.mt5_port,
                engine=self.config.mt5_engine,
                search_on_init=False,
            )
            self.mt5 = mt5
            timeout_s = _rpyc_timeout_seconds()
            container_cfg = getattr(getattr(mt5, "_container", None), "_config", None)
            if isinstance(container_cfg, dict):
                container_cfg["sync_request_timeout"] = timeout_s
            init_ms = _mt5_init_timeout_ms()
            try:
                ok = bool(mt5.initialize(timeout=init_ms) if init_ms is not None else mt5.initialize())
            except Exception:
                self.close()
                raise
            if not ok:
                self.close()
                return False
            return True

    def eval(self, code: str) -> Any:
        if self.mt5 is None:
            raise MT5TransportError("MT5_TRANSPORT_NOT_CONNECTED")
        return self.mt5._container.eval(code)  # noqa: SLF001 - required workaround for mt5linux namedtuple pickling

    def close(self) -> None:
        mt5 = self.mt5
        self.mt5 = None
        if mt5 is not None:
            try:
                mt5.shutdown()
            except Exception:
                pass


class ExternalRPyCTransport(IMT5Transport):
    """Managed external RPyC transport: an already-running bridge."""

    name = "external-rpyc"

    def __init__(self, config: RuntimeConfig, *, rpyc_module: Any = _UNSET):
        super().__init__(config)
        self._rpyc = rpyc if rpyc_module is _UNSET else rpyc_module
        self.conn: Any | None = None

    def connect(self) -> bool:
        if self._rpyc is None:
            raise MT5TransportError("RPYC_PACKAGE_UNAVAILABLE")
        self.close()
        timeout_s = _rpyc_timeout_seconds()
        try:
            conn = self._rpyc.classic.connect(
                self.config.mt5_host,
                self.config.mt5_port,
                config={"sync_request_timeout": timeout_s},
            )
        except TypeError:
            # Fallback for custom/fake rpyc.classic.connect without config kwarg.
            conn = self._rpyc.classic.connect(self.config.mt5_host, self.config.mt5_port)
        self.conn = conn
        init_ms = _mt5_init_timeout_ms()
        init_expr = f"mt5.initialize(timeout={init_ms})" if init_ms is not None else "mt5.initialize()"
        try:
            conn._config["sync_request_timeout"] = timeout_s
            conn.execute("import sys; sys.path.append(\"C:\\\\mt5libs\")")
            conn.execute("import MetaTrader5 as mt5")
            conn.execute("import datetime")
            ok = bool(conn.eval(init_expr))
        except Exception:
            self.close()
            raise
        if not ok:
            self.close()
            return False
        return True

    def eval(self, code: str) -> Any:
        if self.conn is None:
            raise MT5TransportError("MT5_TRANSPORT_NOT_CONNECTED")
        return self.conn.eval(code)

    def close(self) -> None:
        conn = self.conn
        self.conn = None
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


class WindowsNativeMT5Transport(IMT5Transport):
    """Windows-native transport: official ``MetaTrader5`` package in-process.

    The package only loads on Windows (it binds ``terminal64.dll``); on any
other platform ``connect()`` fails closed with
``MT5_TRANSPORT_UNSUPPORTED_ON_PLATFORM`` instead of falling back to RPyC.
    Credentials are read from the environment (same ``MT5_LOGIN`` /
    ``MT5_PASSWORD`` / ``MT5_SERVER`` names ``mt5_container.sh`` uses) and
    are never logged or included in ``describe()``.
    """

    name = "windows-native"

    def __init__(
        self,
        config: RuntimeConfig,
        *,
        os_name: str | None = None,
        terminal_path: str | Path | None = None,
        login: str | None = None,
        password: str | None = None,
        server: str | None = None,
        native_module: Any | None = None,
    ):
        super().__init__(config)
        self._os_name = os_name or os.name
        self.terminal_path = str(
            terminal_path
            if terminal_path is not None
            else os.environ.get("MT5_TERMINAL_PATH", DEFAULT_WINDOWS_TERMINAL_PATH)
        )
        self.login = login if login is not None else os.environ.get("MT5_LOGIN", "")
        self.password = password if password is not None else os.environ.get("MT5_PASSWORD", "")
        self.server = server if server is not None else os.environ.get("MT5_SERVER", "")
        self._native_module = native_module
        self._module: Any | None = None

    def connect(self) -> bool:
        if self._os_name != "nt":
            raise MT5TransportError(
                "MT5_TRANSPORT_UNSUPPORTED_ON_PLATFORM",
                "windows-native transport requires Windows",
            )
        terminal_path = str(self.terminal_path).strip("\"'")
        if not Path(terminal_path).is_file():
            raise MT5TransportError(
                "MT5_TERMINAL_NOT_FOUND", f"terminal not found: {self.terminal_path}"
            )
        if not self.login or not self.server or not self.password:
            raise MT5TransportError(
                "MT5_NATIVE_CREDENTIALS_MISSING",
                "MT5_LOGIN/MT5_PASSWORD/MT5_SERVER must all be set",
            )
        try:
            login = int(str(self.login))
        except ValueError:
            raise MT5TransportError("MT5_NATIVE_CREDENTIALS_INVALID", "MT5_LOGIN must be numeric") from None
        module = self._native_module
        if module is None:
            try:
                import importlib

                module = importlib.import_module("MetaTrader5")
            except ImportError:
                raise MT5TransportError(
                    "MT5_NATIVE_PACKAGE_UNAVAILABLE",
                    "MetaTrader5 package is not installed; add it to the Windows production lock",
                ) from None
        ok = module.initialize(
            path=self.terminal_path, login=login, password=self.password, server=self.server
        )
        if not ok:
            try:
                last_error = module.last_error()
            except Exception:
                last_error = None
            raise MT5TransportError("MT5_NATIVE_INITIALIZE_FAILED", f"last_error={last_error!r}")
        self._module = module
        return True

    @property
    def mt5(self) -> Any | None:
        return self._module

    def eval(self, code: str) -> Any:
        if self._module is None:
            raise MT5TransportError("MT5_TRANSPORT_NOT_CONNECTED")
        return eval(code, {"mt5": self._module, "datetime": datetime})

    def close(self) -> None:
        module = self._module
        self._module = None
        if module is not None:
            try:
                module.shutdown()
            except Exception:
                pass

    def describe(self) -> dict[str, Any]:
        info = super().describe()
        info.update({
            "terminal_path": self.terminal_path,
            "login": self.login,
            "server": self.server,
        })
        return info


def transport_for_config(
    config: RuntimeConfig,
    *,
    os_name: str | None = None,
    mt5_class: Any = _UNSET,
    rpyc_module: Any = _UNSET,
    native_module: Any = _UNSET,
) -> IMT5Transport:
    """Select exactly one transport for ``config.mt5_engine``.

    The selection is explicit and total: an unknown engine or a
    platform/engine combination that cannot run raises
    ``MT5TransportError`` instead of silently falling back to another
    backend. A connect failure likewise never retries another engine.
    """
    engine = str(config.mt5_engine or "")
    platform = os_name or os.name
    if engine in MT5LINUX_ENGINES:
        if platform == "nt":
            raise MT5TransportError(
                "MT5_TRANSPORT_UNSUPPORTED_ON_PLATFORM",
                f"engine {engine!r} requires the Linux mt5linux backend",
            )
        return DockerRPyCTransport(config, mt5_class=mt5_class)
    if engine == "external":
        return ExternalRPyCTransport(config, rpyc_module=rpyc_module)
    if engine == "native":
        if platform != "nt":
            raise MT5TransportError(
                "MT5_TRANSPORT_UNSUPPORTED_ON_PLATFORM",
                "engine native requires Windows",
            )
        return WindowsNativeMT5Transport(
            config, os_name=platform,
            native_module=None if native_module is _UNSET else native_module,
        )
    raise MT5TransportError("MT5_ENGINE_UNKNOWN", f"unknown mt5_engine: {engine!r}")
