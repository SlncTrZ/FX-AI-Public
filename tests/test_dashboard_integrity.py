"""Dashboard-only nonblocking SQLite integrity sampling (AI-OPS-03)."""
from __future__ import annotations

import os
import sqlite3
import threading
import time
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from forex_ai.dashboard import db_integrity, server
from forex_ai.journal.db import initialize
from forex_ai.journal.integration_repository import (
    TradingControlState,
    save_trading_control,
)

UNKNOWN = "DB_INTEGRITY_UNKNOWN"
STALE = "DB_INTEGRITY_STALE"
FAILED = "DB_INTEGRITY_FAILED"


class ManualClock:
    def __init__(self, now: float = 1000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def _wait_until(predicate, timeout: float = 3.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(0.005)
    return predicate()


def _wait_state(sampler, db, state: str, *, timeout: float = 3.0):
    box = {}

    def check():
        snap = sampler.observe(db)
        if snap.state == state:
            box["snap"] = snap
            return snap
        return None

    assert _wait_until(check, timeout), f"state did not become {state}: {box.get('snap')}"
    return box["snap"]


def test_first_observe_is_nonblocking_unknown_and_starts_one_daemon_scan(tmp_path):
    db = tmp_path / "integrity.db"
    db.write_bytes(b"fixture")
    entered, release = threading.Event(), threading.Event()
    calls: list[float] = []
    observed: dict[str, object] = {}
    clock = ManualClock()

    def scanner(path):
        calls.append(clock())
        observed["path"] = path
        observed["thread"] = threading.current_thread()
        entered.set()
        assert release.wait(3)
        return "ok"

    sampler = db_integrity.IntegritySampler(
        ttl_seconds=300, backoff_seconds=30, max_backoff_seconds=600,
        clock=clock, scanner=scanner,
    )
    started = time.monotonic()
    first = sampler.observe(db)
    assert time.monotonic() - started < 0.5
    assert first.state == first.db_integrity == "unknown"
    assert first.healthy is False and first.reason == UNKNOWN
    assert entered.wait(3)
    assert len(calls) == 1
    thread = observed["thread"]
    assert isinstance(thread, threading.Thread)
    assert thread is not threading.current_thread()
    assert thread.daemon is True

    repeated = [sampler.observe(db) for _ in range(12)]
    assert all(s.state == "unknown" and s.reason == UNKNOWN and not s.healthy for s in repeated)
    assert len(calls) == 1

    release.set()
    ok = _wait_state(sampler, db, "ok")
    assert ok.healthy is True and ok.reason is None and ok.db_integrity == "ok"
    assert len(calls) == 1


def test_ttl_marks_stale_while_one_background_refresh_runs(tmp_path):
    db = tmp_path / "ttl.db"
    db.write_bytes(b"fixture")
    entered, release = threading.Event(), threading.Event()
    calls: list[float] = []
    clock = ManualClock()

    def scanner(path):
        n = len(calls)
        calls.append(clock())
        if n == 1:
            entered.set()
            assert release.wait(3)
        return "ok"

    sampler = db_integrity.IntegritySampler(
        ttl_seconds=300, backoff_seconds=30, max_backoff_seconds=600,
        clock=clock, scanner=scanner,
    )
    sampler.observe(db)
    assert _wait_state(sampler, db, "ok").healthy
    assert len(calls) == 1

    clock.advance(299.0)
    still_ok = sampler.observe(db)
    assert still_ok.state == "ok" and still_ok.healthy and len(calls) == 1

    clock.advance(1.0)
    stale = sampler.observe(db)
    assert stale.state == stale.db_integrity == "stale"
    assert stale.healthy is False and stale.reason == STALE
    assert entered.wait(3)
    assert len(calls) == 2
    assert calls[1] == clock.now

    repeated = [sampler.observe(db) for _ in range(8)]
    assert all(s.state == "stale" and s.reason == STALE and not s.healthy for s in repeated)
    assert len(calls) == 2

    release.set()
    refreshed = _wait_state(sampler, db, "ok")
    assert refreshed.healthy and refreshed.reason is None and len(calls) == 2


def test_failure_backoff_keeps_explicit_failed_reason_until_recovery(tmp_path):
    db = tmp_path / "fail.db"
    db.write_bytes(b"fixture")
    retry_entered, retry_release = threading.Event(), threading.Event()
    calls: list[float] = []
    clock = ManualClock()

    def scanner(path):
        n = len(calls)
        calls.append(clock())
        if n == 0:
            return "*** in database main ***"
        if n == 1:
            retry_entered.set()
            assert retry_release.wait(3)
            return "corrupt"
        return "ok"

    sampler = db_integrity.IntegritySampler(
        ttl_seconds=300, backoff_seconds=30, max_backoff_seconds=45,
        clock=clock, scanner=scanner,
    )
    sampler.observe(db)
    failed = _wait_state(sampler, db, "failed")
    assert failed.healthy is False and failed.reason == FAILED and failed.db_integrity == "failed"
    assert failed.consecutive_failures == 1 and len(calls) == 1

    clock.advance(29.0)
    hidden = [sampler.observe(db) for _ in range(4)]
    assert all(s.state == "failed" and s.reason == FAILED and not s.healthy for s in hidden)
    assert all(s.consecutive_failures == 1 for s in hidden)
    assert len(calls) == 1

    clock.advance(1.0)
    during_retry = sampler.observe(db)
    assert during_retry.state == "failed" and during_retry.reason == FAILED
    assert retry_entered.wait(3)
    assert len(calls) == 2
    assert calls[1] == clock.now
    still_failed = [sampler.observe(db) for _ in range(4)]
    assert all(s.state == "failed" and s.reason == FAILED and not s.healthy for s in still_failed)
    assert len(calls) == 2
    retry_release.set()
    second = _wait_until(
        lambda: (s := sampler.observe(db)).consecutive_failures == 2 and s
    )
    assert second and second.state == "failed" and second.reason == FAILED
    assert len(calls) == 2

    # Exponential backoff capped at max_backoff_seconds (30 * 2 = 60 -> cap 45).
    clock.advance(44.0)
    assert sampler.observe(db).state == "failed" and len(calls) == 2
    clock.advance(1.0)
    third = sampler.observe(db)
    assert third.state == "failed" and third.reason == FAILED
    recovered = _wait_state(sampler, db, "ok")
    assert recovered.healthy is True and recovered.reason is None
    assert recovered.consecutive_failures == 0
    assert len(calls) == 3 and calls[2] == clock.now


def test_scanner_exception_is_failed_not_swallowed(tmp_path):
    db = tmp_path / "error.db"
    db.write_bytes(b"fixture")

    def scanner(path):
        raise sqlite3.DatabaseError("malformed fixture")

    sampler = db_integrity.IntegritySampler(
        ttl_seconds=300, backoff_seconds=30, max_backoff_seconds=600,
        clock=ManualClock(), scanner=scanner,
    )
    first = sampler.observe(db)
    assert first.state == "unknown" and first.reason == UNKNOWN
    failed = _wait_state(sampler, db, "failed")
    assert failed.healthy is False and failed.reason == FAILED


def test_missing_db_is_unknown_healthy_false_without_spawning_worker(tmp_path):
    db = tmp_path / "absent.db"
    sampler = db_integrity.IntegritySampler(clock=ManualClock())
    snap = sampler.observe(db)
    assert snap.state == "unknown" and snap.reason == UNKNOWN and snap.healthy is False
    assert sampler._states and next(iter(sampler._states.values())).worker_active is False


def test_missing_then_created_db_starts_scan_and_missing_again_invalidates(tmp_path):
    db = tmp_path / "appears.db"
    clock = ManualClock()
    clock.now = 0.0
    worker_release = threading.Event()
    started = threading.Event()
    calls: list[int] = []

    def scanner(path):
        calls.append(1)
        started.set()
        assert worker_release.wait(3)
        return "ok"

    sampler = db_integrity.IntegritySampler(
        ttl_seconds=300, backoff_seconds=30, max_backoff_seconds=600,
        clock=clock, scanner=scanner,
    )
    # clock at 0 verifies a fresh ok at t=0 is not misread as stale.
    missing = sampler.observe(db)
    assert missing.state == "unknown" and missing.reason == UNKNOWN and not calls
    db.write_bytes(b"created")
    created = sampler.observe(db)
    assert created.state == "unknown" and created.reason == UNKNOWN
    assert started.wait(3)
    worker_release.set()
    ok = _wait_state(sampler, db, "ok")
    assert ok.healthy and ok.age_seconds == 0.0 and len(calls) == 1
    # A fresh-baseline ok remains healthy immediately after completion.
    assert sampler.observe(db).state == "ok"

    # Disappearance invalidates the old successful result; recreate stays unknown/not ok.
    db.unlink()
    gone = sampler.observe(db)
    assert gone.state == "unknown" and gone.reason == UNKNOWN and gone.healthy is False
    db.write_bytes(b"recreated")
    again = sampler.observe(db)
    assert again.state == "unknown" and again.reason == UNKNOWN and again.healthy is False
    assert _wait_state(sampler, db, "ok").healthy
    assert len(calls) == 2


def test_two_databases_scan_independently_one_worker_each(tmp_path):
    first_db, second_db = tmp_path / "first.db", tmp_path / "second.db"
    first_db.write_bytes(b"first")
    second_db.write_bytes(b"second")
    release_events = {first_db.name: threading.Event(), second_db.name: threading.Event()}
    started_events = {first_db.name: threading.Event(), second_db.name: threading.Event()}
    active_per_name: dict[str, int] = {}
    overlap = False
    lock = threading.Lock()

    def scanner(path):
        nonlocal overlap
        with lock:
            active_per_name[path.name] = active_per_name.get(path.name, 0) + 1
            if active_per_name[path.name] > 1:
                overlap = True
        try:
            started_events[path.name].set()
            assert release_events[path.name].wait(3)
            return "ok"
        finally:
            with lock:
                active_per_name[path.name] -= 1

    sampler = db_integrity.IntegritySampler(
        ttl_seconds=300, backoff_seconds=30, max_backoff_seconds=600,
        clock=ManualClock(), scanner=scanner,
    )
    assert sampler.observe(first_db).state == "unknown"
    assert sampler.observe(second_db).state == "unknown"
    assert started_events[first_db.name].wait(3)
    assert started_events[second_db.name].wait(3)
    for _ in range(4):
        assert sampler.observe(first_db).state == "unknown"
        assert sampler.observe(second_db).state == "unknown"
    release_events[first_db.name].set()
    assert _wait_state(sampler, first_db, "ok").healthy
    assert sampler.observe(second_db).state == "unknown"
    release_events[second_db.name].set()
    assert _wait_state(sampler, second_db, "ok").healthy
    assert not overlap


def test_backoff_delay_overflow_guard_and_production_defaults():
    sampler = db_integrity.IntegritySampler()
    assert (sampler.ttl_seconds, sampler.backoff_seconds, sampler.max_backoff_seconds) == (
        300.0, 30.0, 600.0)
    assert db_integrity._backoff_delay(1, 30.0, 600.0) == 30.0
    assert db_integrity._backoff_delay(2, 30.0, 600.0) == 60.0
    assert db_integrity._backoff_delay(10_000, 30.0, 600.0) == 600.0


def test_scanner_failure_backoff_preserved_across_ttl_expired_cached_age(tmp_path):
    # Even if a fresh observe races with a completion, an old failure is never
    # replaced by 'ok' without a real new scanner result.
    db = tmp_path / "no-hide.db"
    db.write_bytes(b"fixture")
    hold_enter, hold_release = threading.Event(), threading.Event()
    hold = {"on": True}
    results = iter(["corrupt", "ok"])
    clock = ManualClock()

    def scanner(path):
        if hold["on"]:
            hold_enter.set()
            assert hold_release.wait(3)
            hold["on"] = False
        return next(results)

    sampler = db_integrity.IntegritySampler(
        ttl_seconds=300, backoff_seconds=30, max_backoff_seconds=600,
        clock=clock, scanner=scanner,
    )
    sampler.observe(db)
    assert hold_enter.wait(3)
    unknown = sampler.observe(db)
    assert unknown.state == "unknown" and unknown.reason == UNKNOWN and not unknown.healthy
    hold_release.set()
    failed = _wait_state(sampler, db, "failed")
    assert failed.healthy is False and failed.reason == FAILED
    # TTL expiry must NOT rewrite an explicit failure into a stale/'ok' state.
    clock.advance(10_000.0)
    clock.advance(-10_000.0)
    before_due = sampler.observe(db)
    assert before_due.state == "failed" and before_due.reason == FAILED
    clock.advance(10_000.0)
    retry = sampler.observe(db)
    assert retry.state == "failed" and retry.reason == FAILED
    assert _wait_state(sampler, db, "ok").healthy


def test_mtime_change_does_not_invalidate_but_db_replacement_preserves_mtime_invalidates(tmp_path):
    db = tmp_path / "replace.db"
    db.write_bytes(b"old")
    old_stat = db.stat()
    second_entered, second_release = threading.Event(), threading.Event()
    calls = 0
    clock = ManualClock()

    def scanner(path):
        nonlocal calls
        calls += 1
        if calls == 2:
            second_entered.set()
            assert second_release.wait(3)
        return "ok"

    sampler = db_integrity.IntegritySampler(
        ttl_seconds=300, backoff_seconds=30, max_backoff_seconds=600,
        clock=clock, scanner=scanner,
    )
    sampler.observe(db)
    assert _wait_state(sampler, db, "ok").healthy and calls == 1

    # Changing mtime alone is not replacement: cached integrity stays valid.
    os.utime(db, ns=(old_stat.st_atime_ns, old_stat.st_mtime_ns + 10_000_000_000))
    assert db.stat().st_mtime_ns != old_stat.st_mtime_ns
    mtime_only = sampler.observe(db)
    assert mtime_only.state == "ok" and mtime_only.healthy and calls == 1

    replacement = tmp_path / "replacement.db"
    replacement.write_bytes(b"new")
    os.utime(replacement, ns=(old_stat.st_atime_ns, old_stat.st_mtime_ns))
    os.replace(replacement, db)
    new_stat = db.stat()
    assert new_stat.st_mtime_ns == old_stat.st_mtime_ns
    assert (new_stat.st_dev, new_stat.st_ino) != (old_stat.st_dev, old_stat.st_ino)

    invalidated = sampler.observe(db)
    assert invalidated.state == "unknown" and invalidated.reason == UNKNOWN
    assert invalidated.healthy is False
    assert second_entered.wait(3)
    assert calls == 2
    repeated = [sampler.observe(db) for _ in range(4)]
    assert all(s.state == "unknown" and s.reason == UNKNOWN and not s.healthy for s in repeated)
    assert calls == 2
    second_release.set()
    fresh = _wait_state(sampler, db, "ok")
    assert fresh.healthy and fresh.reason is None and calls == 2


@pytest.mark.parametrize("old_result", ["ok", "corrupt"])
def test_inflight_old_scan_result_is_discarded_after_db_replacement(tmp_path, old_result):
    db = tmp_path / "inflight.db"
    db.write_bytes(b"old")
    old_stat = db.stat()
    first_entered, first_release = threading.Event(), threading.Event()
    second_entered, second_release = threading.Event(), threading.Event()
    calls: list[int] = []
    active = 0
    overlap = False
    clock = ManualClock()

    def scanner(path):
        nonlocal active, overlap
        active += 1
        if active > 1:
            overlap = True
        try:
            n = len(calls)
            calls.append(n)
            if n == 0:
                first_entered.set()
                assert first_release.wait(3)
                return old_result
            second_entered.set()
            assert second_release.wait(3)
            return "ok"
        finally:
            active -= 1

    sampler = db_integrity.IntegritySampler(
        ttl_seconds=300, backoff_seconds=30, max_backoff_seconds=600,
        clock=clock, scanner=scanner,
    )
    sampler.observe(db)
    assert first_entered.wait(3)
    assert len(calls) == 1

    replacement = tmp_path / "inflight-new.db"
    replacement.write_bytes(b"new")
    os.utime(replacement, ns=(old_stat.st_atime_ns, old_stat.st_mtime_ns))
    os.replace(replacement, db)
    assert db.stat().st_ino != old_stat.st_ino
    while_old_running = sampler.observe(db)
    assert while_old_running.state == "unknown" and while_old_running.reason == UNKNOWN
    assert len(calls) == 1

    first_release.set()

    # The old scan's ok/failure belongs to the old inode and must be discarded;
    # only a new scan of the replacement may make it healthy or failed.
    def second_started():
        snap = sampler.observe(db)
        assert snap.reason != FAILED
        return second_entered.is_set()

    assert _wait_until(second_started, timeout=3)
    assert len(calls) == 2 and not overlap
    during_second = [sampler.observe(db) for _ in range(6)]
    assert all(s.state == "unknown" and s.reason == UNKNOWN and not s.healthy for s in during_second)
    assert len(calls) == 2 and not overlap
    second_release.set()
    fresh = _wait_state(sampler, db, "ok")
    assert fresh.healthy and fresh.reason is None
    assert len(calls) == 2 and not overlap


def _status_fixture(tmp_path, monkeypatch, sampler, clock):
    from forex_ai.runtime import ops

    db = tmp_path / "dashboard-integrity.db"
    initialize(db)
    with sqlite3.connect(db) as con:
        con.execute(
            "INSERT INTO runtime_heartbeats(timestamp_utc,health_state,reason,payload_json) VALUES(?,?,?,?)",
            (datetime.now(UTC).isoformat(), "HEALTHY", "fixture", "{}"),
        )
    save_trading_control(db, TradingControlState(False, None, True, True, "OWNER_CONTROL_TRUTH"))
    monkeypatch.setattr(server, "load_runtime_config", lambda: SimpleNamespace(db_path=db))
    monkeypatch.setattr(server, "read_services", list)
    monkeypatch.setattr(server, "load_execution_enabled", lambda: True)
    monkeypatch.setattr(server, "_risk_summary", dict)
    monkeypatch.setattr(server, "_release_info", dict)
    monkeypatch.setattr(server, "INTEGRITY_SAMPLER", sampler)
    monkeypatch.setattr(ops, "disk_usage", lambda _: SimpleNamespace(free=10**12))
    monkeypatch.setattr(server.LIVE_ACCOUNT, "snapshot", lambda: {
        "state": "LIVE", "source": "MT5_DIRECT", "mode": "DEMO", "bound": True,
        "age_seconds": 0.2, "balance": 1000.0, "equity": 1000.0, "margin": 0.0,
        "free_margin": 1000.0, "currency": "USD", "floating_pnl": 0.0,
        "realized_pnl_utc_day": 0.0, "realized_pnl_session": 0.0,
        "session_pnl_state": "AVAILABLE", "latency_ms": {"total": 1.0},
        "latency_window_ms": {"sample_count": 1},
    })
    return db


def test_read_status_uses_nonblocking_dashboard_sampling_and_preserves_control(tmp_path, monkeypatch):
    real_assess = server.assess_runtime_health
    health_kwargs: list[dict] = []

    def assess_spy(db_path, **kwargs):
        health_kwargs.append(dict(kwargs))
        return real_assess(db_path, **kwargs)

    monkeypatch.setattr(server, "assess_runtime_health", assess_spy)
    entered, release = threading.Event(), threading.Event()
    calls: list[float] = []
    clock = ManualClock()
    mode = {"value": "corrupt"}
    hold: dict[str, tuple[threading.Event, threading.Event] | None] = {"events": None}

    def scanner(path):
        calls.append(clock())
        if len(calls) == 1:
            entered.set()
            assert release.wait(3)
            return "ok"
        events = hold["events"]
        if events is not None:
            events[0].set()
            assert events[1].wait(3)
        return mode["value"]

    sampler = db_integrity.IntegritySampler(
        ttl_seconds=300, backoff_seconds=30, max_backoff_seconds=600,
        clock=clock, scanner=scanner,
    )
    db = _status_fixture(tmp_path, monkeypatch, sampler, clock)
    expected_control = {
        "armed": False, "kill_switch": True, "maintenance": True,
        "reason": "OWNER_CONTROL_TRUTH", "entries_allowed_by_control": False,
        "execution_enabled": True,
    }

    unknown = server.read_status()
    assert unknown["health"]["healthy"] is False
    assert unknown["account"]["financial_state"] == "LIVE"
    assert unknown["infrastructure"] == "DEGRADED"
    assert unknown["health"]["db_integrity"] == "unknown"
    assert UNKNOWN in unknown["health"]["reasons"]
    assert {k: unknown["control"][k] for k in expected_control} == expected_control
    assert entered.wait(3)
    assert health_kwargs and all(kw.get("include_integrity_check") is False for kw in health_kwargs)

    release.set()
    ok = _wait_until(lambda: (s := server.read_status())["health"]["db_integrity"] == "ok" and s)
    assert ok and ok["health"]["healthy"] is True
    assert ok["account"]["financial_state"] == "LIVE"
    assert ok["infrastructure"] == "RUNNING"
    assert not any(r.startswith("DB_INTEGRITY_") for r in ok["health"]["reasons"])
    assert {k: ok["control"][k] for k in expected_control} == expected_control
    assert len(calls) == 1

    # TTL expiry: the old ok is never presented as fresh; the refresh fails explicitly.
    # Hold the background refresh so the stale window stays observable on a fast fake scan.
    refresh_entered, refresh_release = threading.Event(), threading.Event()
    hold["events"] = (refresh_entered, refresh_release)
    clock.advance(300.0)
    stale = server.read_status()
    assert refresh_entered.wait(3)
    assert stale["health"]["healthy"] is False
    assert stale["infrastructure"] == "DEGRADED"
    assert stale["health"]["db_integrity"] == "stale"
    assert STALE in stale["health"]["reasons"]
    assert stale["health"]["db_integrity"] != "ok"
    assert {k: stale["control"][k] for k in expected_control} == expected_control
    refresh_release.set()

    failed = _wait_state(sampler, db, "failed")
    assert failed.healthy is False and failed.reason == FAILED and len(calls) == 2
    for _ in range(3):
        status = server.read_status()
        assert status["health"]["healthy"] is False
        assert status["health"]["db_integrity"] == "failed"
        assert FAILED in status["health"]["reasons"]
        assert {k: status["control"][k] for k in expected_control} == expected_control
        assert status["account"]["financial_state"] == "LIVE"
    assert len(calls) == 2

    # Recovery after backoff restores health without touching live control truth.
    mode["value"] = "ok"
    clock.advance(30.0)
    retrying = server.read_status()
    assert retrying["health"]["healthy"] is False
    assert retrying["health"]["db_integrity"] == "failed"
    assert FAILED in retrying["health"]["reasons"]
    recovered = _wait_until(lambda: (s := server.read_status())["health"]["db_integrity"] == "ok" and s)
    assert recovered and recovered["health"]["healthy"] is True
    assert recovered["infrastructure"] == "RUNNING"
    assert {k: recovered["control"][k] for k in expected_control} == expected_control
    assert ok["health"]["db_integrity"] == "ok"
    assert health_kwargs and all(kw.get("include_integrity_check") is False for kw in health_kwargs)


def test_sqlite_quick_check_failure_through_read_status_is_explicit(tmp_path, monkeypatch):
    real_scanner = db_integrity._quick_check
    monkeypatch.setattr(db_integrity, "_quick_check", lambda path: "*** in database main ***")
    sampler = db_integrity.IntegritySampler(
        ttl_seconds=300, backoff_seconds=30, max_backoff_seconds=600,
        clock=ManualClock(),
    )
    db = _status_fixture(tmp_path, monkeypatch, sampler, ManualClock())
    assert sampler.observe(db).state == "unknown"
    failed_status = _wait_until(
        lambda: (s := server.read_status())["health"]["db_integrity"] == "failed" and s
    )
    assert failed_status and failed_status["health"]["healthy"] is False
    assert FAILED in failed_status["health"]["reasons"]
    assert db.exists() and real_scanner is not None


def test_arm_preflight_keeps_default_integrity_check_and_never_uses_dashboard_sampler(
    tmp_path, monkeypatch,
):
    from forex_ai.dashboard import control
    from forex_ai.runtime import ops

    db = tmp_path / "arm.db"
    initialize(db)
    with sqlite3.connect(db) as con:
        con.execute(
            "INSERT INTO runtime_heartbeats(timestamp_utc,health_state,reason,payload_json) VALUES(?,?,?,?)",
            (datetime.now(UTC).isoformat(), "HEALTHY", "fixture", "{}"),
        )
    monkeypatch.setattr(control, "load_runtime_config", lambda: SimpleNamespace(db_path=db, symbols=("XAUUSD",)))
    monkeypatch.setattr(control, "_fresh_account", lambda: ({}, "DEMO"))
    monkeypatch.setattr(control, "load_execution_enabled", lambda: True)
    monkeypatch.setattr(control, "load_trading_control", lambda _: SimpleNamespace(
        armed=False, kill_switch=False, maintenance_mode=False,
        arm_expires_at_utc=None, reason="fixture", allows_new_entries=lambda **kw: False))
    monkeypatch.setattr(control, "load_risk_profile", lambda: SimpleNamespace(enabled=True, kill_switch=False))
    monkeypatch.setattr(ops, "disk_usage", lambda _: SimpleNamespace(free=10**12))

    real_health = ops.assess_runtime_health
    calls: list[dict] = []

    def health_spy(db_path, **kwargs):
        calls.append(dict(kwargs))
        return real_health(db_path, **kwargs)

    monkeypatch.setattr(control, "assess_runtime_health", health_spy)
    monkeypatch.setattr(db_integrity.INTEGRITY_SAMPLER, "observe",
                        lambda *a, **k: pytest.fail("arm preflight touched dashboard sampler"))

    report = control.arm_preflight()
    assert report.ready is True, report.reasons
    assert calls and "include_integrity_check" not in calls[0]
    assert "DB_INTEGRITY_UNKNOWN" not in report.reasons
