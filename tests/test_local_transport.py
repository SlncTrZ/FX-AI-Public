"""PLAT-H03: LocalControlTransport — Unix socket on Linux, loopback TCP + bearer on Windows.

Windows branches are exercised with the injectable os_name plus real
loopback TCP/UDP sockets on Linux; no Windows host is involved and no
Windows acceptance is claimed here (see PLAT-V09).
"""
import importlib.util
import json
import os
import socket
import socketserver
import threading
import time
import unittest.mock as mock
from email.message import Message
from http.server import BaseHTTPRequestHandler
from pathlib import Path

import pytest

from forex_ai.runtime.local_transport import (
    LocalControlTransport, control_token_valid, issue_control_token,
    read_control_token, worker_endpoint,
)
from forex_ai.dashboard import server as dashboard_server
from scripts import lan_gateway
from forex_ai.runtime import strategy_worker


class _OKHandler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        body = b'{"ok": true}'
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def _load_installer():
    root = Path(__file__).resolve().parents[1]
    script = root / "scripts" / "first_install.py"
    spec = importlib.util.spec_from_file_location("product_installer_transport", script)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module, root


@pytest.mark.skipif(not hasattr(socket, "AF_UNIX"), reason="Unix domain sockets required")
def test_factory_unix_on_linux(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
    monkeypatch.delenv("FOREX_AI_DASHBOARD_SOCKET", raising=False)
    transport = LocalControlTransport.for_dashboard()
    assert transport.kind == "unix"
    assert transport.socket_path == tmp_path / "forex-ai-dashboard.sock"
    assert transport.tcp_address is None
    assert transport.host_header == "localhost:8765"
    assert transport.server_address == str(tmp_path / "forex-ai-dashboard.sock")


def test_factory_loopback_on_windows(tmp_path, monkeypatch):
    monkeypatch.setenv("FOREX_AI_DASHBOARD_PORT", "18799")
    transport = LocalControlTransport.for_dashboard(os_name="nt", runtime_dir=tmp_path)
    assert transport.kind == "loopback"
    assert transport.socket_path is None
    assert transport.tcp_address == ("127.0.0.1", 18799)
    assert transport.host_header == "127.0.0.1:18799"
    assert transport.server_address == ("127.0.0.1", 18799)


def test_unix_server_roundtrip_and_probe(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
    transport = LocalControlTransport.for_dashboard()
    server = transport.make_server(_OKHandler)
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    try:
        assert transport.probe() is True
        with transport.connect() as sock:
            sock.sendall(b"GET /api/status HTTP/1.1\r\nHost: localhost:8765\r\nConnection: close\r\n\r\n")
            assert b"200" in sock.makefile("rb").read()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(2)
    assert transport.probe() is False


def test_loopback_server_binds_127_only_and_serves(tmp_path):
    transport = LocalControlTransport(os_name="nt", runtime_dir=tmp_path, port=0)
    server = transport.make_server(_OKHandler)
    assert server.server_address[0] == "127.0.0.1"
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    try:
        port = server.server_address[1]
        assert port != 0
        import http.client
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        conn.request("GET", "/api/status", headers={"Host": f"127.0.0.1:{port}"})
        assert conn.getresponse().status == 200
        conn.close()
        live = LocalControlTransport(os_name="nt", runtime_dir=tmp_path, port=port)
        assert live.probe() is True
    finally:
        server.shutdown()
        server.server_close()
        thread.join(2)


def test_token_issue_read_validate(tmp_path):
    token = issue_control_token(tmp_path)
    assert token and len(token) >= 32
    assert read_control_token(tmp_path) == token
    if os.name != "nt":
        assert (tmp_path / "forex-ai-dashboard.token").stat().st_mode & 0o777 == 0o600
    assert control_token_valid(token, token) is True
    assert control_token_valid("wrong", token) is False
    assert control_token_valid("", token) is False
    assert control_token_valid(token, None) is False
    assert read_control_token(tmp_path / "missing") is None


def _handler_with(connection_name, authorization=None, token="issued-token"):
    handler = dashboard_server.Handler.__new__(dashboard_server.Handler)
    handler.connection = mock.Mock()
    handler.connection.getsockname.return_value = connection_name
    headers = Message()
    if authorization is not None:
        headers["Authorization"] = authorization
    handler.headers = headers
    handler.server = mock.Mock()
    handler.server.control_token = token
    return handler


def test_loopback_authorization():
    assert _handler_with("/tmp/forex-ai-dashboard.sock")._loopback_authorized() is True
    assert _handler_with(("127.0.0.1", 18765), "Bearer issued-token")._loopback_authorized() is True
    assert _handler_with(("127.0.0.1", 18765), "Bearer wrong")._loopback_authorized() is False
    assert _handler_with(("127.0.0.1", 18765), None)._loopback_authorized() is False
    # No token configured on the server: nothing to enforce (direct TCPServer use).
    assert _handler_with(("127.0.0.1", 18765), "Bearer issued-token", token=None)._loopback_authorized() is True


@pytest.mark.skipif(not hasattr(socket, "AF_UNIX"), reason="Unix domain sockets required")
def test_local_backend_unix_and_loopback(tmp_path, monkeypatch):
    # Unix backend against a real Unix stream server.
    sock_path = tmp_path / "dash.sock"
    unix_server = socketserver.UnixStreamServer(str(sock_path), _OKHandler)
    thread = threading.Thread(target=unix_server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    try:
        backend = lan_gateway.LocalBackend(str(sock_path))
        assert backend.host_header == "localhost:8765"
        assert backend.auth_headers() == {}
        backend.request("GET", "/api/status", headers={"Host": backend.host_header})
        assert backend.getresponse().status == 200
        backend.close()
    finally:
        unix_server.shutdown()
        unix_server.server_close()
        thread.join(2)

    # Loopback backend against a real TCP server; token from the token file.
    token = issue_control_token(tmp_path)
    monkeypatch.setenv("FOREX_AI_DASHBOARD_TOKEN_FILE", str(tmp_path / "forex-ai-dashboard.token"))
    tcp_server = socketserver.TCPServer(("127.0.0.1", 0), _OKHandler)
    thread = threading.Thread(target=tcp_server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    try:
        port = tcp_server.server_address[1]
        backend = lan_gateway.LocalBackend(f"127.0.0.1:{port}")
        assert backend.host_header == f"127.0.0.1:{port}"
        assert backend.auth_headers() == {"Authorization": f"Bearer {token}"}
        backend.request("GET", "/api/status", headers={"Host": backend.host_header, **backend.auth_headers()})
        assert backend.getresponse().status == 200
        backend.close()
    finally:
        tcp_server.shutdown()
        tcp_server.server_close()
        thread.join(2)
    assert lan_gateway.UnixBackend is lan_gateway.LocalBackend


def test_worker_endpoint_kinds(tmp_path):
    path = tmp_path / "candidate_scanner-abc.sock"
    if os.name == "nt":
        # On Windows the wake channel is loopback UDP, not a Unix socket.
        kind, address = worker_endpoint(socket_path=path)
        assert kind == "udp"
        assert address[0] == "127.0.0.1"
        assert 19100 <= address[1] < 19900
    else:
        assert worker_endpoint(socket_path=path) == ("unix", path)
    kind, address = worker_endpoint(socket_path=path, os_name="nt")
    assert kind == "udp"
    assert address[0] == "127.0.0.1"
    assert 19100 <= address[1] < 19900
    assert worker_endpoint(socket_path=path, os_name="nt") == ("udp", address)


def test_worker_wake_over_loopback_udp(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
    config = tmp_path / "strategy.yaml"
    config.write_text("old")
    stop = threading.Event()
    children = []

    class Child:
        returncode = None
        def poll(self):
            return self.returncode
        def wait(self):
            self.returncode = 0
            return 0

    def spawn(argv, **kwargs):
        child = Child()
        children.append((time.monotonic(), config.read_text(), child))
        return child

    thread = threading.Thread(
        target=strategy_worker.serve_worker,
        args=("candidate_scanner",),
        kwargs=dict(config_path=config, project_root=tmp_path, popen=spawn, stop=stop.is_set, os_name="nt"),
        daemon=True)
    thread.start()
    deadline = time.monotonic() + 5
    try:
        while not children and time.monotonic() < deadline:
            time.sleep(0.01)
        assert len(children) == 1
        config.write_text("new")
        assert strategy_worker.notify_workers(config_path=config, os_name="nt")["candidate_scanner"] is True
        time.sleep(0.15)
        assert len(children) == 1  # In-flight job is never interrupted.
        children[0][2].returncode = 0
        while len(children) < 2 and time.monotonic() < deadline:
            time.sleep(0.01)
        assert len(children) == 2 and children[1][1] == "new"
    finally:
        stop.set()
        thread.join(3)
    assert not thread.is_alive()
    assert strategy_worker.notify_workers(config_path=config, os_name="nt") == {
        "candidate_scanner": False, "execution_worker": False}


def test_verify_loopback_dashboard_layer(tmp_path, monkeypatch):
    """PLAT-H03+M07: verify() probes the dashboard over loopback on Windows."""
    import unittest
    installer, root = _load_installer()
    base = tmp_path
    venv = base / "venv"
    venv.mkdir()
    (venv / "pyvenv.cfg").write_text("home = fixture\n", encoding="utf-8")
    # The fake venv must use the real platform layout: _validate_managed_venv
    # looks for Scripts/python.exe on Windows, bin/python on POSIX.
    python = venv / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    python.parent.mkdir(parents=True, exist_ok=True)
    import shutil, sys
    shutil.copy2(sys.executable, python)
    (venv/'pyvenv.cfg').write_text(f'home = {Path(getattr(sys, "_base_executable", sys.executable)).parent}\n')
    site_packages = venv / ("Lib/site-packages" if os.name == "nt" else "lib/python3.12/site-packages")
    shutil.copytree(root / "src/forex_ai", site_packages / "forex_ai")
    app_root = base / "app"
    import hashlib, json
    from forex_ai.strategy import package_release as pr_mod
    _orig_validate = pr_mod.validate_release_pin_index
    _pin_sha = hashlib.sha256((root / pr_mod.PIN_INDEX).read_bytes()).hexdigest()
    def _patched_validate(r, rel, **kw):
        if pr_mod.PIN_FIELD not in rel:
            rel = {**rel, pr_mod.PIN_FIELD: _pin_sha}
        return _orig_validate(r, rel, **kw)
    monkeypatch.setattr(pr_mod, "validate_release_pin_index", _patched_validate)
    installer.install(source_root=root, app_root=app_root, runtime_venv=venv)

    def run_verify(*, probes_ok):
        def fake_telethon(*, source_root, runtime_python, config_dir):
            return {"status": "TELETHON_AUTHORIZED", "authorized": True}

        def fake_loopback(route, *, port, token=None):
            return {"route": route, "http_status": 200 if probes_ok else 500, "ok": probes_ok}

        with (
            mock.patch.object(installer, "provision_telethon", fake_telethon),
            mock.patch.object(installer, "_tcp_port_open", lambda *a, **k: True),
            mock.patch.object(installer, "_mt5_ipc_status", return_value='MT5_READY'),
            mock.patch.object(installer, "_probe_loopback_http", fake_loopback),
        ):
            return installer.verify(source_root=root, app_root=app_root, runtime_venv=venv, os_name="nt")

    ver = run_verify(probes_ok=True)
    assert ver["status"] == "VERIFIED"
    assert ver["layers"]["dashboard"] == "OK" and ver["layers"]["api"] == "OK"
    ver = run_verify(probes_ok=False)
    assert ver["status"] == "DEGRADED"
    assert ver["layers"]["dashboard"] == "DEGRADED"
