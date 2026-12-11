"""Loopback dashboard projection routes used by the cockpit."""
from __future__ import annotations

import json
import re
import socket
import threading
from pathlib import Path
from types import SimpleNamespace

from forex_ai.dashboard import server
from forex_ai.journal.db import initialize
from forex_ai.runtime.local_transport import LocalControlTransport


def _open(tmp_path: Path):
    if hasattr(socket, "AF_UNIX"):
        transport = LocalControlTransport(os_name="posix", socket_path=tmp_path / "s.sock",
                                          runtime_dir=tmp_path)
        family, address = vars(socket)["AF_UNIX"], str(transport.socket_path)
    else:
        transport = LocalControlTransport(os_name="nt", runtime_dir=tmp_path, port=0)
        family = socket.AF_INET
    srv = transport.make_server(server.Handler)
    if not hasattr(socket, "AF_UNIX"):
        address = srv.server_address
    bg = threading.Thread(target=srv.serve_forever, daemon=True)
    bg.start()
    client = socket.socket(family)
    client.settimeout(3)
    client.connect(address)
    return srv, bg, client


def _get(client, target: str):
    client.sendall(b"GET " + target.encode() + b" HTTP/1.1\r\nHost: 127.0.0.1:8765\r\n"
                   b"Connection: keep-alive\r\n\r\n")
    data = b""
    while b"\r\n\r\n" not in data:
        data += client.recv(8192)
    head, body = data.split(b"\r\n\r\n", 1)
    length = int(re.search(rb"Content-Length: (\d+)", head).group(1))
    while len(body) < length:
        body += client.recv(8192)
    status = int(re.search(rb"HTTP/1.1 (\d+)", head).group(1))
    return status, json.loads(body[:length])


def test_loopback_serves_condition_confluence_and_research_events(tmp_path, monkeypatch):
    db = tmp_path / "routes.db"
    initialize(db)
    monkeypatch.setattr(server, "load_runtime_config", lambda: SimpleNamespace(db_path=db))
    srv, bg, client = _open(tmp_path)
    try:
        status, payload = _get(client, "/api/condition-confluence")
        assert status == 200
        assert payload["source"] == "forex_ai_condition_confluence"
        assert isinstance(payload["observations"], list)

        status, payload = _get(client, "/api/research-events?since=0")
        assert status == 200
        assert payload["source"] == "forex_ai_research_events"
        assert isinstance(payload["events"], list)

        status, payload = _get(client, "/api/research-events?since=abc")
        assert status == 400 and payload["error"] == "INVALID_CURSOR"
        status, payload = _get(client, "/api/research-events?since=1&extra=1")
        assert status == 400 and payload["error"] == "INVALID_CURSOR"
    finally:
        client.close()
        srv.shutdown()
        srv.server_close()
        bg.join(3)
