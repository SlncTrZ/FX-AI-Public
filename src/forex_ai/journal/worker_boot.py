"""Check worker journal readiness without contending for the WAL writer.
Wing: ops | Topic: worker startup | Updated: 2026-12-18 10:51
"""
import sqlite3
from contextlib import closing
from functools import cache
from pathlib import Path

from forex_ai.journal import db
from forex_ai.journal.migrations import (
    assert_connection_compatible,
    inspect_schema_inventory,
)

_OBJECTS = "SELECT type, name, tbl_name FROM sqlite_master WHERE name NOT GLOB 'sqlite_*'"


@cache
def _required_objects() -> frozenset[tuple]:
    with closing(sqlite3.connect(':memory:')) as reference:
        reference.executescript(db.SCHEMA)
        db._ensure_execution_tables(reference)
        db._create_decision_views(reference)
        return frozenset(reference.execute(_OBJECTS))


def initialize(path: Path) -> None:
    """Use the canonical migration path for fresh, legacy or incomplete stores."""
    if path.is_file():
        with closing(sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True)) as con:
            con.execute('BEGIN')
            if con.execute('PRAGMA journal_mode').fetchone()[0] == 'wal':
                snapshot = inspect_schema_inventory(con, include_row_counts=False, check_integrity=False)
                if snapshot.schema_version is not None and snapshot.schema_version >= db.SCHEMA_VERSION:
                    assert_connection_compatible(con, expected_version=db.SCHEMA_VERSION, allow_uninitialized=False)
                    if _required_objects().issubset(con.execute(_OBJECTS)):
                        return
    # Close the read snapshot before rechecking under the migration write lock.
    db.initialize(path)
