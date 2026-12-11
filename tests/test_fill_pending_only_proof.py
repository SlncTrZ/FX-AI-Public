"""Pending-only exposure must have a monetary proof before any deal exists."""
from decimal import Decimal as D
from datetime import timedelta

from forex_ai.execution.fill_risk import calculate_fill_risk
from forex_ai.mt5.contracts import BrokerOrder
from tests.test_actual_fill_broker_proof import dispatched


def test_pending_only_uses_active_volume_not_missing_position(tmp_path):
    service, db, original, _, _, receipt_ts = dispatched(tmp_path)
    intent = service.repository.get(original.intent_id)
    pending = BrokerOrder(ticket=701, symbol="EURUSD", side="BUY", state=1,
        volume_initial=.1, volume_current=.1, price_open=1.1, sl=1.09, tp=1.12)
    calls = []
    value, evidence = calculate_fill_risk(db, intent=intent,
        account_fingerprint="fixture-account", observed_account_fingerprint="fixture-account",
        observed_at_utc=receipt_ts+timedelta(seconds=1), now_utc=receipt_ts+timedelta(seconds=1),
        positions=(), deals=(), pending_orders=(pending,),
        calc_profit=lambda *args: calls.append(args) or D("-8"))
    assert value == D("8"), evidence
    assert calls == [("BUY", "EURUSD", D("0.1"), D("1.1"), D("1.09"))]
