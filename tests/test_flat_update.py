import sqlite3
from types import SimpleNamespace

import pytest

from tests.test_scheduled_update import _manual_db, _SequencedBroker, preflight


@pytest.mark.parametrize("positions,orders", [([{}], []), ([], [{}])])
def test_explicit_flat_update_blocks_any_exposure(
    tmp_path, monkeypatch, positions, orders
):
    db = _manual_db(tmp_path)
    broker = _SequencedBroker(
        connected=True,
        accounts=[{"login": 1, "server": "fx", "currency": "USD", "trade_mode": 0}],
        positions=positions,
        pending=orders,
    )
    monkeypatch.setattr(
        preflight, "load_runtime_config", lambda: SimpleNamespace(db_path=db)
    )
    monkeypatch.setattr(preflight, "MT5Client", lambda _: broker)
    monkeypatch.setattr(preflight, "account_matches", lambda _: True)
    monkeypatch.setenv("FOREX_AI_REQUIRE_FLAT_UPDATE", "1")
    with pytest.raises(RuntimeError, match="SCHEDULED_UPDATE_BROKER_EXPOSURE"):
        preflight.verify_manual_update_preflight(db)
    assert broker.closed


def test_pending_manual_attach_is_not_a_drained_journal(tmp_path):
    db = _manual_db(tmp_path)
    with sqlite3.connect(db) as con:
        con.execute("CREATE TABLE manual_attach_pending_v1(ticket INTEGER)")
        con.execute("INSERT INTO manual_attach_pending_v1 VALUES(1)")
    with pytest.raises(RuntimeError, match="SCHEDULED_UPDATE_UNRESOLVED_EXECUTION"):
        preflight._verify_drained_journal(db)
