"""F10 — an already-claimed ticket must not repeat broker preflight every poll.
Wing: code | Topic: manual-watchdog | Updated: 2026-11-21 17:10
"""
from datetime import UTC, datetime, timedelta

from forex_ai.execution.manual_coordinator import process_manual_close
from forex_ai.journal.db import initialize

FIRST = datetime(2026, 11, 21, 8, tzinfo=UTC)
RAW = {"ticket": 17, "symbol": "XAUUSDc", "type": 0, "magic": 0,
       "volume": 0.01, "sl": 0.0, "tp": 0.0, "comment": ""}


class Broker:
    def __init__(self):
        self.checks = 0
        self.sends = 0

    def fingerprint(self):
        return "account-a"

    def positions(self):
        return [RAW]

    def check(self, position):
        self.checks += 1
        return True

    def send(self, position):
        self.sends += 1
        return {"retcode": 10009, "order": 900, "volume": 0.01}


def step(db, broker, now):
    return process_manual_close(db_path=db, broker=broker, detected=RAW,
                                account_fingerprint="account-a", now_utc=now,
                                owned=lambda: (set(), set()),
                                clock=lambda: now)


def test_claimed_ticket_does_not_repeat_preflight_or_send(tmp_path):
    db = tmp_path / "journal.db"
    initialize(db)
    broker = Broker()
    assert step(db, broker, FIRST) == "GRACE"
    assert step(db, broker, FIRST + timedelta(seconds=0.5)) == "ACK_NOT_CLOSED"
    checks_after_ack = broker.checks
    assert checks_after_ack == 1 and broker.sends == 1

    # A tight poll loop must not hammer order_check or resend for the same ticket.
    for i in range(1, 6):
        assert step(db, broker, FIRST + timedelta(seconds=0.5 + i * 0.05)) == "RECONCILE_REQUIRED"
    assert broker.checks == checks_after_ack
    assert broker.sends == 1
