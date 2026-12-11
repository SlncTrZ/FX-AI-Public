"""Optional journal evidence stays compatible with historical v17 inventories."""
from contextlib import closing
import sqlite3

import pytest

from forex_ai.journal import db, migrations


INTERVALS = "mt5_account_deal_intervals_v1"
FENCES = "execution_protection_fences_v1"
LAZY_DDL = {
    INTERVALS: """CREATE TABLE IF NOT EXISTS mt5_account_deal_intervals_v1(
        login INTEGER NOT NULL, server TEXT NOT NULL, currency TEXT NOT NULL,
        start_epoch INTEGER NOT NULL, end_epoch INTEGER NOT NULL,
        PRIMARY KEY(login,server,currency,start_epoch,end_epoch))""",
    FENCES: """CREATE TABLE IF NOT EXISTS execution_protection_fences_v1 (
        account_fingerprint TEXT NOT NULL, intent_id TEXT NOT NULL, reason TEXT NOT NULL,
        PRIMARY KEY(account_fingerprint,intent_id))""",
}


def _old_journal(path, version):
    db.initialize(path)
    with closing(sqlite3.connect(path)) as con:
        for table in LAZY_DDL:
            con.execute(f'DROP TABLE IF EXISTS "{table}"')
        if version == 16:
            for table in (*migrations.V17_ADDITIVE_TABLES, *migrations.IMPLICIT_RUNTIME_TABLES):
                con.execute(f'DROP TABLE "{table}"')
        con.execute("UPDATE schema_meta SET value=? WHERE key='schema_version'", (str(version),))
        con.execute("INSERT INTO mt5_account_deal_coverage VALUES(7,'server','USD',100,900)")
        con.commit()


@pytest.mark.parametrize("existing_version", [None, 16, 17])
def test_initialize_registers_exact_optional_lazy_schema(tmp_path, existing_version):
    path = tmp_path / "journal.db"
    if existing_version is not None:
        _old_journal(path, existing_version)
        if existing_version == 17:
            with closing(db.connect(path)) as con:
                migrations.assert_connection_compatible(con, expected_version=17, allow_uninitialized=False)
    db.initialize(path)
    with closing(sqlite3.connect(path)) as con, closing(sqlite3.connect(":memory:")) as reference:
        for table, ddl in LAZY_DDL.items():
            reference.execute(ddl)
            assert con.execute(f'PRAGMA table_info("{table}")').fetchall() == reference.execute(
                f'PRAGMA table_info("{table}")').fetchall()
            # Compare constraints too, allowing only whitespace/IF NOT EXISTS differences.
            actual = con.execute("SELECT sql FROM sqlite_master WHERE name=?", (table,)).fetchone()[0]
            expected = reference.execute("SELECT sql FROM sqlite_master WHERE name=?", (table,)).fetchone()[0]
            assert "".join(actual.split()).lower() == "".join(expected.split()).lower()
            assert con.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0] == 0
            assert table not in migrations.OFFICIAL_V17_TABLES
        assert migrations.inspect_schema_inventory(con).classification == "OFFICIAL_V17"
        if existing_version is not None:
            assert con.execute("SELECT * FROM mt5_account_deal_coverage").fetchall() == [(7, "server", "USD", 100, 900)]
    db.initialize(path)


@pytest.mark.parametrize("version", [16, 17])
def test_initialize_preserves_existing_lazy_evidence_and_interval_gaps(tmp_path, version):
    path = tmp_path / "journal.db"
    _old_journal(path, version)
    rows = [(7, "server", "USD", 100, 200), (7, "server", "USD", 800, 900)]
    fence = ("account", "intent", "UNPROTECTED_POSITION")
    with closing(sqlite3.connect(path)) as con:
        for ddl in LAZY_DDL.values():
            con.execute(ddl)
        con.executemany(f'INSERT INTO "{INTERVALS}" VALUES(?,?,?,?,?)', rows)
        con.execute(f'INSERT INTO "{FENCES}" VALUES(?,?,?)', fence)
        con.commit()
    db.initialize(path)
    db.initialize(path)
    with closing(sqlite3.connect(path)) as con:
        assert con.execute(f'SELECT * FROM "{INTERVALS}" ORDER BY start_epoch').fetchall() == rows
        assert con.execute(f'SELECT * FROM "{FENCES}"').fetchall() == [fence]
        assert migrations.inspect_schema_inventory(con).classification == "OFFICIAL_V17"


@pytest.mark.parametrize("table", [INTERVALS, FENCES])
@pytest.mark.parametrize("change", ["insert", "update", "delete"])
def test_recovery_refuses_to_discard_optional_evidence(tmp_path, table, change):
    current, snapshot = tmp_path / "current.db", tmp_path / "snapshot.db"
    db.initialize(current)
    row = (7, "server", "USD", 100, 200) if table == INTERVALS else ("account", "intent", "PROTECTION_MISMATCH")
    placeholders = ",".join("?" for _ in row)
    with closing(sqlite3.connect(current)) as con:
        if change != "insert":
            con.execute(f'INSERT INTO "{table}" VALUES({placeholders})', row)
            con.commit()
        with closing(sqlite3.connect(snapshot)) as target:
            con.backup(target)
        if change == "insert":
            con.execute(f'INSERT INTO "{table}" VALUES({placeholders})', row)
        elif change == "update":
            field, value = ("end_epoch", 250) if table == INTERVALS else ("reason", "UNPROTECTED_POSITION")
            con.execute(f'UPDATE "{table}" SET {field}=?', (value,))
        else:
            con.execute(f'DELETE FROM "{table}"')
        con.commit()
    plan = migrations.inspect_recovery_plan(current, snapshot, quiescent=True)
    assert not plan.restore_permitted
    assert plan.mode == "ROLL_FORWARD_RECONCILE"
    assert table in plan.intervening_tables
    assert plan.current_digest != plan.snapshot_digest
    receipt = migrations.rehearse_recovery(current, snapshot, tmp_path / "rehearsal", quiescent=True)
    assert receipt.source_unmodified
    assert receipt.entry_fence_active
    assert receipt.pre_rehearsal_digest == receipt.post_rehearsal_digest
    with closing(sqlite3.connect(current)) as con, closing(sqlite3.connect(receipt.rehearsal_db)) as copy:
        assert con.execute(f'SELECT * FROM "{table}"').fetchall() == copy.execute(f'SELECT * FROM "{table}"').fetchall()
