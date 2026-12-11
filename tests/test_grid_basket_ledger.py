from decimal import Decimal

import pytest

from forex_ai.journal.grid_baskets import GridBasketLedger


def test_opening_equity_is_frozen_across_reopen_and_restart(tmp_path):
    path = tmp_path / 'grid.db'
    ledger = GridBasketLedger(path)
    first = ledger.open_basket('basket-1', 'cohort-a', 'XAUUSDm', Decimal('1000'))
    assert first.loss_budget == Decimal('150')
    reopened = GridBasketLedger(path).open_basket('basket-1', 'cohort-a', 'XAUUSDm', Decimal('2000'))
    assert reopened.opening_equity == Decimal('1000')
    assert reopened.loss_budget == Decimal('150')


def test_reservations_are_idempotent_and_partitioned_by_basket(tmp_path):
    ledger = GridBasketLedger(tmp_path / 'grid.db')
    ledger.open_basket('a', 'cohort', 'XAUUSDm', Decimal('1000'))
    ledger.open_basket('b', 'cohort', 'XAUUSDm', Decimal('1000'))
    for index in range(20):
        assert ledger.reserve('a', f'candidate-{index}')
    assert ledger.reserve('a', 'candidate-19')
    assert not ledger.reserve('a', 'candidate-20')
    assert ledger.reserve('b', 'other')


def test_identity_collision_cannot_rebind_frozen_baseline(tmp_path):
    ledger = GridBasketLedger(tmp_path / 'grid.db')
    ledger.open_basket('a', 'cohort-a', 'XAUUSDm', Decimal('1000'))
    with pytest.raises(ValueError, match='BASKET_IDENTITY_MISMATCH'):
        ledger.open_basket('a', 'cohort-b', 'XAUUSDm', Decimal('1000'))


def test_close_blocks_new_reservations_across_restart(tmp_path):
    path = tmp_path / 'grid.db'
    ledger = GridBasketLedger(path)
    ledger.open_basket('a', 'cohort', 'XAUUSDm', Decimal('1000'))
    assert ledger.reserve('a', 'existing')
    ledger.request_close('a')
    restarted = GridBasketLedger(path)
    assert not restarted.reserve('a', 'new')
    assert restarted.reserve('a', 'existing')
    with pytest.raises(ValueError, match='BASKET_EXPOSURE_UNRESOLVED'):
        restarted.mark_closed('a')


def test_loss_cap_fences_adds_and_missing_valuation_is_unknown(tmp_path):
    ledger = GridBasketLedger(tmp_path / 'grid.db')
    ledger.open_basket('a', 'cohort', 'XAUUSDm', Decimal('1000'))
    assert ledger.assess_loss('a', realized=Decimal('-20'), floating=None,
                              costs=Decimal('-5'), fresh=True) == 'UNKNOWN'
    assert not ledger.reserve('a', 'missing')
    assert ledger.assess_loss('a', realized=Decimal('-20'), floating=Decimal('-100'),
                              costs=Decimal('-5'), fresh=True) == 'OPEN'
    assert ledger.reserve('a', 'valid')
    assert ledger.assess_loss('a', realized=Decimal('-20'), floating=Decimal('-125'),
                              costs=Decimal('-5'), fresh=True) == 'CLOSING'
    assert not ledger.reserve('a', 'breached')
    assert ledger.assess_loss('a', realized=Decimal('0'), floating=Decimal('0'),
                              costs=Decimal('0'), fresh=True) == 'CLOSING'


def test_concurrent_reservations_never_exceed_twenty(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    import sqlite3

    path = tmp_path / 'grid.db'
    ledger = GridBasketLedger(path)
    ledger.open_basket('a', 'cohort', 'XAUUSDm', Decimal('1000'))
    for index in range(19):
        assert ledger.reserve('a', f'old-{index}')
    with ThreadPoolExecutor(max_workers=8) as pool:
        outcomes = list(pool.map(lambda index: GridBasketLedger(path).reserve('a', f'race-{index}'), range(8)))
    assert sum(outcomes) == 1
    with sqlite3.connect(path) as con:
        assert con.execute('SELECT count(*) FROM grid_reservations_v1').fetchone()[0] == 20


def test_runtime_candidate_reservation_is_atomic_per_account_symbol(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    path = tmp_path / 'grid.db'
    GridBasketLedger(path)
    def admit(index):
        return GridBasketLedger(path).reserve_candidate(
            'cohort', 'XAUUSDm', f'candidate-{index}', Decimal('1000'))
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(admit, range(8)))
    assert len({item.basket_id for item in results if item is not None}) == 1
    assert all(item is not None for item in results)


def test_terminal_reservations_are_retained_for_identity_but_release_quota(tmp_path):
    from forex_ai.journal.db import initialize, session
    db = tmp_path / 'grid.db'
    initialize(db)
    ledger = GridBasketLedger(db)
    basket = ledger.reserve_candidate('cohort', 'XAUUSD', 'c', Decimal('1000'))
    assert basket is not None
    with session(db) as con:
        con.execute("INSERT INTO order_intents_v1 VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    ('i','c','key','XAUUSD','BUY','0.1','1.1','1','1.2','CLOSED',
                     '2026-11-07T00:00:00+00:00',None,7,'0.1',None,'2026-11-07T00:00:00+00:00'))
    ledger.reconcile_reservations(basket.basket_id)
    # Natural SL/TP closure needs no preceding basket-level close request.
    ledger.mark_closed(basket.basket_id)
    assert ledger.basket_for_candidate('c') == basket
