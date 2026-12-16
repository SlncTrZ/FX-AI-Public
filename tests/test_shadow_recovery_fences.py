from datetime import timedelta
from decimal import Decimal

import pytest
from test_audit_shadow_20261117 import T, candidate, scoped

from forex_ai.journal.db import initialize, session
from forex_ai.strategy.contracts import Candle

STEP = timedelta(minutes=15)
SYMBOL = 'XAUUSD'


def planner(**position):
    if position['bid'] >= 105 and position['current_stop'] < 100:
        return 'MODIFY_SL', Decimal(100), 'BE'
    return 'HOLD', None, 'WAIT'


def managed(db, **kwargs):
    return scoped(db, strategy_id=candidate().strategy_id, exit_planner=planner, **kwargs)


def bar(i):
    return Candle(T + STEP * i, 101, 106, 99, 105)


@pytest.fixture
def db(tmp_path):
    path = tmp_path / 'shadow.db'
    initialize(path)
    return path


@pytest.mark.parametrize('direct', [True, False])
def test_missing_planner_before_first_adjustment_does_not_expire(db, direct):
    c = candidate(expires_at_utc=T + STEP)
    assert managed(db).open_virtual_trade(c, volume=.1)
    restarted = scoped(db)
    assert not restarted.open_virtual_trade(c, volume=.1)
    if direct:
        assert not restarted.update_virtual_positions(SYMBOL, bar(0), T + STEP)
    else:
        assert not restarted.replay_closed_bars(SYMBOL, [bar(0)], T + STEP)
    assert restarted.get_shadow_performance()['unavailable_reason'] == 'SHADOW_EXIT_PLANNER_UNAVAILABLE'
    with session(db) as con:
        assert restarted._last_bar(con, SYMBOL) is None
        assert len(restarted._open_rows(con, SYMBOL)) == 1
    closed, = managed(db).replay_closed_bars(SYMBOL, [bar(0), bar(1)], T + STEP * 2)
    assert closed.status == 'CLOSED_BE'


def test_management_is_scoped_and_cannot_be_added_by_restart(db):
    c = candidate(expires_at_utc=T + STEP)
    assert managed(db).open_virtual_trade(c, volume=.1)
    assert scoped(db, account_fingerprint='other').open_virtual_trade(c, volume=.1)
    other = managed(db, account_fingerprint='other')
    closed, = other.replay_closed_bars(SYMBOL, [bar(0)], T + STEP)
    assert closed.status == 'EXPIRED'
    assert other.get_shadow_performance()['simulation_state'] == 'AVAILABLE'


def test_legacy_rows_use_existing_binding_but_applied_stop_proves_management(db):
    sim = managed(db)
    c = candidate(expires_at_utc=T + STEP)
    assert sim.open_virtual_trade(c, volume=.1)
    assert scoped(db, account_fingerprint='other').open_virtual_trade(c, volume=.1)
    with session(db) as con:
        con.execute('DELETE FROM shadow_exit_management_v1')
    other = scoped(db, account_fingerprint='other')
    expired, = other.replay_closed_bars(SYMBOL, [bar(0)], T + STEP)
    assert expired.status == 'EXPIRED'
    assert not sim.replay_closed_bars(SYMBOL, [bar(0)], T + STEP)
    restarted = scoped(db)
    assert not restarted.replay_closed_bars(SYMBOL, [bar(1)], T + STEP * 2)
    assert restarted.get_shadow_performance()['unavailable_reason'] == 'SHADOW_EXIT_PLANNER_UNAVAILABLE'
    assert not sim.replay_closed_bars(SYMBOL, [bar(2)], T + STEP * 3)
    assert sim.get_shadow_performance()['unavailable_reason'] == 'SHADOW_BAR_GAP'
    closed, = sim.replay_closed_bars(SYMBOL, [bar(1), bar(2)], T + STEP * 3)
    assert closed.status == 'CLOSED_BE' and closed.closed_at_utc == (T + STEP * 2).isoformat()


@pytest.mark.parametrize('stamp', [None, 'broken', T.replace(tzinfo=None).isoformat(),
                                   (T - STEP).isoformat(), (T + STEP * 2).isoformat(),
                                   (T + timedelta(seconds=1)).isoformat()])
def test_stop_requires_a_consistent_watermark_before_any_replay(db, stamp):
    sim = managed(db)
    assert sim.open_virtual_trade(candidate(), volume=.1)
    assert not sim.replay_closed_bars(SYMBOL, [bar(0)], T + STEP)
    with session(db) as con:
        if stamp is None:
            con.execute('DELETE FROM shadow_simulation_watermarks_v1')
        else:
            con.execute('UPDATE shadow_simulation_watermarks_v1 SET last_bar=?', (stamp,))
    restarted = managed(db)
    for bars in ([bar(0), bar(1)], [bar(1)], []):
        assert not restarted.replay_closed_bars(SYMBOL, bars, T + STEP * 2)
        assert restarted.get_shadow_performance()['unavailable_reason'] == 'SHADOW_EXIT_WATERMARK_UNAVAILABLE'
    with session(db) as con:
        assert restarted._last_bar(con, SYMBOL) == stamp
        assert restarted._open_rows(con, SYMBOL)[0]['current_sl'] == 100
