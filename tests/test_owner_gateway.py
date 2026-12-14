"""Owner tunnel transport tests. All controls target a fake Unix backend."""
from __future__ import annotations
import http.client
import json
from pathlib import Path
import re
import socketserver
import threading
from urllib.parse import urlencode

import pytest
import sys
from scripts import owner_gateway as owner
from scripts import lan_gateway as auth

if sys.platform == "win32":
    pytestmark = pytest.mark.skip(reason="Owner gateway tests require POSIX UnixStreamServer socket support")


class Backend(socketserver.StreamRequestHandler):
    calls = []
    def handle(self):
        method, path, _ = self.rfile.readline().decode().strip().split()
        headers = {}
        while True:
            line = self.rfile.readline().decode().strip()
            if not line:
                break
            key, value = line.split(":", 1)
            headers[key.lower()] = value.strip()
        body = self.rfile.read(int(headers.get("content-length", "0")))
        self.server.calls.append((method, path, headers, body))
        if path == "/api/stream/ticks":
            data = b'event: tick\ndata: {"symbol":"BTCUSDm"}\n\n'
            self.wfile.write(b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nConnection: close\r\n\r\n"+data)
        else:
            data = json.dumps({"ok": True, "result": {"fixture": True}}).encode()
            self.wfile.write(b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: "+
                             str(len(data)).encode()+b"\r\nConnection: close\r\n\r\n"+data)


@pytest.fixture
def gateway(tmp_path):
    with auth.STATE_LOCK:
        auth.SESSIONS.clear(); auth.LOGIN_FORMS.clear(); auth.ATTEMPTS.clear()
    with owner.OWNER_LOCK:
        owner.OWNER_SESSIONS.clear()
    backend = socketserver.UnixStreamServer(str(tmp_path/"backend.sock"), Backend)
    backend.calls = []
    bt = threading.Thread(target=backend.serve_forever, daemon=True); bt.start()
    srv = owner.Gateway(("127.0.0.1", 0), origin="https://fx.selence.online",
                        user="fixture-owner", password="synthetic-password-only",
                        backend=str(tmp_path/"backend.sock"),
                        viewer_user="viewer", viewer_password="fixture-" + tmp_path.name)
    st = threading.Thread(target=srv.serve_forever, daemon=True); st.start()
    yield srv, backend
    srv.shutdown();srv.server_close();backend.shutdown();backend.server_close()


def call(srv, method, path, *, cookie=None, body=None, headers=None):
    h = {"Host": "fx.selence.online"}
    if cookie: h["Cookie"] = cookie
    if method == "POST": h["Origin"] = "https://fx.selence.online"
    h.update(headers or {})
    conn = http.client.HTTPConnection("127.0.0.1", srv.server_port, timeout=4)
    try:
        conn.request(method, path, body=body, headers=h)
        r = conn.getresponse()
        return r.status, dict(r.getheaders()), r.read()
    finally:
        conn.close()


def login(srv):
    code, response_headers, body = call(srv, "GET", "/")
    assert response_headers["Referrer-Policy"] == "same-origin"
    assert code == 200 and b"OWNER ACCESS" in body and b"READ-ONLY" not in body
    assert b'<meta name="referrer" content="same-origin">' in body
    assert b'<meta name="referrer" content="no-referrer">' not in body
    nonce = re.search(rb'name="challenge" value="([^"]+)"', body).group(1).decode()
    data = urlencode({"challenge": nonce, "username": "fixture-owner",
                      "password": "synthetic-password-only"})
    code, headers, _ = call(srv, "POST", "/lan/login", body=data,
                            headers={"Content-Type": "application/x-www-form-urlencoded"})
    assert code == 303
    assert headers["Referrer-Policy"] == "same-origin"
    assert "Secure; HttpOnly; SameSite=Strict" in headers["Set-Cookie"]
    return headers["Set-Cookie"].split(";")[0]


def test_unauthenticated_reads_and_controls_never_reach_backend(gateway):
    srv, backend = gateway
    assert call(srv, "GET", "/api/status")[0] == 401
    assert call(srv, "GET", "/api/preflight")[0] == 401
    assert call(srv, "POST", "/api/control/arm")[0] == 401
    assert backend.calls == []


def test_login_returns_authenticated_origin_bound_owner(gateway):
    srv, backend = gateway
    cookie = login(srv)
    code, _, body = call(srv, "GET", "/api/lan-capabilities", cookie=cookie)
    assert code == 200
    assert json.loads(body) == {"scope":"owner", "control_actions":True, "authenticated":True,
                                "transport":"HTTPS_OWNER_TUNNEL", "origin":"https://fx.selence.online"}
    assert backend.calls == []


def test_authorized_control_preserves_backend_confirmation_and_ack(gateway):
    srv, backend = gateway
    cookie = login(srv)
    body = json.dumps({"confirmation":"DISARM"})
    code, _, response = call(srv, "POST", "/api/control/disarm", cookie=cookie, body=body,
        headers={"Content-Type":"application/json","X-Forex-AI-Action":"operator-v1"})
    assert code == 200 and json.loads(response)["result"]["fixture"]
    method, path, headers, forwarded = backend.calls[0]
    assert method == "POST" and path == "/api/control/disarm" and forwarded.decode() == body
    assert headers["host"] == "localhost:8765"
    assert headers["origin"] == "http://localhost:8765"
    assert "cookie" not in headers and "cf-connecting-ip" not in headers


@pytest.mark.parametrize("headers", [
    {"Origin":"https://attacker.invalid"},
    {"Sec-Fetch-Site":"cross-site"},
    {"X-Forex-AI-Action":"forged"},
    {"Content-Type":"text/plain"},
])
def test_invalid_control_origin_or_headers_have_zero_side_effects(gateway, headers):
    srv, backend = gateway
    cookie = login(srv)
    good = {"Content-Type":"application/json","X-Forex-AI-Action":"operator-v1", **headers}
    assert call(srv, "POST", "/api/control/arm", cookie=cookie,
                body='{"confirmation":"fixture"}', headers=good)[0] == 403
    assert backend.calls == []


def test_logout_revokes_owner_session(gateway):
    srv, backend = gateway
    cookie = login(srv)
    assert call(srv, "POST", "/lan/logout", cookie=cookie)[0] == 303
    assert call(srv, "GET", "/api/status", cookie=cookie)[0] == 401
    assert backend.calls == []


def test_wrong_host_routes_and_methods_are_rejected(gateway):
    srv, backend = gateway
    cookie = login(srv)
    assert call(srv,"GET","/",headers={"Host":"attacker.invalid"})[0] == 403
    for path in ["/api/debug", "/api/control/arm", "/assets/../secret", "http://attacker.invalid/api/status"]:
        assert call(srv,"GET",path,cookie=cookie)[0] in (403,404)
    assert call(srv,"DELETE","/api/control/kill",cookie=cookie)[0] == 405
    assert call(srv,"POST","/api/control/reset",cookie=cookie)[0] == 405
    assert backend.calls == []


def test_invalid_control_json_is_not_forwarded(gateway):
    srv, backend = gateway
    cookie = login(srv)
    for body in ["[]", "{invalid", "x"*2049]:
        code, _, _ = call(srv,"POST","/api/control/kill",cookie=cookie,body=body,
            headers={"Content-Type":"application/json","X-Forex-AI-Action":"operator-v1"})
        assert code == 400
    assert backend.calls == []


def test_read_and_sse_are_authenticated_and_forwarded(gateway):
    srv, backend = gateway
    cookie = login(srv)
    assert call(srv, "GET", "/api/preflight", cookie=cookie)[0] == 200
    code, headers, body = call(srv, "GET", "/api/stream/ticks", cookie=cookie,
                             headers={"Last-Event-ID": "123"})
    assert code == 200 and b"event: tick" in body
    headers = {k.lower(): v for k, v in headers.items()}
    assert headers['cache-control'] == 'no-cache, no-transform'
    assert headers['x-accel-buffering'] == 'no'
    assert headers['cross-origin-resource-policy'] == 'same-origin'
    assert backend.calls[-1][2]['last-event-id'] == '123'
    assert all(method == "GET" for method, *_ in backend.calls)


def test_only_loopback_and_exact_https_origins_can_start():
    for origin in ["http://fx.selence.online", "https://fx.selence.online/path",
                   "https://fx.selence.online:443", "https://user@fx.selence.online"]:
        with pytest.raises(ValueError):
            owner.Gateway(("127.0.0.1",0),origin=origin,user="x",password="x",backend="/unused")
    with pytest.raises(ValueError):
        owner.Gateway(("0.0.0.0",0),origin="https://fx.selence.online",user="x",password="x",backend="/unused")


def test_owner_capability_carries_annotated_product_tag_without_relabeling_backend(gateway):
    srv, backend = gateway
    srv.release_tag = "v0.0.23"
    cookie = login(srv)
    code, _, body = call(srv, "GET", "/api/lan-capabilities", cookie=cookie)
    assert code == 200 and json.loads(body)["release_tag"] == "v0.0.23"
    assert backend.calls == []


def test_real_startup_honors_configured_owner_credentials_and_tagged_manifest(tmp_path, monkeypatch):
    import socket
    import secrets
    fixture_password = secrets.token_urlsafe(24)
    root = tmp_path / "release"
    (root / "scripts").mkdir(parents=True)
    ui = root / "dashboard/ui/dist"
    ui.mkdir(parents=True)
    (ui / "index.html").write_text("<main>fixture</main>")
    manifest = root / "owner_manifest.json"
    manifest.write_text(json.dumps({"release_tag":"v0.0.24"}))
    path = tmp_path / "backend.sock"
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.bind(str(path))
    captured = {}
    class StubGateway:
        def __init__(self, address, **settings):
            captured.update(settings)
        def serve_forever(self, **_):
            captured["started"] = True
    monkeypatch.setattr(owner, "__file__", str(root / "scripts/owner_gateway.py"))
    monkeypatch.setattr(owner, "Gateway", StubGateway)
    monkeypatch.setenv("FOREX_AI_OWNER_ORIGIN", "https://fx.selence.online")
    monkeypatch.setenv("FOREX_AI_OWNER_USERNAME", "fixture-owner")
    monkeypatch.setenv("FOREX_AI_OWNER_PASSWORD", fixture_password)
    monkeypatch.setenv("FOREX_AI_DASHBOARD_SOCKET", str(path))
    monkeypatch.setenv("FOREX_AI_OWNER_UI_ROOT", str(ui))
    monkeypatch.delenv("FOREX_AI_LAN_PASSWORD", raising=False)
    try:
        owner.main()
        assert captured["started"] and captured["password"] == fixture_password
        assert captured["release_tag"] == "v0.0.24"
        for rejected in ("", "short"):
            monkeypatch.setenv("FOREX_AI_OWNER_PASSWORD", rejected)
            with pytest.raises(SystemExit, match="OWNER_CREDENTIALS_REQUIRED"):
                owner.main()
        monkeypatch.setenv("FOREX_AI_OWNER_PASSWORD", fixture_password)
        manifest.write_text(json.dumps({"release_tag":"untagged"}))
        with pytest.raises(SystemExit, match="OWNER_TAGGED_MANIFEST_REQUIRED"):
            owner.main()
    finally:
        sock.close()


def test_owner_regime_projection_is_authenticated_read_only_and_independent(gateway, tmp_path):
    import sqlite3
    srv, backend = gateway
    db = tmp_path / "monitor.db"
    with sqlite3.connect(db) as con:
        con.execute("CREATE TABLE audit_events(id INTEGER PRIMARY KEY,event_type TEXT,timestamp_utc TEXT,symbol TEXT,payload_json TEXT)")
        con.execute("INSERT INTO audit_events VALUES(1,?,?,?,?)",
                    ("MARKET_INTELLIGENCE_OBSERVATION","2026-11-03T03:00:00+00:00",
                     "BTCUSDm",json.dumps({"regime":"UNCERTAIN","market_state":"ACTIVE",
                                           "d3_state":"REVIEWED","model_regime":"SIDEWAY"})))
    srv.market_db = db
    assert call(srv,"GET","/api/regimes")[0] == 401
    cookie = login(srv)
    code, _, body = call(srv,"GET","/api/regimes",cookie=cookie)
    assert code == 200
    record = json.loads(body)["regimes"][0]
    assert record["model_regime"] == "SIDEWAY"
    assert record["confirmed_for_trading"] is False
    assert backend.calls == []
    srv.market_db = tmp_path / "missing.db"
    assert call(srv,"GET","/api/regimes",cookie=cookie)[0] == 503
    assert not srv.market_db.exists()


def test_research_events_require_auth_and_bounded_integer_cursor(gateway, tmp_path):
    import sqlite3
    srv,backend=gateway
    db=tmp_path/"events.db"
    with sqlite3.connect(db) as con:
        con.execute("CREATE TABLE audit_events(id INTEGER PRIMARY KEY,event_type TEXT,timestamp_utc TEXT,symbol TEXT,payload_json TEXT)")
        con.execute("INSERT INTO audit_events VALUES(1,?,?,?,?)",("STRATEGY_CONDITION_REVIEW",
                    "2026-11-03T04:00:00+00:00","XAUUSDm",
                    json.dumps({"status":"REVIEWED","choice":"MIXED","passed":3,"side":"SELL","confidence":.15})))
    srv.market_db=db
    assert call(srv,"GET","/api/research-events?since=0")[0]==401
    cookie=login(srv)
    code,_,body=call(srv,"GET","/api/research-events?since=0",cookie=cookie)
    assert code==200 and json.loads(body)["events"][0]["label"]=="3/5 SELL"
    assert call(srv,"GET","/api/research-events?since=bad",cookie=cookie)[0]==400
    assert call(srv,"GET","/api/research-events?since="+"9"*20,cookie=cookie)[0]==400
    assert backend.calls==[]


@pytest.mark.parametrize("route",["/api/strategy-mode","/api/visual-receipts","/api/owner/close-all"])
def test_owner_new_write_routes_keep_auth_origin_and_action_guards(gateway,route):
    srv,backend=gateway
    headers={"Content-Type":"application/json","X-Forex-AI-Action":"operator-v1","X-Forex-AI-Release":"verified"}
    assert call(srv,"POST",route,body="{}",headers=headers)[0]==401
    cookie=login(srv)
    assert call(srv,"POST",route,cookie=cookie,body="{}",headers={**headers,"Origin":"https://untrusted.invalid"})[0]==403
    assert call(srv,"POST",route,cookie=cookie,body="{}",headers={"Content-Type":"application/json","X-Forex-AI-Action":"operator-v1"})[0]==428
    assert backend.calls==[]
    code,_,_=call(srv,"POST",route,cookie=cookie,body="{}",headers=headers)
    assert code==200 and backend.calls[-1][1]==route


def test_viewer_is_read_only_even_with_owner_action_headers(gateway, tmp_path):
    srv, backend = gateway
    status, _, body = call(srv, "GET", "/")
    assert status == 200
    nonce = re.search(rb'name="challenge" value="([^"]+)"', body).group(1).decode()
    data = urlencode({"challenge": nonce, "username": "viewer",
                      "password": "fixture-" + tmp_path.name})
    status, headers, _ = call(srv, "POST", "/lan/login", body=data,
                             headers={"Content-Type": "application/x-www-form-urlencoded"})
    assert status == 303
    cookie = headers["Set-Cookie"].split(";")[0]
    status, _, body = call(srv, "GET", "/api/lan-capabilities", cookie=cookie)
    assert status == 200
    assert json.loads(body)["scope"] == "viewer"
    assert json.loads(body)["control_actions"] is False
    assert call(srv, "GET", "/api/status", cookie=cookie)[0] == 200
    before = len(backend.calls)
    status, _, _ = call(srv, "POST", "/api/control/arm", cookie=cookie,
                         body='{"confirmation":"ARM"}',
                         headers={"Content-Type":"application/json",
                                  "X-Forex-AI-Action":"operator-v1"})
    assert status == 403
    assert len(backend.calls) == before
    assert call(srv, "POST", "/api/strategy-mode", cookie=cookie,
                body="{}", headers={"Content-Type":"application/json",
                "X-Forex-AI-Action":"operator-v1"})[0] == 403
    for path in ("/api/owner/setup", "/api/owner/mt5-preview", "/api/owner/execution-switch", "/api/owner/close-all"):
        assert call(srv, "GET", path, cookie=cookie)[0] == 403
    for path in ("/api/owner/settings", "/api/owner/mt5-bind", "/api/owner/execution-switch", "/api/owner/close-all"):
        assert call(srv, "POST", path, cookie=cookie, body="{}",
                    headers={"Content-Type":"application/json",
                             "X-Forex-AI-Action":"operator-v1"})[0] == 403
    assert len(backend.calls) == before


def test_viewer_does_not_become_owner_on_role_state_loss(gateway, tmp_path):
    srv, backend = gateway
    status, _, page = call(srv, "GET", "/")
    assert status == 200
    nonce = re.search(rb'name="challenge" value="([^"]+)"', page).group(1).decode()
    data = urlencode({"challenge": nonce, "username": "viewer",
                      "password": "fixture-" + tmp_path.name})
    status, headers, _ = call(srv, "POST", "/lan/login", body=data,
                             headers={"Content-Type":"application/x-www-form-urlencoded"})
    assert status == 303
    cookie = headers["Set-Cookie"].split(";")[0]
    # Role registry can be pruned/restarted; lost entries must fail closed.
    with owner.OWNER_LOCK:
        owner.OWNER_SESSIONS.clear()
    assert json.loads(call(srv, "GET", "/api/lan-capabilities", cookie=cookie)[2])["scope"] == "viewer"
    before = len(backend.calls)
    assert call(srv, "POST", "/api/control/kill", cookie=cookie,
                body='{"confirmation":"KILL"}',
                headers={"Content-Type":"application/json",
                         "X-Forex-AI-Action":"operator-v1"})[0] == 403
    assert len(backend.calls) == before


def test_owner_forwards_the_browser_release_without_substitution(gateway):
    srv, backend = gateway
    cookie = login(srv)
    code, _, _ = call(srv, "POST", "/api/control/arm", cookie=cookie, body=b'{"confirmation":"ARM"}',
                      headers={"Content-Type": "application/json", "X-Forex-AI-Action": "operator-v1",
                               "X-Forex-AI-Release": "stale-bundle"})
    assert code == 200
    assert backend.calls[-1][2]["x-forex-ai-release"] == "stale-bundle"


def test_owner_probe_is_not_exposed_through_public_host(gateway):
    srv, _ = gateway
    srv.running_bundle = {"release_id": "verified", "bundle_fingerprint": "bundle"}
    assert call(srv, "GET", "/_release_probe")[0] == 404
    code, _, body = call(srv, "GET", "/_release_probe", headers={"Host": f"127.0.0.1:{srv.server_port}"})
    assert code == 200 and json.loads(body)["release_id"] == "verified"


def test_owner_setup_routes_are_owner_only_and_csrf_guarded(gateway):
    srv, backend = gateway
    assert call(srv, "GET", "/api/owner/setup")[0] == 401
    cookie = login(srv)
    assert call(srv, "GET", "/api/owner/setup", cookie=cookie)[0] == 200
    assert backend.calls[-1][1] == "/api/owner/setup"
    assert call(srv, "GET", "/api/owner/mt5-preview", cookie=cookie)[0] == 200
    body = json.dumps({"section":"risk","expected_revision":"a"*64,"changes":{"max_active_orders":3}})
    required={"Content-Type":"application/json","X-Forex-AI-Action":"operator-v1","X-Forex-AI-Release":"verified"}
    assert call(srv, "POST", "/api/owner/settings", cookie=cookie,
                body=body, headers={**required,"Origin":"https://elsewhere.invalid"})[0] == 403
    assert call(srv, "POST", "/api/owner/settings", cookie=cookie,
                body=body, headers={"Content-Type":"application/json","X-Forex-AI-Action":"operator-v1"})[0] == 428
    assert call(srv, "POST", "/api/owner/settings", cookie=cookie,
                body=body, headers=required)[0] == 200
    assert backend.calls[-1][1] == "/api/owner/settings"
    assert call(srv, "POST", "/api/owner/mt5-bind", cookie=cookie,
                body='{"confirmation":"invalid"}', headers=required)[0] == 200
    assert backend.calls[-1][1] == "/api/owner/mt5-bind"
    assert call(srv, "GET", "/api/owner/execution-switch", cookie=cookie)[0] == 200
    assert backend.calls[-1][1] == "/api/owner/execution-switch"
    assert call(srv, "POST", "/api/owner/execution-switch", cookie=cookie,
                body='{"enabled":true,"confirmation":"ENABLE-EXECUTION"}',
                headers=required)[0] == 200
    assert backend.calls[-1][1] == "/api/owner/execution-switch"


def test_install_cli_authenticates_and_preserves_package_preview_headers(gateway, monkeypatch):
    from scripts.install_shadow_package import OwnerGateway, PackageInstallError

    srv, backend = gateway
    # Only replace TLS transport at the test boundary. The real OwnerGateway
    # checks Host, Origin, challenge, session, role and action headers.
    monkeypatch.setattr(http.client, 'HTTPSConnection',
                        lambda host, port, timeout: http.client.HTTPConnection('127.0.0.1', srv.server_port, timeout=timeout))
    client = OwnerGateway('https://fx.selence.online')
    client.login('fixture-owner', 'synthetic-password-only')
    payload = {'operation': 'package_lifecycle', 'action': 'add', 'preview': True}
    assert client.request('POST', '/api/owner/instance-config', payload, release_id='verified')['ok']
    method, route, headers, raw = backend.calls[-1]
    assert method == 'POST' and route == '/api/owner/instance-config'
    assert headers['x-forex-ai-release'] == 'verified' and headers['x-forex-ai-action'] == 'operator-v1'
    assert 'cookie' not in headers and json.loads(raw) == payload
    viewer = OwnerGateway('https://fx.selence.online')
    with pytest.raises(PackageInstallError, match='OWNER_SCOPE_REQUIRED'):
        viewer.login('viewer', srv.viewer_password)
