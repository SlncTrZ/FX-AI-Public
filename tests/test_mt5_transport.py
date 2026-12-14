"""MT5 transport contract tests (PLAT-M08): explicit selection, no silent fallback.

Covers IMT5Transport (DockerRPyC / external RPyC / Windows native), the
shared MT5Client.verify_session() (account fingerprint + symbol contract +
readback, identical for every transport), the Windows provision_mt5 branch,
and the mt5_container.sh Linux-only guard. No test here needs a real rpyc,
mt5linux or MetaTrader5 install: backends are injected fakes.
"""
from __future__ import annotations

import importlib
import importlib.util
import os
import subprocess
import sys
import tempfile
import unittest
from collections import namedtuple
from datetime import datetime
from pathlib import Path
from unittest import mock

from forex_ai.config import RuntimeConfig
from forex_ai.mt5.client import MT5Client
from forex_ai.mt5.transport import (
    DockerRPyCTransport,
    ExternalRPyCTransport,
    MT5TransportError,
    WindowsNativeMT5Transport,
    transport_for_config,
)
from forex_ai.risk.account_guard import AccountBindingError, account_fingerprint, bind_account
from tests._posix_bash import find_posix_bash, msys_path

ROOT = Path(__file__).resolve().parents[1]

Account = namedtuple(
    "Account", "login server currency balance equity margin margin_free leverage"
)
Symbol = namedtuple(
    "Symbol",
    "name digits point trade_contract_size trade_tick_size volume_min volume_max "
    "volume_step trade_mode currency_base currency_profit currency_margin",
)
Position = namedtuple(
    "Position", "ticket time type volume price_open sl tp price_current profit symbol comment"
)


def runtime_config(engine="docker", mode="OBSERVE", symbols=("EURUSD",)):
    return RuntimeConfig(
        mode=mode,
        symbols=symbols,
        db_path=Path("/tmp/test.db"),
        log_dir=Path("/tmp/logs"),
        poll_seconds=1,
        mt5_host="127.0.0.1",
        mt5_port=18812,
        mt5_ui_host="127.0.0.1",
        mt5_ui_port=8080,
        mt5_engine=engine,
    )


class _FakeContainer:
    def __init__(self, owner):
        self.owner = owner

    def eval(self, code):
        self.owner.evals.append(code)
        return self.owner.eval_result


def make_fake_mt5linux(initialize_result=True, eval_result=True):
    class FakeMT5Linux:
        def __init__(self, *, host, port, engine, search_on_init):
            self.kwargs = dict(host=host, port=port, engine=engine, search_on_init=search_on_init)
            self.initialize_result = initialize_result
            self.eval_result = eval_result
            self.evals = []
            self.shutdown_called = False
            self._container = _FakeContainer(self)

        def initialize(self):
            return self.initialize_result

        def shutdown(self):
            self.shutdown_called = True

    return FakeMT5Linux


class FakeRPyCConn:
    def __init__(self, initialize_result=True):
        self._config = {}
        self.executed = []
        self.evals = []
        self.closed = False
        self.initialize_result = initialize_result

    def execute(self, code):
        self.executed.append(code)

    def eval(self, code):
        self.evals.append(code)
        if code == "mt5.initialize()":
            return self.initialize_result
        return None

    def close(self):
        self.closed = True


class _FakeClassic:
    def __init__(self, conn):
        self.conn = conn
        self.last = None

    def connect(self, host, port):
        self.last = (host, port)
        return self.conn


class FakeRpycModule:
    def __init__(self, conn):
        self.classic = _FakeClassic(conn)


_MISSING = object()


class CannedMT5:
    """In-process stand-in for a MetaTrader5 module (native transport / verify_session)."""

    def __init__(self, *, account=_MISSING, symbols=None, positions=None,
                 initialize_result=True, last_error=(1, "ok")):
        self.account = account if account is not _MISSING else Account(
            123456, "Demo-Server", "USD", 10000.0, 10000.0, 0.0, 10000.0, 100
        )
        self.symbols = symbols if symbols is not None else {
            "EURUSD": Symbol("EURUSD", 5, 0.00001, 100000.0, 0.00001,
                             0.01, 100.0, 0.01, 2, "EUR", "USD", "USD")
        }
        self.positions_list = positions if positions is not None else [
            Position(880001, 1, 0, 0.01, 1.1000, 0.0, 0.0, 1.1005, 5.0, "EURUSD", "")
        ]
        self.initialize_result = initialize_result
        self.last_error_value = last_error
        self.initialize_kwargs = None
        self.shutdown_called = False

    def initialize(self, **kwargs):
        self.initialize_kwargs = kwargs
        return self.initialize_result

    def last_error(self):
        return self.last_error_value

    def shutdown(self):
        self.shutdown_called = True

    def version(self):
        return (5, 0, 1234)

    def account_info(self):
        return self.account

    def symbol_info(self, symbol):
        return self.symbols.get(symbol)

    def positions_get(self):
        return list(self.positions_list)


class FakeEvalTransport:
    """Transport-shaped fake evaluating client code against CannedMT5."""

    def __init__(self, config, canned, name="fake-eval"):
        self.config = config
        self.name = name
        self._canned = canned
        self.closed = False

    def connect(self):
        return True

    def eval(self, code):
        return eval(code, {"mt5": self._canned, "datetime": datetime})

    def close(self):
        self.closed = True

    def describe(self):
        return {"transport": self.name}


def load_installer():
    script = ROOT / "scripts" / "first_install.py"
    spec = importlib.util.spec_from_file_location("product_installer_mt5", script)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class TransportSelectionTests(unittest.TestCase):
    def test_docker_engine_selects_docker_transport(self):
        t = transport_for_config(runtime_config("docker"), os_name="posix")
        self.assertIsInstance(t, DockerRPyCTransport)
        self.assertEqual(t.name, "docker-rpyc")

    def test_wine_engine_selects_docker_transport(self):
        t = transport_for_config(runtime_config("wine"), os_name="posix")
        self.assertIsInstance(t, DockerRPyCTransport)

    def test_external_engine_selects_external_transport_on_windows(self):
        t = transport_for_config(runtime_config("external"), os_name="nt")
        self.assertIsInstance(t, ExternalRPyCTransport)
        self.assertEqual(t.name, "external-rpyc")

    def test_native_engine_selects_windows_native_on_windows(self):
        t = transport_for_config(runtime_config("native"), os_name="nt")
        self.assertIsInstance(t, WindowsNativeMT5Transport)
        self.assertEqual(t.name, "windows-native")

    def test_docker_engine_rejected_on_windows(self):
        with self.assertRaises(MT5TransportError) as ctx:
            transport_for_config(runtime_config("docker"), os_name="nt")
        self.assertEqual(ctx.exception.reason, "MT5_TRANSPORT_UNSUPPORTED_ON_PLATFORM")

    def test_native_engine_rejected_on_linux(self):
        with self.assertRaises(MT5TransportError) as ctx:
            transport_for_config(runtime_config("native"), os_name="posix")
        self.assertEqual(ctx.exception.reason, "MT5_TRANSPORT_UNSUPPORTED_ON_PLATFORM")

    def test_unknown_engine_rejected(self):
        with self.assertRaises(MT5TransportError) as ctx:
            transport_for_config(runtime_config("bogus"), os_name="posix")
        self.assertEqual(ctx.exception.reason, "MT5_ENGINE_UNKNOWN")

    def test_missing_packages_raise_fail_closed(self):
        with self.assertRaises(MT5TransportError) as ctx:
            DockerRPyCTransport(runtime_config("docker"), mt5_class=None).connect()
        self.assertEqual(ctx.exception.reason, "MT5LINUX_PACKAGE_UNAVAILABLE")
        with self.assertRaises(MT5TransportError) as ctx:
            ExternalRPyCTransport(runtime_config("external"), rpyc_module=None).connect()
        self.assertEqual(ctx.exception.reason, "RPYC_PACKAGE_UNAVAILABLE")


class DockerTransportTests(unittest.TestCase):
    def test_connect_eval_close_roundtrip(self):
        fake_cls = make_fake_mt5linux()
        t = DockerRPyCTransport(runtime_config("docker"), mt5_class=fake_cls)
        self.assertTrue(t.connect())
        self.assertEqual(t.mt5.kwargs["host"], "127.0.0.1")
        self.assertEqual(t.mt5.kwargs["port"], 18812)
        self.assertEqual(t.mt5.kwargs["engine"], "docker")
        self.assertIs(t.mt5.kwargs["search_on_init"], False)
        self.assertEqual(t.eval("mt5.version()"), True)
        self.assertEqual(t.mt5.evals, ["mt5.version()"])
        self.assertEqual(t.describe()["transport"], "docker-rpyc")
        self.assertNotIn("password", str(t.describe()))
        t.close()
        self.assertTrue(t.mt5 is None or t.mt5.shutdown_called)

    def test_connect_false_when_initialize_fails(self):
        fake_cls = make_fake_mt5linux(initialize_result=False)
        t = DockerRPyCTransport(runtime_config("docker"), mt5_class=fake_cls)
        self.assertFalse(t.connect())

    def test_eval_before_connect_raises(self):
        t = DockerRPyCTransport(runtime_config("docker"), mt5_class=make_fake_mt5linux())
        with self.assertRaises(MT5TransportError) as ctx:
            t.eval("mt5.version()")
        self.assertEqual(ctx.exception.reason, "MT5_TRANSPORT_NOT_CONNECTED")


class ExternalTransportTests(unittest.TestCase):
    def test_connect_bootstrap_sets_timeout_and_imports(self):
        conn = FakeRPyCConn()
        t = ExternalRPyCTransport(runtime_config("external"), rpyc_module=FakeRpycModule(conn))
        self.assertTrue(t.connect())
        self.assertEqual(conn._config["sync_request_timeout"], 30)
        self.assertTrue(any("MetaTrader5 as mt5" in c for c in conn.executed))
        self.assertTrue(any("mt5libs" in c for c in conn.executed))
        self.assertEqual(t.eval("mt5.version()"), None)
        self.assertIn("mt5.version()", conn.evals)
        self.assertEqual(t.describe()["transport"], "external-rpyc")
        t.close()
        self.assertTrue(conn.closed)

    def test_connect_bootstrap_strings_are_valid_python(self):
        conn = FakeRPyCConn()
        t = ExternalRPyCTransport(runtime_config("external"), rpyc_module=FakeRpycModule(conn))
        self.assertTrue(t.connect())
        self.assertTrue(conn.executed)
        for code in conn.executed:
            compile(code, "<mt5-connect>", "exec")
        self.assertTrue(any('sys.path.append("C:' in c for c in conn.executed))

    def test_connect_false_when_initialize_fails(self):
        conn = FakeRPyCConn(initialize_result=False)
        t = ExternalRPyCTransport(runtime_config("external"), rpyc_module=FakeRpycModule(conn))
        self.assertFalse(t.connect())

    def test_eval_before_connect_raises(self):
        t = ExternalRPyCTransport(runtime_config("external"), rpyc_module=FakeRpycModule(FakeRPyCConn()))
        with self.assertRaises(MT5TransportError) as ctx:
            t.eval("mt5.version()")
        self.assertEqual(ctx.exception.reason, "MT5_TRANSPORT_NOT_CONNECTED")


class NativeTransportTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.terminal = self.base / "terminal64.exe"
        self.terminal.write_bytes(b"fake terminal; never executed")

    def _transport(self, **kwargs):
        kwargs.setdefault("os_name", "nt")
        kwargs.setdefault("terminal_path", str(self.terminal))
        kwargs.setdefault("login", "123456")
        kwargs.setdefault("password", "s3cret-not-logged")
        kwargs.setdefault("server", "Demo-Server")
        return WindowsNativeMT5Transport(runtime_config("native"), **kwargs)

    def test_connect_rejected_on_linux(self):
        t = self._transport(os_name="posix", native_module=CannedMT5())
        with self.assertRaises(MT5TransportError) as ctx:
            t.connect()
        self.assertEqual(ctx.exception.reason, "MT5_TRANSPORT_UNSUPPORTED_ON_PLATFORM")

    def test_missing_terminal(self):
        t = self._transport(terminal_path=str(self.base / "nope.exe"), native_module=CannedMT5())
        with self.assertRaises(MT5TransportError) as ctx:
            t.connect()
        self.assertEqual(ctx.exception.reason, "MT5_TERMINAL_NOT_FOUND")

    def test_missing_credentials(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            t = WindowsNativeMT5Transport(
                runtime_config("native"), os_name="nt",
                terminal_path=str(self.terminal), native_module=CannedMT5(),
            )
            with self.assertRaises(MT5TransportError) as ctx:
                t.connect()
        self.assertEqual(ctx.exception.reason, "MT5_NATIVE_CREDENTIALS_MISSING")

    def test_non_numeric_login(self):
        t = self._transport(login="not-a-number", native_module=CannedMT5())
        with self.assertRaises(MT5TransportError) as ctx:
            t.connect()
        self.assertEqual(ctx.exception.reason, "MT5_NATIVE_CREDENTIALS_INVALID")

    def test_connect_calls_initialize_with_credentials(self):
        canned = CannedMT5()
        t = self._transport(native_module=canned)
        self.assertTrue(t.connect())
        self.assertEqual(canned.initialize_kwargs["path"], str(self.terminal))
        self.assertEqual(canned.initialize_kwargs["login"], 123456)
        self.assertEqual(canned.initialize_kwargs["password"], "s3cret-not-logged")
        self.assertEqual(canned.initialize_kwargs["server"], "Demo-Server")
        info = t.describe()
        self.assertEqual(info["login"], "123456")
        self.assertEqual(info["server"], "Demo-Server")
        self.assertNotIn("s3cret-not-logged", str(info))
        self.assertEqual(t.eval("mt5.version()"), (5, 0, 1234))
        t.close()
        self.assertTrue(canned.shutdown_called)

    def test_initialize_false_raises_with_last_error(self):
        canned = CannedMT5(initialize_result=False, last_error=(2, "bad login"))
        t = self._transport(native_module=canned)
        with self.assertRaises(MT5TransportError) as ctx:
            t.connect()
        self.assertEqual(ctx.exception.reason, "MT5_NATIVE_INITIALIZE_FAILED")
        self.assertIn("bad login", str(ctx.exception))
        self.assertNotIn("s3cret-not-logged", str(ctx.exception))

    def test_package_unavailable_uses_real_import(self):
        if importlib.util.find_spec("MetaTrader5") is not None:
            self.skipTest("MetaTrader5 is installed on this host")
        t = self._transport(native_module=None)
        with self.assertRaises(MT5TransportError) as ctx:
            t.connect()
        self.assertEqual(ctx.exception.reason, "MT5_NATIVE_PACKAGE_UNAVAILABLE")

    def test_eval_before_connect_raises(self):
        t = self._transport(native_module=CannedMT5())
        with self.assertRaises(MT5TransportError) as ctx:
            t.eval("mt5.version()")
        self.assertEqual(ctx.exception.reason, "MT5_TRANSPORT_NOT_CONNECTED")


class MT5ClientTransportTests(unittest.TestCase):
    def test_client_uses_injected_docker_transport(self):
        fake_cls = make_fake_mt5linux()
        transport = DockerRPyCTransport(runtime_config("docker"), mt5_class=fake_cls)
        client = MT5Client(runtime_config("docker"), transport=transport)
        self.assertTrue(client.connect())
        self.assertIs(client.mt5, transport.mt5)
        self.assertIsNone(client._external_conn)
        self.assertEqual(client._remote_eval("mt5.version()"), True)
        self.assertEqual(transport.mt5.evals, ["mt5.version()"])
        client.close()
        self.assertTrue(transport.mt5 is None or transport.mt5.shutdown_called)

    def test_client_connect_failure_sets_last_error_without_fallback(self):
        fake_cls = make_fake_mt5linux(initialize_result=False)
        transport = DockerRPyCTransport(runtime_config("docker"), mt5_class=fake_cls)
        client = MT5Client(runtime_config("docker"), transport=transport)
        self.assertFalse(client.connect())
        self.assertEqual(client.last_connect_error, "MT5_INITIALIZE_FAILED")
        # No silent fallback to the external RPyC bridge.
        self.assertIsNone(client._external_conn)

    def test_client_unknown_engine_raises(self):
        client = MT5Client(runtime_config("bogus"))
        with self.assertRaises(MT5TransportError) as ctx:
            client.connect()
        self.assertEqual(ctx.exception.reason, "MT5_ENGINE_UNKNOWN")

    def test_client_native_transport_reads_account_symbol_positions(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        terminal = Path(temp.name) / "terminal64.exe"
        terminal.write_bytes(b"fake terminal; never executed")
        canned = CannedMT5()
        transport = WindowsNativeMT5Transport(
            runtime_config("native"), os_name="nt", terminal_path=str(terminal),
            login="123456", password="s3cret", server="Demo-Server", native_module=canned,
        )
        client = MT5Client(runtime_config("native"), transport=transport)
        self.assertTrue(client.connect())
        self.assertEqual(client.account_info()["login"], 123456)
        self.assertEqual(client.symbol_info("EURUSD")["digits"], 5)
        self.assertEqual(len(client.positions()), 1)
        self.assertEqual(client.positions()[0]["symbol"], "EURUSD")
        client.close()
        client.close()  # idempotent

    def test_client_external_transport_via_injected_rpyc(self):
        conn = FakeRPyCConn()
        transport = ExternalRPyCTransport(
            runtime_config("external"), rpyc_module=FakeRpycModule(conn)
        )
        client = MT5Client(runtime_config("external"), transport=transport)
        self.assertTrue(client.connect())
        self.assertIsNone(client.mt5)
        self.assertIs(client._external_conn, conn)
        self.assertEqual(conn._config["sync_request_timeout"], 30)
        client.close()
        self.assertTrue(conn.closed)


class VerifySessionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.fp_path = self.base / "account_fingerprint"

    def _client(self, canned, name, mode="OBSERVE"):
        cfg = runtime_config("docker", mode=mode)
        return MT5Client(cfg, transport=FakeEvalTransport(cfg, canned, name=name))

    def _bind(self, canned):
        account = dict(canned.account_info()._asdict())
        return bind_account(account, path=self.fp_path)

    def test_verify_session_identical_across_transports(self):
        expected_fp = self._bind(CannedMT5())
        docker = self._client(CannedMT5(), "docker-rpyc")
        native = self._client(CannedMT5(), "windows-native")
        docker_res = docker.verify_session(fingerprint_path=self.fp_path)
        native_res = native.verify_session(fingerprint_path=self.fp_path)
        self.assertEqual(docker_res["account_fingerprint"], expected_fp)
        self.assertEqual(native_res["account_fingerprint"], expected_fp)
        self.assertEqual(docker_res["symbols"], native_res["symbols"])
        self.assertEqual(docker_res["positions"], 1)
        self.assertEqual(native_res["positions"], 1)
        self.assertEqual(docker_res["transport"], "docker-rpyc")
        self.assertEqual(native_res["transport"], "windows-native")

    def test_verify_session_mismatch_raises(self):
        self._bind(CannedMT5())
        other = CannedMT5(account=Account(
            999999, "Demo-Server", "USD", 10000.0, 10000.0, 0.0, 10000.0, 100))
        client = self._client(other, "docker-rpyc")
        with self.assertRaises(AccountBindingError):
            client.verify_session(fingerprint_path=self.fp_path)

    def test_verify_session_unbound_observe_allowed(self):
        client = self._client(CannedMT5(), "docker-rpyc", mode="OBSERVE")
        res = client.verify_session(fingerprint_path=self.fp_path)
        self.assertEqual(
            res["account_fingerprint"],
            account_fingerprint({"login": 123456, "server": "Demo-Server", "currency": "USD"}),
        )

    def test_verify_session_unbound_requires_binding_when_required(self):
        client = self._client(CannedMT5(), "docker-rpyc")
        with self.assertRaises(AccountBindingError):
            client.verify_session(fingerprint_path=self.fp_path, require_binding=True)

    def test_verify_session_invalid_symbol_contract(self):
        bad_symbols = {
            "EURUSD": Symbol("EURUSD", 5, 0.00001, 100000.0, 0.00001,
                             0.01, 100.0, 0.01, 0, "EUR", "USD", "USD")
        }
        client = self._client(CannedMT5(symbols=bad_symbols), "docker-rpyc")
        with self.assertRaises(MT5TransportError) as ctx:
            client.verify_session(fingerprint_path=self.fp_path, check_trading=True)
        self.assertIn("MT5_SYMBOL_CONTRACT_INVALID", str(ctx.exception))

    def test_verify_session_symbol_unavailable(self):
        client = self._client(CannedMT5(symbols={}), "docker-rpyc")
        with self.assertRaises(MT5TransportError) as ctx:
            client.verify_session(fingerprint_path=self.fp_path)
        self.assertIn("MT5_SYMBOL_UNAVAILABLE", str(ctx.exception))

    def test_verify_session_account_unavailable(self):
        client = self._client(CannedMT5(account=None), "docker-rpyc")
        with self.assertRaises(MT5TransportError) as ctx:
            client.verify_session(fingerprint_path=self.fp_path)
        self.assertIn("MT5_ACCOUNT_UNAVAILABLE", str(ctx.exception))


class ProvisionMT5WindowsTests(unittest.TestCase):
    def setUp(self):
        self.installer = load_installer()
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.terminal = self.base / "terminal64.exe"
        self.terminal.write_bytes(b"fake terminal; never executed")
        self.venv = self.base / "venv"
        self.venv.mkdir()
        (self.venv / "pyvenv.cfg").write_text("home = fixture\n", encoding="utf-8")
        self.python = self.venv / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
        self.python.parent.mkdir(parents=True, exist_ok=True)
        self.python.write_bytes(b"fixture interpreter; never executed")
        self.env = {
            "MT5_TERMINAL_PATH": str(self.terminal),
            "MT5_LOGIN": "123456",
            "MT5_PASSWORD": "s3cret-not-logged",
            "MT5_SERVER": "Demo-Server",
        }

    def test_windows_ready(self):
        with mock.patch.dict(os.environ, self.env, clear=False):
            with mock.patch.object(self.installer, "_python_import_available", return_value=True):
                res = self.installer.provision_mt5(
                    source_root=ROOT, config_dir=self.base, os_name="nt",
                    runtime_python=self.python,
                )
        self.assertEqual(res["status"], "MT5_NATIVE_READY")
        self.assertEqual(res["transport"], "windows-native")
        self.assertIs(res["rpyc_ready"], False)
        self.assertNotIn("login", res)
        self.assertNotIn("server", res)
        self.assertNotIn("s3cret-not-logged", str(res))

    def test_windows_terminal_missing(self):
        env = dict(self.env, MT5_TERMINAL_PATH=str(self.base / "nope.exe"))
        with mock.patch.dict(os.environ, env, clear=False):
            res = self.installer.provision_mt5(
                source_root=ROOT, config_dir=self.base, os_name="nt",
                runtime_python=self.python,
            )
        self.assertEqual(res["status"], "MT5_NATIVE_TERMINAL_MISSING")

    def test_windows_credentials_missing(self):
        env = {"MT5_TERMINAL_PATH": str(self.terminal)}
        with mock.patch.dict(os.environ, env, clear=True):
            res = self.installer.provision_mt5(
                source_root=ROOT, config_dir=self.base, os_name="nt",
                runtime_python=self.python,
            )
        self.assertEqual(res["status"], "MT5_NATIVE_CREDENTIALS_MISSING")
        self.assertIn("MT5_LOGIN", res["missing_credentials"])

    def test_windows_package_unavailable(self):
        with mock.patch.dict(os.environ, self.env, clear=False):
            with mock.patch.object(self.installer, "_python_import_available", return_value=False):
                res = self.installer.provision_mt5(
                    source_root=ROOT, config_dir=self.base, os_name="nt",
                    runtime_python=self.python,
                )
        self.assertEqual(res["status"], "MT5_NATIVE_PACKAGE_UNAVAILABLE")

    def test_windows_never_calls_docker_or_bash(self):
        with mock.patch.dict(os.environ, self.env, clear=False):
            with mock.patch.object(self.installer, "_python_import_available", return_value=True):
                with mock.patch.object(self.installer, "subprocess") as fake_subprocess:
                    fake_subprocess.run.side_effect = AssertionError("must not shell out")
                    res = self.installer.provision_mt5(
                        source_root=ROOT, config_dir=self.base, os_name="nt",
                        runtime_python=self.python,
                    )
        self.assertEqual(res["status"], "MT5_NATIVE_READY")
        fake_subprocess.run.assert_not_called()

    def test_bootstrap_component_state_native_statuses(self):
        state = self.installer._bootstrap_component_state
        self.assertEqual(state("mt5", {"status": "MT5_NATIVE_READY"}), "ok")
        for status in (
            "MT5_NATIVE_TERMINAL_MISSING",
            "MT5_NATIVE_CREDENTIALS_MISSING",
            "MT5_NATIVE_PACKAGE_UNAVAILABLE",
        ):
            self.assertEqual(state("mt5", {"status": status}), "unavailable")

    def test_verify_mt5_layer_native_windows(self):
        healthy = {"status": "HEALTHY", "controls": {"armed": 0, "kill_switch": 1, "mode": "OBSERVE"}}
        with mock.patch.dict(os.environ, {"MT5_ENGINE": "native"}, clear=False):
            with mock.patch.object(self.installer, "status", return_value=healthy):
                with mock.patch.object(
                    self.installer, "provision_telethon",
                    return_value={"status": "TELETHON_AUTHORIZED"},
                ):
                    with mock.patch.object(self.installer, "_tcp_port_open", return_value=False):
                        with mock.patch.object(
                            self.installer, "_provision_mt5_windows",
                            return_value={"status": "MT5_NATIVE_READY"},
                        ):
                            res = self.installer.verify(
                                source_root=ROOT, app_root=self.base,
                                runtime_venv=self.venv, config_dir=self.base, os_name="nt",
                            )
        self.assertEqual(res["layers"]["mt5"], "OK")
        self.assertIs(res["mt5_native_ready"], True)

    def test_verify_mt5_layer_native_windows_degraded_when_terminal_missing(self):
        healthy = {"status": "HEALTHY", "controls": {"armed": 0, "kill_switch": 1, "mode": "OBSERVE"}}
        with mock.patch.dict(os.environ, {"MT5_ENGINE": "native"}, clear=False):
            with mock.patch.object(self.installer, "status", return_value=healthy):
                with mock.patch.object(
                    self.installer, "provision_telethon",
                    return_value={"status": "TELETHON_AUTHORIZED"},
                ):
                    with mock.patch.object(self.installer, "_tcp_port_open", return_value=False):
                        with mock.patch.object(
                            self.installer, "_provision_mt5_windows",
                            return_value={"status": "MT5_NATIVE_TERMINAL_MISSING"},
                        ):
                            res = self.installer.verify(
                                source_root=ROOT, app_root=self.base,
                                runtime_venv=self.venv, config_dir=self.base, os_name="nt",
                            )
        self.assertEqual(res["layers"]["mt5"], "DEGRADED")
        self.assertIs(res["mt5_native_ready"], False)


class MT5ContainerScriptTests(unittest.TestCase):
    def test_script_refuses_non_linux(self):
        # Bare `bash` on Windows resolves to the WSL launcher (System32
        # precedes Git's bin in PATH); the guard script must run under
        # Git Bash, and the fake `uname` dir must be passed in MSYS form.
        bash = find_posix_bash()
        if bash is None:
            self.skipTest("no POSIX bash (Git Bash) available")
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        fake_bin = Path(temp.name) / "bin"
        fake_bin.mkdir()
        uname = fake_bin / "uname"
        uname.write_text("#!/bin/sh\necho Darwin\n", encoding="utf-8")
        uname.chmod(0o755)
        env = dict(os.environ)
        env["PATH"] = f"{msys_path(fake_bin)}:/usr/bin:/bin"
        proc = subprocess.run(
            [bash, str(ROOT / "scripts" / "mt5_container.sh"), "status"],
            capture_output=True, text=True, env=env, timeout=30,
        )
        self.assertEqual(proc.returncode, 3)
        self.assertIn("Linux/Docker-only", proc.stderr)


class MT5TransportWineTimeoutTests(unittest.TestCase):
    def test_rpyc_and_init_timeout_env_parsing_and_clamping(self):
        from forex_ai.mt5 import transport as mt

        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("MT5_RPYC_TIMEOUT_SECONDS", None)
            os.environ.pop("MT5_INIT_TIMEOUT_MS", None)
            self.assertEqual(mt._rpyc_timeout_seconds(), 30.0)
            self.assertIsNone(mt._mt5_init_timeout_ms())

        with mock.patch.dict(os.environ, {"MT5_RPYC_TIMEOUT_SECONDS": "120", "MT5_INIT_TIMEOUT_MS": "45000"}):
            self.assertEqual(mt._rpyc_timeout_seconds(), 120.0)
            self.assertEqual(mt._mt5_init_timeout_ms(), 45000)

        with mock.patch.dict(os.environ, {"MT5_RPYC_TIMEOUT_SECONDS": "999", "MT5_INIT_TIMEOUT_MS": "500"}):
            self.assertEqual(mt._rpyc_timeout_seconds(), 300.0)
            self.assertEqual(mt._mt5_init_timeout_ms(), 1000)

        with mock.patch.dict(os.environ, {"MT5_RPYC_TIMEOUT_SECONDS": "invalid", "MT5_INIT_TIMEOUT_MS": "bad"}):
            self.assertEqual(mt._rpyc_timeout_seconds(), 30.0)
            self.assertIsNone(mt._mt5_init_timeout_ms())

    def test_external_transport_applies_custom_wine_timeouts(self):
        import types

        eval_calls = []

        class FakeConn:
            def __init__(self):
                self._config = {}
            def execute(self, code):
                pass
            def eval(self, code):
                eval_calls.append(code)
                return True
            def close(self):
                pass

        connect_configs = []

        class FakeClassic:
            @staticmethod
            def connect(host, port, config=None):
                connect_configs.append(config)
                return FakeConn()

        fake_rpyc = types.SimpleNamespace(classic=FakeClassic)
        cfg = runtime_config(engine="external")
        with mock.patch.dict(os.environ, {"MT5_RPYC_TIMEOUT_SECONDS": "90", "MT5_INIT_TIMEOUT_MS": "60000"}):
            tr = ExternalRPyCTransport(cfg, rpyc_module=fake_rpyc)
            self.assertTrue(tr.connect())
            self.assertEqual(connect_configs, [{"sync_request_timeout": 90.0}])
            self.assertEqual(tr.conn._config["sync_request_timeout"], 90.0)
            self.assertEqual(eval_calls, ["mt5.initialize(timeout=60000)"])
            tr.close()



if __name__ == "__main__":
    unittest.main()
