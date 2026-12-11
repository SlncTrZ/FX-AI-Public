"""F10 — durable, account-scoped manual close claim before any broker effect.
Wing: code | Topic: manual-watchdog | Updated: 2026-11-21 15:29
"""
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime

from forex_ai.execution.manual_close_claim import (
    claim_close,
    reconcile_close,
    record_close_ack,
)
from forex_ai.journal.db import initialize, session

NOW = datetime(2026, 11, 21, 8, 0, tzinfo=UTC)


def test_same_ticket_cannot_be_sent_twice_even_after_restart(tmp_path):
    db = tmp_path / "journal.db"
    initialize(db)
    assert claim_close(db, "account-a", 17, "XAUUSDc", "0.01", NOW) == "CLAIMED"
    assert claim_close(db, "account-a", 17, "XAUUSDc", "0.01", NOW) == "RECONCILE_REQUIRED"


def test_ticket_is_bound_to_account_and_never_reassigned(tmp_path):
    db = tmp_path / "journal.db"
    initialize(db)
    assert claim_close(db, "account-a", 17, "XAUUSDc", "0.01", NOW) == "CLAIMED"
    assert claim_close(db, "account-b", 17, "XAUUSDc", "0.01", NOW) == "IDENTITY_CONFLICT"
    assert claim_close(db, "account-a", 17, "EURUSD", "0.01", NOW) == "IDENTITY_CONFLICT"
    assert claim_close(db, "account-a", 17, "XAUUSDc", "0.02", NOW) == "IDENTITY_CONFLICT"


def test_simultaneous_workers_cannot_both_claim_last_ticket(tmp_path):
    db = tmp_path / "journal.db"
    initialize(db)
    with ThreadPoolExecutor(max_workers=2) as workers:
        results = tuple(workers.map(
            lambda _: claim_close(db, "account-a", 17, "XAUUSDc", "0.01", NOW), range(2)
        ))
    assert sorted(results) == ["CLAIMED", "RECONCILE_REQUIRED"]


def test_claim_state_never_marks_closed_without_broker_evidence(tmp_path):
    db = tmp_path / "journal.db"
    initialize(db)
    assert claim_close(db, "account-a", 17, "XAUUSDc", "0.01", NOW) == "CLAIMED"
    with session(db) as con:
        row = con.execute("SELECT state FROM manual_close_claim_v1 WHERE ticket=17").fetchone()
    assert row[0] == "SEND_STARTED"  # an ACK alone cannot certify CLOSED


def test_reconciliation_never_uses_ack_as_closed(tmp_path):
    db = tmp_path / "journal.db"
    initialize(db)
    assert claim_close(db, "account-a", 17, "XAUUSDc", "0.01", NOW) == "CLAIMED"
    exit_deal = {"ticket": 801, "order": 900, "position_id": 17,
                 "symbol": "XAUUSDc", "volume": 0.01, "entry": 1,
                 "time_msc": int(NOW.timestamp() * 1000)}
    assert reconcile_close(db, "account-a", 17, (), (exit_deal,), True, NOW) == "UNVERIFIED"
    assert record_close_ack(db, "account-a", 17, {"retcode": 10009, "order": 900, "volume": 0.01}) == "ACK_RECORDED"
    assert reconcile_close(db, "account-a", 17, (), (), True, NOW) == "UNVERIFIED"
    assert reconcile_close(db, "account-a", 17, (), (exit_deal,), False, NOW) == "UNVERIFIED"
    assert reconcile_close(db, "account-a", 17, (), (exit_deal,), True, NOW) == "CLOSED_VERIFIED"
    assert claim_close(db, "account-a", 17, "XAUUSDc", "0.01", NOW) == "RECONCILE_REQUIRED"
    with session(db) as con:
        assert con.execute("SELECT state FROM manual_close_claim_v1 WHERE ticket=17").fetchone()[0] == "CLOSED_VERIFIED"


def test_reconciliation_does_not_accept_foreign_account(tmp_path):
    db = tmp_path / "journal.db"
    initialize(db)
    assert claim_close(db, "account-a", 17, "XAUUSDc", "0.01", NOW) == "CLAIMED"
    assert record_close_ack(db, "account-b", 17, {"retcode": 10009, "order": 900, "volume": 0.01}) == "IDENTITY_CONFLICT"
    assert reconcile_close(db, "account-b", 17, (), (), True, NOW) == "IDENTITY_CONFLICT"


def test_unknown_partial_and_unbound_ack_cannot_clear_claim(tmp_path):
    db = tmp_path / "journal.db"
    initialize(db)
    assert claim_close(db, "account-a", 17, "XAUUSDc", "0.01", NOW) == "CLAIMED"
    exit_deal = {"ticket": 801, "order": 900, "position_id": 17,
                 "symbol": "XAUUSDc", "volume": 0.01, "entry": 1,
                 "time_msc": int(NOW.timestamp() * 1000)}
    for response in (None, {"retcode": 10010, "order": 900, "volume": 0.005},
                     {"retcode": 10009, "order": 0, "volume": 0.01},
                     {"retcode": 10009, "order": 900, "volume": 0.02}):
        assert record_close_ack(db, "account-a", 17, response) == "UNVERIFIED"
    assert reconcile_close(db, "account-a", 17, (), (exit_deal,), True, NOW) == "UNVERIFIED"
    assert claim_close(db, "account-a", 17, "XAUUSDc", "0.01", NOW) == "RECONCILE_REQUIRED"


def test_invalid_claim_does_not_reserve_ticket(tmp_path):
    db = tmp_path / "journal.db"
    initialize(db)
    assert claim_close(db, "account-a", 17, "XAUUSDc", "nan", NOW) == "INVALID"
    assert claim_close(db, "account-a", 17, "XAUUSDc", "0.01", NOW) == "CLAIMED"

def test_only_positive_prebroker_proof_can_release_manual_close_claim(tmp_path):
    from forex_ai.execution.manual_close_claim import (
        claim_close, claim_state, record_definitely_unsent_close,
    )

    db = tmp_path / "journal.db"
    initialize(db)
    assert claim_close(db, "account-a", 19, "XAUUSDc", "0.01", NOW) == "CLAIMED"
    assert record_definitely_unsent_close(db, "wrong-account", 19, "QUOTE_CHANGED") == "UNVERIFIED"
    assert record_definitely_unsent_close(db, "account-a", 19, "BROKER_TIMEOUT") == "UNVERIFIED"
    assert claim_state(db, "account-a", 19)[0] == "SEND_STARTED"
    with session(db) as con:
        assert con.execute("SELECT COUNT(*) FROM manual_close_unsent_proofs_v1").fetchone()[0] == 0
    assert record_definitely_unsent_close(db, "account-a", 19, "QUOTE_CHANGED") == "UNSENT_RECORDED"
    assert claim_state(db, "account-a", 19) is None
    with session(db) as con:
        assert con.execute("SELECT COUNT(*) FROM manual_close_unsent_proofs_v1").fetchone()[0] == 1

def test_lost_ack_reconciles_only_unique_comment_bound_broker_exit(tmp_path):
    from forex_ai.execution.manual_close_claim import reconcile_unknown_close

    db = tmp_path / "journal.db"
    initialize(db)
    assert claim_close(db, "account-a", 17, "XAUUSDc", "0.01", NOW) == "CLAIMED"
    opening_deal = {
        "ticket": 800, "order": 899, "position_id": 17, "symbol": "XAUUSDc",
        "volume": 0.01, "entry": 0, "time_msc": int(NOW.timestamp() * 1000) - 250,
    }
    exit_deal = {
        "ticket": 801, "order": 900, "position_id": 17, "symbol": "XAUUSDc",
        "volume": 0.01, "entry": 1, "time_msc": int(NOW.timestamp() * 1000) + 100,
    }
    verified_order = {
        "ticket": 900, "position_id": 17, "symbol": "XAUUSDc",
        "volume_initial": 0.01, "magic": 0, "comment": "WATCHDOG:close:17",
        "time_setup_msc": int(NOW.timestamp() * 1000) + 10,
    }
    args = (db, "account-a", 17, [], [opening_deal, exit_deal])
    at = NOW + __import__("datetime").timedelta(seconds=2)
    assert reconcile_unknown_close(*args, [{**verified_order, "comment": "other"}], True, at) == "UNVERIFIED"
    assert reconcile_unknown_close(*args, [verified_order], False, at) == "UNVERIFIED"
    assert reconcile_unknown_close(*args, [verified_order], True, at) == "CLOSED_VERIFIED"
    with session(db) as con:
        state = con.execute(
            "SELECT state,close_order_ticket FROM manual_close_claim_v1 WHERE ticket=17"
        ).fetchone()
    assert tuple(state) == ("CLOSED_VERIFIED", 900)
    assert claim_close(db, "account-a", 17, "XAUUSDc", "0.01", NOW) == "RECONCILE_REQUIRED"


def test_lost_ack_ambiguous_and_partial_never_release_claim(tmp_path):
    from forex_ai.execution.manual_close_claim import reconcile_unknown_close

    db = tmp_path / "journal.db"
    initialize(db)
    assert claim_close(db, "account-a", 17, "XAUUSDc", "0.01", NOW) == "CLAIMED"
    at = NOW + __import__("datetime").timedelta(seconds=1)
    order = {
        "ticket": 900, "position_id": 17, "symbol": "XAUUSDc",
        "volume_initial": 0.01, "magic": 0, "comment": "WATCHDOG:close:17",
        "time_setup_msc": int(NOW.timestamp() * 1000) + 50,
    }
    partial = {
        "ticket": 801, "order": 900, "position_id": 17, "symbol": "XAUUSDc",
        "volume": 0.005, "entry": 1, "time_msc": int(NOW.timestamp() * 1000) + 100,
    }
    assert reconcile_unknown_close(db, "account-a", 17, [], [partial], [order], True, at) == "UNVERIFIED"
    assert reconcile_unknown_close(db, "account-a", 17, [], [partial], [order, {**order, "ticket": 901}], True, at) == "UNVERIFIED"
    assert reconcile_unknown_close(db, "account-a", 17, [], [partial], [order], False, at) == "UNVERIFIED"
    with session(db) as con:
        assert con.execute("SELECT state FROM manual_close_claim_v1 WHERE ticket=17").fetchone()[0] == "SEND_STARTED"


def test_ack_reconcile_ignores_opening_deals_within_history_window(tmp_path):
    db = tmp_path / "journal.db"
    initialize(db)
    assert claim_close(db, "account-a", 17, "XAUUSDc", "0.01", NOW) == "CLAIMED"
    assert record_close_ack(
        db, "account-a", 17, {"retcode": 10009, "order": 900, "volume": 0.01},
    ) == "ACK_RECORDED"
    events = [
        {"ticket": 800, "order": 899, "position_id": 17, "symbol": "XAUUSDc",
         "volume": 0.01, "entry": 0, "time_msc": int(NOW.timestamp() * 1000) - 100},
        {"ticket": 801, "order": 900, "position_id": 17, "symbol": "XAUUSDc",
         "volume": 0.01, "entry": 1, "time_msc": int(NOW.timestamp() * 1000) + 100},
    ]
    assert reconcile_close(db, "account-a", 17, [], events, True, NOW) == "CLOSED_VERIFIED"
