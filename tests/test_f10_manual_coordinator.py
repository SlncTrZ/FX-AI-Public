"""F10 isolated coordinator: grace, fresh ownership, claim, and ACK isolation.
Wing: code | Topic: manual-watchdog | Updated: 2026-11-21 16:00
"""
from datetime import UTC, datetime, timedelta

from forex_ai.execution.manual_coordinator import process_manual_close
from forex_ai.journal.db import initialize, session

FIRST = datetime(2026, 11, 21, 8, tzinfo=UTC)
RAW = {"ticket": 17, "symbol": "XAUUSDc", "type": 0, "magic": 0,
       "volume": 0.01, "sl": 0.0, "tp": 0.0, "comment": ""}


class Broker:
    def __init__(self):
        self.rows = [RAW]
        self.account = "account-a"
        self.checks = 0
        self.sends = 0
        self.result: dict | None = {"retcode": 10009, "order": 900, "volume": 0.01}
        self.raise_on_send = False

    def positions(self):
        return self.rows

    def fingerprint(self):
        return self.account

    def check(self, position):
        self.checks += 1
        return position["ticket"] == 17

    def send(self, position):
        self.sends += 1
        if self.raise_on_send:
            raise TimeoutError("after send")
        return self.result


def step(db, broker, now, *, clock=None):
    return process_manual_close(db_path=db, broker=broker, detected=RAW,
                                account_fingerprint="account-a", now_utc=now,
                                owned=lambda: (set(), set()), clock=clock or (lambda: now))


def test_grace_rechecks_fresh_protection_and_does_not_send(tmp_path):
    db = tmp_path / "journal.db"
    initialize(db)
    broker = Broker()
    assert step(db, broker, FIRST) == "GRACE"
    broker.rows = [{**RAW, "sl": 3695.0, "tp": 3715.0}]
    assert step(db, broker, FIRST + timedelta(seconds=0.5)) == "PROTECTED"
    assert broker.sends == broker.checks == 0


def test_unprotected_claimed_once_ack_not_closed(tmp_path):
    db = tmp_path / "journal.db"
    initialize(db)
    broker = Broker()
    assert step(db, broker, FIRST) == "GRACE"
    assert step(db, broker, FIRST + timedelta(seconds=0.5)) == "ACK_NOT_CLOSED"
    assert broker.sends == 1
    assert step(db, broker, FIRST + timedelta(seconds=1)) == "RECONCILE_REQUIRED"
    assert broker.sends == 1
    with session(db) as con:
        assert con.execute("SELECT state FROM manual_close_claim_v1 WHERE ticket=17").fetchone()[0] == "ACK"


def test_account_or_ownership_change_blocks_send(tmp_path):
    db = tmp_path / "journal.db"
    initialize(db)
    broker = Broker()
    assert step(db, broker, FIRST) == "GRACE"
    broker.account = "account-b"
    assert step(db, broker, FIRST + timedelta(seconds=0.5)) == "ACCOUNT_DRIFT"
    assert broker.sends == 0


def test_only_manual_unprotected_position_starts_grace(tmp_path):
    db = tmp_path / "journal.db"
    initialize(db)
    broker = Broker()
    protected = {**RAW, "sl": 3695.0, "tp": 3715.0}
    assert process_manual_close(db_path=db, broker=broker, detected=protected,
                                account_fingerprint="account-a", now_utc=FIRST,
                                owned=lambda: (set(), set())) == "NOT_APPLICABLE"
    owned_position = {**RAW, "magic": 260904}
    assert process_manual_close(db_path=db, broker=broker, detected=owned_position,
                                account_fingerprint="account-a", now_utc=FIRST,
                                owned=lambda: (set(), set())) == "NOT_APPLICABLE"
    assert step(db, broker, FIRST + timedelta(seconds=5)) == "GRACE"
    assert broker.sends == 0


def test_unverified_position_or_check_rejects_without_claim(tmp_path):
    db = tmp_path / "journal.db"
    initialize(db)
    broker = Broker()
    assert step(db, broker, FIRST) == "GRACE"
    broker.rows = [{**RAW, "comment": "foreign-owner"}]
    assert step(db, broker, FIRST + timedelta(seconds=0.5)) == "UNVERIFIED"
    assert broker.sends == 0
    broker.rows = [RAW]
    broker.check = lambda position: False
    assert step(db, broker, FIRST + timedelta(seconds=0.6)) == "PREFLIGHT_REJECTED"
    assert broker.sends == 0


def test_detected_ownership_and_account_are_checked_before_first_seen(tmp_path):
    db = tmp_path / "journal.db"
    initialize(db)
    broker = Broker()
    broker.account = "account-b"
    assert step(db, broker, FIRST) == "ACCOUNT_DRIFT"
    broker.account = "account-a"
    assert process_manual_close(db_path=db, broker=broker, detected=RAW,
                                account_fingerprint="account-a", now_utc=FIRST,
                                owned=lambda: ({17}, set())) == "NOT_APPLICABLE"
    assert step(db, broker, FIRST + timedelta(seconds=5)) == "GRACE"
    assert broker.sends == 0


def test_send_exception_remains_quarantined_without_retry(tmp_path):
    db = tmp_path / "journal.db"
    initialize(db)
    broker = Broker()
    assert step(db, broker, FIRST) == "GRACE"
    broker.raise_on_send = True
    assert step(db, broker, FIRST + timedelta(seconds=0.5)) == "UNKNOWN"
    assert step(db, broker, FIRST + timedelta(seconds=1)) == "RECONCILE_REQUIRED"
    assert broker.sends == 1


def test_controller_lock_contention_does_not_send_or_claim(tmp_path):
    from forex_ai.execution.locking import dispatch_lock_path, file_lock

    db = tmp_path / "journal.db"
    initialize(db)
    broker = Broker()
    assert step(db, broker, FIRST) == "GRACE"
    with file_lock(dispatch_lock_path(db, "controller"), blocking=False):
        assert step(db, broker, FIRST + timedelta(seconds=0.5)) == "CONTROLLER_BUSY"
    assert broker.sends == 0
    with session(db) as con:
        assert con.execute("SELECT COUNT(*) FROM sqlite_master WHERE name='manual_close_claim_v1'").fetchone()[0] == 0


def test_protection_added_during_order_check_never_sends_or_claims(tmp_path):
    db = tmp_path / "journal.db"
    initialize(db)
    broker = Broker()
    assert step(db, broker, FIRST) == "GRACE"

    def protect_on_check(position):
        broker.checks += 1
        broker.rows = [{**RAW, "sl": 3695.0, "tp": 3715.0}]
        return True

    broker.check = protect_on_check
    assert step(db, broker, FIRST + timedelta(seconds=0.5)) == "PROTECTED"
    assert broker.sends == 0
    with session(db) as con:
        assert con.execute("SELECT COUNT(*) FROM sqlite_master WHERE name='manual_close_claim_v1'").fetchone()[0] == 0


def test_preflight_cannot_start_before_grace_even_if_clock_advances(tmp_path):
    db = tmp_path / "journal.db"
    initialize(db)
    broker = Broker()
    assert step(db, broker, FIRST) == "GRACE"
    assert step(db, broker, FIRST + timedelta(seconds=0.099)) == "GRACE"
    assert broker.checks == broker.sends == 0


def test_deadline_missed_is_observable_not_reported_as_on_time(tmp_path):
    db = tmp_path / "journal.db"
    initialize(db)
    broker = Broker()
    assert step(db, broker, FIRST) == "GRACE"
    assert step(db, broker, FIRST + timedelta(seconds=15)) == "DEADLINE_MISSED"
    assert broker.sends == 1  # late protection still attempts close; never reports on-time
    with session(db) as con:
        assert con.execute("SELECT state FROM manual_close_claim_v1 WHERE ticket=17").fetchone()[0] == "ACK"


def test_broker_ack_latency_does_not_relabel_on_time_send_as_late(tmp_path):
    db = tmp_path / "journal.db"
    initialize(db)
    broker = Broker()
    assert step(db, broker, FIRST) == "GRACE"
    # Detection, grace, first broker snapshot, final snapshot, durable claim, pre-send.
    times = iter([FIRST + timedelta(seconds=0.5)] * 6)
    assert step(db, broker, FIRST + timedelta(seconds=0.5), clock=lambda: next(times)) == "ACK_NOT_CLOSED"
    assert broker.sends == 1


def test_detection_clock_not_stale_caller_timestamp_starts_grace(tmp_path):
    db = tmp_path / "journal.db"
    initialize(db)
    broker = Broker()
    detected_at = FIRST + timedelta(seconds=15)
    assert step(db, broker, FIRST, clock=lambda: detected_at) == "GRACE"
    with session(db) as con:
        row = con.execute("SELECT first_seen_utc FROM manual_detection_v1 WHERE ticket=17").fetchone()
    assert datetime.fromisoformat(row[0]) == detected_at
    assert step(db, broker, FIRST + timedelta(seconds=15.09),
                clock=lambda: detected_at + timedelta(seconds=0.09)) == "GRACE"
    assert broker.sends == 0


def test_stale_decision_time_cannot_authorize_send_before_real_grace(tmp_path):
    db = tmp_path / "journal.db"
    initialize(db)
    broker = Broker()
    assert step(db, broker, FIRST) == "GRACE"
    early = FIRST + timedelta(seconds=0.09)
    assert step(db, broker, FIRST + timedelta(seconds=0.5), clock=lambda: early) == "GRACE"
    assert broker.sends == 0
    with session(db) as con:
        assert con.execute("SELECT COUNT(*) FROM sqlite_master WHERE name='manual_close_claim_v1'").fetchone()[0] == 0


def test_preflight_latency_after_grace_but_within_new_sla_is_on_time(tmp_path):
    db = tmp_path / "journal.db"
    initialize(db)
    broker = Broker()
    assert step(db, broker, FIRST) == "GRACE"
    at_dispatch = FIRST + timedelta(seconds=0.7)
    assert step(db, broker, FIRST + timedelta(seconds=0.5),
                clock=lambda: at_dispatch) == "ACK_NOT_CLOSED"
    assert broker.sends == 1


def test_dispatch_after_1000ms_sla_is_reported_late(tmp_path):
    db = tmp_path / "journal.db"
    initialize(db)
    broker = Broker()
    assert step(db, broker, FIRST) == "GRACE"
    late = FIRST + timedelta(seconds=1.001)
    assert step(db, broker, FIRST + timedelta(seconds=0.5),
                clock=lambda: late) == "DEADLINE_MISSED"
    assert broker.sends == 1


def test_at_1000ms_dispatch_boundary_is_on_time(tmp_path):
    db = tmp_path / "journal.db"
    initialize(db)
    broker = Broker()
    assert step(db, broker, FIRST) == "GRACE"
    at_deadline = FIRST + timedelta(seconds=1.0)
    assert step(db, broker, at_deadline) == "ACK_NOT_CLOSED"
    assert broker.sends == 1


def test_ambiguous_send_is_quarantined(tmp_path):
    db = tmp_path / "journal.db"
    initialize(db)
    broker = Broker()
    assert step(db, broker, FIRST) == "GRACE"
    broker.result = None
    assert step(db, broker, FIRST + timedelta(seconds=0.5)) == "UNKNOWN"
    assert step(db, broker, FIRST + timedelta(seconds=15)) == "RECONCILE_REQUIRED"
    assert broker.sends == 1

def test_positive_unsent_proof_releases_only_prebroker_claim(tmp_path):
    """Quote drift before MT5 close is provably not a send; UNKNOWN is not."""
    from forex_ai.execution.manual_close_claim import DefinitelyNotSent

    db = tmp_path / "journal.db"
    initialize(db)
    broker = Broker()
    assert step(db, broker, FIRST) == "GRACE"

    def reject_before_external_send(_position):
        raise DefinitelyNotSent("QUOTE_CHANGED")

    broker.send = reject_before_external_send
    at_limit = FIRST + timedelta(seconds=0.5)
    assert step(db, broker, at_limit) == "NOT_SENT_VERIFIED"
    with session(db) as con:
        assert con.execute("SELECT COUNT(*) FROM manual_close_claim_v1").fetchone()[0] == 0
        evidence = con.execute(
            "SELECT account_fingerprint,ticket,reason FROM manual_close_unsent_proofs_v1"
        ).fetchone()
        assert tuple(evidence) == ("account-a", 17, "QUOTE_CHANGED")
    broker.send = Broker.send.__get__(broker)
    # A *new* guarded check is required; the first no-send was recorded.
    assert step(db, broker, FIRST + timedelta(seconds=0.6)) == "ACK_NOT_CLOSED"
    assert broker.sends == 1
    assert step(db, broker, FIRST + timedelta(seconds=1)) == "RECONCILE_REQUIRED"
