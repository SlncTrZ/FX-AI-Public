"""Manual watchdog startup/reconnect lifecycle cleanup; fake clients only."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace

from forex_ai.execution.manual_mt5_adapter import ManualMT5Adapter
from forex_ai.execution.manual_protection_manager import protect_once
from forex_ai.journal.db import initialize, session

NOW = datetime(2026, 12, 17, 9, 0, tzinfo=UTC)


class _LeakyClient:
    def __init__(self, outcomes):
        self.outcomes = list(outcomes)
        self.active_handles = 0
        self.max_active_handles = 0
        self.close_calls = 0
        self.connects = 0

    def connect(self):
        self.connects += 1
        self.active_handles += 1
        self.max_active_handles = max(self.max_active_handles, self.active_handles)
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    def close(self):
        self.close_calls += 1
        self.active_handles = 0


def test_startup_failed_connect_is_closed_before_retry(monkeypatch, tmp_path):
    from scripts import run_manual_watchdog

    client = _LeakyClient([False, True])
    sleeps = []
    events = []
    monkeypatch.setattr(
        "forex_ai.config.load_runtime_config",
        lambda: SimpleNamespace(db_path=tmp_path / "journal.db"),
    )
    monkeypatch.setattr("forex_ai.journal.db.initialize", lambda db: None)
    monkeypatch.setattr(
        "forex_ai.execution.manual_mt5_adapter.ManualMT5Adapter",
        lambda raw_client: raw_client,
    )
    monkeypatch.setattr(
        "forex_ai.execution.manual_runner.run_watchdog", lambda **kw: None
    )
    monkeypatch.setattr(
        "forex_ai.execution.manual_watchdog_sweep.load_owned_position_identity",
        lambda db, **kwargs: (set(), set()),
    )

    original_close = client.close

    def tracked_close():
        events.append(("close", client.active_handles))
        original_close()

    def tracked_sleep(seconds):
        events.append(("sleep", client.active_handles))
        sleeps.append(seconds)

    monkeypatch.setattr(client, "close", tracked_close)
    monkeypatch.setattr(
        "forex_ai.execution.manual_runner.run_watchdog",
        lambda **kw: events.append(("run", client.active_handles)),
    )

    rc = run_manual_watchdog.main(
        client_factory=lambda cfg: client,
        stop=lambda: False,
        sleep=tracked_sleep,
    )

    assert rc == 0
    assert client.connects == 2 and len(sleeps) == 1
    assert client.max_active_handles == 1
    assert client.active_handles == 0
    assert events[:2] == [("close", 1), ("sleep", 0)]


def test_reconnect_closes_failed_connect_and_returns_false():
    client = _LeakyClient([False])
    adapter = ManualMT5Adapter(client)

    assert adapter.reconnect() is False
    assert client.connects == 1
    assert client.active_handles == 0
    assert client.close_calls == 2


def test_reconnect_cleans_up_raising_connect_and_propagates():
    import pytest

    client = _LeakyClient([TimeoutError("bridge")])
    adapter = ManualMT5Adapter(client)

    with pytest.raises(TimeoutError):
        adapter.reconnect()
    assert client.active_handles == 0
    assert client.close_calls == 2


class _DelayedModifyClient(_LeakyClient):
    def __init__(self, row):
        super().__init__([True])
        self.row = dict(row)
        self.pending = None
        self.sends = []
        self.checks = []
        self.order_check_result = {"retcode": 0}

    def account_info(self):
        return {"login": 12345, "server": "Demo", "currency": "USD"}

    def positions(self):
        return [dict(self.row)]

    def symbol_info(self, symbol):
        return {
            "name": symbol,
            "digits": 2,
            "point": 0.01,
            "trade_tick_size": 0.01,
            "trade_contract_size": 1,
            "volume_min": 0.01,
            "volume_max": 100,
            "volume_step": 0.01,
            "trade_mode": 4,
            "order_mode": 127,
            "filling_mode": 3,
        }

    def tick(self, symbol):
        return {
            "bid": self.row["price_current"],
            "ask": self.row["price_current"] + 0.1,
            "time_msc": int(NOW.timestamp() * 1000),
        }

    def constants(self):
        return {"POSITION_TYPE_BUY": 0, "POSITION_TYPE_SELL": 1}

    def execution_constants(self):
        return {"TRADE_ACTION_SLTP": 6}

    def order_check(self, request):
        self.checks.append(dict(request))
        return self.order_check_result

    def update_protection(self, request):
        self.sends.append(dict(request))
        self.pending = (request["sl"], request["tp"])
        raise TimeoutError("lost modify reply")

    def apply_delayed_readback(self):
        assert self.pending is not None
        sl, tp = self.pending
        self.pending = None
        self.row.update(sl=sl, tp=tp)


def test_unknown_modify_then_reconnect_and_delayed_readback_no_duplicate(
    tmp_path, monkeypatch
):
    db = tmp_path / "journal.db"
    initialize(db)
    client = _DelayedModifyClient(
        {
            "ticket": 17,
            "symbol": "XAUUSDm",
            "price_open": 3700.0,
            "sl": 3695.0,
            "tp": 3720.0,
            "price_current": 3704.0,
            "volume": 0.01,
            "type": 0,
            "magic": 0,
            "comment": "",
            "profit": 0.0,
        }
    )
    adapter = ManualMT5Adapter(client, clock=lambda: NOW)
    monkeypatch.setattr(
        adapter, "_validated_account", lambda: (client.account_info(), "demo-account")
    )

    def protect():
        return protect_once(
            db_path=db,
            broker=adapter,
            raw=dict(client.row),
            account_fingerprint="demo-account",
            owned_tickets=set(),
            owned_comments=set(),
            clock=lambda: NOW,
        )

    assert protect() == "UNKNOWN_MODIFY"
    assert len(client.sends) == 1 and client.pending == (3703.25, 3720.0)
    # The broker has not applied the delayed readback yet: no blind retry.
    assert protect() == "RECONCILE_REQUIRED"
    assert len(client.sends) == 1

    assert adapter.reconnect() is True
    client.apply_delayed_readback()
    client.row["price_current"] = 3704.0

    assert protect() == "HOLD"
    assert len(client.sends) == 1
    assert client.row["sl"] == 3703.25 and client.row["tp"] == 3720.0
    assert client.active_handles == 1 and client.max_active_handles == 1
    with session(db) as con:
        assert (
            con.execute("SELECT state FROM manual_sl_guard_v1").fetchone()[0]
            == "VERIFIED"
        )
