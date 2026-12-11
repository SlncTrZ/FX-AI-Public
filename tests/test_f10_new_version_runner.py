"""F10 new-version runner: own broker session, no second legacy close.
Wing: code | Topic: manual-watchdog | Updated: 2026-11-21 16:03
"""
from datetime import UTC, datetime, timedelta

import pytest

from forex_ai.execution.manual_runner import poll_watchdog
from forex_ai.journal.db import initialize

FIRST = datetime(2026, 11, 21, 8, tzinfo=UTC)
RAW = {"ticket": 17, "symbol": "XAUUSDc", "type": 0, "magic": 0,
       "volume": 0.01, "sl": 0.0, "tp": 0.0, "comment": ""}


class Broker:
    def __init__(self):
        self.rows: list[dict] | None = [RAW]
        self.sends = 0

    def fingerprint(self):
        return "account-a"

    def positions(self):
        return self.rows

    def check(self, position):
        return True

    def send(self, position):
        self.sends += 1
        return {"retcode": 10009, "order": 900, "volume": 0.01}


def test_runner_polls_once_per_cycle_and_only_closes_after_grace(tmp_path):
    db = tmp_path / "journal.db"
    initialize(db)
    broker = Broker()
    assert poll_watchdog(db_path=db, broker=broker, now_utc=FIRST,
                         clock=lambda: FIRST, owned=lambda: (set(), set())) == ("GRACE",)
    assert broker.sends == 0
    at_limit = FIRST + timedelta(seconds=0.5)
    assert poll_watchdog(db_path=db, broker=broker, now_utc=at_limit,
                         clock=lambda: at_limit, owned=lambda: (set(), set())) == ("ACK_NOT_CLOSED",)
    assert broker.sends == 1
    assert poll_watchdog(db_path=db, broker=broker, now_utc=at_limit + timedelta(seconds=1),
                         clock=lambda: at_limit + timedelta(seconds=1),
                         owned=lambda: (set(), set())) == ("RECONCILE_REQUIRED",)
    assert broker.sends == 1


def test_runner_reports_unavailable_broker_readback_without_claim(tmp_path):
    db = tmp_path / "journal.db"
    initialize(db)
    broker = Broker()
    broker.rows = None
    assert poll_watchdog(db_path=db, broker=broker, now_utc=FIRST,
                         clock=lambda: FIRST, owned=lambda: (set(), set())) == ("POSITIONS_UNAVAILABLE",)
    assert broker.sends == 0

def test_transient_readback_exception_does_not_terminate_runner(tmp_path):
    db = tmp_path / "journal.db"
    initialize(db)
    broker = Broker()
    broker.positions = lambda: (_ for _ in ()).throw(TimeoutError("broker"))
    assert poll_watchdog(db_path=db, broker=broker, now_utc=FIRST,
                         clock=lambda: FIRST, owned=lambda: (set(), set())) == ("BROKER_READBACK_ERROR",)
    assert broker.sends == 0


def test_per_ticket_infrastructure_error_is_observable_and_isolated(tmp_path):
    db = tmp_path / "journal.db"
    initialize(db)
    broker = Broker()
    def busy():
        raise OSError("journal busy")
    outcomes = poll_watchdog(db_path=db, broker=broker, now_utc=FIRST,
                             clock=lambda: FIRST, owned=busy)
    assert outcomes == ("MANUAL_WATCHDOG_ERROR:OSError",)
    assert broker.sends == 0

def test_runner_reconciles_ack_after_position_disappears(tmp_path):
    from forex_ai.execution.manual_close_claim import claim_close, record_close_ack
    from forex_ai.journal.db import session

    db = tmp_path / "journal.db"
    initialize(db)
    broker = Broker()
    broker.rows = []
    assert claim_close(db, "account-a", 17, "XAUUSDc", "0.01", FIRST) == "CLAIMED"
    assert record_close_ack(
        db, "account-a", 17, {"retcode": 10009, "order": 900, "volume": 0.01},
    ) == "ACK_RECORDED"
    broker.history_deals = lambda start, end: [
        {"ticket": 801, "order": 900, "position_id": 17, "symbol": "XAUUSDc",
         "volume": 0.01, "entry": 1,
         "time_msc": int(FIRST.timestamp() * 1000) + 100},
    ]
    broker.history_orders = lambda start, end: []
    at = FIRST + timedelta(seconds=2)
    assert poll_watchdog(
        db_path=db, broker=broker, now_utc=at,
        owned=lambda: (set(), set()), clock=lambda: at,
    ) == ("RECONCILE:17:CLOSED_VERIFIED",)
    assert broker.sends == 0
    with session(db) as con:
        assert con.execute("SELECT state FROM manual_close_claim_v1 WHERE ticket=17").fetchone()[0] == "CLOSED_VERIFIED"


def test_runner_lost_ack_reconciles_without_resending(tmp_path):
    from forex_ai.execution.manual_close_claim import claim_close
    from forex_ai.journal.db import session

    db = tmp_path / "journal.db"
    initialize(db)
    broker = Broker()
    broker.rows = []
    assert claim_close(db, "account-a", 17, "XAUUSDc", "0.01", FIRST) == "CLAIMED"
    broker.history_deals = lambda start, end: [
        {"ticket": 801, "order": 900, "position_id": 17, "symbol": "XAUUSDc",
         "volume": 0.01, "entry": 1,
         "time_msc": int(FIRST.timestamp() * 1000) + 100},
    ]
    broker.history_orders = lambda start, end: [
        {"ticket": 900, "position_id": 17, "symbol": "XAUUSDc",
         "volume_initial": 0.01, "magic": 0, "comment": "WATCHDOG:close:17",
         "time_setup_msc": int(FIRST.timestamp() * 1000) + 20},
    ]
    at = FIRST + timedelta(seconds=2)
    assert poll_watchdog(
        db_path=db, broker=broker, now_utc=at,
        owned=lambda: (set(), set()), clock=lambda: at,
    ) == ("RECONCILE:17:CLOSED_VERIFIED",)
    assert broker.sends == 0
    with session(db) as con:
        row = con.execute("SELECT state,close_order_ticket FROM manual_close_claim_v1 WHERE ticket=17").fetchone()
        assert tuple(row) == ("CLOSED_VERIFIED", 900)

def test_deadline_aware_sleep_shortens_the_final_grace_poll(tmp_path):
    from forex_ai.execution.manual_detection import observe_missing_protection
    from forex_ai.execution.manual_runner import (
        POLL_INTERVAL_SECONDS, next_grace_sleep,
    )

    db = tmp_path / "journal.db"
    initialize(db)
    observe_missing_protection(db, "account-a", 17, "XAUUSDc", FIRST)
    assert next_grace_sleep(
        db, now_utc=FIRST + timedelta(seconds=0.07),
    ) < POLL_INTERVAL_SECONDS
    assert 0.025 <= next_grace_sleep(
        db, now_utc=FIRST + timedelta(seconds=0.07),
    ) <= 0.031
    assert next_grace_sleep(
        db, now_utc=FIRST + timedelta(seconds=0.101),
    ) == 0.0
    assert next_grace_sleep(
        db, now_utc=FIRST + timedelta(seconds=0.8),
    ) == POLL_INTERVAL_SECONDS

def test_runner_compensates_for_polling_work_in_50ms_cadence(monkeypatch, tmp_path):
    from types import SimpleNamespace
    from forex_ai.execution import manual_runner

    calls = []
    sleeps = []
    def slow_poll(**kwargs):
        calls.append(kwargs)
        return ("DETECTED:1",)
    ticks = iter([100.0, 100.02])  # 20 ms of real work inside the cycle
    fake_time = SimpleNamespace(monotonic=lambda: next(ticks), sleep=lambda _: None)
    monkeypatch.setattr(manual_runner, "time", fake_time)
    monkeypatch.setattr(manual_runner, "poll_watchdog", slow_poll)
    run_watchdog = manual_runner.run_watchdog
    run_watchdog(
        db_path=tmp_path / "db", broker=Broker(),
        owned=lambda: (set(), set()), stop=lambda: len(calls) == 1,
        clock=lambda: FIRST, sleep=sleeps.append,
    )
    assert len(sleeps) == 1
    assert sleeps[0] == pytest.approx(manual_runner.POLL_INTERVAL_SECONDS - 0.02, abs=1e-6)


def test_runner_uses_idle_cadence_when_nothing_to_do(monkeypatch, tmp_path):
    from types import SimpleNamespace
    from forex_ai.execution import manual_runner

    calls = []
    sleeps = []
    def idle_poll(**kwargs):
        calls.append(kwargs)
        return ()
    ticks = iter([100.0, 100.02])
    fake_time = SimpleNamespace(monotonic=lambda: next(ticks), sleep=lambda _: None)
    monkeypatch.setattr(manual_runner, "time", fake_time)
    monkeypatch.setattr(manual_runner, "poll_watchdog", idle_poll)
    manual_runner.run_watchdog(
        db_path=tmp_path / "db", broker=Broker(),
        owned=lambda: (set(), set()), stop=lambda: len(calls) == 1,
        clock=lambda: FIRST, sleep=sleeps.append,
    )
    assert sleeps[0] == pytest.approx(manual_runner.IDLE_POLL_INTERVAL_SECONDS - 0.02, abs=1e-6)
