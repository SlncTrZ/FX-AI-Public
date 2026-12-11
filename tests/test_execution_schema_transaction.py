"""Execution bootstrap must preserve its caller's SQLite transaction."""
import sqlite3

import pytest

from forex_ai.journal.db import _ensure_execution_tables


def test_execution_schema_bootstrap_rolls_back_with_caller():
    with sqlite3.connect(':memory:') as con:
        with pytest.raises(RuntimeError, match='abort bootstrap'):
            with con:
                con.execute('BEGIN IMMEDIATE')
                con.execute('CREATE TABLE bootstrap_marker (value TEXT)')
                _ensure_execution_tables(con)
                assert con.in_transaction
                raise RuntimeError('abort bootstrap')
        names = {row[0] for row in con.execute("SELECT name FROM sqlite_master")}
        assert 'bootstrap_marker' not in names
        assert 'execution_claims_v1' not in names
