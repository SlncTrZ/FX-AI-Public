"""Broker-inert shadow audit regressions; financial values are synthetic fixtures."""
from datetime import datetime, timedelta, timezone
from dataclasses import replace
from decimal import Decimal
from typing import Any
import pytest
from forex_ai.journal.db import initialize, session
from forex_ai.strategy.contracts import CandidateEnvelope, Candle
from forex_ai.strategy.v3.simulator import ShadowSimulator
T = datetime(2026,11,17,12,tzinfo=timezone.utc)

def candidate(**kw):
    values: dict[str, Any]=dict(candidate_id='c',correlation_id='c',strategy_id='supertrend_stochastic',
        strategy_version='3.0.0',symbol='XAUUSD',side='BUY',reference_entry=100,
        stop_loss=90,take_profit=110,generated_at_utc=T,market_time_msc=1,
        expires_at_utc=T+timedelta(hours=2),evidence_hash='e',market_snapshot_fingerprint='m',
        strategy_config_fingerprint='fp',instance_id='a',decision_timeframe='M15')
    values.update(kw)
    return CandidateEnvelope(**values)

@pytest.fixture
def db(tmp_path):
    path=tmp_path/'shadow.db';initialize(path);return path

def test_no_invented_volume_or_net_pnl(db):
    sim=ShadowSimulator(db)
    with pytest.raises(ValueError,match='SHADOW_SIZING_UNAVAILABLE'):
        sim.open_virtual_trade(candidate())
    assert sim.open_virtual_trade(candidate(),volume=.2)
    closed=sim.update_virtual_positions('XAUUSD',Candle(T+timedelta(minutes=15),100,111,99,105),T+timedelta(minutes=30))
    assert len(closed)==1
    assert closed[0].pnl_gross is None
    assert closed[0].pnl_net is None
    stats=sim.get_shadow_performance('a')
    assert stats['total_net_pnl'] is None
    assert stats['financial_state']=='UNAVAILABLE'

def scoped(db, **kw):
    args=dict(account_fingerprint='acct',instance_id='a',config_fingerprint='fp',decision_timeframe='M15')
    args.update(kw)
    return ShadowSimulator(db, **args)

def test_scoped_replay_isolates_accounts_instances_revisions_and_timeframes(db):
    a=scoped(db)
    scopes=[dict(account_fingerprint='other'),dict(instance_id='b'),dict(config_fingerprint='rev2'),dict(decision_timeframe='H1')]
    a.open_virtual_trade(candidate(),volume=.2)
    for i, scope in enumerate(scopes):
        sim=scoped(db,**scope)
        sim.open_virtual_trade(candidate(candidate_id='c',instance_id=scope.get('instance_id','a'),
            strategy_config_fingerprint=scope.get('config_fingerprint','fp'),decision_timeframe=scope.get('decision_timeframe','M15')),volume=.2)
    bars=[Candle(T+timedelta(minutes=m),100,111 if m==15 else 105,99,100) for m in (0,15,30)]
    closed=a.replay_closed_bars('XAUUSD',bars,T+timedelta(minutes=45))
    assert [r.status for r in closed]==['CLOSED_TP']
    assert a.replay_closed_bars('XAUUSD',bars,T+timedelta(minutes=45))==[]
    with session(db) as con:
        assert con.execute("SELECT COUNT(*) FROM shadow_simulated_trades_v1 WHERE status='OPEN'").fetchone()[0]==4
        assert con.execute('SELECT COUNT(*) FROM shadow_trades_v3').fetchone()[0]==0
        assert con.execute('SELECT COUNT(*) FROM mt5_deals').fetchone()[0]==0

def test_replay_gap_is_explicit_unavailable_not_late_tp(db):
    sim=scoped(db);sim.open_virtual_trade(candidate(),volume=.2)
    assert sim.replay_closed_bars('XAUUSD',[Candle(T+timedelta(minutes=30),100,111,99,105)],T+timedelta(minutes=45))==[]
    assert sim.get_shadow_performance()['simulation_state']=='UNAVAILABLE'
    assert sim.get_shadow_performance()['unavailable_reason']=='SHADOW_BAR_GAP'

@pytest.mark.parametrize('mode', ['risk_budget','fixed_lot'])
def test_scan_shadow_reuses_strategy_broker_sizing(db,mode):
    from forex_ai.integration.engine import DecisionOrchestrator, StrategyBinding
    from forex_ai.strategy.config import RunMode
    from forex_ai.strategy.contracts import StrategyConfig, StrategyVersion, StrategyResult, DecisionEvidence, MarketSnapshot, TimeframeSnapshot
    from forex_ai.mt5.contracts import AccountSnapshot, SymbolContract, TickSnapshot, SafetySnapshot
    from forex_ai.risk.profile import RiskProfile
    from forex_ai.risk.broker_engine import RiskContext, BrokerAwareRiskEngine
    from forex_ai.integration.adapters import candidate_input
    from tests.test_integration_phase import _PINNED_FP
    cfg=StrategyConfig(StrategyVersion('supertrend_stochastic','3.0.0'),{'decision_timeframe':'M15'},instance_id='a',symbols=('XAUUSD',),package_fingerprint=_PINNED_FP,preset_fingerprint=_PINNED_FP)
    market=MarketSnapshot('XAUUSD',T,1,99.8,100,{'M15':TimeframeSnapshot('M15',(Candle(T-timedelta(minutes=15),100,101,99,100),))},metadata={'canonical_symbol':'XAUUSD','broker_symbol':'XAUUSD'})
    cand=candidate(strategy_id='supertrend_stochastic',strategy_version='3.0.0',canonical_symbol='XAUUSD',strategy_config_fingerprint=cfg.fingerprint,market_snapshot_fingerprint=market.decision_fingerprint,sizing_mode=mode,
        proposed_risk_pct=1 if mode=='risk_budget' else None,proposed_volume=.3 if mode=='fixed_lot' else None)
    account=AccountSnapshot(login=1,server='fake',currency='USC',balance=10000,equity=10000,margin=0,margin_free=10000,leverage=100,captured_at_utc=T)
    contract=SymbolContract(symbol='XAUUSD',digits=2,point=.01,trade_tick_size=.01,trade_contract_size=7,volume_min=.01,volume_max=100,volume_step=.01)
    tick=TickSnapshot(symbol='XAUUSD',bid=99.8,ask=100,time_msc=1,captured_at_utc=T)
    safety=SafetySnapshot(account_fingerprint=account.identity_fingerprint,contracts_fingerprint='b'*64,reconciled=True,captured_at_utc=T)
    profile=RiskProfile(max_risk_per_trade_pct=Decimal('1'),max_total_open_risk_pct=Decimal('3'),daily_loss_limit_pct=Decimal('3'),weekly_loss_limit_pct=Decimal('5'),max_active_orders=3,min_margin_reserve_pct=Decimal('0'))
    def profit(side,symbol,volume,entry,exit):
        return (exit-entry)*volume*Decimal('7')*(1 if side=='BUY' else -1)
    margin=lambda side,symbol,volume,entry: volume*entry
    context=RiskContext(daily_reference_equity=Decimal('10000'),weekly_reference_equity=Decimal('10000'))
    expected=BrokerAwareRiskEngine(profile).evaluate(candidate_input(cand,now_utc=T,contract=contract),account=account,contract=contract,tick=tick,safety=safety,context=context,calc_profit=profit,calc_margin=margin,now_utc=T,run_mode='trade')
    assert expected.approved,expected.reason_codes
    binding=StrategyBinding(lambda *args: StrategyResult.from_candidate(cand,DecisionEvidence(('TEST',),{})),cfg,RunMode.SHADOW)
    orchestrator=DecisionOrchestrator(db_path=db,risk_profile=profile,strategies=(binding,))
    result=orchestrator.scan(market,account=account,contract=contract,tick=tick,safety=safety,risk_context=context,calc_profit=profit,calc_margin=margin,now_utc=T)
    assert not result[0].executable
    with session(db) as con:
        row=con.execute('SELECT volume, entry_price FROM shadow_simulated_trades_v1').fetchone()
        assert row is not None
        assert Decimal(str(row['volume']))==expected.normalized_volume
        assert row['entry_price']==100
        assert con.execute('SELECT COUNT(*) FROM order_intents_v1').fetchone()[0]==0


def test_scoped_pnl_uses_account_calculator_without_inventing_net_costs(db):
    def profit(side,symbol,volume,entry,exit):return (exit-entry)*volume*Decimal('7')
    sim=ShadowSimulator(db,account_fingerprint='acct',instance_id='a',config_fingerprint='fp',decision_timeframe='M15',calc_profit=profit)
    sim.open_virtual_trade(candidate(),volume=.2)
    closed=sim.replay_closed_bars('XAUUSD',[Candle(T,100,111,99,105)],T+timedelta(minutes=15))
    assert closed[0].pnl_gross==14
    assert closed[0].pnl_net is None


@pytest.mark.parametrize('case,reason', [('bounded','SHADOW_REPLAY_LIMIT'),('duplicate','SHADOW_DUPLICATE_BAR')])
def test_replay_rejects_unprovable_windows(db,case,reason):
    sim=scoped(db);sim.open_virtual_trade(candidate(),volume=.2)
    bars=[Candle(T+timedelta(minutes=m),100,111,99,105) for m in (0,15)]
    if case=='duplicate':bars[1]=bars[0]
    assert sim.replay_closed_bars('XAUUSD',bars,T+timedelta(minutes=30),max_bars=1)==[]
    assert sim.get_shadow_performance()['unavailable_reason']==reason


def test_replay_never_uses_partial_entry_bar(db):
    sim=scoped(db);sim.open_virtual_trade(candidate(generated_at_utc=T+timedelta(minutes=5)),volume=.2)
    bars=[Candle(T,100,111,99,105),Candle(T+timedelta(minutes=15),100,105,99,100)]
    assert sim.replay_closed_bars('XAUUSD',bars,T+timedelta(minutes=30))==[]
    assert sim.get_shadow_performance()['unavailable_reason'] is None


def test_replay_does_not_use_entry_bar_after_subsecond_open(db):
    sim = scoped(db)
    sim.open_virtual_trade(candidate(generated_at_utc=T + timedelta(milliseconds=500)), volume=.2)
    bars = [Candle(T, 100, 111, 99, 105), Candle(T + timedelta(minutes=15), 100, 105, 99, 100)]
    assert sim.replay_closed_bars('XAUUSD', bars, T + timedelta(minutes=30)) == []
    assert sim.get_shadow_performance()['unavailable_reason'] is None


def test_replay_pricing_can_run_while_another_journal_writer_commits(db):
    from forex_ai.journal.db import write_session

    writes = []

    def profit(*_args):
        with write_session(db) as con:
            con.execute('CREATE TABLE IF NOT EXISTS concurrent_receipt(id INTEGER)')
            con.execute('INSERT INTO concurrent_receipt VALUES(1)')
        writes.append(True)
        return Decimal('2')

    sim = scoped(db, calc_profit=profit)
    sim.open_virtual_trade(candidate(), volume=.2)
    (trade,) = sim.replay_closed_bars('XAUUSD', [Candle(T, 100, 111, 99, 105)], T + timedelta(minutes=15))
    assert writes == [True]
    assert trade.pnl_gross == 2


def test_replay_does_not_overwrite_a_concurrent_committed_close(db):
    bar = Candle(T, 100, 111, 99, 105)
    end = T + timedelta(minutes=15)
    winner = scoped(db, calc_profit=lambda *_: Decimal('7'))

    def profit(*_args):
        winner.replay_closed_bars('XAUUSD', [bar], end)
        return Decimal('2')

    late = scoped(db, calc_profit=profit)
    late.open_virtual_trade(candidate(), volume=.2)
    with pytest.raises(RuntimeError, match='SHADOW_REPLAY_STATE_CHANGED'):
        late.replay_closed_bars('XAUUSD', [bar], end)

    with session(db) as con:
        row = con.execute('SELECT status,pnl_gross FROM shadow_simulated_trades_v1').fetchone()
        watermark = con.execute('SELECT last_bar FROM shadow_simulation_watermarks_v1').fetchone()[0]
    assert tuple(row) == ('CLOSED_TP', 7)
    assert watermark == T.isoformat()
    assert late.replay_closed_bars('XAUUSD', [bar], end) == []


def test_replay_new_position_does_not_require_bars_before_its_entry(db):
    sim = scoped(db)
    # The scope previously observed a bar, with no open exposure.
    sim.replay_closed_bars('XAUUSD', [Candle(T,100,105,99,100)], T+timedelta(minutes=15))
    sim.open_virtual_trade(candidate(generated_at_utc=T+timedelta(hours=1)), volume=.2)
    closed = sim.replay_closed_bars('XAUUSD',
        [Candle(T+timedelta(hours=1),100,111,99,105)], T+timedelta(minutes=75))
    assert [trade.status for trade in closed] == ['CLOSED_TP']
    assert sim.get_shadow_performance()['unavailable_reason'] is None
