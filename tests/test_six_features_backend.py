"""Tests for the 6 feature specs: UNKILL, Service Health controls, Switch Account, Telegram Bot API."""
from __future__ import annotations

import json
import sqlite3
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from forex_ai.dashboard import control as ctrl
from forex_ai.dashboard.service_control import execute_service_action, list_managed_services
from forex_ai.dashboard.setup_v2 import SetupDenied, send_owner_test_telegram, switch_mt5_account_from_owner
from forex_ai.journal.db import initialize, log_audit_event
from forex_ai.journal.integration_repository import load_trading_control
from forex_ai.mt5.account_symbols import resolve_account_symbol
from forex_ai.notifications.bot_api import BotApiNotifier, read_bot_status, send_bot_message
from forex_ai.notifications.worker import NotificationWorker
from forex_ai.release_identity import VERSIONED_ACTIONS, release_blocker
from forex_ai.risk.account_guard import account_fingerprint, bind_account, load_bound_fingerprint


def test_owner_control_kill_and_unkill_preserves_journal_and_stays_disarmed(tmp_path: Path, monkeypatch):
    db = tmp_path / "forex.db"
    initialize(db)
    monkeypatch.setattr(ctrl, "load_runtime_config", lambda: SimpleNamespace(db_path=db))

    # Put a row in audit_events to prove UNKILL never resets journal
    from contextlib import closing
    with closing(sqlite3.connect(db)) as con:
        con.execute(
            "INSERT OR REPLACE INTO trading_control_state(singleton, armed, arm_expires_at_utc, kill_switch, maintenance_mode, updated_at_utc, reason) "
            "VALUES(1, 0, NULL, 0, 0, '2026-12-04T00:00:00+00:00', 'INIT')"
        )
        con.commit()

    # UNKILL when KILL is already off must be denied
    with pytest.raises(ctrl.ControlDenied) as exc_off:
        ctrl.change_control("unkill", {"confirmation": "CLEAR KILL"})
    assert exc_off.value.reason == "KILL_NOT_ACTIVE"

    # KILL -> KILL=1, DISARMED
    res_kill = ctrl.change_control("kill", {"confirmation": "EMERGENCY STOP"})
    assert res_kill["kill_switch"] is True and res_kill["armed"] is False

    # Wrong confirmation rejected
    with pytest.raises(ctrl.ControlDenied) as exc_bad:
        ctrl.change_control("unkill", {"confirmation": "RESET"})
    assert exc_bad.value.reason == "CONFIRM_UNKILL"

    # UNKILL -> KILL=0, STILL DISARMED, journal preserved
    res_unkill = ctrl.change_control("unkill", {"confirmation": "CLEAR KILL"})
    assert res_unkill["kill_switch"] is False and res_unkill["armed"] is False
    st = load_trading_control(db)
    assert st.kill_switch is False and st.armed is False and st.reason == "OPERATOR_UNKILL"

    with sqlite3.connect(db) as con:
        actions = [json.loads(r[0])["action"] for r in con.execute("SELECT payload_json FROM audit_events WHERE event_type='OPERATOR_TRADING_CONTROL' ORDER BY id").fetchall()]
    assert actions == ["KILL", "UNKILL"]


@pytest.mark.parametrize("name", ["forex-ai-candidate-scan", "forex-ai-execute-pending"])
def test_worker_pause_resume_controls_schedule(name):
    service, timer = f"{name}.service", f"{name}.timer"
    states = {service: "inactive", timer: "active"}
    changes = []

    def runner(args, timeout):
        verb, unit = args[2:4]
        if verb == "show":
            return SimpleNamespace(returncode=0, stdout=f"ActiveState={states[unit]}\n")
        changes.append(args)
        states[unit] = {"start": "active", "stop": "inactive"}[verb]
        return SimpleNamespace(returncode=0, stdout="")

    for action, expected in [("pause_timer", "inactive"), ("resume_timer", "active")]:
        result = execute_service_action({"unit": service, "action": action}, runner=runner)
        assert result["outcome"] == "SUCCESS"
        assert result["after"]["timer_active"] == expected
    assert changes == [["systemctl", "--user", verb, timer] for verb in ("stop", "start")]


def test_service_health_controls_allowlist_timer_waiting_and_timeout(tmp_path: Path):
    db = tmp_path / "forex.db"
    initialize(db)
    calls: list[list[str]] = []
    state = {"observe": "active", "mi_timer": "active"}

    def fake_runner(args: list[str], timeout: float):
        calls.append(args)
        verb = args[2]
        unit = args[3]
        if verb == "stop" and unit == "forex-ai-market-intelligence.timer":
            state["mi_timer"] = "inactive"
            return SimpleNamespace(returncode=0, stdout="")
        if verb == "start" and unit == "forex-ai-market-intelligence.timer":
            state["mi_timer"] = "active"
            return SimpleNamespace(returncode=0, stdout="")
        if verb == "stop" and unit == "forex-ai-observe.service":
            state["observe"] = "inactive"
            return SimpleNamespace(returncode=0, stdout="")
        if verb in ("start", "restart") and unit == "forex-ai-observe.service":
            state["observe"] = "active"
            return SimpleNamespace(returncode=0, stdout="")
        if verb == "show" and unit == "forex-ai-market-intelligence.service":
            return SimpleNamespace(returncode=0, stdout="ActiveState=inactive\nSubState=dead\nResult=success\n")
        if verb == "show" and unit == "forex-ai-market-intelligence.timer":
            return SimpleNamespace(returncode=0, stdout=f"ActiveState={state['mi_timer']}\nNextElapseUSecRealtime=Sat 2026-12-05 00:30:00 +07\n")
        if verb == "show" and unit == "forex-ai-observe.service":
            return SimpleNamespace(returncode=0, stdout=f"ActiveState={state['observe']}\nSubState=running\nResult=success\n")
        if verb == "show":
            return SimpleNamespace(returncode=0, stdout="ActiveState=active\nSubState=running\nResult=success\n")
        return SimpleNamespace(returncode=0, stdout="")

    listed = list_managed_services(runner=fake_runner)
    mi = next(s for s in listed["services"] if s["unit"] == "forex-ai-market-intelligence.service")
    assert mi["status"] == "waiting"
    assert mi["timer_active"] == "active"
    dash = next(s for s in listed["services"] if s["unit"] == "forex-ai-dashboard.service")
    gw = next(s for s in listed["services"] if s["unit"] == "forex-ai-owner-gateway.service")
    assert dash["self_disruptive"] is True and gw["self_disruptive"] is True

    # Disallowed arbitrary unit rejected
    with pytest.raises(SetupDenied) as exc_unit:
        execute_service_action({"unit": "sshd.service", "action": "restart"}, db_path=db, runner=fake_runner)
    assert exc_unit.value.status == 403

    # Disallowed action for timer unit rejected
    with pytest.raises(SetupDenied) as exc_act:
        execute_service_action({"unit": "forex-ai-market-intelligence.service", "action": "restart"}, db_path=db, runner=fake_runner)
    assert exc_act.value.reason == "SERVICE_ACTION_NOT_ALLOWED"

    # Valid daemon stop -> start/restart with readback verification
    res_stop = execute_service_action({"unit": "forex-ai-observe.service", "action": "stop"}, db_path=db, runner=fake_runner)
    assert res_stop["outcome"] == "SUCCESS" and res_stop["after"]["raw_active_state"] == "inactive"

    res = execute_service_action({"unit": "forex-ai-observe.service", "action": "restart"}, db_path=db, runner=fake_runner)
    assert res["outcome"] == "SUCCESS" and res["after"]["raw_active_state"] == "active"
    assert ["systemctl", "--user", "restart", "forex-ai-observe.service"] in calls

    # Timer run_once returns ACCEPTED (non-blocking), pause_timer & resume_timer verify readback
    res_run = execute_service_action({"unit": "forex-ai-market-intelligence.service", "action": "run_once"}, db_path=db, runner=fake_runner)
    assert res_run["outcome"] == "ACCEPTED"
    assert ["systemctl", "--user", "start", "--no-block", "forex-ai-market-intelligence.service"] in calls

    res_pause = execute_service_action({"unit": "forex-ai-market-intelligence.service", "action": "pause_timer"}, db_path=db, runner=fake_runner)
    assert res_pause["outcome"] == "SUCCESS" and res_pause["after"]["timer_active"] == "inactive"
    assert ["systemctl", "--user", "stop", "forex-ai-market-intelligence.timer"] in calls

    res_resume = execute_service_action({"unit": "forex-ai-market-intelligence.service", "action": "resume_timer"}, db_path=db, runner=fake_runner)
    assert res_resume["outcome"] == "SUCCESS" and res_resume["after"]["timer_active"] == "active"

    # Readback mismatch -> UNVERIFIED
    def mismatch_runner(args: list[str], timeout: float):
        if args[2] == "show":
            return SimpleNamespace(returncode=0, stdout="ActiveState=active\nSubState=running\nResult=success\n")
        return SimpleNamespace(returncode=0, stdout="")

    res_mm = execute_service_action({"unit": "forex-ai-observe.service", "action": "stop"}, db_path=db, runner=mismatch_runner)
    assert res_mm["outcome"] == "UNVERIFIED" and res_mm["error"] == "STATE_MISMATCH_AFTER_ACTION"

    # Timeout reports UNVERIFIED
    def timeout_runner(args: list[str], timeout: float):
        if args[2] == "restart":
            raise subprocess.TimeoutExpired(args, timeout)
        return SimpleNamespace(returncode=0, stdout="ActiveState=active\nSubState=running\nResult=success\n")

    res_to = execute_service_action({"unit": "forex-ai-observe.service", "action": "restart"}, db_path=db, runner=timeout_runner)
    assert res_to["outcome"] == "UNVERIFIED"
    assert res_to["after"]["status"] == "UNVERIFIED"


def test_switch_mt5_account_requires_flat_backups_and_rebinds_disarmed(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("FOREX_AI_CONFIG_DIR", str(tmp_path))
    monkeypatch.delenv("FOREX_AI_SYMBOL_MAP", raising=False)
    db = tmp_path / "forex.db"
    initialize(db)
    from contextlib import closing
    with closing(sqlite3.connect(db)) as con:
        con.execute(
            "INSERT OR REPLACE INTO trading_control_state(singleton, armed, arm_expires_at_utc, kill_switch, maintenance_mode, updated_at_utc, reason) "
            "VALUES(1, 0, NULL, 0, 0, '2026-12-04T00:00:00+00:00', 'INIT')"
        )
        con.commit()
    binding = tmp_path / "account_fingerprint"
    old_acc = {"login": 1001, "server": "OldSrv", "currency": "USD", "balance": 500.0, "equity": 500.0}
    bind_account(old_acc, path=binding, confirm_overwrite=True)

    new_acc = {"login": 2002, "server": "NewDemo", "currency": "USD", "balance": 10000.0, "equity": 10000.0}
    new_fp = account_fingerprint(new_acc)

    # 1. Reject when open positions exist
    class _BusyClient:
        def account_info(self): return new_acc
        def positions(self): return [{"ticket": 1}]
        def active_orders(self): return []

    with pytest.raises(SetupDenied) as exc_flat:
        switch_mt5_account_from_owner(
            {"expected_fingerprint": new_fp, "confirmation": "SWITCH ACCOUNT"},
            client=_BusyClient(), db_path=db, binding_path=binding, config_dir=tmp_path,
            stop_units=lambda: (), restore_units=lambda _u: [],
        )
    assert exc_flat.value.reason == "SWITCH_REQUIRES_FLAT_ACCOUNT"

    # 2. Happy path: flat account -> verified backup -> fresh DB DISARMED -> bound to new account + symbol_mapping
    class _FlatClient:
        def account_info(self): return new_acc
        def positions(self): return []
        def active_orders(self): return []

    res = switch_mt5_account_from_owner(
        {"expected_fingerprint": new_fp, "confirmation": "SWITCH ACCOUNT", "symbol_mapping": {"XAUUSD": "XAUUSD247m"}},
        client=_FlatClient(), db_path=db, binding_path=binding, config_dir=tmp_path,
        stop_units=lambda: (), restore_units=lambda _u: [],
    )
    assert res["status"] == "ACCOUNT_SWITCHED"
    assert res["fingerprint"] == new_fp
    assert res["armed"] is False
    assert res["backup_path"] and Path(res["backup_path"]).is_file()
    assert binding.read_text(encoding="utf-8").strip() == new_fp
    assert resolve_account_symbol("XAUUSD", [{"name": "XAUUSDm"}, {"name": "XAUUSD247m"}], new_acc) == "XAUUSD247m"


def test_telegram_bot_api_independent_from_telethon_and_never_leaks_token(tmp_path: Path, monkeypatch):
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    monkeypatch.delenv("TELEGRAM_BOT_CHAT_ID", raising=False)
    monkeypatch.delenv("TELEGRAM_NOTIFY_USER_ID", raising=False)

    # API_HASH alone must NOT be treated as Bot Token
    (tmp_path / "telegram.env").write_text("TELEGRAM_API_HASH=not_a_bot_token\nTELEGRAM_NOTIFY_USER_ID=12345\n", encoding="utf-8")
    st0 = read_bot_status(tmp_path)
    assert st0.bot_token_set is False and st0.ready is False

    # Configure Bot Token + Chat ID (no Telethon session file present)
    secret_token = "999999:AAFakeSecretTokenDoNotLeak"
    (tmp_path / "telegram.env").write_text(f"TELEGRAM_BOT_TOKEN={secret_token}\nTELEGRAM_BOT_CHAT_ID=55555\n", encoding="utf-8")
    st1 = read_bot_status(tmp_path)
    assert st1.bot_token_set is True and st1.chat_id_set is True and st1.ready is True

    # Delivered
    res_ok = send_owner_test_telegram(
        config_dir=tmp_path,
        post_fn=lambda url, body, timeout: (200, b'{"ok": true, "result": {"message_id": 42}}'),
    )
    assert res_ok["delivered"] is True and res_ok["status"] == "DELIVERED" and res_ok["message_id"] == 42

    # Auth error and transport error must never leak secret_token
    res_auth = send_bot_message("hi", config_dir=tmp_path, post_fn=lambda u, b, t: (401, b'{"ok":false}'))
    assert res_auth.status == "AUTH_FAILED" and secret_token not in str(res_auth)

    def _boom(u, b, t):
        raise RuntimeError(f"connection failed for {u}")

    res_err = send_bot_message("hi", config_dir=tmp_path, post_fn=_boom)
    assert res_err.status == "TRANSPORT_ERROR" and secret_token not in str(res_err)


def test_versioned_actions_cover_new_v033_mutating_endpoints():
    for route in (
        "/api/owner/mt5-switch",
        "/api/owner/service-control",
        "/api/control/unkill",
        "/api/owner/telegram-test",
    ):
        assert route in VERSIONED_ACTIONS
        blocked = release_blocker({"release_id": "v0.3.3"}, route, "v0.3.2")
        assert blocked == (409, "RELEASE_MISMATCH_RELOAD_REQUIRED")


def test_switch_mt5_account_stop_restore_rollback_and_idempotency(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("FOREX_AI_CONFIG_DIR", str(tmp_path))
    monkeypatch.delenv("FOREX_AI_SYMBOL_MAP", raising=False)
    db = tmp_path / "forex.db"
    initialize(db)
    from contextlib import closing
    with closing(sqlite3.connect(db)) as con:
        con.execute(
            "INSERT OR REPLACE INTO trading_control_state(singleton, armed, arm_expires_at_utc, kill_switch, maintenance_mode, updated_at_utc, reason) "
            "VALUES(1, 0, NULL, 0, 0, '2026-12-04T00:00:00+00:00', 'INIT')"
        )
        con.commit()
    log_audit_event(db, event_type="MARKER", source="test", symbol=None, payload={"keep": True})
    binding = tmp_path / "account_fingerprint"
    old_acc = {"login": 1001, "server": "OldSrv", "currency": "USD", "balance": 500.0, "equity": 500.0}
    old_fp = bind_account(old_acc, path=binding, confirm_overwrite=True)

    new_acc = {"login": 2002, "server": "NewDemo", "currency": "USD", "balance": 10000.0, "equity": 10000.0}
    new_fp = account_fingerprint(new_acc)

    # 1. Exposure appearing AFTER stop_units must abort without deleting DB and still restore units.
    events: list[str] = []

    class _RaceClient:
        def __init__(self):
            self.calls = 0

        def account_info(self):
            events.append("account_info")
            return new_acc

        def positions(self):
            self.calls += 1
            events.append(f"positions_{self.calls}")
            return [] if self.calls == 1 else [{"ticket": 99}]

        def active_orders(self):
            return []

    def stop_cb():
        events.append("stop_units")
        return ("forex-ai-observe.service",)

    def restore_cb(units):
        events.append(f"restore:{','.join(units)}")

    with pytest.raises(SetupDenied) as exc_race:
        switch_mt5_account_from_owner(
            {"expected_fingerprint": new_fp, "confirmation": "SWITCH ACCOUNT", "request_id": "req-race-001"},
            client=_RaceClient(), db_path=db, binding_path=binding, config_dir=tmp_path,
            stop_units=stop_cb, restore_units=restore_cb,
        )
    assert exc_race.value.reason == "SWITCH_REQUIRES_FLAT_ACCOUNT"
    assert events.index("stop_units") < events.index("positions_2")
    assert "restore:forex-ai-observe.service" in events
    assert load_bound_fingerprint(binding) == old_fp

    # 2. Failure after DB unlink (v0 is None) must rollback DB & binding fail-closed.
    class _FlatClient:
        def account_info(self): return new_acc
        def positions(self): return []
        def active_orders(self): return []

    monkeypatch.setattr("forex_ai.runtime.level_reset.recorded_baseline", lambda *a, **kw: None)
    with pytest.raises(SetupDenied) as exc_v0:
        switch_mt5_account_from_owner(
            {"expected_fingerprint": new_fp, "confirmation": "SWITCH ACCOUNT", "request_id": "req-v0-missing"},
            client=_FlatClient(), db_path=db, binding_path=binding, config_dir=tmp_path,
            stop_units=stop_cb, restore_units=restore_cb,
        )
    assert exc_v0.value.reason == "MT5_BASELINE_NOT_RECORDED"
    assert load_bound_fingerprint(binding) == old_fp
    with closing(sqlite3.connect(db)) as con:
        markers = con.execute("SELECT COUNT(*) FROM audit_events WHERE event_type='MARKER'").fetchone()[0]
    assert markers == 1

    # 3. Restore real recorded_baseline and verify idempotency on duplicate request_id.
    monkeypatch.undo()
    monkeypatch.setenv("FOREX_AI_CONFIG_DIR", str(tmp_path))
    monkeypatch.delenv("FOREX_AI_SYMBOL_MAP", raising=False)
    stop_count = [0]

    def counted_stop():
        stop_count[0] += 1
        return ("forex-ai-observe.service",)

    first = switch_mt5_account_from_owner(
        {"expected_fingerprint": new_fp, "confirmation": "SWITCH ACCOUNT", "request_id": "req-idem-12345"},
        client=_FlatClient(), db_path=db, binding_path=binding, config_dir=tmp_path,
        stop_units=counted_stop, restore_units=restore_cb,
    )
    second = switch_mt5_account_from_owner(
        {"expected_fingerprint": new_fp, "confirmation": "SWITCH ACCOUNT", "request_id": "req-idem-12345"},
        client=object(), db_path=db, binding_path=binding, config_dir=tmp_path,
        stop_units=counted_stop, restore_units=restore_cb,
    )
    assert first == second
    assert stop_count[0] == 1

    for changed in ({"expected_fingerprint": old_fp}, {"symbol_mapping": {"XAUUSD": "XAUUSDm"}}):
        with pytest.raises(SetupDenied, match="MT5_SWITCH_REQUEST_CONFLICT"):
            switch_mt5_account_from_owner(
                {"expected_fingerprint": new_fp, "confirmation": "SWITCH ACCOUNT",
                 "request_id": "req-idem-12345", **changed},
                client=object(), db_path=db, binding_path=binding, config_dir=tmp_path,
                stop_units=counted_stop, restore_units=restore_cb,
            )
    with pytest.raises(SetupDenied, match="MT5_SWITCH_OUTCOME_UNVERIFIED"):
        switch_mt5_account_from_owner(
            {"expected_fingerprint": new_fp, "confirmation": "SWITCH ACCOUNT", "request_id": "req-v0-missing"},
            client=object(), db_path=db, binding_path=binding, config_dir=tmp_path,
            stop_units=counted_stop, restore_units=restore_cb,
        )
    assert stop_count[0] == 1


def test_bot_api_notifier_worker_dispatches_real_events_without_telethon(tmp_path: Path, monkeypatch):
    import asyncio
    monkeypatch.delenv("TELEGRAM_API_ID", raising=False)
    monkeypatch.delenv("TELEGRAM_API_HASH", raising=False)
    (tmp_path / "telegram.env").write_text("TELEGRAM_BOT_TOKEN=123:BotSecret\nTELEGRAM_BOT_CHAT_ID=777\n", encoding="utf-8")

    sent: list[dict] = []

    def fake_post(url: str, body: bytes, timeout: float):
        sent.append(json.loads(body.decode("utf-8")))
        return 200, b'{"ok": true, "result": {"message_id": 101}}'

    spool = tmp_path / "spool"
    spool.mkdir()
    (spool / "01_entry.json").write_text(json.dumps({
        "event_type": "order_entry",
        "data": {
            "strategy_name": "xauusd_m5_macro_fundamental_event",
            "symbol": "XAUUSDm", "side": "BUY",
            "entry_price": 2650.0, "stop_loss": 2640.0, "take_profit": 2670.0,
            "lots": 0.01, "risk_usd": 10.0, "risk_pct": 1.0,
        },
    }), encoding="utf-8")
    (spool / "02_close.json").write_text(json.dumps({
        "event_type": "order_close",
        "data": {
            "strategy_name": "xauusd_m5_macro_fundamental_event",
            "symbol": "XAUUSDm", "side": "BUY",
            "close_price": 2670.0, "net_pnl_usd": 20.0, "net_pnl_r": 2.0, "close_reason": "TP",
        },
    }), encoding="utf-8")
    (spool / "03_weekly.json").write_text(json.dumps({
        "event_type": "weekly_report",
        "data": {
            "start_equity": 1000.0, "end_equity": 1120.0,
            "weekly_pnl_usd": 120.0, "weekly_pnl_pct": 12.0,
            "total_trades": 5, "winrate_pct": 80.0,
            "profit_factor": 4.0, "max_drawdown_pct": 1.2,
        },
    }), encoding="utf-8")

    worker = NotificationWorker(
        notifier=BotApiNotifier(config_dir=tmp_path, post_fn=fake_post),
        spool_dir=spool,
    )
    processed = asyncio.run(worker.process_spool_once())
    assert processed == 3
    assert len(sent) == 3
    assert all(msg["chat_id"] == "777" and msg["parse_mode"] == "HTML" for msg in sent)


def test_d3_systemd_units_include_macro_pass1_d3_env():
    repo = Path(__file__).resolve().parents[1]
    for unit_name in (
        "forex-ai-macro-pass1.service",
        "forex-ai-research-watch.service",
        "forex-ai-d3-observation.service",
        "forex-ai-candidate-scan.service",
        "forex-ai-execute-pending.service",
    ):
        text = (repo / "deploy" / unit_name).read_text(encoding="utf-8")
        assert "EnvironmentFile=-%h/.config/forex-ai/macro-pass1-d3.env" in text, unit_name


def test_switch_mt5_account_http_route_stops_writers_on_linux_and_fails_closed(tmp_path: Path, monkeypatch):
    from forex_ai.dashboard import setup_v2

    monkeypatch.setenv("FOREX_AI_CONFIG_DIR", str(tmp_path))
    db = tmp_path / "forex.db"
    initialize(db)
    binding = tmp_path / "account_fingerprint"
    old_acc = {"login": 1001, "server": "OldSrv", "currency": "USD", "balance": 500.0, "equity": 500.0}
    old_fp = bind_account(old_acc, path=binding, confirm_overwrite=True)
    new_acc = {"login": 2002, "server": "NewDemo", "currency": "USD", "balance": 10000.0, "equity": 10000.0}
    new_fp = account_fingerprint(new_acc)

    class _FlatClient:
        def account_info(self): return new_acc
        def positions(self): return []
        def active_orders(self): return []

    monkeypatch.setattr(setup_v2, "_is_windows", lambda: False)
    monkeypatch.setattr(setup_v2.shutil, "which", lambda cmd: "/usr/bin/systemctl" if cmd == "systemctl" else None)

    # Case A: writer stays active after stop -> fail-closed, DB & binding untouched
    monkeypatch.setattr(
        setup_v2.subprocess,
        "check_output",
        lambda args, **kw: json.dumps([{"unit": "forex-ai-observe.service", "active": "active"}])
        if "list-units" in args
        else "active\n",
    )
    monkeypatch.setattr(setup_v2.subprocess, "run", lambda args, **kw: SimpleNamespace(returncode=0))

    with pytest.raises(SetupDenied) as exc_still_active:
        switch_mt5_account_from_owner(
            {"expected_fingerprint": new_fp, "confirmation": "SWITCH ACCOUNT"},
            client=_FlatClient(), db_path=db, binding_path=binding, config_dir=tmp_path,
        )
    assert exc_still_active.value.reason == "SWITCH_STOP_WRITERS_FAILED"
    assert load_bound_fingerprint(binding) == old_fp

    # Case B: writer stops -> inactive readback -> switch succeeds -> restore readback active
    phase = {"stopped": False}

    def fake_run(args, **kw):
        if "stop" in args:
            phase["stopped"] = True
        elif "start" in args:
            phase["stopped"] = False
        return SimpleNamespace(returncode=0)

    def fake_check_output(args, **kw):
        if "list-units" in args:
            return json.dumps([{"unit": "forex-ai-observe.service", "active": "active"}])
        return "inactive\n" if phase["stopped"] else "active\n"

    monkeypatch.setattr(setup_v2.subprocess, "run", fake_run)
    monkeypatch.setattr(setup_v2.subprocess, "check_output", fake_check_output)

    res = switch_mt5_account_from_owner(
        {"expected_fingerprint": new_fp, "confirmation": "SWITCH ACCOUNT"},
        client=_FlatClient(), db_path=db, binding_path=binding, config_dir=tmp_path,
    )
    assert res["status"] == "ACCOUNT_SWITCHED"
    assert res["restored_units"] == ["forex-ai-observe.service"]
    assert res["restore_failed_units"] == []


def test_switch_mt5_account_partial_restore_and_symbol_map_rollback(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("FOREX_AI_CONFIG_DIR", str(tmp_path))
    db = tmp_path / "forex.db"
    initialize(db)
    from contextlib import closing
    with closing(sqlite3.connect(db)) as con:
        con.execute(
            "INSERT OR REPLACE INTO trading_control_state(singleton, armed, arm_expires_at_utc, kill_switch, maintenance_mode, updated_at_utc, reason) "
            "VALUES(1, 0, NULL, 0, 0, '2026-12-04T00:00:00+00:00', 'INIT')"
        )
        con.commit()
    binding = tmp_path / "account_fingerprint"
    old_acc = {"login": 1001, "server": "OldSrv", "currency": "USD", "balance": 500.0, "equity": 500.0}
    old_fp = bind_account(old_acc, path=binding, confirm_overwrite=True)
    sym_map_file = tmp_path / "account-symbol-map.json"
    old_sym_bytes = b'{"legacy": true}'
    sym_map_file.write_bytes(old_sym_bytes)

    new_acc = {"login": 2002, "server": "NewDemo", "currency": "USD", "balance": 10000.0, "equity": 10000.0}
    new_fp = account_fingerprint(new_acc)

    class _SymbolClient:
        def account_info(self): return new_acc
        def positions(self): return []
        def active_orders(self): return []
        def symbols_get(self): return [SimpleNamespace(name="XAUUSD247m"), SimpleNamespace(name="BTCUSDm")]

    # 1. Invalid symbol_mapping rejected before touching DB/files
    with pytest.raises(SetupDenied) as exc_sym:
        switch_mt5_account_from_owner(
            {"expected_fingerprint": new_fp, "confirmation": "SWITCH ACCOUNT", "symbol_mapping": {"XAUUSD": "NONEXISTENT"}},
            client=_SymbolClient(), db_path=db, binding_path=binding, config_dir=tmp_path,
            stop_units=lambda: (), restore_units=lambda _u: [],
        )
    assert exc_sym.value.reason == "MT5_SYMBOL_MAPPING_INVALID"
    assert sym_map_file.read_bytes() == old_sym_bytes

    # 2. Failure after save_account_symbol_mapping rolls back DB, binding AND account-symbol-map.json
    monkeypatch.setattr("forex_ai.runtime.level_reset.recorded_baseline", lambda *a, **kw: None)
    with pytest.raises(SetupDenied) as exc_v0:
        switch_mt5_account_from_owner(
            {"expected_fingerprint": new_fp, "confirmation": "SWITCH ACCOUNT", "symbol_mapping": {"XAUUSD": "XAUUSD247m"}},
            client=_SymbolClient(), db_path=db, binding_path=binding, config_dir=tmp_path,
            stop_units=lambda: ("forex-ai-observe.service",), restore_units=lambda _u: [],
        )
    assert exc_v0.value.reason == "MT5_BASELINE_NOT_RECORDED"
    assert load_bound_fingerprint(binding) == old_fp
    assert sym_map_file.read_bytes() == old_sym_bytes

    # 3. Restore failure reports ACCOUNT_SWITCHED_PARTIAL_RESTORE
    monkeypatch.undo()
    monkeypatch.setenv("FOREX_AI_CONFIG_DIR", str(tmp_path))
    res_partial = switch_mt5_account_from_owner(
        {"expected_fingerprint": new_fp, "confirmation": "SWITCH ACCOUNT", "symbol_mapping": {"XAUUSD": "XAUUSD247m"}},
        client=_SymbolClient(), db_path=db, binding_path=binding, config_dir=tmp_path,
        stop_units=lambda: ("forex-ai-observe.service",),
        restore_units=lambda _u: ["forex-ai-observe.service"],
    )
    assert res_partial["status"] == "ACCOUNT_SWITCHED_PARTIAL_RESTORE"
    assert res_partial["restore_failed_units"] == ["forex-ai-observe.service"]
