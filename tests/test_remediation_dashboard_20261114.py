"""Offline dashboard audit regressions: isolated SQLite and fake broker only."""
from contextlib import contextmanager
from datetime import datetime, timezone
import sqlite3
from types import SimpleNamespace
from typing import Any, cast
from email.message import Message

import pytest
from forex_ai.dashboard import server, live_account
from forex_ai.risk import account_guard

UTC = timezone.utc
ACCOUNT = {"login": 11, "server": "fixture", "currency": "USD"}


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    import socket
    def denied(*args, **kwargs):
        raise AssertionError("network forbidden")
    monkeypatch.setattr(socket.socket, "connect", denied)
    monkeypatch.setattr(socket, "create_connection", denied)


@pytest.fixture
def ledger(monkeypatch):
    con = sqlite3.connect(":memory:")
    con.row_factory = sqlite3.Row
    con.executescript('''
        CREATE TABLE accounts(snapshot_id INTEGER,login INTEGER,server TEXT,currency TEXT);
        CREATE TABLE audit_events(id INTEGER PRIMARY KEY AUTOINCREMENT,timestamp_utc TEXT,
            epoch_ms INTEGER,event_type TEXT,source TEXT,symbol TEXT,entity_id TEXT,payload_json TEXT);
        CREATE TABLE mt5_deals(ticket INTEGER PRIMARY KEY,position_id INTEGER,symbol TEXT,
            type INTEGER,entry INTEGER,volume REAL,price REAL,time INTEGER,time_msc INTEGER,
            profit REAL,commission REAL,swap REAL,fee REAL,comment TEXT,reason INTEGER);
        CREATE TABLE mt5_account_deals(login INTEGER,server TEXT,currency TEXT,ticket INTEGER,
            order_ticket INTEGER,time INTEGER,time_msc INTEGER,type INTEGER,entry INTEGER,
            magic INTEGER,position_id INTEGER,symbol TEXT,volume REAL,price REAL,
            reason INTEGER,comment TEXT,profit REAL,commission REAL,swap REAL,fee REAL);
    ''')
    @contextmanager
    def db():
        yield con
    monkeypatch.setattr(server, "_db", db)
    monkeypatch.setattr(account_guard, "load_bound_fingerprint", lambda: account_guard.account_fingerprint(ACCOUNT))
    monkeypatch.setattr(server, "account_matches", lambda _: True)
    monkeypatch.setattr(server.LIVE_ACCOUNT, "snapshot", lambda: {"state": "LIVE", "bound": True, "identity": ACCOUNT})
    def add(ticket, entry, volume, price, *, login=11, time=None, profit=0, commission=0, swap=0, fee=0):
        t = time if time is not None else ticket
        con.execute("INSERT INTO mt5_deals VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (ticket, 71, "EURUSD", 0 if entry == 0 else 1, entry, volume, price, t, t*1000,
                     profit, commission, swap, fee, "fixture", 0))
        con.execute("INSERT INTO mt5_account_deals VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (login, "fixture", "USD", ticket, ticket, t, t*1000, 0 if entry == 0 else 1, entry,
                     0, 71, "EURUSD", volume, price, 0, "fixture", profit, commission, swap, fee))
    yield add
    con.close()


def test_scale_in_exit_is_unique_and_entry_provenance_is_account_scoped(ledger):
    ledger(1, 0, 1, 100)
    ledger(2, 0, 1, 120)
    ledger(3, 0, 20, 999, login=99)
    ledger(4, 1, 1, 130, profit=19)
    rows = server.read_equity_history()["trades"]
    assert len(rows) == 1
    assert rows[0]["ticket"] == 4
    assert rows[0]["price_open"] == 110
    assert rows[0]["profit"] == 19


def test_exit_without_entry_history_does_not_claim_actual_net(ledger):
    ledger(1, 1, 1, 110, profit=5, commission=-1)
    row = server.read_equity_history()["trades"][0]
    assert row["net_profit"] is None
    assert row["net_state"] == "ENTRY_HISTORY_UNAVAILABLE"


def test_net_allocates_entry_costs_to_partial_exits_before_display_limit(ledger):
    ledger(1, 0, 2, 100, commission=-4, swap=-2, fee=-2)
    ledger(2, 1, 1, 110, profit=5, commission=-1, swap=-1, fee=-1)
    ledger(3, 0, 1, 120, commission=-2, fee=-2)
    ledger(4, 1, 2, 110, profit=10, commission=-2, swap=-1, fee=-1)
    rows = server.read_equity_history(limit_trades=1)["trades"]
    assert len(rows) == 1
    assert rows[0]["net_profit"] == 10 - 4 - 8
    assert rows[0]["entry_cost_allocation"] == -8
    assert rows[0]["fee"] == -1
    assert rows[0]["price_open"] == 110
    assert server.read_equity_history()["trade_statistics_unit"] == "EXIT_DEAL"


def test_utc_day_is_independent_of_same_day_session_reset(monkeypatch):
    now = datetime(2026, 11, 14, 12, tzinfo=UTC)
    reset = now.replace(hour=10)
    monkeypatch.setattr(live_account, "account_matches", lambda _: True)
    monkeypatch.setattr(live_account, "get_session_start_time", lambda **_: reset)
    monkeypatch.setattr(live_account, "resolve_initial_deposit_v0", lambda *a, **k: (None, "UNAVAILABLE"))
    class Broker:
        calls = []
        def account_info(self):
            return dict(ACCOUNT, balance=100, equity=100, trade_mode=0)
        def positions(self):
            return []
        def history_deals(self, start, end):
            self.calls.append((start, end))
            return [{"symbol": "EURUSD", "profit": 10, "commission": -1, "swap": -2, "fee": -1}] if start == reset.timestamp() else [
                {"symbol": "EURUSD", "profit": 30, "commission": -1, "swap": -2, "fee": -1},
                {"symbol": "", "profit": 9999}]
    broker = Broker()
    result = live_account.broker_financial_snapshot(cast(Any, broker), now)
    assert result["realized_pnl_utc_day"] == 26
    assert result["realized_pnl_session"] == 6
    assert broker.calls == [(now.replace(hour=0).timestamp(), now.timestamp()), (reset.timestamp(), now.timestamp())]


@pytest.mark.parametrize("fingerprint,accepted", [("stale", False), ("current", True), (None, True), ("", True)])
@pytest.mark.parametrize("kind", ["scan", "risk"])
def test_fingerprint_precedes_identifier_with_legacy_fallback(tmp_path, monkeypatch, kind, fingerprint, accepted):
    from forex_ai.dashboard import strategy_controls as controls
    db = tmp_path / "evidence.db"
    cfg = SimpleNamespace(fingerprint="current", version=SimpleNamespace(strategy_id="fixture", version="1"),
                          symbols=["EURUSD"], resolved_instance_id="fixture",
                          parameters={"decision_timeframe": "M15"},
                          package_fingerprint=None, preset_fingerprint=None)
    spec = SimpleNamespace(config=cfg, run_mode=SimpleNamespace(value="observe"), can_trade=False)
    snapshot = SimpleNamespace(strategies={"fixture": spec}, fingerprint="revision", schema_version=3)
    monkeypatch.setattr(controls, "load_strategy_snapshot", lambda *a, **k: snapshot)
    monkeypatch.setattr(controls, "load_trading_control", lambda *a: SimpleNamespace(armed=False, allows_new_entries=lambda **k: False))
    monkeypatch.setattr(controls, "load_execution_enabled", lambda: False)
    import json
    with sqlite3.connect(db) as con:
        con.executescript('''CREATE TABLE audit_events(id INTEGER PRIMARY KEY,event_type TEXT,source TEXT,timestamp_utc TEXT,payload_json TEXT);
            CREATE TABLE scan_records_v1(strategy_id TEXT,strategy_params_hash TEXT,symbol TEXT,observed_at_utc TEXT,run_mode TEXT,has_setup INTEGER,reason TEXT,payload_json TEXT);''')
        if kind == "scan":
            con.execute("INSERT INTO scan_records_v1 VALUES(?,?,?,?,?,?,?,?)", ("fixture", fingerprint, "EURUSD", "2026-11-14T12:00:00+00:00", "observe", 1, "OLD", "{}"))
        else:
            con.execute("INSERT INTO audit_events VALUES(1,?,?,?,?)", ("V1_CANDIDATE_ACCEPTED", "fixture", "2026-11-14T12:00:00+00:00", json.dumps({"instance_id": "fixture", "strategy_config_fingerprint": fingerprint, "risk_reason_codes": [], "risk_approved": True})))
    result = controls.read_strategy_controls(db_path=db, path=tmp_path / "unused")
    assert (result["strategies"][0]["evaluation" if kind == "scan" else "latest_candidate_risk"] is not None) == accepted


def test_auth_current_contract_ignores_forwarded_headers_and_keeps_bruteforce_budget():
    from scripts import owner_gateway as owner, lan_gateway as auth
    handler = object.__new__(owner.Handler)
    handler.client_address = ("127.0.0.1", 12345)
    handler.headers = Message()
    handler.headers["CF-Connecting-IP"] = "198.51.100.1"
    handler.headers["X-Forwarded-For"] = "198.51.100.2"
    assert handler._address() == "127.0.0.1"
    with auth.STATE_LOCK:
        saved = dict(auth.ATTEMPTS)
        auth.ATTEMPTS.clear()
    try:
        assert [auth.login_rate_limited(handler._address()) for _ in range(6)] == [False] * 5 + [True]
    finally:
        with auth.STATE_LOCK:
            auth.ATTEMPTS.clear()
            auth.ATTEMPTS.update(saved)

