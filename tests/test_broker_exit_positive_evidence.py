"""Natural exits require full attributable evidence. Updated: 2026-11-15 20:39."""
from datetime import timedelta
import pytest
from forex_ai.execution.state import ExecutionState
from forex_ai.mt5.contracts import BrokerDeal
from test_execution_lifecycle_close import NOW, make_service


@pytest.mark.parametrize('case', ['partial', 'foreign_symbol', 'foreign_related', 'unknown_entry', 'conflict', 'valid', 'duplicate'])
def test_natural_exit_requires_unique_full_symbol_attributed_exits(tmp_path, case):
    service, db = make_service(tmp_path)
    deal = BrokerDeal(ticket=901, order=88, position_id=77, symbol='EURUSD',
        volume=.01, price=1.09, entry=1, profit=-1, reason=4,
        time_msc=int(NOW.timestamp()*1000))
    deals = {
        'partial': (deal.model_copy(update={'volume': .005}),),
        'foreign_symbol': (deal.model_copy(update={'symbol': 'GBPUSD'}),),
        'foreign_related': (deal, deal.model_copy(update={'ticket': 902, 'symbol': 'GBPUSD', 'entry': 0})),
        'unknown_entry': (deal.model_copy(update={'entry': None}),),
        'conflict': (deal, deal.model_copy(update={'profit': 999})),
        'valid': (deal,), 'duplicate': (deal, deal),
    }[case]
    result = service.reconcile_broker_exit('intent-1', now_utc=NOW+timedelta(seconds=1),
                                          positions=(), deals=deals)
    if case in ('valid', 'duplicate'):
        assert result.state is ExecutionState.CLOSED
        from forex_ai.journal.integration_repository import load_trade_closure
        assert load_trade_closure(db, 'intent-1')['final_pnl'] == '-1.0'
    else:
        assert result.state is not ExecutionState.CLOSED
