from datetime import datetime, timezone
from decimal import Decimal

from forex_ai.execution.reconcile import reconcile_intent
from forex_ai.execution.state import ExecutionState, OrderIntent
from forex_ai.mt5.contracts import BrokerPosition, SymbolContract
from dataclasses import replace


def test_positive_but_wrong_protection_is_not_verified():
    intent = OrderIntent('i', 'c', 'key', 'EURUSD', 'BUY', Decimal('0.1'),
                         Decimal('1.10'), Decimal('1.09'), Decimal('1.12'),
                         ExecutionState.FILLED, datetime.now(timezone.utc),
                         broker_position_ticket=99, filled_volume=Decimal('0.1'))
    position = BrokerPosition(ticket=99, symbol='EURUSD', side='BUY', volume=0.1,
                              price_open=1.1, price_current=1.1, sl=1.10, tp=1.11)
    result = reconcile_intent(intent, positions=(position,))
    assert result.intent.state is ExecutionState.FILLED
    assert 'PROTECTION_MISMATCH' in result.blocking_reasons


def test_matching_protection_within_half_broker_tick_is_verified():
    intent = OrderIntent('i', 'c', 'key', 'EURUSD', 'BUY', Decimal('0.1'),
                         Decimal('1.10'), Decimal('1.09'), Decimal('1.12'),
                         ExecutionState.FILLED, datetime.now(timezone.utc),
                         broker_position_ticket=99, filled_volume=Decimal('0.1'))
    position = BrokerPosition(ticket=99, symbol='EURUSD', side='BUY', volume=0.1,
                              price_open=1.1, price_current=1.1, sl=1.090005, tp=1.120005)
    contract = SymbolContract(symbol='EURUSD', digits=5, point=0.00001,
                              trade_tick_size=0.00001, trade_contract_size=100000,
                              volume_min=0.01, volume_max=100, volume_step=0.01)
    assert reconcile_intent(intent, positions=(position,), contract=contract).intent.state is ExecutionState.RECONCILED
    outside = position.model_copy(update={'sl': 1.090006})
    assert 'PROTECTION_MISMATCH' in reconcile_intent(intent, positions=(outside,), contract=contract).blocking_reasons
    wrong = contract.model_copy(update={'symbol': 'GBPUSD'})
    assert 'PROTECTION_CONTRACT_MISMATCH' in reconcile_intent(intent, positions=(position,), contract=wrong).blocking_reasons
