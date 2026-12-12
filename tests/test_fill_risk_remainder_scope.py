"""AI-EXEC-01: partial-fill remainder termination needs account- and time-scoped proof."""
from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta
from decimal import Decimal as D

from forex_ai.execution.fill_risk import calculate_fill_risk
from forex_ai.execution.state import ExecutionState, OrderIntent
from forex_ai.journal.db import initialize
from forex_ai.journal.repository import upsert_mt5_orders
from forex_ai.mt5.contracts import BrokerDeal, BrokerOrder, BrokerPosition
from forex_ai.risk.reservations import derive_account_fingerprint

LOGIN, SERVER, CURRENCY = 51002030, "Fixture-Server", "USD"
ACCOUNT = derive_account_fingerprint(LOGIN, SERVER, CURRENCY)
T0 = datetime(2026, 12, 1, 10, 0, tzinfo=UTC)
T1 = T0 + timedelta(seconds=5)


def _terminal_order(*, state=2, time_done=None, identity=(LOGIN, SERVER, CURRENCY), db):
    """Persist one account-scoped order-history row through the repository path."""
    upsert_mt5_orders(db, [{
        "ticket": 111, "time_setup": int(T0.timestamp()),
        "time_done": int(T0.timestamp()) if time_done is None else time_done,
        "type": 2, "state": state, "position_id": 0, "symbol": "XAUUSD",
        "volume_initial": 0.1, "volume_current": 0.06, "price_open": 2000.0,
        "sl": 1990.0, "tp": 2020.0, "price_current": 2000.0,
    }], account_identity=identity)


def _fixture(tmp_path):
    db = tmp_path / "forex.db"
    initialize(db)
    with closing(sqlite3.connect(db)) as con:
        con.execute(
            "INSERT INTO execution_fill_risk_dispatch_v1(account_fingerprint,intent_id,"
            "reservation_id,timestamp_utc,approved_loss,risk_result_json) VALUES(?,?,?,?,?,?)",
            (ACCOUNT, "int-1", "res-1", T0.isoformat(), "10",
             json.dumps({"conservative_fee_per_lot": "0"})),
        )
        con.commit()
    intent = OrderIntent(
        intent_id="int-1", candidate_id="cand-1", idempotency_key="idem-1",
        symbol="XAUUSD", side="BUY", volume=D("0.10"), entry=D("2000.0"),
        stop_loss=D("1990.0"), take_profit=D("2020.0"),
        state=ExecutionState.RECONCILED, created_at_utc=T0,
        broker_order_ticket=111, broker_position_ticket=222,
        filled_volume=D("0.04"), last_reason="PARTIAL_REMAINDER_TERMINATED",
    )
    position = BrokerPosition(ticket=222, symbol="XAUUSD", side="BUY", volume=0.04,
        price_open=2000.0, price_current=2001.0, sl=1990.0, tp=2020.0)
    entry = BrokerDeal(ticket=333, order=111, position_id=222, symbol="XAUUSD",
        volume=0.04, price=2000.0, profit=0.0,
        time_msc=int((T0 + timedelta(seconds=1)).timestamp() * 1000), entry=0)
    return db, intent, position, entry


def _calculate(db, intent, position, entry, *, observed_at=T1, fingerprint=ACCOUNT,
               pending=()):
    return calculate_fill_risk(
        db, intent=intent, account_fingerprint=fingerprint,
        observed_account_fingerprint=fingerprint, observed_at_utc=observed_at,
        now_utc=observed_at, positions=(position,), deals=(entry,),
        pending_orders=pending,
        calc_profit=lambda _s, _sym, v, e, sl: D(str((sl - e) * 100 * v)),
    )


def test_terminal_remainder_proof_accepts_matching_account_and_window(tmp_path):
    db, intent, position, entry = _fixture(tmp_path)
    _terminal_order(db=db, time_done=int(T0.timestamp()))
    loss, evidence = _calculate(db, intent, position, entry)
    assert loss == D("40.0"), evidence
    assert evidence["risk_evidence"] == "BROKER_CURRENCY_PROOF"


def test_reason_alone_cannot_release_remainder(tmp_path):
    db, intent, position, entry = _fixture(tmp_path)
    loss, evidence = _calculate(db, intent, position, entry)
    assert loss is None
    assert evidence["risk_evidence"] == "REMAINDER_PROOF_INCOMPLETE"


def test_terminal_remainder_proof_rejects_foreign_account(tmp_path):
    db, intent, position, entry = _fixture(tmp_path)
    _terminal_order(db=db, identity=(LOGIN + 1, SERVER, CURRENCY),
                    time_done=int(T0.timestamp()))
    loss, evidence = _calculate(db, intent, position, entry)
    assert loss is None
    assert evidence["risk_evidence"] == "REMAINDER_PROOF_INCOMPLETE"


def test_terminal_remainder_proof_rejects_evidence_at_or_after_capture(tmp_path):
    db, intent, position, entry = _fixture(tmp_path)
    _terminal_order(db=db, time_done=int(T1.timestamp()))
    loss, evidence = _calculate(db, intent, position, entry)
    assert loss is None
    assert evidence["risk_evidence"] == "REMAINDER_PROOF_INCOMPLETE"


def test_terminal_remainder_proof_rejects_evidence_before_dispatch(tmp_path):
    db, intent, position, entry = _fixture(tmp_path)
    _terminal_order(db=db, time_done=int(T0.timestamp()) - 1)
    loss, evidence = _calculate(db, intent, position, entry)
    assert loss is None
    assert evidence["risk_evidence"] == "REMAINDER_PROOF_INCOMPLETE"


def test_active_pending_remainder_is_not_released_by_terminal_row(tmp_path):
    db, intent, position, entry = _fixture(tmp_path)
    _terminal_order(db=db, time_done=int(T0.timestamp()))
    pending = BrokerOrder(ticket=111, symbol="XAUUSD", side="BUY", state=3,
        volume_initial=0.1, volume_current=0.04, price_open=2000.0,
        sl=1990.0, tp=2020.0)
    loss, evidence = _calculate(db, intent, position, entry, pending=(pending,))
    assert loss is None
    assert evidence["risk_evidence"] == "REMAINDER_PROOF_INCOMPLETE"
