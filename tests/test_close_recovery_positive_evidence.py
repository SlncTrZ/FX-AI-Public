"""Close recovery must not convert absent history to confirmed elimination."""

import pytest
from forex_ai.execution.claims import MutationOperation
from forex_ai.execution.lifecycle import BrokerReadbackSnapshot, DurableExecutionLifecycle
from forex_ai.execution.state import ExecutionState
from tests.test_p7_atomic_dispatch_lifecycle import _lifecycle_env


@pytest.mark.parametrize('evidence', ['empty', 'wrong_order', 'partial', 'duplicate', 'conflict', 'partial_request', 'prior_exit', 'valid', 'valid_duplicate'])
def test_empty_close_readback_retains_open_intent(tmp_path, evidence):
    env = _lifecycle_env(tmp_path)
    lifecycle = DurableExecutionLifecycle(db_path=env['db'], account_fingerprint=env['bound_fp'])
    intent = env['make_intent']()
    risk = env['make_risk']()
    entry = lifecycle.dispatch_entry(intent=intent,
        request={'action': 1, 'symbol': intent.symbol, 'type': 0, 'volume': .1,
                 'price': 1.1, 'sl': 1.09, 'tp': 1.12, 'comment': env['comment_fn'](intent.intent_id)},
        fence_context=lambda cur: env['make_fence'](cur, op=MutationOperation.ENTRY, risk_res=risk),
        order_check=env['broker'].order_check, order_send=env['broker'].order_send,
        classify=env['classifier'].classify, now_utc=env['now'], risk_result=risk,
        readback_provider=env['broker'].snapshot)
    assert entry.intent.state is ExecutionState.RECONCILED
    position = next(iter(env['broker'].positions.values()))
    env['broker'].mode = 'NO_APPLY_CLOSE'
    close = lifecycle.submit_close(intent_id=intent.intent_id, position=position, tick=None,
        request={'action': 1, 'position': position.ticket, 'symbol': intent.symbol,
                 'type': 1, 'volume': .05 if evidence in ('partial_request', 'prior_exit') else .1, 'price': 1.105},
        fence_context=lambda cur: env['make_fence'](cur, op=MutationOperation.CLOSE),
        order_check=env['broker'].order_check, order_send=env['broker'].order_send,
        classify=env['classifier'].classify, now_utc=env['now'])
    assert close.mutation is not None
    from forex_ai.mt5.contracts import BrokerDeal
    deal = BrokerDeal(ticket=9001, order=9991, position_id=position.ticket,
        symbol=intent.symbol, volume=.1, price=1.105, profit=5,
        time_msc=int(env['now'].timestamp()*1000), entry=1)
    deals = {'empty': (), 'wrong_order': (deal.model_copy(update={'order': 9992}),),
        'partial': (deal.model_copy(update={'volume': .05}),),
        'conflict': (deal, deal.model_copy(update={'symbol': 'GBPUSD'})),
        'partial_request': (deal.model_copy(update={'volume': .05}),),
        'prior_exit': (deal.model_copy(update={'volume': .05}),
            deal.model_copy(update={'ticket': 9000, 'order': 9990, 'volume': .05})),
        'duplicate': (deal.model_copy(update={'volume': .05}), deal.model_copy(update={'volume': .05})),
        'valid': (deal,), 'valid_duplicate': (deal, deal)}[evidence]
    result = lifecycle.reconcile_close(close.mutation.mutation_id,
        readback=BrokerReadbackSnapshot(deals=deals), now_utc=env['now'])
    if evidence in ('valid', 'valid_duplicate', 'prior_exit'):
        assert result.reconciled
        assert result.intent.state is ExecutionState.CLOSED
        replay = lifecycle.reconcile_close(close.mutation.mutation_id,
            readback=BrokerReadbackSnapshot(), now_utc=env['now'])
        assert replay.reconciled
        assert replay.intent.state is ExecutionState.CLOSED
        return
    assert not result.reconciled
    assert result.intent.state is not ExecutionState.CLOSED
    assert result.blocking_reasons == ('CLOSE_READBACK_UNCONFIRMED',)
