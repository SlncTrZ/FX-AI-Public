from __future__ import annotations

import json
import os
import socket
import sqlite3
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from forex_ai.dashboard import control, server
from forex_ai.journal.db import initialize
from forex_ai.journal.integration_repository import TradingControlState, load_trading_control, save_trading_control

UTC = timezone.utc


def database(tmp_path, monkeypatch, state=None):
    db = tmp_path / "dashboard.db"
    initialize(db)
    monkeypatch.setattr(control, "load_runtime_config", lambda: SimpleNamespace(db_path=db, symbols=("XAUUSD",)))
    if state is not None:
        save_trading_control(db, state)
    # ARM fixtures explicitly supply an observed revision and isolate ACK checks;
    # real lock/ACK behavior has broker-inert audit regression coverage.
    from forex_ai.dashboard import owner_controls, strategy_controls
    from contextlib import nullcontext
    monkeypatch.setattr(strategy_controls, 'strategy_mode_lock', lambda *a, **k: nullcontext())
    monkeypatch.setattr(owner_controls, 'evaluate_arm_worker_ack_fence', lambda **k: None)
    return db


def audit(db):
    with sqlite3.connect(db) as con:
        return con.execute("SELECT event_type,payload_json FROM audit_events WHERE source='dashboard'").fetchall()


def test_emergency_stop_is_atomic_and_does_not_touch_broker(tmp_path, monkeypatch):
    db = database(tmp_path, monkeypatch, TradingControlState(True, datetime.now(UTC)+timedelta(hours=1), False, False, "test"))
    result = control.change_control("kill", {"confirmation":"EMERGENCY STOP"})
    assert result["kill_switch"] is True
    s = load_trading_control(db)
    assert not s.armed and s.kill_switch
    events = audit(db)
    assert len(events) == 1
    assert json.loads(events[0][1])["action"] == "KILL"
    with pytest.raises(control.ControlDenied, match="KILL_ALREADY_ACTIVE"):
        control.change_control("kill", {"confirmation":"EMERGENCY STOP"})
    assert len(audit(db)) == 1


def test_disarm_preserves_existing_kill_switch(tmp_path, monkeypatch):
    db = database(tmp_path, monkeypatch, TradingControlState(True, datetime.now(UTC)+timedelta(hours=1), True, False, "test"))
    result = control.change_control("disarm", {"confirmation":"DISARM"})
    assert result["kill_switch"] is True
    assert load_trading_control(db).kill_switch


def test_arm_preflight_denial_never_writes(tmp_path, monkeypatch):
    db = database(tmp_path, monkeypatch)
    monkeypatch.setattr(control, "arm_preflight", lambda: control.ArmCheck("REAL",False,("RISK_PROFILE_BLOCKED",)))
    with pytest.raises(control.ControlDenied, match="RISK_PROFILE_BLOCKED"):
        control.change_control("arm", {"confirmation":"ARM","revision":"fixture","minutes":60})
    assert load_trading_control(db).kill_switch
    assert audit(db) == []


def test_manual_kill_cannot_be_cleared_by_arm(tmp_path, monkeypatch):
    db = database(tmp_path, monkeypatch, TradingControlState(False,None,True,False,"MANUAL_KILL_SWITCH"))
    monkeypatch.setattr(control, "arm_preflight", lambda: control.ArmCheck("REAL",True,()))
    with pytest.raises(control.ControlDenied, match="MANUAL_SAFETY_LOCK_ACTIVE"):
        control.change_control("arm", {"confirmation":"ARM","revision":"fixture","minutes":60})
    assert load_trading_control(db).kill_switch
    assert not audit(db)


def test_manual_arm_persists_indefinitely_on_demo_and_real(tmp_path, monkeypatch):
    for mode in ("DEMO", "REAL"):
        directory = tmp_path / mode.lower()
        directory.mkdir()
        db = database(directory, monkeypatch, TradingControlState(
            False, None, True, False, "AUTO_PREFLIGHT_BLOCKED:ACCOUNT_NOT_REAL"))
        monkeypatch.setattr(control, "arm_preflight",
                            lambda mode=mode: control.ArmCheck(mode, True, ()))
        with pytest.raises(control.ControlDenied, match="CONFIRM_ARM"):
            control.change_control("arm", {"confirmation": "ARM OTHER", "revision":"fixture"})
        assert not audit(db)
        result = control.change_control("arm", {"confirmation": "ARM", "revision":"fixture"})
        assert result["armed"] and result["expires_at"] is None
        state = load_trading_control(db)
        assert state.arm_expires_at_utc is None and state.armed
        assert state.allows_new_entries(now_utc=datetime.now(UTC) + timedelta(days=3650))
        assert len(audit(db)) == 1
        with pytest.raises(control.ControlDenied, match="ALREADY_ARMED"):
            control.change_control("arm", {"confirmation": "ARM", "revision":"fixture"})
        result = control.change_control("disarm", {"confirmation": "DISARM"})
        assert not result["armed"]
        assert not load_trading_control(db).allows_new_entries(now_utc=datetime.now(UTC))


def test_legacy_expired_arm_stays_blocked_until_manual_rearm(tmp_path, monkeypatch):
    now = datetime.now(UTC)
    db = database(tmp_path, monkeypatch, TradingControlState(
        True, now - timedelta(minutes=10), False, False, "OPERATOR_ARM_DEMO"))
    assert not load_trading_control(db).allows_new_entries(now_utc=now)
    monkeypatch.setattr(control, "arm_preflight",
                        lambda: control.ArmCheck("DEMO", True, ()))
    result = control.change_control("arm", {"confirmation": "ARM", "revision":"fixture", "minutes": 15})
    assert result["expires_at"] is None
    assert load_trading_control(db).allows_new_entries(
        now_utc=now + timedelta(days=3650))


def test_account_mode_read_direct_from_mt5_and_failure_denies(monkeypatch):
    class Fake:
        def __init__(self,cfg): pass
        def connect(self): return True
        def account_info(self): return {"trade_mode":2,"trade_allowed":True,"trade_expert":True}
        def terminal_info(self): return {"connected":True,"trade_allowed":True,"tradeapi_disabled":False}
        def close(self): pass
    monkeypatch.setattr(control,"MT5Client",Fake)
    monkeypatch.setattr(control,"load_runtime_config",lambda:SimpleNamespace(mode="DEMO"))
    monkeypatch.setattr(control,"assert_account_matches",lambda *a,**kw:None)
    _,mode=control._fresh_account()
    assert mode == "REAL"
    monkeypatch.setattr(control,"assert_account_matches",lambda *a,**kw: (_ for _ in ()).throw(RuntimeError("mismatch")))
    with pytest.raises(control.ControlDenied,match="MT5_ACCOUNT_VERIFICATION_FAILED"):
        control._fresh_account()


@pytest.mark.parametrize("mode", ["REAL", "DEMO", "CONTEST", "UNKNOWN"])
def test_arm_preflight_uses_shared_policy(tmp_path, monkeypatch, mode):
    db = database(tmp_path, monkeypatch, TradingControlState(False, None, False, False, "test"))
    monkeypatch.setattr(control, "load_runtime_config",
                        lambda: SimpleNamespace(db_path=db, symbols=("XAUUSD", "BTCUSD")))
    monkeypatch.setattr(control,"_fresh_account",lambda: ({}, mode))
    monkeypatch.setattr(control,"assess_runtime_health",lambda *a,**kw:SimpleNamespace(healthy=True,reasons=()))
    monkeypatch.setattr(control,"load_execution_enabled",lambda:True)
    monkeypatch.setattr(control,"load_risk_profile",lambda:SimpleNamespace(enabled=True,kill_switch=False))
    monkeypatch.delenv("FOREX_AI_STRATEGY_APPROVAL_FILE",raising=False)
    report=control.arm_preflight()
    assert report.ready and report.account_type == mode and report.reasons == ()


def _http(path,method="GET",headers=None,body=b"",socket_path=None):
    s=socket.socket(socket.AF_UNIX)
    s.settimeout(3)
    s.connect(str(socket_path))
    h={"Host":"127.0.0.1:8765","Connection":"close",**(headers or {})}
    h["Content-Length"]=str(len(body))
    raw=(method+" "+path+" HTTP/1.1\r\n"+"".join(k+": "+v+"\r\n" for k,v in h.items())+"\r\n").encode()+body
    s.sendall(raw)
    chunks=[]
    while True:
        try: data=s.recv(32768)
        except socket.timeout: break
        if not data:break
        chunks.append(data)
    s.close()
    response=b"".join(chunks)
    code=int(response.split(b" ")[1])
    return code,response


@pytest.fixture
def site(tmp_path):
    if not hasattr(socket, "AF_UNIX"):
        pytest.skip("Unix domain sockets required")
    path=tmp_path/"dashboard.sock"
    s=server.ThreadingUnixServer(str(path),server.Handler)
    os.chmod(path,0o600)
    thread=threading.Thread(target=s.serve_forever,daemon=True)
    thread.start()
    yield path
    s.shutdown()
    s.server_close()
    thread.join(5)


def test_socket_permissions_and_static_interface(site):
    assert site.stat().st_mode & 0o777 == 0o600
    code,data=_http("/",socket_path=site)
    assert code==200 and b"FOREX" in data
    assert b"/assets/app.js" in data or b'<div id="root">' in data
    code,data=_http("/assets/app.css",socket_path=site)
    assert code==200 and b"metric-grid" in data
    code,data=_http("/api/status",headers={"Host":"evil.test"},socket_path=site)
    assert code==403
    assert b"UNTRUSTED_HOST" in data


@pytest.mark.parametrize("headers",[
    {"Origin":"http://evil.test","Content-Type":"application/json","X-Forex-AI-Action":"operator-v1"},
    {"Origin":"http://127.0.0.1:8765","Content-Type":"text/plain","X-Forex-AI-Action":"operator-v1"},
    {"Origin":"http://127.0.0.1:8765","Content-Type":"application/json"},
    {"Content-Type":"application/json","X-Forex-AI-Action":"operator-v1"},
])
def test_control_endpoint_rejects_csrf_without_mutation(site,headers,monkeypatch):
    monkeypatch.setattr(server,"change_control",lambda *a,**kw:pytest.fail("mutating control handler invoked"))
    code,_=_http("/api/control/arm","POST",headers,b'{"confirmation":"ARM"}',site)
    assert code==403


def test_invalid_json_never_invokes_control(site,monkeypatch):
    monkeypatch.setattr(server,"change_control",lambda *a,**kw:pytest.fail("mutating control handler invoked"))
    code,body=_http("/api/control/arm","POST",{
        "Origin":"http://127.0.0.1:8765","Content-Type":"application/json","X-Forex-AI-Action":"operator-v1"
    },b'{"broken":',site)
    assert code==400
    payload=json.loads(body.split(b"\r\n\r\n",1)[1])
    assert payload["error"]=="INVALID_JSON"
    assert payload["message"] and payload["message"]!=payload["error"]


def test_log_scrubber_hides_account_secrets():
    assert server._safe_payload(json.dumps({"password":"never-output","login":"secret","reason":"BLOCKED","token":"hidden"})) == '{"reason": "BLOCKED"}'


def test_running_release_does_not_follow_current_alias(site, tmp_path, monkeypatch):
    from scripts.release_bundle import DASHBOARD, Runtime

    before = tmp_path / "before"
    before.mkdir()
    (before / "release_manifest.json").write_text(json.dumps({"release_tag": "v0.1.3"}))
    after = tmp_path / "after"
    after.mkdir()
    (after / "release_manifest.json").write_text(json.dumps({"release_tag": "v0.1.4"}))
    current = tmp_path / "current"
    current.symlink_to(after)
    monkeypatch.setattr(server, "RELEASE_ROOT", before)
    monkeypatch.setattr(server, "RUNNING_BUNDLE", {
        "release_tag": "v0.1.3", "release_id": "old", "bundle_fingerprint": "old-fp",
    })
    assert server._release_info()["version"] == "v0.1.3"
    runtime = Runtime(tmp_path, tmp_path / "core", tmp_path / "venv", tmp_path / "db")
    monkeypatch.setattr(runtime, "ctl", lambda *_: str(os.getpid()))
    monkeypatch.setattr(runtime, "process_environment", lambda *_: {"FOREX_AI_DASHBOARD_SOCKET": str(site)})
    with pytest.raises(RuntimeError, match="RELEASE_PROCESS_MISMATCH"):
        runtime.probe(DASHBOARD, {"release_id": "new", "bundle_fingerprint": "new-fp"})

    import hashlib

    ui = before / "dashboard/ui/dist"
    (ui / "assets").mkdir(parents=True)
    index = b'<script type="module" src="/assets/index.js"></script>'
    (ui / "index.html").write_bytes(index)
    (ui / "assets/index.js").write_text("console.log('fixture');")
    runtime.links["core"].parent.mkdir()
    runtime.links["core"].symlink_to(before)
    monkeypatch.setattr(server, "BUILT_UI", ui)
    monkeypatch.setattr(server, "load_runtime_config", lambda: SimpleNamespace(db_path=runtime.db))
    runtime.probe(DASHBOARD, {
        "release_id": "old", "bundle_fingerprint": "old-fp",
        "frontend_index_sha256": hashlib.sha256(index).hexdigest(),
    })


def test_stale_tab_and_cutover_block_entry_but_allow_emergency_stop(site, tmp_path, monkeypatch):
    from forex_ai import release_identity

    marker = tmp_path / "release-maintenance"
    monkeypatch.setattr(release_identity, "cutover_marker", lambda: marker)
    monkeypatch.setattr(server, "RUNNING_BUNDLE", {"release_id": "current"})
    calls = []
    monkeypatch.setattr(server, "change_control", lambda action, _: calls.append(action))
    headers = {"Origin": "http://127.0.0.1:8765", "Content-Type": "application/json",
               "X-Forex-AI-Action": "operator-v1", "X-Forex-AI-Release": "previous"}
    for route in ("/api/control/arm", "/api/strategy-mode"):
        status, body = _http(route, "POST", headers, b"{}", site)
        assert status == 409 and b"RELEASE_MISMATCH_RELOAD_REQUIRED" in body
    assert not calls
    marker.touch()
    headers["X-Forex-AI-Release"] = "current"
    assert _http("/api/control/arm", "POST", headers, b"{}", site)[0] == 503
    headers["X-Forex-AI-Release"] = "previous"
    assert _http("/api/control/kill", "POST", headers, b"{}", site)[0] == 200
    assert _http("/api/control/disarm", "POST", headers, b"{}", site)[0] == 200
    assert calls == ["kill", "disarm"]


def test_reset_session_requires_confirmation(site, tmp_path, monkeypatch):
    from forex_ai.dashboard import control
    called = []
    expected = {"login": 123, "server": "test-server", "currency": "USD"}
    request_id = "00000000-0000-4000-8000-000000000001"
    monkeypatch.setattr(control, "_reset_session_and_baseline", lambda request, account: called.append((request, account)) or {"action": "reset_session", "base_v0": 2102.24, "account_identity": account})
    headers = {"Origin": "http://127.0.0.1:8765", "Content-Type": "application/json",
               "X-Forex-AI-Action": "operator-v1"}
    # Fails without confirmation
    status, body = _http("/api/control/reset_session", "POST", headers, b'{"confirmation":"WRONG"}', site)
    assert status == 400
    assert not called
    # Confirmation alone cannot authorize a reset without the displayed identity.
    status, body = _http("/api/control/reset_session", "POST", headers, b'{"confirmation":"RESET SESSION"}', site)
    assert status == 400
    assert not called
    payload = {"confirmation": "RESET SESSION", "request_id": request_id, "expected_account": expected}
    status, body = _http("/api/control/reset_session", "POST", headers, json.dumps(payload).encode(), site)
    assert status == 200
    assert called == [(request_id, expected)]
    assert json.loads(body.split(b"\r\n\r\n", 1)[1])["result"]["account_identity"] == expected


def test_read_equity_history_endpoint(site, tmp_path, monkeypatch):
    db = tmp_path / "dashboard_equity.db"
    initialize(db)
    monkeypatch.setattr(server, "load_runtime_config", lambda: SimpleNamespace(db_path=db, symbols=("XAUUSD",)))
    headers = {"Host": "127.0.0.1:8765"}
    status, body = _http("/api/equity-history", "GET", headers, b"", site)
    assert status == 200
    data = json.loads(body.split(b"\r\n\r\n", 1)[1])
    assert data["source"] == "forex_ai_equity_history"
    assert "points" in data
    assert "trades" in data
    assert isinstance(data["points"], list)
    assert isinstance(data["trades"], list)




def test_equity_history_http_returns_four_hour_samples(site, tmp_path, monkeypatch):
    from datetime import timedelta
    from forex_ai.journal.equity_samples import record_equity_4h_sample
    from forex_ai.risk.account_guard import bind_account
    from forex_ai.risk import account_guard
    identity = {"login": 777, "server": "fixture", "currency": "USC"}
    db = tmp_path / "dashboard_4h.db"
    initialize(db)
    bind_account(identity, path=account_guard.DEFAULT_FINGERPRINT_PATH)
    sample_day = (datetime.now(UTC) - timedelta(days=2)).date()
    for hour, eq, bal in ((0, 1000, 1000), (4, 1015, 1000), (12, 1030, 1018)):
        record_equity_4h_sample(
            db, {**identity, "balance": bal, "equity": eq},
            observed_at_utc=datetime(sample_day.year, sample_day.month, sample_day.day, hour, 2, tzinfo=UTC),
        )
    monkeypatch.setattr(server, "load_runtime_config", lambda: SimpleNamespace(db_path=db))
    monkeypatch.setattr(server.LIVE_ACCOUNT, "snapshot", lambda: {
        "state": "LIVE", "bound": True, "identity": identity,
    })
    status, response = _http("/api/equity-history", "GET", {"Host": "127.0.0.1:8765"}, b"", site)
    assert status == 200
    data = json.loads(response.split(b"\r\n\r\n", 1)[1])
    assert data["sampling"]["interval_seconds"] == 14400
    assert len(data["sampled_points"]) == 3
    assert data["sampled_points"][1]["balance"] == 1000
    assert data["sampled_points"][1]["equity"] == 1015
    assert f"{sample_day.isoformat()}T08:00:00Z" in data["missing_buckets"]
    assert data["trades"] == []
