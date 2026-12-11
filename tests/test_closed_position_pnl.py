import json
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest

from forex_ai.journal.db import initialize, session
from forex_ai.journal.repository import upsert_mt5_deals
from forex_ai.mt5.contracts import AccountSnapshot, BrokerPosition, BrokerState
from forex_ai.risk.closed_position_pnl import prove_closed_position_pnl


@pytest.mark.parametrize('case', ['complete', 'partial', 'netted', 'wrong_side', 'gap',
                                  'fractional_gap', 'foreign_exit', 'missing_cost', 'live_identifier',
                                  'conflicting_instance', 'competing_receipt', 'prior_entry'])
def test_closed_position_pnl_requires_account_volume_and_cost_proof(tmp_path, case):
    db = tmp_path / 'proof.db'
    initialize(db)
    dispatched = datetime(2026, 11, 25, 12, tzinfo=timezone.utc)
    captured = dispatched + timedelta(seconds=10, milliseconds=500 if case == 'fractional_gap' else 0)
    account = AccountSnapshot(login=101, server='Broker', currency='USD', balance=1000,
                              equity=1000, margin=0, margin_free=1000, leverage=100,
                              captured_at_utc=captured)
    identity = (account.login, account.server, account.currency)
    fingerprint = account.identity_fingerprint
    stamp = dispatched.isoformat()
    with session(db) as con:
        con.execute("""INSERT INTO order_intents_v1 VALUES
            ('i','c','k','EURUSD','BUY','0.1','1.1','1.09','1.12','CLOSED',?,10,10,'0.1',NULL,?)""",
                    (stamp, stamp))
        con.execute("""INSERT INTO risk_reservations_v1(reservation_id,account_fingerprint,
            account_currency,opportunity_id,candidate_id,idempotency_key,strategy_id,canonical_symbol,
            broker_symbol,side,correlation_group,volume,risk_amount,margin_required,state,
            created_at_utc,updated_at_utc,broker_order_ticket,broker_position_ticket,conversion_metadata_json,payload_json)
            VALUES ('r',?,'USD','o','c','k','instance-1','EURUSD','EURUSD','BUY','fx','0.1','5','10',
                    'RELEASED',?,?,10,10,'{}',?)""", (fingerprint, stamp, stamp, json.dumps({
                        'resolved_instance_id': 'instance-1', 'metadata': {
                            'instance_id': 'instance-2' if case == 'conflicting_instance' else 'instance-1'}})))
        con.execute("INSERT INTO execution_fill_risk_dispatch_v1 VALUES (?, 'i', 'r', ?, '5', ?)",
                    (fingerprint, stamp, json.dumps(dict(normalized_volume='0.1', candidate_id='c',
                                                        side='BUY', normalized_symbol='EURUSD'))))
        if case == 'competing_receipt':
            con.execute("""INSERT INTO order_intents_v1 VALUES
                ('i2','c','k2','EURUSD','BUY','0.1','1.1','1.09','1.12','CLOSED',?,10,10,'0.1',NULL,?)""",
                        (stamp, stamp))
            con.execute("""INSERT INTO execution_fill_risk_dispatch_v1
                SELECT account_fingerprint, 'i2', reservation_id, timestamp_utc, approved_loss, risk_result_json
                FROM execution_fill_risk_dispatch_v1 WHERE intent_id='i'""")

    start = int(dispatched.timestamp())
    end = int(captured.timestamp())
    common = dict(symbol='EURUSD', position_id=10, price=1.1, swap=0, fee=-.05, commission=-.1)
    entry = dict(common, ticket=100, order=10, type=0, entry=0, volume=.1, time=start+1, profit=0)
    exit_one = dict(common, ticket=101, order=11, type=1, entry=1, volume=.04, time=start+2, profit=1)
    exit_two = dict(common, ticket=102, order=12, type=1, entry=1, volume=.06, time=start+3, profit=-2, swap=-.2)
    if case == 'netted':
        exit_two['entry'] = 2
    if case == 'wrong_side':
        exit_two['type'] = 0
    if case == 'missing_cost':
        exit_two['fee'] = None
    deals = [entry, exit_one]
    if case not in {'partial', 'foreign_exit'}:
        deals.append(exit_two)
    if case == 'prior_entry':
        deals.append(dict(entry, ticket=99, order=9, time=start-1))
    upsert_mt5_deals(db, deals, account_identity=identity,
                     history_window=(start, end - int(case == 'gap')))
    if case == 'foreign_exit':
        upsert_mt5_deals(db, [exit_two], account_identity=(102, 'Broker', 'USD'), history_window=(start, end))
    positions = ()
    if case == 'live_identifier':
        positions = (BrokerPosition(ticket=99, identifier=10, symbol='EURUSD', side='BUY',
                                    volume=.01, price_open=1.1, price_current=1.1),)
    with session(db) as con:
        broker = BrokerState(account=account, contracts=(), ticks=(), positions=positions, reconciled_at_utc=captured)
        proof = prove_closed_position_pnl(con, broker, intent_id='i')
    if case == 'complete':
        assert proof.instance_id == 'instance-1'
        assert proof.deal_tickets == (100, 101, 102)
        assert proof.closed_at_msc == (start+3)*1000
        assert proof.net_pnl_account_currency == Decimal('-1.65')
    else:
        assert proof is None
