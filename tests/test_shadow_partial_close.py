from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from forex_ai.journal.db import initialize, session
from forex_ai.mt5.contracts import SymbolContract
from forex_ai.strategy.contracts import CandidateEnvelope, Candle
from forex_ai.strategy.v3.simulator import ShadowSimulator

START = datetime(2026, 12, 3, 4, tzinfo=UTC)
BAR = timedelta(minutes=15)


@pytest.mark.parametrize(('volume', 'high', 'low', 'expected', 'legs'), [
    (.10, 109, 99, -.46, 1),
    (.10, 107, 99, -1., 0),
    (.10, 109, 89, -1., 0),
    (.03, 109, 99, -.30, 0),
])
def test_shadow_reduction_is_frozen_and_replayable_after_restart(tmp_path, volume, high, low, expected, legs):
    db = tmp_path / 'shadow.sqlite'
    initialize(db)
    def simulator():
        return ShadowSimulator(db, account_fingerprint='demo', instance_id='fixture',
            config_fingerprint='preset', decision_timeframe='M15',
            calc_profit=lambda side, symbol, lots, entry, price: (price - entry) * lots)
    candidate = CandidateEnvelope('id', 'correlation', 'fixture', '1.0.0', 'XAUUSD', 'BUY', 100., 90., 125.,
        START, int(START.timestamp()*1000), START+4*BAR, 'test', 'test',
        strategy_config_fingerprint='preset', decision_timeframe='M15', instance_id='fixture')
    contract = SymbolContract(symbol='XAUUSD', digits=2, point=.01, trade_contract_size=100,
                              volume_min=.01, volume_step=.01, volume_max=10)
    sim = simulator()
    assert sim.open_virtual_trade(candidate, volume=volume, partial_close_steps=(('take-1', '0.8', '0.3'),),
                                  partial_close_contract=contract)
    # A repeat of the same opportunity must not change its already-frozen plan.
    assert not sim.open_virtual_trade(replace(candidate, reference_entry=101.), volume=.5)
    first = Candle(START, 100., high, low, 105.)
    prior = sim.replay_closed_bars('XAUUSD', [first], START+BAR)
    restarted = simulator()
    assert restarted.replay_closed_bars('XAUUSD', [first], START+BAR) == []
    second = Candle(START+BAR, 105., 106., 89., 92.)
    outcome = prior or restarted.replay_closed_bars('XAUUSD', [first, second], START+2*BAR)
    assert len(outcome) == 1 and outcome[0].status == 'CLOSED_SL'
    assert outcome[0].pnl_gross == pytest.approx(expected)
    assert outcome[0].pnl_net is None
    with session(db) as con:
        row = con.execute('SELECT volume, price FROM shadow_partial_close_steps_v1 WHERE filled_at_utc IS NOT NULL').fetchall()
    assert len(row) == legs
    if legs:
        assert (Decimal(row[0]['volume']), Decimal(row[0]['price'])) == (Decimal('.03'), Decimal(108))


def test_sell_tp_prices_threshold_using_original_r_not_drifted_entry(tmp_path):
    db = tmp_path / 'shadow.sqlite'
    initialize(db)
    sim = ShadowSimulator(db, account_fingerprint='demo', instance_id='fixture',
        config_fingerprint='preset', decision_timeframe='M15',
        calc_profit=lambda side, symbol, lots, entry, price: (entry - price) * lots)
    candidate = CandidateEnvelope('sell', 'correlation', 'fixture', '1.0.0', 'XAUUSD', 'SELL', 99., 110., 75.,
        START, int(START.timestamp()*1000), START+4*BAR, 'test', 'test',
        strategy_config_fingerprint='preset', decision_timeframe='M15', instance_id='fixture')
    contract = SymbolContract(symbol='XAUUSD', digits=2, point=.01, trade_contract_size=100,
                              volume_min=.01, volume_step=.01, volume_max=10)
    assert sim.open_virtual_trade(candidate, volume=.10, partial_close_steps=(('take-1', '.8', '.3'),),
        partial_close_contract=contract, original_risk_anchor=(Decimal(100), Decimal(110)))
    (closed,) = sim.replay_closed_bars('XAUUSD', [Candle(START, 99, 100, 74, 80)], START+BAR)
    assert closed.status == 'CLOSED_TP'
    assert closed.pnl_gross == pytest.approx(1.89)  # 0.03 @ 92 + 0.07 @ 75, both opened at 99.
