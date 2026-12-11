"""Reset source of truth and account-safe cashflow behavior."""
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import sqlite3
import pytest
from forex_ai.journal.db import initialize
from forex_ai.runtime.level_reset import active_baseline, reset_manual

UTC=timezone.utc


def snapshot(con, now, *, login=77, equity=1000):
    con.execute("INSERT INTO accounts(timestamp,login,equity,raw_json) VALUES(?,?,?,?)",
                (now.isoformat(),login,equity,"{}"))


def test_manual_level_zero_and_idempotence(tmp_path):
    db=tmp_path/"journal.db"
    initialize(db)
    now=datetime(2026,11,3,9,0,tzinfo=UTC)
    with sqlite3.connect(db) as con:
        snapshot(con,now,equity=1432)
    first=reset_manual(db,login=77,now=now)
    second=reset_manual(db,login=77,now=now)
    assert first==second
    assert first["v0"]=="1432.0"
    with sqlite3.connect(db) as con:
        assert active_baseline(con,login=77,now=now,current_equity=Decimal("1432"))==Decimal("1432")
        assert con.execute("SELECT COUNT(*) FROM audit_events WHERE event_type='LEVEL_BASELINE_RESET'").fetchone()[0]==1


def test_transfer_requires_new_account_snapshot_then_resets_once(tmp_path):
    db=tmp_path/"journal.db"
    initialize(db)
    initial=datetime(2026,11,3,9,0,tzinfo=UTC)
    event_time=initial+timedelta(seconds=30)
    now=initial+timedelta(minutes=1)
    with sqlite3.connect(db) as con:
        snapshot(con,initial,equity=1000)
        assert active_baseline(con,login=77,now=initial,current_equity=Decimal("1000")) is None
        con.execute("INSERT INTO mt5_deals(ticket,time,type,profit,raw_json) VALUES(?,?,?,?,?)",
                    (101,int(event_time.timestamp()),2,200,"{}"))
        assert active_baseline(con,login=77,now=now,current_equity=Decimal("1200")) is None
        snapshot(con,now-timedelta(seconds=20),equity=1200)
        assert active_baseline(con,login=77,now=now,current_equity=Decimal("1200"))==Decimal("1200.0")
        assert active_baseline(con,login=77,now=now,current_equity=Decimal("1200"))==Decimal("1200.0")
        assert con.execute("SELECT COUNT(*) FROM audit_events WHERE event_type='LEVEL_BASELINE_RESET'").fetchone()[0]==1


def test_historical_transfer_on_rollout_does_not_reset_risk_level(tmp_path):
    db=tmp_path/"journal.db"
    initialize(db)
    now=datetime(2026,11,3,11,30,tzinfo=UTC)
    past=now-timedelta(hours=1)
    with sqlite3.connect(db) as con:
        snapshot(con,past+timedelta(minutes=1),equity=1320)
        snapshot(con,now,equity=1340)
        con.execute("INSERT INTO mt5_deals(ticket,time,type,profit,raw_json) VALUES(?,?,?,?,?)",
                    (101,int(past.timestamp()),2,300,"{}"))
        assert active_baseline(con,login=77,now=now,current_equity=Decimal("1340")) is None
        assert active_baseline(con,login=77,now=now+timedelta(minutes=1),
                               current_equity=Decimal("1340")) is None
        assert con.execute("SELECT COUNT(*) FROM audit_events WHERE event_type='LEVEL_BASELINE_RESET'").fetchone()[0]==0
        assert con.execute("SELECT COUNT(*) FROM audit_events WHERE event_type='LEVEL_CASHFLOW_MONITOR_STARTED'").fetchone()[0]==1


def test_mixed_accounts_cannot_attribute_cash_transfer(tmp_path):
    db=tmp_path/"journal.db"
    initialize(db)
    now=datetime(2026,11,3,9,1,tzinfo=UTC)
    with sqlite3.connect(db) as con:
        snapshot(con,now,login=77)
        snapshot(con,now,login=88)
        con.execute("INSERT INTO mt5_deals(ticket,time,type,profit,raw_json) VALUES(?,?,?,?,?)",
                    (101,int(now.timestamp()),2,-300,"{}"))
        assert active_baseline(con,login=77,now=now,current_equity=Decimal("700")) is None


def test_manual_snapshot_must_be_recent(tmp_path):
    db=tmp_path/"journal.db"
    initialize(db)
    now=datetime(2026,11,3,9,1,tzinfo=UTC)
    with sqlite3.connect(db) as con:
        snapshot(con,now-timedelta(minutes=5))
    with pytest.raises(ValueError,match="FRESH_ACCOUNT_SNAPSHOT"):
        reset_manual(db,login=77,now=now)
