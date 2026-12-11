"""LAN HTTPS viewer: browser login and bounded read-only session security."""
from __future__ import annotations

import http.client
import importlib.util
import ipaddress
import re
import socket
import socketserver
import ssl
import threading
from pathlib import Path
from urllib.parse import urlencode

import pytest
import scripts.lan_gateway as lan

if not hasattr(socketserver, "UnixStreamServer"):
    pytest.skip("Unix-specific gateway tests require Linux", allow_module_level=True)


@pytest.fixture(autouse=True)
def isolated_auth_state():
    with lan.STATE_LOCK:
        lan.ATTEMPTS.clear()
        lan.LOGIN_FORMS.clear()
        lan.SESSIONS.clear()
    yield
    with lan.STATE_LOCK:
        lan.ATTEMPTS.clear()
        lan.LOGIN_FORMS.clear()
        lan.SESSIONS.clear()


def test_route_allowlist_blocks_trading_and_unknown_routes():
    for route in ("/", "/lan/login", "/lan/login.css", "/api/status",
                  "/api/stream/ticks", "/api/stream/orbital", "/api/lan-capabilities",
                  "/api/condition-confluence", "/api/research-events",
                  "/assets/index-ABc.js"):
        assert lan.allowed_route("GET", route)
    for route in ("/api/control/arm", "/api/control/disarm", "/api/control/kill",
                  "/api/preflight", "/api/debug", "/../private", "/assets/../../secret"):
        assert not lan.allowed_route("GET", route)
    assert not lan.allowed_route("POST", "/api/status")
    assert not lan.allowed_route("POST", "/api/control/arm")


def test_lan_source_filter():
    net = ipaddress.ip_network("10.20.30.0/24")
    assert lan.source_allowed("10.20.30.41", net)
    assert not lan.source_allowed("10.20.31.41", net)
    assert not lan.source_allowed("not-an-address", net)


@pytest.mark.skipif(importlib.util.find_spec("cryptography") is None,
                    reason="system cryptography dependency not installed in runtime venv")
def test_ephemeral_tls_identity_does_not_write_secret_files(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    ctx = lan.ephemeral_tls_context("10.20.30.40")
    assert ctx.minimum_version >= ssl.TLSVersion.TLSv1_2
    assert list(tmp_path.iterdir()) == []


class FakeBackend(socketserver.StreamRequestHandler):
    def handle(self):
        request = self.rfile.readline()
        while self.rfile.readline().strip():
            pass
        route = request.split()[1]
        if route == b"/api/stream/ticks":
            payload = b'event: tick\ndata: {"symbol":"BTCUSDm"}\n\n'
            response = (b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\n"
                        b"Connection: close\r\n\r\n"+payload)
        else:
            payload = b'{"status":"ok"}'
            response = (b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
                        b"Content-Length: "+str(len(payload)).encode()+b"\r\n"
                        b"Connection: close\r\n\r\n"+payload)
        self.wfile.write(response)


@pytest.fixture
def gateway(tmp_path, monkeypatch):
    path = tmp_path/"backend.sock"
    backend = socketserver.UnixStreamServer(str(path), FakeBackend)
    bt = threading.Thread(target=backend.serve_forever, daemon=True)
    bt.start()
    srv = lan.Gateway(
        ("127.0.0.1", 0), lan.Handler,
        network=ipaddress.ip_network("127.0.0.0/8"),
        user="operator", password="synthetic-only", backend=str(path))
    st = threading.Thread(target=srv.serve_forever, daemon=True)
    st.start()
    yield srv
    srv.shutdown()
    srv.server_close()
    backend.shutdown()
    backend.server_close()


def call(srv, method, route, *, body=None, cookie=None, origin=None, fetch_site=None):
    conn = http.client.HTTPConnection("127.0.0.1", srv.server_port, timeout=4)
    headers = {"Host": f"127.0.0.1:{srv.server_port}"}
    if cookie:
        headers["Cookie"] = cookie
    if origin:
        headers["Origin"] = origin
    if fetch_site is not None:
        headers["Sec-Fetch-Site"] = fetch_site
    if body is not None:
        headers["Content-Type"] = "application/x-www-form-urlencoded"
    try:
        conn.request(method, route, body=body, headers=headers)
        response = conn.getresponse()
        return response.status, dict(response.getheaders()), response.read()
    finally:
        conn.close()


def get_form(gateway):
    code, headers, body = call(gateway, "GET", "/")
    assert code == 200
    assert b"LAN VIEWER" in body
    assert "WWW-Authenticate" not in headers
    challenge = re.search(rb'name="challenge" value="([A-Za-z0-9_-]+)"', body)
    assert challenge is not None
    return challenge.group(1).decode()


def sign_in(gateway, nonce, *, origin=None, username="operator", password="synthetic-only", fetch_site=None):
    origin = origin or f"https://127.0.0.1:{gateway.server_port}"
    return call(gateway, "POST", "/lan/login", origin=origin,
                fetch_site=fetch_site, body=urlencode({"challenge": nonce, "username": username,
                                "password": password}))


def test_anonymous_gets_login_form_not_basic_auth_and_api_is_denied(gateway):
    get_form(gateway)
    code, headers, body = call(gateway, "GET", "/api/status")
    assert code == 401 and b"LOGIN_REQUIRED" in body
    assert "WWW-Authenticate" not in headers
    code, _, body = call(gateway, "GET", "/lan/login.css")
    assert code == 200 and b".login" in body


def test_form_login_session_cookie_proxy_sse_logout(gateway, monkeypatch):
    challenge = get_form(gateway)
    code, headers, _ = sign_in(gateway, challenge)
    assert code == 303 and headers["Location"] == "/"
    sc = headers["Set-Cookie"]
    assert "Secure" in sc and "HttpOnly" in sc and "SameSite=Strict" in sc
    assert sc.startswith(lan.COOKIE_NAME+"=")
    cookie = sc.split(";", 1)[0]
    assert lan.credential_matches("operator", "synthetic-only", "operator", "synthetic-only")
    assert cookie not in repr(lan.SESSIONS)
    assert b"synthetic-only" not in repr(lan.SESSIONS).encode()
    code, _, body = call(gateway, "GET", "/api/status", cookie=cookie)
    assert code == 200 and body == b'{"status":"ok"}'
    code, _, body = call(gateway, "GET", "/api/lan-capabilities", cookie=cookie)
    assert code == 200 and b'"control_actions":false' in body
    # Server-side, not merely disabled React controls.
    for route in ("/api/control/arm", "/api/control/disarm",
                  "/api/control/kill", "/api/preflight"):
        code, _, _ = call(gateway, "GET", route, cookie=cookie)
        assert code == 404
    code, _, _ = call(gateway, "POST", "/api/control/arm", cookie=cookie)
    assert code == 405
    origin = f"https://127.0.0.1:{gateway.server_port}"
    code, headers, _ = call(gateway, "POST", "/lan/logout",
                            cookie=cookie, origin=origin)
    assert code == 303 and "Max-Age=0" in headers["Set-Cookie"]
    code, _, _ = call(gateway, "GET", "/api/status", cookie=cookie)
    assert code == 401


def test_login_rejects_invalid_origin_and_replayed_challenge(gateway, monkeypatch):
    nonce = get_form(gateway)
    code, _, _ = sign_in(gateway, nonce, origin="https://external.invalid")
    assert code == 403
    code, _, _ = sign_in(gateway, nonce)
    assert code == 303
    code, _, _ = sign_in(gateway, nonce)
    assert code == 403



def test_opaque_origin_needs_same_origin_fetch_metadata_and_nonce(gateway):
    nonce = get_form(gateway)
    code, _, _ = sign_in(gateway, nonce, origin="null", fetch_site="cross-site")
    assert code == 403
    # Earlier rejection must not consume a nonce; legitimate browser may retry.
    code, _, _ = sign_in(gateway, nonce, origin="null", fetch_site="same-origin")
    assert code == 303
    code, _, _ = sign_in(gateway, nonce, origin="null", fetch_site="same-origin")
    assert code == 403


def test_login_fails_closed_on_invalid_env_password(gateway):
    nonce = get_form(gateway)
    code, headers, body = sign_in(gateway, nonce, password="deliberately-incorrect")
    assert code == 401
    assert "Không đăng nhập được." in body.decode()
    assert b"<code>LOGIN_NOT_ACCEPTED</code>" in body
    assert "Set-Cookie" not in headers
    nonce = get_form(gateway)
    code, _, _ = sign_in(gateway, nonce, username="invalid-user")
    assert code == 401


def test_rate_limiter_denies_multiple_attempts(gateway):
    for _ in range(5):
        code, _, _ = sign_in(gateway, get_form(gateway), password="deliberately-incorrect")
        assert code == 401
    code, _, _ = sign_in(gateway, get_form(gateway), password="deliberately-incorrect")
    assert code == 429


def test_session_ip_binding_and_expiration():
    token = lan.issue_session("10.20.30.41")
    cookie = f"{lan.COOKIE_NAME}={token}"
    assert lan.session_valid("10.20.30.41", cookie)
    assert not lan.session_valid("10.20.30.42", cookie)
    assert not lan.session_valid("10.20.30.41", cookie)
    token = lan.issue_session("10.20.30.41")
    cookie = f"{lan.COOKIE_NAME}={token}"
    with lan.STATE_LOCK:
        key = lan.digest_value(token)
        ip, issued, last, absolute = lan.SESSIONS[key]
        lan.SESSIONS[key] = (ip, issued, last-lan.SESSION_IDLE-1, absolute)
    assert not lan.session_valid("10.20.30.41", cookie)


def test_sse_fanout_cookie_is_supported(gateway, monkeypatch):
    code, headers, _ = sign_in(gateway, get_form(gateway))
    assert code == 303
    cookie = headers["Set-Cookie"].split(";", 1)[0]
    conn = socket.create_connection(("127.0.0.1", gateway.server_port), timeout=4)
    try:
        conn.sendall(("GET /api/stream/ticks HTTP/1.1\r\n"
                      "Host: localhost\r\nCookie: "+cookie+
                      "\r\nConnection: close\r\n\r\n").encode())
        conn.settimeout(3)
        received = b""
        while b"event: tick\ndata:" not in received:
            part = conn.recv(4096)
            assert part
            received += part
        assert b"text/event-stream" in received
    finally:
        conn.close()



def test_plaintext_env_credentials_require_exact_match():
    assert lan.credential_matches("operator", "synthetic-only", "operator", "synthetic-only")
    assert not lan.credential_matches("operator", "synthetic-other", "operator", "synthetic-only")
    assert not lan.credential_matches("other", "synthetic-only", "operator", "synthetic-only")
    assert not lan.credential_matches("", "", "operator", "synthetic-only")


def test_rejected_post_must_not_reparse_credentials_as_http_method(gateway):
    # Regression: old HTTP/1.1 keep-alive left a POST body unread on 403,
    # and Python's BaseHTTPRequestHandler reflected it into a 501 page.
    synthetic_form = b"challenge=synthetic&username=operator&password=synthetic-hidden-only"
    message = (
        b"POST /lan/login HTTP/1.1\r\nHost: 127.0.0.1\r\n"
        b"Origin: https://untrusted.invalid\r\n"
        b"Content-Type: application/x-www-form-urlencoded\r\n"
        b"Content-Length: "+str(len(synthetic_form)).encode()+b"\r\n\r\n"
        +synthetic_form)
    sock = socket.create_connection(("127.0.0.1", gateway.server_port), timeout=4)
    try:
        sock.sendall(message)
        sock.settimeout(3)
        received = b""
        while True:
            part = sock.recv(4096)
            if not part:
                break
            received += part
        assert received.count(b"HTTP/1.1") == 1
        assert b"403 Forbidden" in received
        assert b"Connection: close" in received
        assert b"synthetic-hidden-only" not in received
        assert b"501" not in received
    finally:
        sock.close()


def test_invalid_request_line_must_not_reflect_secret_into_error(gateway):
    synthetic_line = b"password=synthetic-hidden-only / HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n"
    sock = socket.create_connection(("127.0.0.1", gateway.server_port), timeout=4)
    try:
        sock.sendall(synthetic_line)
        sock.settimeout(3)
        response = b""
        while True:
            part = sock.recv(4096)
            if not part:
                break
            response += part
        assert b"HTTP_REQUEST_REJECTED" in response
        assert b"synthetic-hidden-only" not in response
    finally:
        sock.close()


def test_user_service_uses_unprivileged_env_credentials():
    unit = (Path(__file__).resolve().parents[1] /
            "deploy" / "forex-ai-lan-gateway.service").read_text()
    assert "CapabilityBoundingSet=" not in unit
    assert "NoNewPrivileges=yes" in unit
    assert "ProtectSystem=strict" in unit
    assert "ProtectHome=read-only" in unit
