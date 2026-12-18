import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing

import pytest

from forex_ai.journal import worker_boot as db
from forex_ai.journal.migrations import SchemaCompatibilityError


def test_ready_journal_starts_while_another_connection_owns_writer(tmp_path):
    path = tmp_path / 'journal.db'
    db.initialize(path)
    with closing(sqlite3.connect(path)) as writer:
        writer.execute('BEGIN IMMEDIATE')
        with ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(db.initialize, [path] * 16))
        assert writer.in_transaction


def test_boot_repairs_missing_auxiliary_objects(tmp_path):
    path = tmp_path / 'journal.db'
    db.initialize(path)
    with closing(sqlite3.connect(path)) as con:
        con.execute('DROP VIEW decision_cache_v1')
        con.execute('DROP TABLE risk_reservations_v1')
        db.initialize(path)
        assert con.execute("SELECT count(*) FROM sqlite_master WHERE name IN ('decision_cache_v1', 'risk_reservations_v1')").fetchone() == (2,)


def test_newer_schema_refused_even_during_writer_contention(tmp_path):
    path = tmp_path / 'journal.db'
    db.initialize(path)
    with closing(sqlite3.connect(path, isolation_level=None)) as writer:
        writer.execute("UPDATE schema_meta SET value='999' WHERE key='schema_version'")
        writer.execute('BEGIN IMMEDIATE')
        with pytest.raises(SchemaCompatibilityError, match='NEWER_THAN_RUNTIME'):
            db.initialize(path)
