"""Offline production guarded dispatch/readback monetary proof."""
import pytest
from datetime import datetime, timedelta
from decimal import Decimal as D

from forex_ai.execution.mt5 import MT5RetcodeClassifier, order_check_passed, intent_comment
from forex_ai.journal.db import session
from forex_ai.mt5.contracts import BrokerDeal, BrokerPosition
from tests.test_gate3_execution import NOW, constants, contract
from tests.test_guarded_entry_durable_receipts import prepared


def receipt_timestamp(db, intent_id):
    """Dispatch receipt timestamp (real dispatch time) for an intent.

    send_once() stamps the receipt with the real elapsed time, so fixture
    deal/observation times must be anchored to it, never to NOW.
    """
    with session(db) as con:
        row = con.execute(
            "SELECT timestamp_utc FROM execution_fill_risk_dispatch_v1 WHERE intent_id=?",
            (intent_id,),
        ).fetchone()
    return datetime.fromisoformat(row[0])


def dispatched(tmp_path):
    service, db, item, risk, request = prepared(tmp_path)
    service.send_once(item.intent_id, now_utc=NOW, request=request,
        send=lambda _: {"retcode":10009,"order":701},
        classify=MT5RetcodeClassifier(constants()).classify,
        fresh_revalidate=lambda _:risk, final_check=lambda _:{"retcode":0},
        is_final_check_passed=order_check_passed)
    comment = intent_comment(item.intent_id)
    receipt_ts = receipt_timestamp(db, item.intent_id)
    deal = BrokerDeal(ticket=702, order=701, position_id=703, symbol=item.symbol,
        volume=.1, price=1.1, time_msc=int((receipt_ts+timedelta(seconds=1)).timestamp()*1000), entry=0, comment=comment)
    position = BrokerPosition(ticket=703, symbol=item.symbol, side="BUY", volume=.1,
        price_open=1.1, price_current=1.1, sl=1.09, tp=1.12, comment=comment)
    return service, db, item, deal, position, receipt_ts


def test_synthetic_readback_clock_follows_delayed_dispatch_receipt(tmp_path):
    from broker_readback_times import readback_times

    from forex_ai.journal.db import initialize

    # Create a synthetic receipt with a late timestamp in a disposable DB.
    # The real dispatch ledger is immutable: never UPDATE a broker receipt.
    db = tmp_path / "synthetic-delayed-dispatch.db"
    initialize(db)
    delayed_dispatch = NOW + timedelta(seconds=10)
    with session(db) as con:
        con.execute(
            "INSERT INTO execution_fill_risk_dispatch_v1 "
            "(account_fingerprint,intent_id,reservation_id,timestamp_utc,"
            "approved_loss,risk_result_json) VALUES(?,?,?,?,?,?)",
            ("fixture-account", "delayed-intent", "fixture-reservation",
             delayed_dispatch.isoformat(), "10", "{}"),
        )
    times = readback_times(db, "delayed-intent")
    assert times.fill == delayed_dispatch + timedelta(seconds=1)
    assert times.restart == delayed_dispatch + timedelta(seconds=2)
    assert times.exit == delayed_dispatch + timedelta(seconds=3)
    assert times.exit_replay == delayed_dispatch + timedelta(seconds=4)
    assert times.fill > delayed_dispatch


def proof_row(db):
    with session(db) as con:
        return dict(con.execute("SELECT * FROM execution_fill_risk_v1").fetchone())


def test_guarded_safe_fill_uses_broker_pnl_and_receipt_fee(tmp_path):
    service, db, item, deal, position, receipt_ts = dispatched(tmp_path)
    calls=[]
    service.reconcile(item.intent_id, deals=(deal,), positions=(position,), orders=(),
        pending_orders=(), contract=contract(), now_utc=receipt_ts+timedelta(seconds=1),
        observed_at_utc=receipt_ts+timedelta(seconds=1), observed_account_fingerprint="fixture-account",
        calc_profit=lambda *args: (calls.append(args) or D('-5')))
    row=proof_row(db)
    assert row['reason'] is None
    with session(db) as con:
        import json
        fee=D(json.loads(con.execute('SELECT risk_result_json FROM execution_fill_risk_dispatch_v1').fetchone()[0])['conservative_fee_per_lot'])
    assert D(row['actual_loss']) == D('5')+fee*D('.1')
    assert calls == [('BUY','EURUSD',D('.1'),D('1.1'),D('1.09'))]


@pytest.mark.parametrize('case', ['excess','unavailable','account','stale','future','missing_pending','missing_deals','no_positions','positive_pnl','pending','wrong_entry'])
def test_guarded_proof_boundaries(tmp_path, case):
    from forex_ai.mt5.contracts import BrokerOrder
    service, db, item, deal, position, receipt_ts = dispatched(tmp_path)
    kwargs=dict(deals=(deal,), positions=(position,), pending_orders=(), orders=(),
        contract=contract(), now_utc=receipt_ts+timedelta(seconds=2),
        observed_at_utc=receipt_ts+timedelta(seconds=1), observed_account_fingerprint='fixture-account',
        calc_profit=lambda *args:D('-5'))
    expected=None
    if case=='excess':
        kwargs['calc_profit']=lambda *args:D('-11')
        expected='ACTUAL_FILL_RISK_EXCEEDS_APPROVAL'
    elif case=='positive_pnl': kwargs['calc_profit']=lambda *args:D('99')
    elif case=='pending':
        kwargs['positions']=(position.model_copy(update={'volume':.05}),)
        kwargs['deals']=(deal.model_copy(update={'volume':.05}),)
        kwargs['pending_orders']=(BrokerOrder(ticket=701,symbol=item.symbol,side='BUY',
            volume_initial=.1,volume_current=.05,price_open=1.11,sl=1.09,tp=1.12,state=3),)
        kwargs['calc_profit']=lambda side,symbol,vol,entry,sl:D('-4') if entry==D('1.1') else D('-8')
        expected='ACTUAL_FILL_RISK_EXCEEDS_APPROVAL'
    else:
        expected='ACTUAL_FILL_RISK_UNAVAILABLE'
        if case=='unavailable': kwargs['calc_profit']=lambda *args:None
        elif case=='account': kwargs['observed_account_fingerprint']='foreign'
        elif case=='stale': kwargs['now_utc']=receipt_ts+timedelta(seconds=10)
        elif case=='future': kwargs['observed_at_utc']=receipt_ts+timedelta(seconds=3)
        elif case=='missing_pending': kwargs['pending_orders']=None
        elif case=='missing_deals': kwargs['deals']=()
        elif case=='no_positions': kwargs['positions']=()
        elif case=='wrong_entry': kwargs['positions']=(position.model_copy(update={'price_open':1.2}),)
    service.reconcile(item.intent_id, **kwargs)
    row=proof_row(db)
    assert row['reason']==expected
    if case=='positive_pnl': assert D(row['actual_loss'])==0
    if case=='pending': assert D(row['actual_loss'])==12
    if expected=='ACTUAL_FILL_RISK_UNAVAILABLE': assert row['actual_loss'] is None


def test_reconcile_cli_threads_broker_observation_and_calculator():
    import ast
    from pathlib import Path
    tree=ast.parse((Path(__file__).resolve().parents[1]/'scripts/reconcile_execution.py').read_text())
    call=next(n for n in ast.walk(tree) if isinstance(n,ast.Call)
        and isinstance(n.func,ast.Attribute) and isinstance(n.func.value,ast.Name)
        and n.func.value.id=='entry_service' and n.func.attr=='reconcile')
    assert {'pending_orders','calc_profit','observed_account_fingerprint','observed_at_utc','now_utc'} <= {k.arg for k in call.keywords}


def test_conflicting_duplicate_deal_cannot_be_overwritten_by_safe_copy(tmp_path):
    service, db, item, deal, position, receipt_ts = dispatched(tmp_path)
    service.reconcile(
        item.intent_id, deals=(deal.model_copy(update={'price': 1.2}), deal),
        positions=(position,), pending_orders=(), orders=(), contract=contract(),
        now_utc=receipt_ts+timedelta(seconds=2), observed_at_utc=receipt_ts+timedelta(seconds=1),
        observed_account_fingerprint='fixture-account', calc_profit=lambda *args: D('-5'),
    )
    row = proof_row(db)
    assert row['reason'] == 'ACTUAL_FILL_RISK_UNAVAILABLE'
    assert row['actual_loss'] is None
