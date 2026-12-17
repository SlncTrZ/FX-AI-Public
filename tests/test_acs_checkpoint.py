import sqlite3
from datetime import UTC, datetime, timedelta
from decimal import Decimal as D

import pytest

from forex_ai.risk.acs_checkpoint import load_memory, save_memory
from forex_ai.risk.acs_memory import CapitalMemory


def test_restart_fences_stale_writer_and_keeps_accounts_isolated(tmp_path):
    path = tmp_path / "shadow.db"
    start = CapitalMemory.start(
        account="one", currency="USD", equity=D(100), at=datetime.now(UTC)
    )
    later = start.observe(
        account="one",
        currency="USD",
        at=start.at + timedelta(days=1),
        equity=D(90),
        flow=D(-30),
        event_id="withdraw",
    )
    with sqlite3.connect(path) as db:
        save_memory(db, start, previous=None)
        save_memory(db, later, previous=start)
        save_memory(db, later, previous=start)
    db.close()
    with sqlite3.connect(path) as db:
        assert load_memory(db, account="one", currency="USD") == later
        assert load_memory(db, account="one", currency="USC") is None
        assert load_memory(db, account="two", currency="USD") is None
        with pytest.raises(ValueError):
            save_memory(db, start, previous=None)
        db.execute("UPDATE acs_memory_v1 SET payload='{}'")
        with pytest.raises(ValueError):
            load_memory(db, account="one", currency="USD")
