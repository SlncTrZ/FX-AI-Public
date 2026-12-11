"""Bridge the runtime trigger and journal protocol with a broker-inert port."""
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal
from types import SimpleNamespace

import pytest

from forex_ai.execution.claims import (
    MutationState,
    list_mutations_for_intent,
    update_lifecycle_record,
    upsert_lifecycle_anchor,
)
from forex_ai.execution.close_service import GuardedCloseService
from forex_ai.execution.mt5 import MT5MarketRequestPolicy
from forex_ai.integration.adapters import (
    account_snapshot,
    broker_position,
    symbol_contract,
    tick_snapshot,
)
from forex_ai.journal.integration_repository import persist_candidate
from forex_ai.mt5.contracts import BrokerDeal, BrokerState
from forex_ai.runtime import strategy_partial_close as lane
from forex_ai.strategy.contracts import CandidateEnvelope
from tests.test_execution_lifecycle_close import NOW, make_service


@pytest.mark.parametrize('reply_lost', [False, True])
def test_runtime_uses_frozen_plan_without_repeating_close_after_restart(tmp_path, monkeypatch, reply_lost):
    service, db = make_service(tmp_path)
    now = NOW + timedelta(seconds=5)
    raw = {'login': 777, 'server': 'fixture', 'currency': 'USD', 'balance': 100., 'equity': 100., 'leverage': 100,
           'trade_allowed': True, 'trade_expert': True}
    account = account_snapshot(raw, captured_at_utc=now)
    service.account_fingerprint = account.identity_fingerprint
    stored = service.repository.get('intent-1')
    assert stored is not None
    intent = replace(stored, filled_volume=Decimal('.1'), volume=Decimal('.1'), broker_order_ticket=79)
    service.repository.save(intent)
    candidate = CandidateEnvelope('candidate-1', 'test', 'fixture', '1', 'EURUSD', 'BUY', 1.1, 1.09, 1.12,
        NOW, int(NOW.timestamp()*1000), NOW+timedelta(hours=1), 'test', 'test', strategy_config_fingerprint='configuration')
    persist_candidate(db, candidate, partial_close_plan=(account.identity_fingerprint, 'package', (('take-1', '.8', '.3'),)))
    upsert_lifecycle_anchor(db, intent_id=intent.intent_id, account_fingerprint=account.identity_fingerprint,
        candidate_id=candidate.candidate_id, symbol='EURUSD', side='BUY', original_entry=intent.entry,
        original_stop_loss=intent.stop_loss, original_take_profit=intent.take_profit, expected_volume=intent.volume,
        lifecycle_state=intent.state.value, now_utc=NOW, config_fingerprint='configuration')
    update_lifecycle_record(db, intent.intent_id, now_utc=NOW, protection_verified=True, broker_position_ticket=77)
    original = {'ticket':77, 'identifier':77, 'symbol':'EURUSD', 'type':0, 'volume':.1, 'price_open':1.1,
                'price_current':1.11, 'sl':1.09, 'tp':1.12}
    spec = {'name':'EURUSD', 'digits':5, 'point':.00001, 'trade_contract_size':100000., 'volume_min':.01,
            'volume_step':.01, 'volume_max':100., 'filling_mode':2}
    quote = {'bid':1.108, 'ask':1.1083, 'time_msc':int(now.timestamp()*1000)}
    contract = symbol_contract(spec, trade_allowed=True, market_orders_allowed=True, session_open=True)
    entry = BrokerDeal(ticket=51, order=79, position_id=77, symbol='EURUSD', volume=.1, price=1.1,
                       time_msc=int(NOW.timestamp()*1000), entry=0)
    position = broker_position(original, buy_type=0, sell_type=1)
    broker = BrokerState(account=account, contracts=(contract,), positions=(position,),
        recent_deals=(entry,), ticks=(tick_snapshot(quote, symbol='EURUSD', captured_at_utc=now),), reconciled_at_utc=now)
    sent = []
    def send(request):
        sent.append(request)
        return None if reply_lost else {'retcode':10009, 'order':88, 'volume':.03}
    client = SimpleNamespace(account_info=lambda: raw, terminal_info=lambda: {'connected':True,'trade_allowed':True,'tradeapi_disabled':False},
        symbol_info=lambda _:spec, active_orders=list, positions=lambda:[original], tick=lambda _:quote,
        order_check=lambda _: {'retcode':0}, close_position=send)
    monkeypatch.setattr(lane, 'assert_account_matches', lambda *a, **kw: None)
    monkeypatch.setattr(lane, 'load_execution_enabled', lambda: True)
    monkeypatch.setattr(lane, 'cutover_marker', lambda: tmp_path/'no-cutover')
    constants = {'POSITION_TYPE_BUY':0,'POSITION_TYPE_SELL':1,'ORDER_TYPE_BUY':0,'ORDER_TYPE_SELL':1,
                 'TRADE_ACTION_DEAL':1,'ORDER_FILLING_IOC':1,'ORDER_TIME_GTC':0}
    def manage(target, snapshot):
        lane.manage_strategy_partial_close(service=target, broker=snapshot, intent=intent, client=client,
            constants=constants, policy=MT5MarketRequestPolicy(deviation_points=20, magic=260904), clock=lambda: now)

    manage(service, broker)
    assert len(sent)==1 and sent[0]['volume']==.03 and sent[0]['position']==77
    restarted = GuardedCloseService(db_path=db, execution_enabled=True, identity_guard=lambda: None,
                                     account_fingerprint=account.identity_fingerprint)
    residual = position.model_copy(update={'volume':.07})
    original['volume']=.07
    reduced = BrokerDeal(ticket=52, order=88, position_id=77, symbol='EURUSD', volume=.03,
        price=1.108, time_msc=int(now.timestamp()*1000), entry=1, comment=sent[0]['comment'])
    restarted.reconcile_close(intent.intent_id, now_utc=now, positions=(residual,), deals=(entry, reduced), pending_orders=())
    assert list_mutations_for_intent(db, intent.intent_id)[-1].state is MutationState.RECONCILED
    manage(restarted, broker.model_copy(update={'positions':(residual,), 'recent_deals':(entry,reduced)}))
    assert len(sent)==1
