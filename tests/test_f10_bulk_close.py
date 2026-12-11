"""F10 grouped dispatch: 100-ms grace, all-eligible fan-out, per-ticket proof.

Mock broker only: no real MT5 orders and no execution permission changes.
"""
from datetime import UTC, datetime, timedelta
from threading import Lock
from time import sleep

from forex_ai.execution.manual_bulk_close import process_manual_close_batch
from forex_ai.execution.manual_mt5_adapter import ManualMT5Adapter
from forex_ai.execution.manual_runner import poll_watchdog
from forex_ai.journal.db import initialize, session

FIRST = datetime(2026, 11, 21, 13, tzinfo=UTC)


def position(ticket, *, sl=0.0, tp=0.0, magic=0, comment=""):
    return {
        "ticket": ticket, "symbol": "BTCUSDm", "type": 0,
        "volume": 0.01, "magic": magic, "sl": sl, "tp": tp,
        "comment": comment, "price_open": 58000.0, "price_current": 58050.0,
    }


class BatchBroker:
    def __init__(self, rows):
        self.rows = rows
        self.calls = []
        self.response_status = {}
        self.fp = "demo-bound"
        self.drift_after_first_fp = False
        self.fp_calls = 0

    def positions(self):
        return list(self.rows)

    def fingerprint(self):
        self.fp_calls += 1
        if self.drift_after_first_fp and self.fp_calls >= 2:
            return "other-account"
        return self.fp

    def send_many(self, rows, expected_fingerprint):
        tickets = [int(row["ticket"]) for row in rows]
        self.calls.append(tickets)
        assert expected_fingerprint == "demo-bound"
        return [
            {
                "ticket": ticket,
                "status": self.response_status.get(ticket, "ACK"),
                "response": {"retcode": 10009, "order": 100_000 + ticket, "volume": 0.01},
                "send_attempt_utc": (FIRST + timedelta(seconds=0.13)).isoformat(),
                "reason": "PREFLIGHT_REJECTED",
            }
            for ticket in tickets
        ]


def run(db, broker, now, *, owned=lambda: (set(), set())):
    return process_manual_close_batch(
        db_path=db, broker=broker, detected_rows=broker.positions(),
        account_fingerprint="demo-bound", owned=owned, clock=lambda: now,
    )


def test_all_unprotected_mature_tickets_fan_out_in_one_batch(tmp_path):
    db = tmp_path / "journal.db"
    initialize(db)
    broker = BatchBroker([
        position(10), position(11), position(12),
        position(13, sl=57900, tp=58300),  # protected, must not close
        position(14, magic=260904),          # strategy-owned
        position(15, comment="owned-intent"), # explicit ownership
    ])
    owned = lambda: (set(), {"owned-intent"})
    assert run(db, broker, FIRST, owned=owned).count("GRACE") == 1
    assert broker.calls == []
    assert run(db, broker, FIRST + timedelta(seconds=0.099), owned=owned).count("GRACE") == 1
    assert broker.calls == []
    result = run(db, broker, FIRST + timedelta(seconds=0.1), owned=owned)
    assert broker.calls == [[10, 11, 12]]
    assert len([s for s in result if s.endswith("ACK_NOT_CLOSED")]) == 3
    with session(db) as con:
        rows = con.execute("SELECT ticket,state FROM manual_close_claim_v1 ORDER BY ticket").fetchall()
    assert [tuple(row) for row in rows] == [(10, "ACK"), (11, "ACK"), (12, "ACK")]
    assert all("RECONCILE_REQUIRED" in s for s in run(
        db, broker, FIRST + timedelta(seconds=2), owned=owned
    ) if s.startswith("BULK:"))
    assert len(broker.calls) == 1  # never re-send ACK/UNKNOWN tickets


def test_partial_group_send_proof_is_quarantined_per_ticket(tmp_path):
    db = tmp_path / "journal.db"
    initialize(db)
    broker = BatchBroker([position(10), position(11), position(12)])
    broker.response_status = {11: "NOT_SENT", 12: "UNKNOWN"}
    run(db, broker, FIRST)
    out = run(db, broker, FIRST + timedelta(seconds=0.1))
    assert "BULK:10:ACK_NOT_CLOSED" in out
    assert "BULK:11:NOT_SENT_VERIFIED" in out
    assert "BULK:12:UNKNOWN" in out
    with session(db) as con:
        states = dict(con.execute("SELECT ticket,state FROM manual_close_claim_v1"))
        proof = tuple(con.execute(
            "SELECT ticket,reason FROM manual_close_unsent_proofs_v1"
        ).fetchone())
    assert states == {10: "ACK", 12: "SEND_STARTED"}
    assert proof == (11, "PREFLIGHT_REJECTED")
    later = run(db, broker, FIRST + timedelta(seconds=0.2))
    assert "GRACE" in later  # a NEW 100ms group begins for never-sent ticket
    assert len(broker.calls) == 1
    later = run(db, broker, FIRST + timedelta(seconds=0.3))
    assert broker.calls[-1] == [11]  # only proven NEVER SENT is eligible again
    assert "BULK:12:RECONCILE_REQUIRED" in later


def test_added_sl_tp_in_grace_skips_that_ticket_without_claim(tmp_path):
    db = tmp_path / "journal.db"
    initialize(db)
    broker = BatchBroker([position(10), position(11)])
    run(db, broker, FIRST)
    broker.rows[1] = position(11, sl=57900, tp=58300)
    result = run(db, broker, FIRST + timedelta(seconds=0.1))
    assert broker.calls == [[10]]
    assert "BULK:10:ACK_NOT_CLOSED" in result


def test_account_drift_before_batch_claims_prevents_all_sends(tmp_path):
    db = tmp_path / "journal.db"
    initialize(db)
    broker = BatchBroker([position(10), position(11)])
    run(db, broker, FIRST)
    broker.fp_calls = 0
    broker.drift_after_first_fp = True
    result = run(db, broker, FIRST + timedelta(seconds=0.1))
    assert result == ("BULK:ACCOUNT_DRIFT",)
    assert not broker.calls


def test_existing_unknown_claim_never_blind_retries(tmp_path):
    db = tmp_path / "journal.db"
    initialize(db)
    broker = BatchBroker([position(10)])
    broker.response_status = {10: "UNKNOWN"}
    run(db, broker, FIRST)
    assert "BULK:10:UNKNOWN" in run(db, broker, FIRST + timedelta(seconds=0.1))
    assert run(db, broker, FIRST + timedelta(seconds=10)) == (
        "BULK:10:RECONCILE_REQUIRED",
    )
    assert len(broker.calls) == 1


def test_runner_uses_bulk_path_instead_of_per_ticket_send(tmp_path):
    db = tmp_path / "journal.db"
    initialize(db)
    broker = BatchBroker([position(10), position(11)])
    assert poll_watchdog(db_path=db, broker=broker, now_utc=FIRST,
        owned=lambda: (set(),set()),clock=lambda:FIRST,
        reconcile_due=False, bulk=True) == ("GRACE",)
    now = FIRST + timedelta(seconds=0.1)
    result = poll_watchdog(db_path=db, broker=broker, now_utc=now,
        owned=lambda: (set(),set()),clock=lambda:now,
        reconcile_due=False,bulk=True)
    assert len([s for s in result if s.endswith("ACK_NOT_CLOSED")]) == 2
    assert len(broker.calls) == 1


def test_adapter_fanout_uses_independent_clients_and_overlapping_send_calls(monkeypatch):
    class Child:
        def connect(self):return True
        def account_info(self):return {"trade_mode":0}
        def close(self):pass
    parent = ManualMT5Adapter(Child())
    parent.bulk_client_factory = Child
    parent.bulk_demo_only = True
    monkeypatch.setattr(ManualMT5Adapter, "fingerprint", lambda self:"demo-bound")
    monkeypatch.setattr(ManualMT5Adapter, "check", lambda self,p:True)
    tracker = {"active":0, "peak":0}
    lock = Lock()
    def fake_send(self, pos):
        with lock:
            tracker["active"] += 1
            tracker["peak"] = max(tracker["peak"],tracker["active"])
        sleep(0.025)
        with lock:tracker["active"] -= 1
        return {"retcode":10009,"order":int(pos["ticket"])+500,"volume":0.01}
    monkeypatch.setattr(ManualMT5Adapter, "send",fake_send)
    results = parent.send_many([position(i) for i in (10,11,12,13)],"demo-bound")
    assert len(results)==4
    assert all(x["status"]=="ACK" for x in results)
    assert tracker["peak"]>=2


def test_no_bulk_factory_is_an_explicit_error():
    from pytest import raises
    broker=ManualMT5Adapter(object())
    with raises(RuntimeError,match="BULK_CLIENT_FACTORY_NOT_CONFIGURED"):
        broker.send_many([position(10)],"demo-bound")


def test_first_unprotected_starts_one_100ms_window_for_later_tickets(tmp_path):
    """T0 first ticket, second arrives T0+90ms; both must close at T0+100ms."""
    db = tmp_path / "journal.db"
    initialize(db)
    broker = BatchBroker([position(10)])
    assert run(db, broker, FIRST) == ("GRACE",)
    broker.rows.append(position(11))
    assert run(db, broker, FIRST + timedelta(seconds=0.09)) == ("GRACE",)
    assert broker.calls == []
    out = run(db, broker, FIRST + timedelta(seconds=0.1))
    assert broker.calls == [[10, 11]]
    assert len([x for x in out if x.endswith("ACK_NOT_CLOSED")]) == 2


def test_last_millisecond_arrival_in_fresh_deadline_readback_is_included(tmp_path):
    """A ticket may arrive after discovery snapshot but before T0+100ms rescan."""
    db = tmp_path / "journal.db"
    initialize(db)
    broker = BatchBroker([position(10)])
    assert run(db, broker, FIRST) == ("GRACE",)
    initial_positions = broker.positions
    calls = [0]

    def newly_arrived_on_rescan():
        calls[0] += 1
        if calls[0] == 2:
            broker.rows.append(position(11))
        return initial_positions()

    broker.positions = newly_arrived_on_rescan
    out = run(db, broker, FIRST + timedelta(seconds=0.1))
    assert broker.calls == [[10, 11]]
    assert len([x for x in out if x.endswith("ACK_NOT_CLOSED")]) == 2


def test_first_detected_ticket_protected_before_timer_still_closes_later_ticket(tmp_path):
    db = tmp_path / "journal.db"
    initialize(db)
    broker = BatchBroker([position(10)])
    assert run(db, broker, FIRST) == ("GRACE",)
    broker.rows = [position(10, sl=57900, tp=58300), position(11)]
    assert run(db, broker, FIRST + timedelta(seconds=0.09)) == ("GRACE",)
    assert not broker.calls
    out = run(db, broker, FIRST + timedelta(seconds=0.1))
    assert broker.calls == [[11]]
    assert len([x for x in out if x.endswith("ACK_NOT_CLOSED")]) == 1


def test_armed_window_survives_restart_when_initiator_disappears(tmp_path):
    db = tmp_path / "journal.db"
    initialize(db)
    first_process = BatchBroker([position(10)])
    assert run(db, first_process, FIRST) == ("GRACE",)
    new_process = BatchBroker([position(11)])
    out = run(db, new_process, FIRST + timedelta(seconds=0.1))
    assert new_process.calls == [[11]]
    assert len([x for x in out if x.endswith("ACK_NOT_CLOSED")]) == 1


def test_empty_expired_window_resets_for_next_group(tmp_path):
    db = tmp_path / "journal.db"
    initialize(db)
    broker = BatchBroker([position(10)])
    assert run(db, broker, FIRST) == ("GRACE",)
    broker.rows.clear()
    assert run(db, broker, FIRST + timedelta(seconds=0.1)) == ()
    assert not broker.calls
    broker.rows = [position(11)]
    assert run(db, broker, FIRST + timedelta(seconds=0.11)) == ("GRACE",)
    assert run(db, broker, FIRST + timedelta(seconds=0.2)) == ("GRACE",)
    out = run(db, broker, FIRST + timedelta(seconds=0.21))
    assert broker.calls == [[11]]
    assert len([x for x in out if x.endswith("ACK_NOT_CLOSED")]) == 1


def test_bulk_sleep_uses_first_group_t0_not_last_ticket(tmp_path):
    from forex_ai.execution.manual_runner import next_grace_sleep
    db = tmp_path / "journal.db"
    initialize(db)
    broker = BatchBroker([position(10)])
    assert run(db, broker, FIRST) == ("GRACE",)
    broker.rows.append(position(11))
    assert run(db, broker, FIRST + timedelta(seconds=0.09)) == ("GRACE",)
    remaining = next_grace_sleep(
        db, now_utc=FIRST + timedelta(seconds=0.09), bulk=True,
    )
    assert 0.007 <= remaining <= 0.01
    assert next_grace_sleep(
        db, now_utc=FIRST + timedelta(seconds=0.101), bulk=True,
    ) == 0
    result = run(db, broker, FIRST + timedelta(seconds=0.101))
    assert broker.calls == [[10, 11]]
    assert len([x for x in result if x.endswith("ACK_NOT_CLOSED")]) == 2


def test_due_batch_ignores_protected_and_strategy_positions_in_fresh_readback(tmp_path):
    db = tmp_path / "journal.db"
    initialize(db)
    broker = BatchBroker([position(10)])
    assert run(db, broker, FIRST) == ("GRACE",)
    broker.rows.extend([
        position(11, sl=57900, tp=58100),
        position(12, magic=1618),
        position(13, comment="strategy"),
        position(14),
    ])
    out = run(
        db, broker, FIRST + timedelta(seconds=0.1),
        owned=lambda: (set(), {"strategy"}),
    )
    assert broker.calls == [[10, 14]]
    assert len([x for x in out if x.endswith("ACK_NOT_CLOSED")]) == 2
