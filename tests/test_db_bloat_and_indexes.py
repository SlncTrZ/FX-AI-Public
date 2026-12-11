import sqlite3
from contextlib import closing
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from forex_ai.journal.db import initialize
from forex_ai.learning.steward_agent import run_steward_agent
from forex_ai.runtime import observer, ops


def test_market_snapshot_writes(tmp_path, monkeypatch):
    db = tmp_path / 'journal.db'
    observer.initialize(db)
    frame = SimpleNamespace(closed_bars=(1,))
    tick = Mock(symbol='EURUSD')
    tick.model_dump.return_value = {'bid': 1}
    outcome = SimpleNamespace(broker_state=SimpleNamespace(ticks=[tick]),
                              markets={'EURUSD': SimpleNamespace(timeframes={'M5': frame})},
                              symbol_mapping={'EURUSD': 'EURUSD'}, state=SimpleNamespace(value='READY'))
    monkeypatch.setattr(observer, '_market_payload', lambda *_: {})
    last = {}
    for instant, bar, count in [(0, 1, 1), (1, 1, 1), (2, 2, 2), (301, 2, 2), (302, 2, 3)]:
        monkeypatch.setattr(observer, 'time', SimpleNamespace(monotonic=Mock(return_value=instant)))
        frame.closed_bars = (bar,)
        observer._persist_markets(db, outcome, last)
        with closing(sqlite3.connect(db)) as con:
            assert con.execute('SELECT count(*) FROM market_snapshots').fetchone() == (count,)


def test_sync_healthy_throttle(tmp_path, monkeypatch):
    coordinator = Mock()
    coordinator.sync_once.return_value = SimpleNamespace(raw_account=None, broker_state=object(),
        safety=SimpleNamespace(fingerprint='test'), ready=True, state=SimpleNamespace(value='READY'),
        symbol_mapping={'EURUSD': 'EURUSD'})
    times = iter([0, 599, 600, 601])
    clock = Mock()
    clock.monotonic.return_value = next(times)
    clock.time.return_value = 0
    def advance(_):
        try:
            clock.monotonic.return_value = next(times)
        except StopIteration:
            raise RuntimeError('end of polls') from None
    clock.sleep.side_effect = advance
    events = []
    monkeypatch.setattr(observer, 'time', clock)
    monkeypatch.setattr(observer, 'signal', Mock())
    monkeypatch.setattr(observer, 'MT5Client', Mock())
    monkeypatch.setattr(observer, 'MT5ResyncCoordinator', Mock(return_value=coordinator))
    for name in ('_persist_broker_outcome', '_persist_markets', 'ensure_disk_headroom', 'prune_database_records'):
        monkeypatch.setattr(observer, name, Mock())
    monkeypatch.setattr(observer, 'log_event', lambda _, level, source, event, payload:
                        events.append((event, clock.monotonic())))
    with pytest.raises(RuntimeError, match='end of polls'):
        observer.run_observer(SimpleNamespace(db_path=tmp_path / 'test.db', symbols=('EURUSD',), poll_seconds=1))
    assert [t for event, t in events if event == 'sync_healthy'] == [0, 600]


def test_schema_indexes(tmp_path):
    db_path = tmp_path / 'journal.db'
    initialize(db_path)
    ops.ensure_runtime_indexes(db_path)
    with closing(sqlite3.connect(db_path)) as con:
        indexes = {r[0] for r in con.execute("SELECT name FROM sqlite_schema WHERE type='index'")}
    assert {'idx_candidate_expiry', 'idx_candidate_gen_id', 'idx_risk_cand_time',
            'idx_admissibility_cand_time', 'idx_intents_created_id', 'idx_accounts_ts_id'} <= indexes


def test_disk_usage_missing_directory(tmp_path):
    missing = tmp_path / 'missing' / 'nested'
    assert ops.disk_usage(missing).total == ops.disk_usage(tmp_path).total
    assert not missing.parent.exists()


def test_steward_empty_db_dry_run(tmp_path):
    db = tmp_path / 'empty.db'
    assert run_steward_agent(db, dry_run=True)['buckets'] == []
    assert not db.exists()
    db.touch()
    assert run_steward_agent(db, dry_run=True)['buckets'] == []
    assert db.read_bytes() == b''
