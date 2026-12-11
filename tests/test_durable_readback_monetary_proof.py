"""Durable restart readback must refresh the same monetary ledger as guarded readback."""
from datetime import timedelta
from decimal import Decimal
from forex_ai.execution.lifecycle import BrokerReadbackSnapshot, DurableExecutionLifecycle
from tests.test_actual_fill_broker_proof import dispatched, proof_row
from tests.test_gate3_execution import contract


def test_restart_readback_persists_account_currency_evidence(tmp_path):
    service, db, item, deal, position, receipt_ts = dispatched(tmp_path)
    lifecycle = DurableExecutionLifecycle(db_path=db, account_fingerprint="fixture-account",
        repository=service.repository, lock_path=service.controller.lock_path)
    snapshot = BrokerReadbackSnapshot(orders=(), deals=(deal,), positions=(position,),
        contract=contract(), pending_orders=(), observed_account_fingerprint="fixture-account",
        observed_at_utc=receipt_ts+timedelta(seconds=1), calc_profit=lambda *args: Decimal("-5"))
    lifecycle.reconcile_entry(item.intent_id, readback=snapshot, now_utc=receipt_ts+timedelta(seconds=1))
    row = proof_row(db)
    assert Decimal(row["actual_loss"]) == Decimal("5")
    assert row["reason"] is None


def test_restart_without_account_proof_keeps_uncertainty(tmp_path):
    service, db, item, deal, position, receipt_ts = dispatched(tmp_path)
    lifecycle = DurableExecutionLifecycle(db_path=db, account_fingerprint="fixture-account",
        repository=service.repository, lock_path=service.controller.lock_path)
    lifecycle.reconcile_entry(item.intent_id,
        readback=BrokerReadbackSnapshot(deals=(deal,), positions=(position,), contract=contract()),
        now_utc=receipt_ts+timedelta(seconds=1))
    row = proof_row(db)
    assert row["actual_loss"] is None
    assert row["reason"] == "ACTUAL_FILL_RISK_UNAVAILABLE"


def test_legacy_intent_without_lifecycle_anchor_refreshes_monetary_proof(tmp_path):
    from forex_ai.journal.db import session
    service, db, item, deal, position, receipt_ts = dispatched(tmp_path)
    with session(db) as con:
        con.execute("DELETE FROM execution_lifecycle_v1 WHERE intent_id=?", (item.intent_id,))
    service.reconcile(item.intent_id, deals=(deal,), positions=(position,), orders=(),
        pending_orders=(), contract=contract(), now_utc=receipt_ts+timedelta(seconds=1),
        observed_at_utc=receipt_ts+timedelta(seconds=1), observed_account_fingerprint="fixture-account",
        calc_profit=lambda *args: Decimal("-5"))
    row = proof_row(db)
    assert Decimal(row["actual_loss"]) == Decimal("5")
    assert row["reason"] is None
