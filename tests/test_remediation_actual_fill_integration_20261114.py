"""Offline actual-fill producer/consumer safety tests; temporary SQLite only."""
from datetime import datetime, timedelta, timezone
from decimal import Decimal as D
import socket
import pytest
from forex_ai.integration.execution import GuardedExecutionService, ExecutionDisarmed
from forex_ai.journal.db import initialize
from forex_ai.journal.integration_repository import (
    persist_fill_risk_reconciliation, TradingControlState, save_trading_control,
)
NOW = datetime(2026, 11, 14, tzinfo=timezone.utc)

@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    def denied(*args, **kwargs):
        raise AssertionError('network forbidden')
    monkeypatch.setattr(socket.socket, 'connect', denied)

@pytest.fixture
def db(tmp_path):
    path = tmp_path / 'actual-fill.db'
    initialize(path)
    save_trading_control(path, TradingControlState(True, NOW + timedelta(hours=1), False, False, 'test'))
    return path

def service(db, account='account-a'):
    return GuardedExecutionService(db_path=db, execution_enabled=True,
        identity_guard=lambda: None, bound_account_fingerprint=account)

def test_durable_fill_risk_fences_every_entry_even_ignored_intent(db):
    persist_fill_risk_reconciliation(db, account_fingerprint='account-a', intent_id='old',
        approved_loss=D('10'), actual_loss=D('20'), timestamp_utc=NOW, evidence={})
    with pytest.raises(ExecutionDisarmed, match='ACTUAL_FILL_RISK'):
        service(db)._assert_entry_allowed(NOW, ignore_intent_id='old')
    service(db, 'account-b')._assert_entry_allowed(NOW)
