"""Immutable approval persistence must precede every guarded broker send."""
from __future__ import annotations

from forex_ai.execution.claims import list_mutations_for_intent
from forex_ai.execution.mt5 import MT5RetcodeClassifier, order_check_passed
from tests.test_gate3_execution import NOW, constants
from tests.test_guarded_entry_durable_receipts import prepared


def test_receipt_write_failure_never_reaches_broker(tmp_path, monkeypatch):
    service, _, item, risk, request = prepared(tmp_path)
    sent = []

    def fail_receipt(*args, **kwargs):
        raise RuntimeError("AUDIT_RECEIPT_WRITE_FAILED")

    monkeypatch.setattr(
        "forex_ai.journal.integration_repository.persist_fill_risk_dispatch_receipt",
        fail_receipt,
    )
    try:
        service.send_once(
            item.intent_id, now_utc=NOW, request=request,
            send=lambda payload: (sent.append(payload) or {"retcode": 10009, "order": 701}),
            classify=MT5RetcodeClassifier(constants()).classify,
            fresh_revalidate=lambda _: risk,
            final_check=lambda _: {"retcode": 0},
            is_final_check_passed=order_check_passed,
        )
    except RuntimeError as exc:
        assert str(exc) == "AUDIT_RECEIPT_WRITE_FAILED"
    assert sent == []
    mutations = list_mutations_for_intent(service.db_path, item.intent_id)
    assert all(m.state.value != "SEND_STARTED" for m in mutations)


def test_real_guarded_claim_produces_receipt_before_network(tmp_path):
    from forex_ai.journal.db import session

    service, db, item, risk, request = prepared(tmp_path)
    sent = []

    def send(payload):
        with session(db) as con:
            receipt = con.execute(
                "SELECT approved_loss FROM execution_fill_risk_dispatch_v1 WHERE intent_id=?",
                (item.intent_id,),
            ).fetchone()
        assert receipt is not None
        sent.append(payload)
        return {"retcode": 10009, "order": 701}

    service.send_once(
        item.intent_id, now_utc=NOW, request=request, send=send,
        classify=MT5RetcodeClassifier(constants()).classify,
        fresh_revalidate=lambda _: risk,
        final_check=lambda _: {"retcode": 0},
        is_final_check_passed=order_check_passed,
    )
    assert len(sent) == 1


def test_readback_without_monetary_evidence_persists_unavailable(tmp_path):
    from forex_ai.journal.integration_repository import load_fill_risk_blockers
    from forex_ai.mt5.contracts import BrokerDeal, BrokerPosition
    from forex_ai.execution.mt5 import intent_comment
    from tests.test_gate3_execution import contract

    service, db, item, risk, request = prepared(tmp_path)
    service.send_once(
        item.intent_id, now_utc=NOW, request=request,
        send=lambda _: {"retcode": 10009, "order": 701},
        classify=MT5RetcodeClassifier(constants()).classify,
        fresh_revalidate=lambda _: risk, final_check=lambda _: {"retcode": 0},
        is_final_check_passed=order_check_passed,
    )
    comment = intent_comment(item.intent_id)
    deal = BrokerDeal(ticket=702, order=701, position_id=703, symbol=item.symbol,
        volume=0.1, price=1.1, time_msc=int(NOW.timestamp() * 1000), entry=0, comment=comment)
    position = BrokerPosition(ticket=703, symbol=item.symbol, side="BUY", volume=0.1,
        price_open=1.1, price_current=1.1, sl=1.09, tp=1.12, comment=comment)
    service.reconcile(item.intent_id, deals=(deal,), positions=(position,), contract=contract())
    blockers = load_fill_risk_blockers(db, account_fingerprint="fixture-account")
    assert (item.intent_id, "ACTUAL_FILL_RISK_UNAVAILABLE") in blockers
