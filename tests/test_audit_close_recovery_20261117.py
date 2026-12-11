"""Broker-inert close/recovery audit regressions."""
from dataclasses import replace
from decimal import Decimal as D
from forex_ai.execution.reconcile import reconcile_intent
from forex_ai.execution.state import ExecutionState as S
from forex_ai.mt5.contracts import BrokerDeal, BrokerOrder
from tests.test_execution_lifecycle_close import make_service, NOW
from tests.test_crash_recovery_audit import _reserve, _make_intent
from forex_ai.execution.recovery import reconcile_account_reservations_and_claims
from forex_ai.execution.mt5 import intent_comment
from forex_ai.journal.db import initialize
from forex_ai.journal.integration_repository import SQLiteIntentRepository
from forex_ai.risk.reservations import RiskReservationStore, ReservationState
import pytest
from forex_ai.execution.controller import SendOutcome
from forex_ai.execution.claims import list_mutations_for_intent, MutationState
from forex_ai.mt5.contracts import BrokerPosition


def test_done_partial_close_verifies_residual_and_allows_next_close(tmp_path):
    service, db = make_service(tmp_path)
    def submit(volume):
        from datetime import timedelta
        when = NOW + timedelta(seconds=len(list_mutations_for_intent(db, 'intent-1')))
        return service.submit_close_once('intent-1', now_utc=when, exit_reason='REDUCE',
            request={'position': 77, 'volume': volume}, final_check=lambda _: {},
            is_final_check_passed=lambda _: True, send=lambda _: {'order': 88, 'volume': volume},
            classify=lambda _: SendOutcome(True, broker_order_ticket=88))
    submit(.004)
    residual = BrokerPosition(ticket=77, symbol='EURUSD', side='BUY', volume=.006,
        price_open=1.1, price_current=1.1, sl=1.09, tp=1.12)
    result = service.reconcile_close('intent-1', now_utc=NOW, positions=(residual,))
    assert result.state is S.RECONCILED
    mutation = list_mutations_for_intent(db, 'intent-1')[-1]
    assert mutation.state is MutationState.RECONCILED
    assert mutation.last_reason == 'PARTIAL_REDUCTION_VERIFIED'
    submit(.006)
    assert len(list_mutations_for_intent(db, 'intent-1')) == 2

from forex_ai.journal.integration_repository import load_trade_closure
from forex_ai.execution.close_service import GuardedCloseService, CloseDisarmed


def test_close_restart_with_observed_account_closes_without_resend(tmp_path):
    service, db = make_service(tmp_path)
    service.account_fingerprint = 'observed-account'
    service.submit_close_once('intent-1', now_utc=NOW, exit_reason='WEEKEND_CLOSE',
        request={'position': 77, 'volume': .01}, final_check=lambda _: {},
        is_final_check_passed=lambda _: True, send=lambda _: {'order': 88},
        classify=lambda _: SendOutcome(True, broker_order_ticket=88))
    restarted = GuardedCloseService(db_path=db, execution_enabled=True,
        identity_guard=lambda: None, account_fingerprint='observed-account')
    def unexpected_send(_):
        pytest.fail('duplicate send')
    with pytest.raises(CloseDisarmed):
        restarted.submit_close_once('intent-1', now_utc=NOW, exit_reason='WEEKEND_CLOSE',
            request={'position': 77, 'volume': .01}, final_check=unexpected_send,
            is_final_check_passed=lambda _: True, send=unexpected_send,
            classify=lambda _: SendOutcome(True))
    deal = BrokerDeal(ticket=9, order=88, position_id=77, symbol='EURUSD',
        volume=.01, price=1.1, time_msc=1, entry=1)
    assert restarted.reconcile_close('intent-1', now_utc=NOW,
        positions=(), deals=(deal,)).state is S.CLOSED
    assert len(list_mutations_for_intent(db, 'intent-1')) == 1


@pytest.mark.parametrize('case', ['missing_ack', 'wrong_ack', 'wrong_residual', 'foreign_symbol', 'foreign_account'])
def test_done_residual_rejects_incomplete_or_contradictory_proof(tmp_path, case):
    service, db = make_service(tmp_path)
    response = {'order': 88, 'volume': .004}
    if case == 'missing_ack':
        response.pop('volume')
    if case == 'wrong_ack':
        response['volume'] = .003
    service.submit_close_once('intent-1', now_utc=NOW, exit_reason='REDUCE',
        request={'position': 77, 'volume': .004}, final_check=lambda _: {},
        is_final_check_passed=lambda _: True, send=lambda _: response,
        classify=lambda _: SendOutcome(True, broker_order_ticket=88))
    residual = BrokerPosition(ticket=77, symbol='GBPUSD' if case == 'foreign_symbol' else 'EURUSD',
        side='BUY', volume=.007 if case == 'wrong_residual' else .006,
        price_open=1.1, price_current=1.1, sl=1.09, tp=1.12)
    if case == 'foreign_account':
        service.account_fingerprint = 'other'
    service.reconcile_close('intent-1', now_utc=NOW, positions=(residual,))
    assert list_mutations_for_intent(db, 'intent-1')[-1].state is MutationState.ACK_ACCEPTED
    assert load_trade_closure(db, 'intent-1')['outcome_class'] == 'ACCEPTED'


def test_weekend_main_passes_observed_account_fingerprint(tmp_path, monkeypatch):
    import importlib.util
    from pathlib import Path
    from types import SimpleNamespace as NS
    from forex_ai.risk.reservations import derive_account_fingerprint
    spec = importlib.util.spec_from_file_location('audit_weekend', Path(__file__).resolve().parents[1]/'scripts/close_before_weekend.py')
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    service, db = make_service(tmp_path)
    raw = {'login': 1234, 'server': 'Fake-Server', 'currency': 'USD', 'trade_allowed': True}
    broker = NS(positions=(), contracts=(), ticks=())
    class Coordinator:
        def __init__(self, **kw): pass
        def sync_once(self, **kw): return NS(ready=True, raw_account=raw, broker_state=broker)
        def close(self): pass
    class Client:
        def __init__(self, cfg): pass
        def account_info(self): return raw
        def terminal_info(self): return {}
        def execution_constants(self): return {}
    captured = {}
    def close_service(**kw):
        captured.update(kw)
        return service
    monkeypatch.setattr(mod, 'weekend_force_close_due', lambda _: True)
    monkeypatch.setattr(mod, 'load_runtime_config', lambda: NS(db_path=db, symbols=('EURUSD',)))
    monkeypatch.setattr(mod, 'load_execution_enabled', lambda: True)
    monkeypatch.setattr(mod, 'load_strategy_snapshot', lambda: None)
    monkeypatch.setattr(mod, 'required_raw_bars', lambda *a, **kw: 80)
    monkeypatch.setattr(mod, 'MT5Client', Client)
    monkeypatch.setattr(mod, 'MT5ResyncCoordinator', Coordinator)
    monkeypatch.setattr(mod, 'assert_account_matches', lambda *a, **kw: None)
    monkeypatch.setattr(mod, 'broker_trade_permitted', lambda *a: True)
    monkeypatch.setattr(mod, 'MT5RetcodeClassifier', lambda _: None)
    monkeypatch.setattr(mod, 'GuardedCloseService', close_service)
    assert mod.main() == 0
    assert captured.get('account_fingerprint') == derive_account_fingerprint(1234, 'Fake-Server', 'USD')



@pytest.mark.parametrize('requested', [False, True])
@pytest.mark.parametrize('residual', ['position_identifier', 'working_order'])
def test_exit_deals_do_not_release_surviving_exposure(tmp_path, requested, residual):
    service, _ = make_service(tmp_path)
    current = replace(service.repository.get('intent-1'), broker_order_ticket=10)
    service.repository.save(current)
    if requested:
        service.submit_close_once('intent-1', now_utc=NOW, exit_reason='TEST',
            request={'position': 77, 'volume': .01}, final_check=lambda _: {},
            is_final_check_passed=lambda _: True, send=lambda _: {'order': 88},
            classify=lambda _: SendOutcome(True, broker_order_ticket=88))
    deal = BrokerDeal(ticket=9, order=88, position_id=77, symbol='EURUSD',
                      volume=.01, price=1.1, time_msc=1, entry=1)
    positions = ()
    pending = ()
    if residual == 'position_identifier':
        positions = (BrokerPosition(ticket=99, identifier=77, symbol='EURUSD', side='BUY',
                                    volume=.01, price_open=1.1, price_current=1.1),)
    else:
        pending = (BrokerOrder(ticket=current.broker_order_ticket, symbol='EURUSD', state=3,
                               volume_initial=.02, volume_current=.01, price_open=1.1),)
    method = service.reconcile_close if requested else service.reconcile_broker_exit
    result = method('intent-1', now_utc=NOW, positions=positions, deals=(deal,), pending_orders=pending)
    assert result.state is S.RECONCILED


@pytest.mark.parametrize('requested', [False, True])
def test_closure_pnl_includes_all_unique_deal_costs(tmp_path, requested):
    service, db = make_service(tmp_path)
    if requested:
        service.submit_close_once('intent-1', now_utc=NOW, exit_reason='TEST',
            request={'position': 77, 'volume': .01}, final_check=lambda _: {},
            is_final_check_passed=lambda _: True, send=lambda _: {'order': 88},
            classify=lambda _: SendOutcome(True, broker_order_ticket=88))
    entry = BrokerDeal(ticket=1, order=10, position_id=77, symbol='EURUSD',
        volume=.01, price=1.1, time_msc=1, entry=0, commission=-.2, fee=-.1)
    exit = BrokerDeal(ticket=2, order=88, position_id=77, symbol='EURUSD',
        volume=.01, price=1.11, time_msc=2, entry=1, profit=2.5, commission=-.2, swap=-.3, fee=-.1)
    method = service.reconcile_close if requested else service.reconcile_broker_exit
    result = method('intent-1', now_utc=NOW, positions=(), deals=(entry, exit, exit))
    assert result.state is S.CLOSED
    assert D(load_trade_closure(db, 'intent-1')['final_pnl']) == D('1.6')


@pytest.mark.parametrize('reservation_state', ['INFLIGHT', 'OPEN'])
def test_filled_history_order_retains_and_quarantines_reservation(tmp_path, reservation_state):
    db = tmp_path/'recover.db'
    initialize(db)
    store = RiskReservationStore(db)
    rid = _reserve(store, acct_fp='account-a', candidate_id='c', opp_id='o', idem_key='k')
    store.mark_inflight(rid, account_fingerprint='account-a', now_utc=NOW)
    if reservation_state == 'OPEN':
        store.mark_open(rid, account_fingerprint='account-a', now_utc=NOW,
                        broker_order_ticket=88, broker_position_ticket=None)
    _make_intent(SQLiteIntentRepository(db), intent_id='i', candidate_id='c', state=S.SEND_STARTED)
    order = BrokerOrder(ticket=88, symbol='XAUUSDm', volume_initial=.01,
                        volume_current=0, price_open=2750, state=4, comment=intent_comment('i'))
    report = reconcile_account_reservations_and_claims(db, account_fingerprint='account-a',
                                                       orders=(order,), now_utc=NOW)
    assert not report.promoted_open
    assert not report.released
    assert rid in report.quarantined
    assert store.get_reservation(rid).state.value == reservation_state
    assert SQLiteIntentRepository(db).get('i').state is not S.CANCELLED



def test_partial_fill_cumulative_progress_is_persistable(tmp_path):
    service, _ = make_service(tmp_path)
    intent = replace(service.repository.get('intent-1'), state=S.PARTIALLY_FILLED,
                     volume=D('.03'), filled_volume=D('.01'), broker_order_ticket=88)
    deal = BrokerDeal(ticket=1, order=88, position_id=77, symbol='EURUSD',
                      volume=.02, price=1.1, time_msc=1, entry=0)
    result = reconcile_intent(intent, deals=(deal,))
    assert result.intent.filled_volume == D('.02')
    assert result.transition_path[-1].filled_volume == D('.02')
    assert result.intent.state is S.PARTIALLY_FILLED
    for step in result.transition_path:
        service.repository.save(step)
    saved = service.repository.get('intent-1')
    assert saved is not None and saved.filled_volume == D('.02')
    replay = reconcile_intent(saved, deals=(deal, deal))
    assert replay.intent.filled_volume == D('.02')
    assert replay.transition_path == ()


@pytest.mark.parametrize('post_readback', ['complete', 'empty', 'partial'])
def test_weekend_main_durable_close_restart_with_real_service(tmp_path, monkeypatch, capsys, post_readback):
    """Characterization: real entrypoint/builder/classifier/service; broker boundary faked."""
    import importlib.util
    import json
    from pathlib import Path
    from types import SimpleNamespace as NS
    from forex_ai.risk.reservations import derive_account_fingerprint

    spec = importlib.util.spec_from_file_location(
        'audit_weekend_unified', Path(__file__).resolve().parents[1] / 'scripts/close_before_weekend.py')
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    _, db = make_service(tmp_path)
    raw = {'login': 1234, 'server': 'Fake-Server', 'currency': 'USD', 'trade_allowed': True}
    fingerprint = derive_account_fingerprint(1234, 'Fake-Server', 'USD')
    managed = BrokerPosition(ticket=77, symbol='EURUSD', side='BUY', volume=.01,
        price_open=1.1, price_current=1.11, sl=1.09, tp=1.12)
    # External exposure is deliberately not represented by an intent.
    external_position = managed.model_copy(update={'ticket': 999})
    contract = NS(symbol='EURUSD', volume_min=.001, volume_step=.001, filling_mode=1)
    tick = NS(symbol='EURUSD', bid=1.11, ask=1.1102)
    entry = BrokerDeal(ticket=1, order=10, position_id=77, symbol='EURUSD',
        volume=.01, price=1.1, time_msc=1, entry=0, commission=-.2)
    exit = BrokerDeal(ticket=2, order=88, position_id=77, symbol='EURUSD',
        volume=.01, price=1.11, time_msc=2, entry=1, profit=2.5, commission=-.2, swap=-.3, fee=-.1)
    partial = exit.model_copy(update={'volume': .004})
    post_deals = {'complete': (entry, exit, exit), 'empty': (), 'partial': (entry, partial)}[post_readback]
    snapshots = [NS(positions=(managed, external_position), contracts=(contract,), ticks=(tick,), recent_deals=()),
                 NS(positions=(external_position,), contracts=(contract,), ticks=(tick,), recent_deals=post_deals)]
    checked, sent, syncs, closed = [], [], [], []
    constants = {'ORDER_TYPE_BUY': 0, 'ORDER_TYPE_SELL': 1, 'TRADE_ACTION_DEAL': 1,
                 'ORDER_TIME_GTC': 0, 'ORDER_FILLING_FOK': 0, 'ORDER_FILLING_IOC': 1}
    class Client:
        def __init__(self, cfg): pass
        def account_info(self): return raw
        def terminal_info(self): return {}
        def execution_constants(self): return constants
        def order_check(self, request):
            checked.append(dict(request))
            return {'retcode': 0}
        def close_position(self, request):
            sent.append(dict(request))
            return {'retcode': 10009, 'order': 88, 'volume': .01}
    class Coordinator:
        def __init__(self, **kw): pass
        def sync_once(self, **kw):
            syncs.append(kw)
            return NS(ready=True, raw_account=raw, broker_state=snapshots[len(syncs)-1])
        def close(self): closed.append(True)
    monkeypatch.setattr(mod, 'weekend_force_close_due', lambda _: True)
    monkeypatch.setattr(mod, 'load_runtime_config', lambda: NS(db_path=db, symbols=('EURUSD',)))
    monkeypatch.setattr(mod, 'load_execution_enabled', lambda: True)
    monkeypatch.setattr(mod, 'load_strategy_snapshot', lambda: None)
    monkeypatch.setattr(mod, 'required_raw_bars', lambda *a, **kw: 80)
    monkeypatch.setattr(mod, 'MT5Client', Client)
    monkeypatch.setattr(mod, 'MT5ResyncCoordinator', Coordinator)
    monkeypatch.setattr(mod, 'assert_account_matches', lambda *a, **kw: None)
    monkeypatch.setattr(mod, 'broker_trade_permitted', lambda *a: True)
    assert mod.main() == 0
    output = json.loads(capsys.readouterr().out)
    assert output['submitted'] == ['intent-1']
    assert output['external_position_tickets_untouched'] == [999]
    assert closed == [True] and len(syncs) == 2
    assert checked == sent and len(sent) == 1
    assert {key: sent[0][key] for key in ('position', 'symbol', 'volume', 'type', 'price')} == {
        'position': 77, 'symbol': 'EURUSD', 'volume': .01, 'type': 1, 'price': 1.11}
    mutations = list_mutations_for_intent(db, 'intent-1')
    assert len(mutations) == 1
    assert mutations[0].account_fingerprint == fingerprint
    assert mutations[0].broker_order_ticket == 88
    assert mutations[0].state is (MutationState.RECONCILED if post_readback == 'complete' else MutationState.ACK_ACCEPTED)
    persisted = SQLiteIntentRepository(db).get('intent-1')
    assert persisted is not None
    assert persisted.state is (S.CLOSED if post_readback == 'complete' else S.RECONCILED)
    restarted = GuardedCloseService(db_path=db, execution_enabled=True,
        identity_guard=lambda: None, account_fingerprint=fingerprint)
    def no_resend(_): pytest.fail('restart attempted broker interaction')
    with pytest.raises(CloseDisarmed):
        restarted.submit_close_once('intent-1', now_utc=NOW, exit_reason='WEEKEND_CLOSE',
            request=sent[0], final_check=no_resend, is_final_check_passed=lambda _: True,
            send=no_resend, classify=no_resend)
    assert restarted.reconcile_close('intent-1', now_utc=NOW,
        positions=(external_position,), deals=(entry, exit, exit)).state is S.CLOSED
    closure = load_trade_closure(db, 'intent-1')
    assert closure['exit_reason'] == 'WEEKEND_CLOSE'
    assert D(closure['final_pnl']) == D('1.7')
    before = (SQLiteIntentRepository(db).get('intent-1'), list_mutations_for_intent(db, 'intent-1'), closure)
    assert restarted.reconcile_close('intent-1', now_utc=NOW, positions=(), deals=()).state is S.CLOSED
    assert before == (SQLiteIntentRepository(db).get('intent-1'), list_mutations_for_intent(db, 'intent-1'), load_trade_closure(db, 'intent-1'))
    assert len(sent) == 1


@pytest.mark.parametrize('requested', [False, True])
def test_conflicting_duplicate_costs_do_not_establish_closure(tmp_path, requested):
    """Cost summation must not weaken conflicting-ticket evidence rejection."""
    service, db = make_service(tmp_path)
    if requested:
        service.submit_close_once('intent-1', now_utc=NOW, exit_reason='TEST',
            request={'position': 77, 'volume': .01}, final_check=lambda _: {},
            is_final_check_passed=lambda _: True, send=lambda _: {'order': 88},
            classify=lambda _: SendOutcome(True, broker_order_ticket=88))
    exit = BrokerDeal(ticket=2, order=88, position_id=77, symbol='EURUSD',
        volume=.01, price=1.11, time_msc=2, entry=1, profit=2.5, commission=-.2)
    contradiction = exit.model_copy(update={'commission': -.3})
    before = (service.repository.get('intent-1'), list_mutations_for_intent(db, 'intent-1'), load_trade_closure(db, 'intent-1'))
    method = service.reconcile_close if requested else service.reconcile_broker_exit
    assert method('intent-1', now_utc=NOW, positions=(), deals=(exit, contradiction)).state is S.RECONCILED
    assert before == (service.repository.get('intent-1'), list_mutations_for_intent(db, 'intent-1'), load_trade_closure(db, 'intent-1'))
    assert method('intent-1', now_utc=NOW, positions=(), deals=(exit, exit)).state is S.CLOSED
    assert D(load_trade_closure(db, 'intent-1')['final_pnl']) == D('2.3')
