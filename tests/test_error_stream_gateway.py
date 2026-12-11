"""Regression: a rejected SSE subscription is a bounded JSON response.
Wing: code | Topic: operator HTTP errors | Updated: 2026-12-11 10:31
"""
from __future__ import annotations

import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import ipaddress
import json
import threading

import pytest

from forex_ai.dashboard.error_messages import describe_error
from scripts import lan_gateway, owner_gateway


@pytest.mark.parametrize("owner_access", [False, True], ids=["lan", "owner"])
def test_gateway_preserves_json_error_on_stream_route(monkeypatch, owner_access):
    code = "MAX_STREAM_CLIENTS"
    body = json.dumps({"error": code, "message": describe_error(code)}, ensure_ascii=False).encode()

    class Backend(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(429)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_):
            pass

    address = "127.0.0.1"
    host = "fx.example.invalid"
    monkeypatch.setattr(lan_gateway, "_read_dashboard_token", lambda: None)
    monkeypatch.delenv("FOREX_AI_TRUSTED_CLOUDFLARE_TUNNEL", raising=False)
    token = lan_gateway.issue_session(address)
    with ThreadingHTTPServer((address, 0), Backend) as backend:
        options = {"backend": f"{address}:{backend.server_port}", "user": "fixture", "password": "synthetic"}
        if owner_access:
            gateway = owner_gateway.Gateway((address, 0), origin=f"https://{host}", **options)
            cookie_name = owner_gateway.COOKIE_NAME
        else:
            gateway = lan_gateway.Gateway((address, 0), lan_gateway.Handler,
                                          network=ipaddress.ip_network("127.0.0.0/8"), **options)
            cookie_name = lan_gateway.COOKIE_NAME
        with gateway:
            backend_thread = threading.Thread(target=backend.serve_forever, daemon=True)
            gateway_thread = threading.Thread(target=gateway.serve_forever, daemon=True)
            backend_thread.start()
            gateway_thread.start()
            client = http.client.HTTPConnection(address, gateway.server_port, timeout=3)
            try:
                client.request("GET", "/api/stream/ticks", headers={
                    "Host": host, "Cookie": f"{cookie_name}={token}", "Accept": "text/event-stream",
                })
                response = client.getresponse()
                assert response.status == 429
                assert response.getheader("Content-Type") == "application/json"
                assert response.getheader("Content-Length") == str(len(body))
                assert response.read() == body
            finally:
                client.close()
                gateway.shutdown()
                backend.shutdown()
                lan_gateway.revoke_session(f"{lan_gateway.COOKIE_NAME}={token}")


@pytest.mark.parametrize("handler_type", [lan_gateway.Handler, owner_gateway.Handler], ids=["lan", "owner"])
def test_gateway_login_shows_vietnamese_before_error_code(monkeypatch, handler_type):
    handler = handler_type.__new__(handler_type)
    handler.client_address = ("127.0.0.1", 0)
    monkeypatch.setattr(owner_gateway.Handler, "_address", lambda self: self.client_address[0])
    monkeypatch.setattr(lan_gateway, "issue_login_form", lambda address: "fixture-challenge")
    response = []
    handler.send_body = lambda status, body, content_type: response.append((status, body.decode(), content_type))

    handler.html_login(incorrect=True)

    status, html, content_type = response[0]
    assert status == 401 and content_type == "text/html; charset=utf-8"
    message = "Không đăng nhập được."
    details = "<details><summary>Chi tiết lỗi</summary><code>LOGIN_NOT_ACCEPTED</code></details>"
    assert html.index(message) < html.index(details)
    assert "LOGIN NOT ACCEPTED" not in html
