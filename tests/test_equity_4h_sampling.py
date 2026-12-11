"""Fixed UTC 4-hour equity/balance observations are broker-bound, not deal-triggered."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import cast

import pytest

from forex_ai.dashboard import server
from forex_ai.journal.db import initialize, session
from forex_ai.journal.equity_samples import read_equity_4h_series, record_equity_4h_sample
from forex_ai.journal.repository import insert_account
from forex_ai.risk.account_guard import account_fingerprint, bind_account
from forex_ai.risk import account_guard

UTC = timezone.utc
ACCOUNT_A = {"login": 501, "server": "test-a", "currency": "USC"}
ACCOUNT_B = {"login": 502, "server": "test-b", "currency": "USD"}


def ts(hour: int, minute: int = 0, day: int = 13) -> datetime:
    return datetime(2026, 11, day, hour, minute, tzinfo=UTC)


def sample(account, equity: float, balance: float):
    return dict(account, equity=equity, balance=balance, margin=0, margin_free=balance)


def test_broker_equity_moves_without_closed_trade_and_balance_remains_constant(tmp_path):
    db = tmp_path / "equity.db"
    initialize(db)
    bind_account(ACCOUNT_A, path=account_guard.DEFAULT_FINGERPRINT_PATH)
    assert record_equity_4h_sample(db, sample(ACCOUNT_A, 1000, 1000), observed_at_utc=ts(0, 2))
    assert record_equity_4h_sample(db, sample(ACCOUNT_A, 1015, 1000), observed_at_utc=ts(4, 1))
    assert record_equity_4h_sample(db, sample(ACCOUNT_A, 1028, 1018), observed_at_utc=ts(8, 2))
    with session(db) as con:
        payload = read_equity_4h_series(con, account_fingerprint(ACCOUNT_A), now_utc=ts(8, 3))
        assert con.execute("SELECT COUNT(*) FROM mt5_deals").fetchone()[0] == 0
    assert [(p["equity"], p["balance"]) for p in payload["sampled_points"]] == [
        (1000, 1000), (1015, 1000), (1028, 1018),
    ]
    assert [p["bucket_start_utc"] for p in payload["sampled_points"]] == [
        "2026-11-13T00:00:00Z", "2026-11-13T04:00:00Z", "2026-11-13T08:00:00Z",
    ]
    assert payload["sampling"]["interval_seconds"] == 4 * 3600
    assert payload["sampling"]["timezone"] == "UTC"
    assert payload["missing_buckets"] == []


def test_only_one_observed_sample_per_bucket_and_no_backfill_after_missed_boundary(tmp_path):
    db = tmp_path / "equity.db"
    initialize(db)
    bind_account(ACCOUNT_A, path=account_guard.DEFAULT_FINGERPRINT_PATH)
    assert record_equity_4h_sample(db, sample(ACCOUNT_A, 1001, 1000), observed_at_utc=ts(0, 4))
    assert not record_equity_4h_sample(db, sample(ACCOUNT_A, 9000, 9000), observed_at_utc=ts(0, 4))
    assert not record_equity_4h_sample(db, sample(ACCOUNT_A, 9999, 9999), observed_at_utc=ts(0, 6))
    assert not record_equity_4h_sample(db, sample(ACCOUNT_A, 9999, 9999), observed_at_utc=ts(12, 9))
    assert record_equity_4h_sample(db, sample(ACCOUNT_A, 1005, 1000), observed_at_utc=ts(16, 0))
    with session(db) as con:
        payload = read_equity_4h_series(con, account_fingerprint(ACCOUNT_A), now_utc=ts(16, 1))
    assert len(payload["sampled_points"]) == 2
    assert payload["sampled_points"][0]["equity"] == 1001
    assert payload["missing_buckets"] == [
        "2026-11-13T04:00:00Z", "2026-11-13T08:00:00Z", "2026-11-13T12:00:00Z",
    ]


def test_account_switch_unbound_or_invalid_readback_does_not_store(tmp_path):
    db = tmp_path / "equity.db"
    initialize(db)
    assert not record_equity_4h_sample(db, sample(ACCOUNT_A, 1000, 1000), observed_at_utc=ts(0))
    bind_account(ACCOUNT_A, path=account_guard.DEFAULT_FINGERPRINT_PATH)
    assert not record_equity_4h_sample(db, sample(ACCOUNT_B, 1000, 1000), observed_at_utc=ts(0))
    for bad in (dict(sample(ACCOUNT_A, 1, 1), equity=float("nan")),
                dict(sample(ACCOUNT_A, 1, 1), balance=float("inf")),
                dict(ACCOUNT_A, balance=None, equity=1),
                dict(ACCOUNT_A, balance=1, equity=None)):
        assert not record_equity_4h_sample(db, bad, observed_at_utc=ts(0))
    assert record_equity_4h_sample(db, sample(ACCOUNT_A, -50, 0), observed_at_utc=ts(0))
    with pytest.raises(ValueError, match="TIMEZONE"):
        record_equity_4h_sample(db, sample(ACCOUNT_A, 1, 1),
                                observed_at_utc=datetime(2026, 11, 13, 4))
    with session(db) as con:
        assert con.execute("SELECT count(*) FROM equity_4h_samples_v1").fetchone()[0] == 1
        assert not read_equity_4h_series(con, account_fingerprint(ACCOUNT_B), now_utc=ts(0))["sampled_points"]


def test_late_or_future_observation_never_claims_old_four_hour_bucket(tmp_path):
    db = tmp_path / "equity.db"
    initialize(db)
    bind_account(ACCOUNT_A, path=account_guard.DEFAULT_FINGERPRINT_PATH)
    for time in (ts(3, 59), ts(4, 5), ts(8, 7), ts(0, 12)):
        assert not record_equity_4h_sample(db, sample(ACCOUNT_A, 1010, 1000),
                                            observed_at_utc=time)
    assert record_equity_4h_sample(db, sample(ACCOUNT_A, 1010, 1000), observed_at_utc=ts(4, 4))
    with session(db) as con:
        pts = read_equity_4h_series(con, account_fingerprint(ACCOUNT_A), now_utc=ts(5))["sampled_points"]
    assert len(pts) == 1
    assert pts[0]["bucket_start_utc"] == "2026-11-13T04:00:00Z"
    assert pts[0]["captured_at_utc"] == "2026-11-13T04:04:00Z"


def test_account_scoped_api_no_fallback_to_other_account_or_unbound_rows(tmp_path, monkeypatch):
    from types import SimpleNamespace
    db = tmp_path / "equity.db"
    initialize(db)
    bind_account(ACCOUNT_A, path=account_guard.DEFAULT_FINGERPRINT_PATH)
    record_equity_4h_sample(db, sample(ACCOUNT_A, 1000, 1000), observed_at_utc=ts(0))
    # Legacy snapshots for B must never appear in the A chart even if inserted later.
    insert_account(db, sample(ACCOUNT_B, 4000, 4000))
    monkeypatch.setattr(server, "load_runtime_config", lambda: SimpleNamespace(db_path=db))
    monkeypatch.setattr(server.LIVE_ACCOUNT, "snapshot", lambda: {
        "state": "LIVE", "bound": True, "identity": ACCOUNT_A,
    })
    data = server.read_equity_history(now_utc=ts(4, 8))
    assert len(data["sampled_points"]) == 1
    assert data["sampled_points"][0]["equity"] == 1000
    assert data["missing_buckets"] == ["2026-11-13T04:00:00Z"]
    monkeypatch.setattr(server.LIVE_ACCOUNT, "snapshot", lambda: {
        "state": "STALE", "bound": False,
    })
    data = server.read_equity_history(now_utc=ts(4, 8))
    # Offline historical samples remain visible, strictly under the owner's
    # persisted bound fingerprint; the latest B journal row is never reused.
    assert len(data["sampled_points"]) == 1
    assert data["sampled_points"][0]["equity"] == 1000
    assert data["points"] == []
    assert data["trades"] == []
    assert data["sampling"]["account_state"] == "HISTORICAL_ONLY"
    monkeypatch.setattr(account_guard, "DEFAULT_FINGERPRINT_PATH", tmp_path / "no-binding")
    data = server.read_equity_history(now_utc=ts(4, 8))
    assert data["sampled_points"] == []
    assert data["trades"] == []
    assert data["sampling"]["state"] == "ACCOUNT_UNAVAILABLE"


def test_uninitialized_sampling_table_fails_closed_without_deal_fallback(tmp_path, monkeypatch):
    from types import SimpleNamespace
    db = tmp_path / "db.sqlite"
    initialize(db)
    bind_account(ACCOUNT_A, path=account_guard.DEFAULT_FINGERPRINT_PATH)
    monkeypatch.setattr(server, "load_runtime_config", lambda: SimpleNamespace(db_path=db))
    monkeypatch.setattr(server.LIVE_ACCOUNT, "snapshot", lambda: {
        "state": "LIVE", "bound": True, "identity": ACCOUNT_A,
    })
    with session(db) as con:
        con.execute("DROP TABLE equity_4h_samples_v1")
    result = server.read_equity_history(now_utc=ts(8))
    assert result["sampling"]["state"] == "SAMPLING_UNAVAILABLE"
    assert result["sampled_points"] == []


def test_real_observer_readback_writes_samples_even_when_market_blocks_entries(tmp_path, monkeypatch):
    """The observer owns capture, not the trading engine or closed-trades worker."""
    from types import SimpleNamespace
    from unittest.mock import Mock
    from forex_ai.runtime import observer

    db = tmp_path / "observer.db"
    initialize(db)
    bind_account(ACCOUNT_A, path=account_guard.DEFAULT_FINGERPRINT_PATH)
    account = sample(ACCOUNT_A, 1015, 1000)
    client = Mock()
    client.terminal_info.return_value = {"connected": True}
    outcome = SimpleNamespace(
        raw_account=account, broker_state=SimpleNamespace(account=SimpleNamespace(captured_at_utc=ts(4, 2))),
        raw_positions=(), raw_deals=(), raw_orders=(), history_window=None,
        safety=None, ready=False, state=SimpleNamespace(value="BLOCKED"), reason="MARKET_OFF_SESSION",
    )
    coordinator = Mock()
    coordinator.sync_once.return_value = outcome
    coordinator.backoff.delay.return_value = 1
    monkeypatch.setattr(observer, "MT5Client", lambda cfg: client)
    monkeypatch.setattr(observer, "MT5ResyncCoordinator", lambda **kw: coordinator)
    monkeypatch.setattr(observer, "ensure_disk_headroom", lambda *args, **kw: None)
    monkeypatch.setattr(observer, "prune_database_records", lambda *args: None)
    monkeypatch.setattr(observer.signal, "signal", lambda *args: None)
    monkeypatch.setattr(observer, "datetime", SimpleNamespace(now=lambda tz: ts(4, 2)))
    for name in ("insert_position_snapshots", "trace_external_positions", "upsert_mt5_deals",
                 "audit_mt5_deals", "sync_trades_from_deals", "upsert_mt5_orders"):
        monkeypatch.setattr(observer, name, lambda *args, **kw: None)
    monkeypatch.setattr(observer.time, "sleep", Mock(side_effect=RuntimeError("cycle finished")))
    with pytest.raises(RuntimeError, match="cycle finished"):
        observer.run_observer(cast(observer.RuntimeConfig, SimpleNamespace(db_path=db, symbols=("XAUUSD",), poll_seconds=1)))
    with session(db) as con:
        rows = con.execute("SELECT balance,equity,captured_at_utc FROM equity_4h_samples_v1").fetchall()
    assert [(row["balance"], row["equity"], row["captured_at_utc"]) for row in rows] == [
        (1000, 1015, "2026-11-13T04:02:00Z")
    ]
    client.order_send.assert_not_called()
    coordinator.close.assert_called_once()


def test_existing_live_account_worker_captures_without_market_ready(tmp_path, monkeypatch):
    """Reuses the already running read-only account worker if market bars are unavailable."""
    from unittest.mock import Mock
    from forex_ai.dashboard import live_account
    from types import SimpleNamespace
    db = tmp_path / "live.db"
    initialize(db)
    bind_account(ACCOUNT_A, path=account_guard.DEFAULT_FINGERPRINT_PATH)
    client = Mock()
    client.connect.return_value = True
    cache = live_account.LiveAccountCache(poll_seconds=3)
    monkeypatch.setattr(live_account, "load_runtime_config", lambda: SimpleNamespace(db_path=db))
    monkeypatch.setattr(live_account, "MT5Client", lambda cfg: client)
    monkeypatch.setattr(live_account, "broker_financial_snapshot", lambda client: {
        "identity": ACCOUNT_A, "balance": 1000, "equity": 1015,
        "observed_at": ts(4, 2).isoformat(),
        "latency_ms": {name: 1 for name in ("account_info", "history_deals", "positions", "total")},
    })
    monkeypatch.setattr(cache.stop_event, "wait", lambda duration: cache.stop_event.set())
    cache.run()
    with session(db) as con:
        rows = con.execute("SELECT source,equity,balance FROM equity_4h_samples_v1").fetchall()
    assert [(r["source"], r["equity"], r["balance"]) for r in rows] == [
        ("live_account", 1015, 1000),
    ]
    client.order_send.assert_not_called()
    client.close.assert_called_once()
    assert cache.last_error is None


def test_live_broker_sampling_write_failure_does_not_disable_existing_financial_feed(tmp_path, monkeypatch):
    import sqlite3
    from unittest.mock import Mock
    from forex_ai.dashboard import live_account
    from types import SimpleNamespace
    db = tmp_path / "live.db"
    initialize(db)
    bind_account(ACCOUNT_A, path=account_guard.DEFAULT_FINGERPRINT_PATH)
    client = Mock()
    client.connect.return_value = True
    cache = live_account.LiveAccountCache(poll_seconds=3)
    monkeypatch.setattr(live_account, "load_runtime_config", lambda: SimpleNamespace(db_path=db))
    monkeypatch.setattr(live_account, "MT5Client", lambda cfg: client)
    monkeypatch.setattr(live_account, "broker_financial_snapshot", lambda client: {
        "identity": ACCOUNT_A, "balance": 1000, "equity": 1015,
        "observed_at": ts(4, 2).isoformat(),
        "latency_ms": {name: 1 for name in ("account_info", "history_deals", "positions", "total")},
    })
    monkeypatch.setattr(live_account, "record_equity_4h_sample", lambda *a, **k:
                        (_ for _ in ()).throw(sqlite3.OperationalError("injected-write-failure")))
    monkeypatch.setattr(cache.stop_event, "wait", lambda duration: cache.stop_event.set())
    cache.run()
    assert cache.latest is not None and cache.latest["equity"] == 1015
    assert cache.last_error is None
    assert cache.last_sampling_error == "OperationalError"


def test_offline_bound_history_survives_latest_broker_disconnection(tmp_path, monkeypatch):
    from types import SimpleNamespace
    db = tmp_path / "offline.db"
    initialize(db)
    bind_account(ACCOUNT_A, path=account_guard.DEFAULT_FINGERPRINT_PATH)
    insert_account(db, sample(ACCOUNT_A, 1000, 1000))
    assert record_equity_4h_sample(db, sample(ACCOUNT_A, 1015, 1000), observed_at_utc=ts(4, 1))
    monkeypatch.setattr(server, "load_runtime_config", lambda: SimpleNamespace(db_path=db))
    monkeypatch.setattr(server.LIVE_ACCOUNT, "snapshot", lambda: {"state": "UNAVAILABLE"})
    result = server.read_equity_history(now_utc=ts(8, 8))
    assert result["sampled_points"][0]["equity"] == 1015
    assert len(result["points"]) == 1
    assert result["sampling"]["account_state"] == "HISTORICAL_ONLY"
    # Invalid persistent binding cannot leak data from the legacy history fallback.
    account_guard.DEFAULT_FINGERPRINT_PATH.write_text("not-a-valid-fingerprint")
    invalid = server.read_equity_history(now_utc=ts(8, 8))
    assert invalid["sampled_points"] == []
    assert invalid["points"] == []
    assert invalid["trades"] == []
    assert invalid["sampling"]["state"] == "ACCOUNT_UNAVAILABLE"
