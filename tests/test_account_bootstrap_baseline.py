"""Account-native bootstrap baseline regressions. Updated: 2026-11-10 09:20."""
from datetime import datetime, timezone
from decimal import Decimal
import sqlite3

import pytest
from forex_ai.journal.db import initialize
from forex_ai.journal.repository import insert_account
from forex_ai.runtime.level_reset import recorded_baseline
from forex_ai.risk.tiered_compound import resolve_level_baseline


@pytest.mark.parametrize('currency,equity', [('USD', '2109'), ('USC', '210900')])
def test_first_snapshot_seals_native_equity_without_rebasing(tmp_path, currency, equity):
    db = tmp_path / 'journal.db'
    initialize(db)
    identity = dict(login=77, server='test', currency=currency)
    insert_account(db, dict(identity, equity=equity, balance=equity))
    insert_account(db, dict(identity, equity='999999', balance='999999'))
    with sqlite3.connect(db) as con:
        value = recorded_baseline(con, **identity, as_of=datetime.now(timezone.utc))
    assert value == Decimal(equity)
    from forex_ai.risk.tiered_compound import TieredCompoundRiskEngine
    assert TieredCompoundRiskEngine(value).calculate_level(Decimal(equity)) == 0


def test_configured_capital_is_not_account_baseline():
    assert resolve_level_baseline(None, Decimal('1000')) == (None, 'UNAVAILABLE')


def test_bootstrap_uses_equity_not_balance(tmp_path):
    db = tmp_path / 'journal.db'
    initialize(db)
    identity = dict(login=101, server='broker-live', currency='USD')
    # Equity is 1023.85, balance is 1000.00
    insert_account(db, dict(identity, equity='1023.85', balance='1000.00'))
    with sqlite3.connect(db) as con:
        value = recorded_baseline(con, **identity, as_of=datetime.now(timezone.utc))
    assert value == Decimal('1023.85')


def test_concurrent_first_writers_create_single_baseline(tmp_path):
    import concurrent.futures
    import json
    db = tmp_path / 'journal.db'
    initialize(db)
    identity = dict(login=202, server='broker-live', currency='USD')

    def do_insert(eq):
        insert_account(db, dict(identity, equity=str(eq), balance=str(eq)))

    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as ex:
        futures = [ex.submit(do_insert, 1000 + i) for i in range(4)]
        for f in concurrent.futures.as_completed(futures):
            f.result()

    with sqlite3.connect(db) as con:
        rows = con.execute(
            "SELECT payload_json FROM audit_events WHERE event_type='LEVEL_BASELINE_RESET'"
        ).fetchall()
        assert len(rows) == 1
        payload = json.loads(rows[0][0])
        assert payload["reason"] == "INITIAL_ACCOUNT_EQUITY"
        assert payload["marker"].startswith("bootstrap:")


def test_nonpositive_or_invalid_equity_rejected_from_baseline(tmp_path):
    db = tmp_path / 'journal.db'
    initialize(db)
    identity = dict(login=303, server='broker-live', currency='USD')
    # Nonpositive equity
    insert_account(db, dict(identity, equity='0', balance='1000'))
    insert_account(db, dict(identity, equity='-50', balance='1000'))
    with sqlite3.connect(db) as con:
        value = recorded_baseline(con, **identity, as_of=datetime.now(timezone.utc))
        assert value is None

    # Subsequent positive equity anchors cleanly
    insert_account(db, dict(identity, equity='500.50', balance='500.50'))
    with sqlite3.connect(db) as con:
        value = recorded_baseline(con, **identity, as_of=datetime.now(timezone.utc))
        assert value == Decimal('500.50')


def test_account_switch_isolation(tmp_path):
    db = tmp_path / 'journal.db'
    initialize(db)
    acc1 = dict(login=401, server='server1', currency='USD')
    acc2 = dict(login=402, server='server2', currency='USC')

    insert_account(db, dict(acc1, equity='1000.00', balance='1000.00'))
    insert_account(db, dict(acc2, equity='250000', balance='250000'))

    with sqlite3.connect(db) as con:
        now = datetime.now(timezone.utc)
        v1 = recorded_baseline(con, **acc1, as_of=now)
        v2 = recorded_baseline(con, **acc2, as_of=now)

    assert v1 == Decimal('1000.00')
    assert v2 == Decimal('250000')


def test_reset_manual_idempotent_on_same_snapshot(tmp_path):
    from forex_ai.runtime.level_reset import reset_manual
    db = tmp_path / 'journal.db'
    initialize(db)
    identity = dict(login=501, server='srv', currency='USD')
    insert_account(db, dict(identity, equity='1500.00', balance='1500.00'))

    res1 = reset_manual(db, login=501, server='srv', currency='USD')
    assert res1["reason"] == "MANUAL_CLI"

    res2 = reset_manual(db, login=501, server='srv', currency='USD')
    assert res2["marker"] == res1["marker"]

    with sqlite3.connect(db) as con:
        rows = con.execute(
            "SELECT count(*) FROM audit_events WHERE event_type='LEVEL_BASELINE_RESET' AND payload_json LIKE '%MANUAL_CLI%'"
        ).fetchone()
        assert rows[0] == 1
