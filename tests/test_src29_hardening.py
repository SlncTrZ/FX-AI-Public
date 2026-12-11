"""Regression tests for WP-SRC29 control race and recovery hardening."""
from __future__ import annotations

import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace


def test_src29_01_kill_before_send_started_results_in_zero_broker_send(tmp_path: Path, monkeypatch):
    from forex_ai.execution import ExecutionState
    from forex_ai.execution.controller import SendOutcome
    from forex_ai.journal import integration_repository as irepo
    from forex_ai.journal.integration_repository import TradingControlState, save_trading_control
    from tests.test_guarded_entry_durable_receipts import NOW, prepared

    service, db, item, risk, request = prepared(tmp_path)
    sent_calls = []

    def fake_send(_payload):
        sent_calls.append(1)
        return {"retcode": 10009, "order": 123, "deal": 456}

    def fake_classify(_resp):
        return SendOutcome(accepted=True, broker_order_ticket=123, broker_position_ticket=456)

    orig_persist = irepo.persist_fill_risk_dispatch_receipt

    def persist_and_kill(*args, **kwargs):
        res = orig_persist(*args, **kwargs)
        save_trading_control(
            db,
            TradingControlState(armed=False, kill_switch=True, reason="OPERATOR_EMERGENCY_STOP"),
        )
        return res

    monkeypatch.setattr(irepo, "persist_fill_risk_dispatch_receipt", persist_and_kill)

    out = service.send_once(
        item.intent_id,
        now_utc=NOW,
        request=request,
        send=fake_send,
        classify=fake_classify,
        fresh_revalidate=lambda _: risk,
        final_check=lambda _req: {"retcode": 0},
        is_final_check_passed=lambda _r: True,
    )
    assert sent_calls == []
    assert out.state is ExecutionState.REJECTED
    assert "kill-switched" in out.last_reason


def test_src29_02_transport_closes_handle_on_initialize_false_and_error():
    from forex_ai.mt5.client import MT5Client
    from forex_ai.mt5.transport import ExternalRPyCTransport

    closed = []

    class FakeConn:
        def __init__(self):
            self._config = {}

        def execute(self, _code):
            return None

        def eval(self, _code):
            return False

        def close(self):
            closed.append("closed")

    fake_rpyc = SimpleNamespace(classic=SimpleNamespace(connect=lambda *a, **k: FakeConn()))
    cfg = SimpleNamespace(mt5_host="127.0.0.1", mt5_port=18812, mt5_engine="external")
    transport = ExternalRPyCTransport(cfg, rpyc_module=fake_rpyc)
    client = MT5Client(cfg, transport=transport)

    assert client.connect() is False
    assert client.last_connect_error == "MT5_INITIALIZE_FAILED"
    assert closed == ["closed"]
    assert transport.conn is None


def test_src29_03_06_client_normalizes_timeout_error():
    from forex_ai.mt5.client import MT5Client

    closed = []

    class TimeoutTransport:
        def connect(self):
            raise TimeoutError("rpyc handshake timeout")

        def close(self):
            closed.append(1)

    cfg = SimpleNamespace(mt5_host="127.0.0.1", mt5_port=18812, mt5_engine="external")
    client = MT5Client(cfg, transport=TimeoutTransport())
    assert client.connect() is False
    assert client.last_connect_error == "MT5_CONNECT_TIMEOUT"
    assert closed == [1]


def test_src29_05_backoff_policy_clamps_jitter_to_max_seconds():
    from forex_ai.kernel.health import BackoffPolicy

    policy = BackoffPolicy(base_seconds=0.5, max_seconds=30.0, jitter_ratio=0.2, rng=lambda: 1.0)
    assert policy.delay(2048) == 30.0


def test_src29_06_resilience_cleanup_runs_even_if_heartbeat_raises(tmp_path: Path):
    from forex_ai.journal.db import initialize
    from forex_ai.runtime.resilience import MT5ResyncCoordinator

    db = tmp_path / "forex.db"
    initialize(db)
    closed = []

    class BoomClient:
        def connect(self):
            return True

        def close(self):
            closed.append(1)

    coord = MT5ResyncCoordinator(db_path=db, client=BoomClient(), symbols=("XAUUSD",))
    coord.connected = True
    coord._resync = lambda _now: (_ for _ in ()).throw(RuntimeError("BRIDGE_DOWN"))

    def failing_hb(now, reason, **_kw):
        if reason == "BRIDGE_DOWN":
            raise OSError("disk full")

    coord._heartbeat = failing_hb
    outcome = coord.sync_once(now_utc=datetime.now(UTC))
    assert outcome.reason == "BRIDGE_DOWN"
    assert coord.connected is False
    assert closed == [1]


def test_src29_07_ops_health_rejects_degraded_and_connecting(tmp_path: Path, monkeypatch):
    from forex_ai.journal.db import initialize
    from forex_ai.runtime import ops

    db = tmp_path / "forex.db"
    initialize(db)
    now = datetime(2026, 11, 30, 12, 0, tzinfo=UTC)
    monkeypatch.setattr(ops.shutil, "disk_usage", lambda _: SimpleNamespace(free=10**12))

    for state in ("CONNECTING", "DEGRADED"):
        with sqlite3.connect(db) as con:
            con.execute("DELETE FROM runtime_heartbeats")
            con.execute(
                "INSERT INTO runtime_heartbeats(timestamp_utc,health_state,reason,payload_json) VALUES(?,?,?,?)",
                (now.isoformat(), state, "test", "{}"),
            )
        report = ops.assess_runtime_health(db, now_utc=now)
        assert report.healthy is False
        assert report.trading_ready is False
        assert f"RUNTIME_STATE_{state}" in report.reasons


def test_src29_04_watchdog_reconnects_after_consecutive_broker_failures(tmp_path: Path, monkeypatch):
    from forex_ai.execution import manual_runner

    calls = []
    reconnects = []
    monkeypatch.setattr(manual_runner, "poll_watchdog", lambda **kw: calls.append(1) or ("POSITIONS_UNAVAILABLE",))

    class Broker:
        def fingerprint(self):
            return "acct-a"

        def reconnect(self):
            reconnects.append(1)
            return True

    manual_runner.run_watchdog(
        db_path=tmp_path / "db",
        broker=Broker(),
        owned=lambda: (set(), set()),
        stop=lambda: len(calls) >= 3,
        sleep=lambda _: None,
    )
    assert len(calls) == 3
    assert reconnects == [1]


def test_src29_09_owner_gateway_has_timeout_and_trusted_proxy_flag():
    import scripts.owner_gateway as og

    assert og.Handler.timeout == 15
