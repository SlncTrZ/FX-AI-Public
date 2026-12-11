"""Scoped monetary correction/restart regressions, 2026-11-07 02:00."""
from datetime import timedelta
from decimal import Decimal

from forex_ai.journal.db import initialize, session
from forex_ai.journal.repository import upsert_mt5_deals
from forex_ai.runtime.risk_context import _weekly_net_realized_loss
from test_integration_phase import NOW


def test_corrected_partial_and_late_fees_replace_not_duplicate_after_restart(tmp_path):
    db = tmp_path / 'journal.db'
    initialize(db)
    scope = (1, 'demo', 'USD')
    sec = int(NOW.timestamp())
    def save(deals):
        upsert_mt5_deals(db, deals, account_identity=scope, history_window=(sec-100, sec+10))
    def loss():
        with session(db) as con:
            return _weekly_net_realized_loss(con, NOW-timedelta(days=1), NOW, scope=scope)
    base = dict(time=sec, time_msc=sec*1000, type=1, commission=0, swap=0, fee=0)
    save([{**base, 'ticket': 1, 'profit': -50}, {**base, 'ticket': 2, 'profit': 20}])
    assert loss() == Decimal('30')
    save([{**base, 'ticket': 1, 'profit': -10, 'commission': -2, 'fee': -1}])
    initialize(db)
    assert loss() == Decimal('0')
    save([{**base, 'ticket': 2, 'profit': -20, 'swap': -3}])
    assert loss() == Decimal('36')
    save([{**base, 'ticket': 2, 'profit': -20, 'swap': -3}])
    assert loss() == Decimal('36')
    upsert_mt5_deals(db, [{**base, 'ticket': 2, 'profit': -999}],
                     account_identity=(2, 'other', 'USC'), history_window=(sec-100, sec+10))
    assert loss() == Decimal('36')
