"""Offline safety regressions: fake broker responses and temporary SQLite only."""
from typing import Any
from datetime import datetime, timedelta, timezone
from decimal import Decimal as D

import pytest

from forex_ai.execution.close_service import CloseDisarmed, GuardedCloseService
from forex_ai.execution.controller import SendOutcome
from forex_ai.execution.mt5 import build_close_request, MT5MarketRequestPolicy, MT5RequestError
from forex_ai.execution.reconcile import reconcile_intent
from forex_ai.execution.state import ExecutionState as S, OrderIntent
from forex_ai.integration.execution import GuardedExecutionService, ExecutionDisarmed
from forex_ai.journal.db import initialize, session
from forex_ai.journal.integration_repository import SQLiteIntentRepository, TradingControlState, save_trading_control
from forex_ai.mt5.contracts import BrokerDeal, BrokerPosition, SymbolContract, TickSnapshot

NOW = datetime(2026, 11, 14, tzinfo=timezone.utc)


def position(volume=0.1, sl=1.09):
    return BrokerPosition(ticket=77, symbol="EURUSD", side="BUY", volume=volume,
                          price_open=1.1, price_current=1.1, sl=sl, tp=1.12)


def item(state=S.RECONCILED):
    return OrderIntent("intent-1", "candidate-1", "key-1", "EURUSD", "BUY", D('.1'),
                       D('1.1'), D('1.09'), D('1.12'), state, NOW,
                       broker_position_ticket=77, filled_volume=D('.1'))


@pytest.fixture
def db(tmp_path):
    path = tmp_path / 'execution.db'
    initialize(path)
    save_trading_control(path, TradingControlState(True, NOW + timedelta(hours=1), False, False, 'test'))
    SQLiteIntentRepository(path).save(item())
    return path


def submit(service, volume='.1', *, when=NOW, outcome=None):
    return service.submit_close_once('intent-1', now_utc=when, exit_reason='TEST_EXIT',
        request={'position': 77, 'volume': float(volume)}, final_check=lambda _: {'retcode': 0},
        is_final_check_passed=lambda _: True,
        send=lambda _: {'retcode': 10010, 'volume': .04},
        classify=lambda _: outcome or SendOutcome(True, partial=True, filled_volume=D('.04')))


def test_partial_close_readback_allows_only_bounded_residual_retry(db):
    service = GuardedCloseService(db_path=db, execution_enabled=True, identity_guard=lambda: None)
    submit(service)
    with pytest.raises(CloseDisarmed):
        submit(service, '.06', when=NOW + timedelta(seconds=1))
    service.reconcile_close('intent-1', now_utc=NOW + timedelta(seconds=2), positions=(position(.06),))
    # A new service instance must consume durable proof, not in-memory retry state.
    service = GuardedCloseService(db_path=db, execution_enabled=True, identity_guard=lambda: None)
    with pytest.raises(CloseDisarmed):
        submit(service, '.1', when=NOW + timedelta(seconds=3))
    submit(service, '.06', when=NOW + timedelta(seconds=4))
    from forex_ai.execution.claims import list_mutations_for_intent, MutationState
    mutations = list_mutations_for_intent(db, 'intent-1')
    assert len(mutations) == 2
    assert mutations[0].state is MutationState.RECONCILED
    assert mutations[1].expected_volume == D('.06')
    current = service.repository.get('intent-1')
    assert current is not None and current.state is S.RECONCILED
    service.reconcile_close('intent-1', now_utc=NOW + timedelta(seconds=5), positions=(position(.02),))
    submit(service, '.02', when=NOW + timedelta(seconds=6), outcome=SendOutcome(True))
    closed = service.reconcile_close('intent-1', now_utc=NOW + timedelta(seconds=7), positions=(),
        deals=(BrokerDeal(ticket=901, order=88, position_id=77, symbol='EURUSD',
            volume=.1, price=1.1, entry=1, time_msc=int(NOW.timestamp()*1000)),))
    assert closed.state is S.CLOSED


@pytest.mark.parametrize('volume,sl,account,outcome', [
    (.1, 1.09, 'bound-account', None),
    (.05, 1.09, 'bound-account', None),
    (.06, 1.09, 'other-account', None),
    (.06, 1.09, 'bound-account', SendOutcome(False, unknown=True)),
])
def test_unproven_or_unknown_close_stays_quarantined(db, volume, sl, account, outcome):
    service = GuardedCloseService(db_path=db, execution_enabled=True, identity_guard=lambda: None)
    submit(service, outcome=outcome)
    reader = GuardedCloseService(db_path=db, execution_enabled=True, identity_guard=lambda: None,
                                 account_fingerprint=account)
    reader.reconcile_close('intent-1', now_utc=NOW + timedelta(seconds=2), positions=(position(volume, sl),))
    with pytest.raises(CloseDisarmed):
        submit(service, '.06', when=NOW + timedelta(seconds=3))


def test_partial_reduction_reconciliation_recovers_interrupted_closure_write(db, monkeypatch):
    import forex_ai.execution.close_service as module
    service = GuardedCloseService(db_path=db, execution_enabled=True, identity_guard=lambda: None)
    submit(service)
    persist = module._persist_trade_closure
    def interrupted(*args, **kwargs):
        raise RuntimeError('simulated crash')
    monkeypatch.setattr(module, '_persist_trade_closure', interrupted)
    with pytest.raises(RuntimeError, match='simulated crash'):
        service.reconcile_close('intent-1', now_utc=NOW + timedelta(seconds=2), positions=(position(.06),))
    monkeypatch.setattr(module, '_persist_trade_closure', persist)
    service.reconcile_close('intent-1', now_utc=NOW + timedelta(seconds=3), positions=(position(.06),))
    submit(service, '.06', when=NOW + timedelta(seconds=4))


def test_mismatch_does_not_advance_verified_to_reconciled():
    result = reconcile_intent(item(S.PROTECTION_VERIFIED), positions=(position(sl=1.08),))
    assert 'PROTECTION_MISMATCH' in result.blocking_reasons
    assert result.intent.state is S.PROTECTION_VERIFIED


def test_protection_fence_survives_restart_until_matching_repair(db):
    def service(account='account-a'):
        return GuardedExecutionService(db_path=db, execution_enabled=True,
            identity_guard=lambda: None, bound_account_fingerprint=account)
    result = service().reconcile('intent-1', positions=(position(sl=1.08),))
    assert 'PROTECTION_MISMATCH' in result.blocking_reasons
    with pytest.raises(ExecutionDisarmed, match='ACTUAL_FILL_RISK'):
        service()._assert_entry_allowed(NOW)
    service('account-b')._assert_entry_allowed(NOW)
    service().reconcile('intent-1', positions=())
    with pytest.raises(ExecutionDisarmed, match='ACTUAL_FILL_RISK'):
        service()._assert_entry_allowed(NOW, ignore_intent_id='intent-1')
    service().reconcile('intent-1', positions=(position(),))
    with session(db) as con:
        assert con.execute("SELECT COUNT(*) FROM execution_protection_fences_v1").fetchone()[0] == 0
    with pytest.raises(ExecutionDisarmed, match='ACTUAL_FILL_RISK'):
        service()._assert_entry_allowed(NOW)


def test_protection_fence_ends_only_after_verified_closure(db):
    service = GuardedExecutionService(db_path=db, execution_enabled=True,
        identity_guard=lambda: None, bound_account_fingerprint='account-a')
    service.reconcile('intent-1', positions=(position(sl=1.08),))
    close = GuardedCloseService(db_path=db, execution_enabled=True, identity_guard=lambda: None,
                                 account_fingerprint='account-a')
    submit(close, outcome=SendOutcome(True))
    close.reconcile_close('intent-1', now_utc=NOW + timedelta(seconds=1), positions=(),
        deals=(BrokerDeal(ticket=901, order=88, position_id=77, symbol='EURUSD',
            volume=.1, price=1.1, entry=1, time_msc=int(NOW.timestamp()*1000)),))
    with session(db) as con:
        assert con.execute("SELECT COUNT(*) FROM execution_protection_fences_v1 f JOIN order_intents_v1 i ON i.intent_id=f.intent_id WHERE i.state!='CLOSED'").fetchone()[0] == 0
    # Closure clears protection fencing, not missing monetary history/receipt.
    with pytest.raises(ExecutionDisarmed, match='ACTUAL_FILL_RISK'):
        service._assert_entry_allowed(NOW)


def test_reconciler_binds_close_service_to_traced_account():
    import ast
    from pathlib import Path
    tree = ast.parse((Path(__file__).resolve().parents[1] / 'scripts/reconcile_execution.py').read_text())
    calls = [node for node in ast.walk(tree) if isinstance(node, ast.Call)
             and isinstance(node.func, ast.Name) and node.func.id == 'GuardedCloseService']
    assert len(calls) == 1
    account = next((k.value for k in calls[0].keywords if k.arg == 'account_fingerprint'), None)
    assert isinstance(account, ast.Name) and account.id == 'bound_account_fp'


def test_explicit_zero_close_volume_is_not_full_liquidation():
    contract = SymbolContract(symbol='EURUSD', digits=5, point=.00001, trade_tick_size=.00001,
        trade_contract_size=100000, volume_min=.01, volume_max=100, volume_step=.01,
        trade_stops_level=10, filling_mode=3)
    constants = dict(TRADE_ACTION_DEAL=1, ORDER_TYPE_BUY=0, ORDER_TYPE_SELL=1,
                     ORDER_FILLING_FOK=0, ORDER_FILLING_IOC=1, ORDER_FILLING_RETURN=2, ORDER_TIME_GTC=0)
    tick = TickSnapshot(symbol='EURUSD', bid=1.1, ask=1.1001, time_msc=1, captured_at_utc=NOW)
    kwargs: dict[str, Any] = dict(tick=tick, contract=contract, constants=constants,
                  policy=MT5MarketRequestPolicy(deviation_points=20, magic=1))
    with pytest.raises(MT5RequestError, match='invalid close volume'):
        build_close_request(position(), volume=D('0'), **kwargs)
    assert build_close_request(position(), **kwargs)['volume'] == .1
