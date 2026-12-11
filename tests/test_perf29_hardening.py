"""WP-PERF29 regressions: netref storm, idle replay, watchdog cadence, audit dedup."""
from __future__ import annotations

import json
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from forex_ai.mt5.client import MT5Client, plain
from test_mt5_external_client import runtime_config

UTC = timezone.utc


class ExplodingDict(dict):
    def __getattr__(self, name):  # pragma: no cover - must never run
        raise AssertionError(f"remote attribute probe: {name}")


def test_plain_does_not_probe_dict_attributes():
    value = ExplodingDict(a=1, b="x")
    assert plain(value) == {"a": 1, "b": "x"}


def test_plain_still_normalizes_namedtuples_locally():
    from collections import namedtuple

    Point = namedtuple("Point", "x y")
    assert plain(Point(1, 2)) == {"x": 1, "y": 2}
    assert plain((1, 2)) == [1, 2]


class JsonConn:
    def __init__(self, payload):
        self.payload = payload
        self.requests: list[str] = []

    def eval(self, expression):
        self.requests.append(expression)
        assert expression.startswith("__import__('json').dumps(")
        return json.dumps(self.payload)


def test_single_record_reads_return_one_json_string():
    client = MT5Client(runtime_config())
    conn = JsonConn({"login": 1, "balance": 5000.0})
    client._external_conn = conn
    assert client.account_info() == {"login": 1, "balance": 5000.0}
    assert client.terminal_info() == {"login": 1, "balance": 5000.0}
    assert len(conn.requests) == 2
    assert all("_asdict" in expression for expression in conn.requests)


class JsonTransport:
    name = "fake-json-bundle"

    def __init__(self, payload):
        self.payload = payload
        self.requests: list[str] = []

    def eval(self, code):
        self.requests.append(code)
        return json.dumps(self.payload)


def test_managed_scan_bundle_uses_single_json_roundtrip():
    client = MT5Client(runtime_config())
    transport = JsonTransport({"tick": {"bid": 1.0}, "bars": {"M15": []}})
    client._transport = transport
    result = client.scan_bundle("XAUUSDm", {"M15": 15}, 10)
    assert result == {"tick": {"bid": 1.0}, "bars": {"M15": []}}
    assert len(transport.requests) == 1


def test_active_replay_symbols_is_empty_without_candidates():
    from scripts.run_missed_quote_worker import active_replay_symbols

    assert active_replay_symbols([], ("XAUUSDm", "EURUSDm")) == []
    assert active_replay_symbols(["XAUUSDm"], ("XAUUSDm", "EURUSDm")) == ["XAUUSDm"]


def test_fast_forward_advances_idle_cursor_only(tmp_path):
    import sqlite3

    from forex_ai.journal.db import initialize
    from forex_ai.runtime.quote_replay import fast_forward_missed_cursors

    db = tmp_path / "ff.db"
    initialize(db)
    fast_forward_missed_cursors(db, ("XAUUSDm",), 1000)  # table bootstrap only
    with sqlite3.connect(db) as con:
        con.execute("INSERT INTO missed_broker_cursors_v1 VALUES ('XAUUSDm', 100, '[]')")
        con.execute("INSERT INTO missed_broker_cursors_v1 VALUES ('EURUSDm', 9000, '[]')")
        con.commit()
    assert fast_forward_missed_cursors(db, ("XAUUSDm", "EURUSDm"), 5000) == 1
    with sqlite3.connect(db) as con:
        rows = dict(con.execute("SELECT symbol, last_ms FROM missed_broker_cursors_v1"))
    assert rows == {"XAUUSDm": 5000, "EURUSDm": 9000}


def test_runner_backs_off_when_broker_readback_fails(monkeypatch, tmp_path):
    from forex_ai.execution import manual_runner

    calls = []
    sleeps = []

    def failing_poll(**kwargs):
        calls.append(kwargs)
        return ("BROKER_READBACK_ERROR",)

    ticks = iter([0.0, 0.02, 0.04, 0.06, 0.08, 0.10])
    fake_time = SimpleNamespace(monotonic=lambda: next(ticks), sleep=lambda _: None)
    monkeypatch.setattr(manual_runner, "time", fake_time)
    monkeypatch.setattr(manual_runner, "poll_watchdog", failing_poll)
    manual_runner.run_watchdog(
        db_path=tmp_path / "db", broker=object(),
        owned=lambda: (set(), set()), stop=lambda: len(calls) == 3,
        clock=lambda: datetime.now(UTC), sleep=sleeps.append,
    )
    assert sleeps[0] == pytest.approx(1.0 - 0.02, abs=1e-6)
    assert sleeps[1] == pytest.approx(2.0 - 0.02, abs=1e-6)
    assert sleeps[2] == pytest.approx(2.0 - 0.02, abs=1e-6)


def test_runner_backs_off_on_account_or_ownership_failures(monkeypatch, tmp_path):
    from forex_ai.execution import manual_runner

    calls = []
    sleeps = []

    def failing_poll(**kwargs):
        calls.append(kwargs)
        return ("OWNERSHIP_OR_ACCOUNT_UNAVAILABLE",)

    ticks = iter([0.0, 0.01, 1.0, 1.01])
    fake_time = SimpleNamespace(monotonic=lambda: next(ticks), sleep=lambda _: None)
    monkeypatch.setattr(manual_runner, "time", fake_time)
    monkeypatch.setattr(manual_runner, "poll_watchdog", failing_poll)
    manual_runner.run_watchdog(
        db_path=tmp_path / "db", broker=object(),
        owned=lambda: (set(), set()), stop=lambda: len(calls) == 2,
        clock=lambda: datetime.now(UTC), sleep=sleeps.append,
    )
    assert sleeps[0] == pytest.approx(1.0 - 0.01, abs=1e-6)
    assert sleeps[1] == pytest.approx(2.0 - 0.01, abs=1e-6)


def _financial_snapshot():
    return SimpleNamespace(
        strategies={
            "xauusd_m15_supertrend_stochastic": SimpleNamespace(
                config=SimpleNamespace(symbols=("XAUUSD",), fingerprint="inst")
            )
        },
        loaded_from_last_good=False,
        rejected_error=None,
        fingerprint="rev-1",
        operating_profile_for=lambda sid: None,
    )


def _financial_outcome(now):
    account = SimpleNamespace(
        login="26978869", server="FivePercentOnline-Real", currency="USD",
        captured_at_utc=now, identity_fingerprint="fp",
    )
    broker = SimpleNamespace(
        account=account, contracts=(SimpleNamespace(symbol="XAUUSDm"),)
    )
    return SimpleNamespace(
        ready=True,
        raw_account={"login": "26978869"},
        broker_state=broker,
        symbol_mapping={"XAUUSD": "XAUUSDm"},
    )


def test_financial_policy_attestation_is_deduplicated_across_timer_runs(monkeypatch, tmp_path):
    import sqlite3

    from forex_ai.dashboard import strategy_controls
    from forex_ai.journal.db import initialize
    from forex_ai.risk import account_guard, capital_profile

    db = tmp_path / "attest.db"
    initialize(db)
    monkeypatch.setattr(strategy_controls, "_FINANCIAL_ACK_LAST", {})
    monkeypatch.setattr(strategy_controls, "load_risk_profile",
                        lambda **kw: SimpleNamespace(fingerprint="risk-fp"))
    monkeypatch.setattr(account_guard, "account_matches", lambda raw: True)
    monkeypatch.setattr(account_guard, "account_fingerprint", lambda raw: "fp")
    monkeypatch.setattr(capital_profile, "resolve_instance_capital_policy",
                        lambda *a, **kw: SimpleNamespace(violations=(), fingerprint="eff"))

    def rows():
        with sqlite3.connect(db) as con:
            return con.execute("SELECT COUNT(*) FROM audit_events WHERE "
                               "event_type='STRATEGY_FINANCIAL_POLICY_APPLIED'").fetchone()[0]

    def record(snapshot, outcome, now):
        strategy_controls.record_financial_policy_applied(
            db, snapshot, worker="execution_worker", canonical_symbol="XAUUSD",
            outcome=outcome, now=now,
        )

    now = datetime.now(UTC)
    outcome = _financial_outcome(now)
    snapshot = _financial_snapshot()

    record(snapshot, outcome, now)
    assert rows() == 1

    # New timer run = new process: RAM cache is empty, SQLite must dedup.
    strategy_controls._FINANCIAL_ACK_LAST.clear()
    record(snapshot, outcome, now)
    assert rows() == 1

    # A real revision change must still be attested.
    changed = SimpleNamespace(**{**snapshot.__dict__, "fingerprint": "rev-2"})
    strategy_controls._FINANCIAL_ACK_LAST.clear()
    record(changed, outcome, now)
    assert rows() == 2

    # Evidence turning empty must still clear the acknowledgement once.
    stale = SimpleNamespace(**{**outcome.__dict__})
    stale.ready = False
    strategy_controls._FINANCIAL_ACK_LAST.clear()
    record(changed, stale, now)
    assert rows() == 3
    strategy_controls._FINANCIAL_ACK_LAST.clear()
    record(changed, stale, now)
    assert rows() == 3


def test_financial_policy_attestation_refreshes_before_ttl_expiry(monkeypatch, tmp_path):
    from datetime import timedelta
    import sqlite3

    from forex_ai.dashboard import strategy_controls
    from forex_ai.journal.db import initialize
    from forex_ai.risk import account_guard, capital_profile

    db = tmp_path / "attest_ttl.db"
    initialize(db)
    monkeypatch.setattr(strategy_controls, "_FINANCIAL_ACK_LAST", {})
    monkeypatch.setattr(strategy_controls, "load_risk_profile",
                        lambda **kw: SimpleNamespace(fingerprint="risk-fp"))
    monkeypatch.setattr(account_guard, "account_matches", lambda raw: True)
    monkeypatch.setattr(account_guard, "account_fingerprint", lambda raw: "fp")
    monkeypatch.setattr(capital_profile, "resolve_instance_capital_policy",
                        lambda *a, **kw: SimpleNamespace(violations=(), fingerprint="eff"))

    t0 = datetime(2026, 11, 30, 8, 0, 0, tzinfo=UTC)
    snapshot = _financial_snapshot()

    # t=0s: initial live attestation written.
    strategy_controls.record_financial_policy_applied(
        db, snapshot, worker="execution_worker", canonical_symbol="XAUUSD",
        outcome=_financial_outcome(t0), now=t0,
    )
    # t=20s (same invariants, fresh capture): must refresh before 30s TTL expires.
    t1 = t0 + timedelta(seconds=20)
    strategy_controls._FINANCIAL_ACK_LAST.clear()
    strategy_controls.record_financial_policy_applied(
        db, snapshot, worker="execution_worker", canonical_symbol="XAUUSD",
        outcome=_financial_outcome(t1), now=t1,
    )
    with sqlite3.connect(db) as con:
        latest = con.execute(
            "SELECT payload_json FROM audit_events WHERE event_type='STRATEGY_FINANCIAL_POLICY_APPLIED' "
            "ORDER BY id DESC LIMIT 1"
        ).fetchone()[0]
    assert json.loads(latest)["account_captured_at_utc"] == t1.isoformat()
    # At t=35s, t1 is only 15s old (< 30s TTL) so receipt remains valid.
    t_check = t0 + timedelta(seconds=35)
    expected = {
        "revision": "rev-1", "account_fingerprint": "fp",
        "broker_symbol": "XAUUSDm", "risk_profile_fingerprint": "risk-fp",
        "effective_fingerprint": "eff",
    }
    assert strategy_controls._financial_receipt_matches(json.loads(latest), expected, now=t_check) is True
