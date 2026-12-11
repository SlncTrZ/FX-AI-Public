"""Natural basket exits reconcile through the production worker without sending."""
from types import SimpleNamespace
from decimal import Decimal
import pytest

from forex_ai.journal.db import initialize, session
from forex_ai.journal.grid_baskets import GridBasketLedger
from test_crash_recovery_audit import _load_reconciler
from test_integration_phase import NOW, _account


@pytest.mark.parametrize('inflight', [False, True])
def test_worker_closes_terminal_basket_without_close_request(tmp_path, monkeypatch, inflight):
    worker = _load_reconciler()
    db = tmp_path / 'natural.db'
    initialize(db)
    account = _account()
    ledger = GridBasketLedger(db)
    basket = ledger.reserve_candidate(account.identity_fingerprint, 'XAUUSD', 'natural', Decimal('1000'))
    assert basket is not None
    if inflight:
        assert ledger.reserve(basket.basket_id, 'awaiting-dispatch')
    with session(db) as con:
        con.execute('INSERT INTO order_intents_v1 VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
            ('natural-intent', 'natural', 'natural-key', 'XAUUSD', 'BUY', '0.1', '1.1', '1', '1.2',
             'CLOSED', NOW.isoformat(), None, 7, '0.1', None, NOW.isoformat()))
    cfg = SimpleNamespace(db_path=db, symbols=('XAUUSD',))
    monkeypatch.setattr(worker, 'load_runtime_config', lambda: cfg)
    monkeypatch.setattr(worker, '_trace_position_truth', lambda cfg: ([], account.identity_fingerprint))
    broker = SimpleNamespace(account=account, contracts=(), recent_orders=(), recent_deals=(), positions=(), ticks=(), pending_orders=(), reconciled_at_utc=NOW)
    outcome = SimpleNamespace(broker_state=broker, reason=None,
        raw_account={'login': account.login, 'server': account.server, 'currency': account.currency},
        raw_deals=(), raw_positions=(), history_window=None)

    class Client:
        def __init__(self, cfg):
            pass
        def execution_constants(self):
            return {'DEAL_REASON_SL': 4, 'DEAL_REASON_TP': 5}
        def close(self):
            pass

    class Coordinator:
        def __init__(self, **kwargs):
            pass
        def sync_once(self, **kwargs):
            return outcome
        def close(self):
            pass

    monkeypatch.setattr(worker, 'MT5Client', Client)
    monkeypatch.setattr(worker, 'MT5ResyncCoordinator', Coordinator)
    import forex_ai.runtime.grid_monitor as monitor
    monkeypatch.setattr(monitor, 'close_requested_baskets', lambda *a, **kw: None)
    assert worker.main() == 0
    with session(db) as con:
        row = con.execute('SELECT state FROM grid_basket_lifecycle_v1 WHERE basket_id=?',
                          (basket.basket_id,)).fetchone()
        if inflight:
            assert row is None
        else:
            assert row[0] == 'CLOSED'
    assert ledger.basket_for_candidate('natural') == basket
