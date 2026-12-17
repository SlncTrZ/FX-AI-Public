from datetime import UTC, datetime

import pytest

from forex_ai.execution.offline_receipt import verify_execution_chain

SHA = "a" * 40
ACCOUNT = "b" * 64
NOW = datetime(2026, 12, 17, tzinfo=UTC)


def row(hour, **fields):
    return {"revision": SHA, "account": ACCOUNT, "observed_at": NOW.replace(hour=hour).isoformat(), **fields}


def case():
    costs = {"commission_signed": "-1", "swap_signed": "0", "fee_signed": "-0.25", "currency": "USD"}
    return {
        "schema": "fxai.execution_chain.v1", "origin": "NATURAL",
        "sizing": row(1, candidate="1"*64, reservation="2"*64, lots="0.01", approved_loss="12", currency="USD", side="BUY", stop_loss="2688", take_profit="2701"),
        "request": row(2, candidate="1"*64, reservation="2"*64, lots="0.010", order="3"*64,
                       intent="4"*64, request_digest="5"*64, side="BUY", stop_loss="2688", take_profit="2701"),
        "entry": row(3, actor="BOT", order="3"*64, position="6"*64, deal="7"*64, lots="0.01", fill_price="2698", **costs),
        "exit": row(5, actor="BOT", position="6"*64, deal="8"*64, lots="0.01", gross_profit="5", fill_price="2701", **costs),
        "fill_risk": row(4, intent="4"*64, request_digest="5"*64, entry_deal="7"*64,
                         approved_loss="12", actual_loss="11", currency="USD", reason="WITHIN_APPROVAL"),
        "reconcile": row(6, state="CLOSED_MATCHED", deal_count=2, position="6"*64, entry_deal="7"*64,
                         exit_deal="8"*64, intent="4"*64, net_after_costs="2.50", currency="USD"),
    }


def check(data):
    return verify_execution_chain(data, expected_sha=SHA, expected_account=ACCOUNT,
                                  not_before=NOW, as_of=NOW.replace(hour=7))


def test_complete_and_excess_risk_are_distinct():
    data = case()
    assert check(data) == "COHERENT_OFFLINE_ONLY"
    data["fill_risk"].update(actual_loss="13", reason="ACTUAL_FILL_RISK_EXCEEDS_APPROVAL")
    assert check(data) == "COHERENT_EXCESS_FILL_RISK"


def test_reconciliation_keeps_small_charges_when_large_signed_amounts_cancel():
    data = case()
    data["entry"].update(commission_signed="-100000000000000000", fee_signed="-0.000000000001")
    data["exit"].update(gross_profit="100000000000000000", commission_signed="0", fee_signed="0")
    data["reconcile"]["net_after_costs"] = "0"
    assert check(data) == "COST_RECONCILIATION_MISMATCH"
    data["reconcile"]["net_after_costs"] = "-0.000000000001"
    assert check(data) == "COHERENT_OFFLINE_ONLY"


@pytest.mark.parametrize(("leg", "key", "value", "code"), [
    ("request", "stop_loss", "2680", "STRATEGY_LEVEL_MISMATCH"),
    ("request", "side", "SELL", "SIDE_MISMATCH"),
    ("exit", "fill_price", "0", "INVALID_FILL_PRICE"),
    ("exit", "actor", "MANUAL", "NON_BOT_OR_UNPROVEN_ORIGIN"),
    ("exit", "actor", "MIXED", "NON_BOT_OR_UNPROVEN_ORIGIN"),
    ("exit", "actor", "UNKNOWN_SL", "NON_BOT_OR_UNPROVEN_ORIGIN"),
    ("exit", "position", "0"*64, "BROKEN_IDENTITY_CHAIN"),
    ("exit", "revision", "0"*40, "REVISION_OR_ACCOUNT_MISMATCH"),
    ("exit", "lots", "0.02", "UNSUPPORTED_OR_MISMATCHED_LOTS"),
    ("exit", "currency", "EUR", "CURRENCY_MISMATCH"),
    ("exit", "gross_profit", "NaN", "MALFORMED_OR_MISSING_EVIDENCE"),
    ("exit", "observed_at", "2026-12-17T00:00:00Z", "STALE_OR_UNORDERED_EVIDENCE"),
    ("fill_risk", "approved_loss", "13", "RISK_LINK_MISMATCH"),
    ("fill_risk", "actual_loss", "13", "RISK_CLASSIFICATION_MISMATCH"),
    ("reconcile", "net_after_costs", "5", "COST_RECONCILIATION_MISMATCH"),
    ("reconcile", "deal_count", 3, "INCOMPLETE_OR_UNSUPPORTED_RECONCILIATION"),
])
def test_negative_receipts(leg, key, value, code):
    data = case()
    data[leg][key] = value
    assert check(data) == code


def test_missing_fields_and_non_natural_rejected():
    data = case()
    del data["exit"]["swap_signed"]
    assert check(data) == "MALFORMED_OR_MISSING_EVIDENCE"
    data = case()
    data["origin"] = "TEST"
    assert check(data) == "NON_BOT_OR_UNPROVEN_ORIGIN"
