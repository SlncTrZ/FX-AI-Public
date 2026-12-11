"""Full exit evidence, not terminal intent state, proves realized exposure."""
from datetime import timedelta
from dataclasses import replace
from decimal import Decimal as D
import pytest
from forex_ai.execution.fill_risk import calculate_fill_risk
from forex_ai.mt5.contracts import BrokerDeal
from tests.test_actual_fill_broker_proof import dispatched


@pytest.mark.parametrize("remaining", ["0", "0.04"])
def test_closed_and_partial_exit_proof_requires_complete_deal_costs(tmp_path, remaining):
    service, db, original, entry, position, receipt_ts = dispatched(tmp_path)
    intent = replace(service.repository.get(original.intent_id), broker_position_ticket=703)
    entry = entry.model_copy(update={"commission": -1.0, "swap": 0.0, "fee": 0.0})
    exit_volume = D("0.1")-D(remaining)
    exit = BrokerDeal(ticket=704, order=705, position_id=703, symbol="EURUSD",
        volume=float(exit_volume), price=1.09, profit=-6.0,
        time_msc=int((receipt_ts+timedelta(seconds=2)).timestamp()*1000), entry=1,
        commission=-.5, swap=-.2, fee=-.1)
    positions = () if remaining == "0" else (position.model_copy(update={"volume":float(remaining)}),)
    kwargs = dict(intent=intent, account_fingerprint="fixture-account",
        observed_account_fingerprint="fixture-account", observed_at_utc=receipt_ts+timedelta(seconds=2),
        now_utc=receipt_ts+timedelta(seconds=2), positions=positions, pending_orders=(),
        calc_profit=lambda *args: D("-4"))
    loss, evidence = calculate_fill_risk(db, deals=(entry, exit), **kwargs)
    assert loss == (D("7.8") if remaining == "0" else D("11.8")), evidence
    missing_cost = exit.model_copy(update={"commission": None})
    unavailable, evidence = calculate_fill_risk(db, deals=(entry, missing_cost), **kwargs)
    assert unavailable is None
    assert evidence["risk_evidence"] == "DEAL_COST_EVIDENCE_REQUIRED"


def test_partial_exit_with_active_unfilled_remainder_is_counted_once(tmp_path):
    from forex_ai.mt5.contracts import BrokerOrder
    service, db, original, entry, position, receipt_ts = dispatched(tmp_path)
    intent = replace(service.repository.get(original.intent_id), broker_position_ticket=703)
    entry = entry.model_copy(update={"volume": .06, "commission": 0.0, "swap": 0.0, "fee": 0.0})
    exit_deal = BrokerDeal(ticket=704, order=705, position_id=703, symbol="EURUSD",
        volume=.02, price=1.09, profit=-2.0,
        time_msc=int((receipt_ts+timedelta(seconds=2)).timestamp()*1000), entry=1,
        commission=0.0, swap=0.0, fee=0.0)
    pending = BrokerOrder(ticket=701, symbol="EURUSD", side="BUY", state=3,
        volume_initial=.1, volume_current=.04, price_open=1.1, sl=1.09, tp=1.12)
    calls = []
    loss, evidence = calculate_fill_risk(db, intent=intent,
        account_fingerprint="fixture-account", observed_account_fingerprint="fixture-account",
        observed_at_utc=receipt_ts+timedelta(seconds=2), now_utc=receipt_ts+timedelta(seconds=2),
        positions=(position.model_copy(update={"volume": .04}),), deals=(entry, exit_deal),
        pending_orders=(pending,), calc_profit=lambda *args: calls.append(args) or D("-4"))
    assert loss == D("10"), evidence
    assert len(calls) == 2
