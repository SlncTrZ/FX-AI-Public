"""Guarded close must retain uncertainty. Updated: 2026-11-15 20:39."""
from datetime import timedelta
import pytest

from forex_ai.execution.controller import SendOutcome
from forex_ai.execution.state import ExecutionState
from test_execution_lifecycle_close import NOW, make_service


@pytest.mark.parametrize('evidence', ['empty', 'entry', 'foreign_symbol', 'foreign_related', 'partial', 'conflict', 'foreign_account', 'wrong_order', 'order_partial', 'valid', 'duplicate'])
def test_guarded_close_empty_readback_does_not_release_position(tmp_path, evidence):
    service, db = make_service(tmp_path)
    service.submit_close_once('intent-1', now_utc=NOW, exit_reason='STRATEGY_INVALIDATION',
        request={'position': 77, 'symbol': 'EURUSD', 'volume': 0.01},
        final_check=lambda _: {'retcode': 0}, is_final_check_passed=lambda _: True,
        send=lambda _: {'retcode': 10009, 'order': 88},
        classify=lambda _: SendOutcome(True, broker_order_ticket=88))
    before = service.repository.get('intent-1')
    assert before is not None
    from forex_ai.mt5.contracts import BrokerDeal
    deal = BrokerDeal(ticket=901, order=88, position_id=77, symbol='EURUSD',
        volume=.01, price=1.1, entry=1, time_msc=int(NOW.timestamp()*1000))
    deals = {
        'empty': (), 'entry': (deal.model_copy(update={'entry': 0}),),
        'foreign_symbol': (deal.model_copy(update={'symbol': 'GBPUSD'}),),
        'foreign_related': (deal, deal.model_copy(update={'ticket': 902, 'symbol': 'GBPUSD', 'entry': 0})),
        'partial': (deal.model_copy(update={'volume': .005}),),
        'conflict': (deal, deal.model_copy(update={'profit': 999})),
        'wrong_order': (deal.model_copy(update={'order': 89}),),
        'order_partial': (deal.model_copy(update={'volume': .005}),
                          deal.model_copy(update={'ticket': 902, 'order': 89, 'volume': .005})),
        'foreign_account': (deal,), 'valid': (deal,), 'duplicate': (deal, deal),
    }[evidence]
    if evidence == 'foreign_account':
        service.account_fingerprint = 'foreign-account'
    result = service.reconcile_close('intent-1', now_utc=NOW+timedelta(seconds=1),
                                     positions=(), deals=deals)
    if evidence in ('valid', 'duplicate'):
        assert result.state is ExecutionState.CLOSED
        return
    assert result.state is not ExecutionState.CLOSED
    after = service.repository.get('intent-1')
    assert after is not None and after.state is before.state
