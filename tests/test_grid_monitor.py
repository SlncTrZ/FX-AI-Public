"""Basket runtime protection regressions, 2026-11-07 02:00."""
from decimal import Decimal
from types import SimpleNamespace
import pytest

from forex_ai.journal.db import initialize
from forex_ai.journal.grid_baskets import GridBasketLedger
from forex_ai.runtime.grid_monitor import assess_baskets
from test_integration_phase import NOW, _account


def test_missing_owned_exposure_fences_adds_instead_of_assuming_zero(tmp_path):
    db = tmp_path / 'journal.db'
    initialize(db)
    account = _account()
    ledger = GridBasketLedger(db)
    basket = ledger.reserve_candidate(account.identity_fingerprint, 'XAUUSD', 'unresolved', Decimal('1000'))
    assert basket is not None
    broker = SimpleNamespace(account=account, positions=(), reconciled_at_utc=NOW)
    outcome = SimpleNamespace(broker_state=broker, raw_deals=(), raw_positions=(), history_window=None)
    results = assess_baskets(db, outcome, now_utc=NOW)
    assert results[basket.basket_id] == 'UNKNOWN'
    assert not ledger.admission_open(basket.basket_id)


def test_closing_basket_dispatches_only_owned_protected_intent(tmp_path):
    from forex_ai.runtime.grid_monitor import close_requested_baskets
    from test_gate3_execution import armed_service, approved_risk_result
    from forex_ai.execution.state import ExecutionState
    from dataclasses import replace
    service, db = armed_service(tmp_path)
    risk = approved_risk_result()
    item = service.create_intent(risk, now_utc=NOW)
    service.repository.save(replace(item, state=ExecutionState.PROTECTION_VERIFIED, broker_position_ticket=7))
    ledger = GridBasketLedger(db)
    basket = ledger.reserve_candidate(_account().identity_fingerprint, item.symbol, item.candidate_id, Decimal('1000'))
    assert basket is not None
    ledger.request_close(basket.basket_id)
    calls = []
    close_requested_baskets(db, cohort=_account().identity_fingerprint, close_intent=lambda i: calls.append(i.intent_id))
    assert calls == [item.intent_id]
    calls.clear()
    close_requested_baskets(db, cohort='other', close_intent=lambda i: calls.append(i.intent_id))
    assert calls == []


def test_known_broker_floating_and_costs_trigger_persistent_close_fence(tmp_path):
    from test_gate3_execution import armed_service, approved_risk_result
    from forex_ai.execution.state import ExecutionState
    from dataclasses import replace
    service, db = armed_service(tmp_path)
    risk = approved_risk_result()
    item = service.create_intent(risk, now_utc=NOW)
    service.repository.save(replace(item, state=ExecutionState.PROTECTION_VERIFIED, broker_position_ticket=7))
    ledger = GridBasketLedger(db)
    basket = ledger.reserve_candidate(_account().identity_fingerprint, item.symbol, item.candidate_id, Decimal('1000'))
    assert basket is not None
    broker = SimpleNamespace(account=_account(), reconciled_at_utc=NOW)
    outcome = SimpleNamespace(broker_state=broker, raw_account={'login': 1, 'server': 'demo', 'currency': 'USD'}, history_window=(0, int(NOW.timestamp())),
        raw_deals=({'ticket': 91, 'position_id': 7, 'symbol': item.symbol, 'profit': 0, 'commission': -2, 'swap': 0, 'fee': 0},),
        raw_positions=({'ticket': 7, 'symbol': item.symbol, 'profit': -150, 'swap': 0},))
    assert assess_baskets(db, outcome, now_utc=NOW)[basket.basket_id] == 'CLOSING'


@pytest.mark.parametrize('evidence', ['conflict', 'duplicate', 'missing_ticket', 'position_conflict', 'foreign_symbol'])
def test_conflicting_broker_deal_ticket_cannot_value_basket(tmp_path, evidence):
    from dataclasses import replace
    from forex_ai.execution.state import ExecutionState
    from test_gate3_execution import armed_service, approved_risk_result

    service, db = armed_service(tmp_path)
    item = service.create_intent(approved_risk_result(), now_utc=NOW)
    service.repository.save(replace(item, state=ExecutionState.PROTECTION_VERIFIED, broker_position_ticket=7))
    ledger = GridBasketLedger(db)
    basket = ledger.reserve_candidate(_account().identity_fingerprint, item.symbol, item.candidate_id, Decimal('1000'))
    assert basket is not None
    deal = {'ticket': 91, 'position_id': 7, 'symbol': item.symbol, 'profit': 0, 'commission': -2, 'swap': 0, 'fee': 0}
    deals = (deal, {**deal, 'profit': 500}) if evidence == 'conflict' else (deal, deal)
    if evidence == 'missing_ticket':
        deals = ({k: v for k, v in deal.items() if k != 'ticket'},)
    position = {'ticket': 7, 'symbol': item.symbol, 'profit': -150, 'swap': 0}
    if evidence == 'foreign_symbol':
        deals = ({**deal, 'symbol': 'GBPUSD'},)
        position = {**position, 'symbol': 'GBPUSD'}
    outcome = SimpleNamespace(
        broker_state=SimpleNamespace(account=_account(), reconciled_at_utc=NOW),
        raw_account={'login': 1, 'server': 'demo', 'currency': 'USD'},
        history_window=(0, int(NOW.timestamp())),
        raw_deals=deals,
        raw_positions=(position, {**position, 'profit': 500}) if evidence == 'position_conflict' else (position,),
    )
    expected = 'CLOSING' if evidence == 'duplicate' else 'UNKNOWN'
    assert assess_baskets(db, outcome, now_utc=NOW)[basket.basket_id] == expected


def test_foreign_account_raw_history_cannot_value_basket(tmp_path):
    db = tmp_path / 'journal.db'
    initialize(db)
    ledger = GridBasketLedger(db)
    basket = ledger.reserve_candidate(_account().identity_fingerprint, 'XAUUSD', 'c', Decimal('1000'))
    assert basket is not None
    outcome = SimpleNamespace(broker_state=SimpleNamespace(account=_account(), reconciled_at_utc=NOW),
                              raw_account={'login': 2, 'server': 'foreign', 'currency': 'USD'},
                              raw_deals=(), raw_positions=(), history_window=(0, 1))
    assert assess_baskets(db, outcome, now_utc=NOW)[basket.basket_id] == 'UNKNOWN'
