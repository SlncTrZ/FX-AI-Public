from datetime import timedelta
from decimal import Decimal

import pytest
from test_audit_shadow_20261117 import T, candidate, scoped

from forex_ai.journal.db import initialize, session
from forex_ai.strategy.contracts import Candle

FEE_PER_LOT = Decimal(7)


def CALC_PROFIT(side, symbol, lots, entry, price):
    return (price - entry) * Decimal(100000) * lots


def _db(tmp_path, name="shadow.db"):
    folder = tmp_path / name
    folder.mkdir()
    path = folder / "shadow.db"
    initialize(path)
    return path


def test_no_fee_keeps_pnl_net_none(tmp_path):
    db = _db(tmp_path)
    sim = scoped(db, calc_profit=CALC_PROFIT)
    assert sim.open_virtual_trade(candidate(), volume=.2)
    closed, = sim.update_virtual_positions(
        "XAUUSD", Candle(T + timedelta(minutes=15), 100, 111, 99, 105), T + timedelta(minutes=30))
    assert closed.status == "CLOSED_TP"
    assert closed.pnl_gross == pytest.approx(200000.0)
    assert closed.pnl_net is None
    with session(db) as con:
        row = con.execute(
            "SELECT status, pnl_gross, pnl_net FROM shadow_simulated_trades_v1 "
            "WHERE candidate_id='c'"
        ).fetchone()
    assert row["status"] == "CLOSED_TP"
    assert row["pnl_gross"] == pytest.approx(200000.0)
    assert row["pnl_net"] is None


@pytest.mark.parametrize(("status", "candle"), [
    ("CLOSED_TP", Candle(T + timedelta(minutes=15), 100, 111, 99, 105)),
    ("CLOSED_SL", Candle(T + timedelta(minutes=15), 100, 105, 89, 95)),
])
def test_conservative_fee_settles_pnl_net_in_shadow_table(tmp_path, status, candle):
    db = _db(tmp_path, status.lower())
    sim = scoped(db, calc_profit=CALC_PROFIT, conservative_fee_per_lot=FEE_PER_LOT)
    volume = .2
    assert sim.open_virtual_trade(candidate(), volume=volume)
    closed, = sim.update_virtual_positions("XAUUSD", candle, T + timedelta(minutes=30))
    assert closed.status == status
    expected_gross = 200000.0 if status == "CLOSED_TP" else -200000.0
    expected_net = expected_gross - float(FEE_PER_LOT * Decimal(str(volume)))
    assert closed.pnl_gross == pytest.approx(expected_gross)
    assert closed.pnl_net == pytest.approx(expected_net)
    with session(db) as con:
        row = con.execute(
            "SELECT status, pnl_gross, pnl_net FROM shadow_simulated_trades_v1 "
            "WHERE candidate_id='c'"
        ).fetchone()
    assert row["status"] == status
    assert row["pnl_gross"] == pytest.approx(expected_gross)
    assert row["pnl_net"] == pytest.approx(expected_gross - 7 * volume)
