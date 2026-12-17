import json
from datetime import UTC, datetime, timezone
from decimal import Decimal

from forex_ai.journal.db import connect, initialize
from forex_ai.journal.trade_sync import sync_trades_from_deals


def test_sync_trades_from_deals(tmp_path):
    db_file = tmp_path / "test.db"
    with connect(db_file) as con:
        con.execute(
            """CREATE TABLE mt5_deals (
                ticket INTEGER PRIMARY KEY,
                order_id INTEGER,
                time INTEGER,
                time_msc INTEGER,
                type INTEGER,
                entry INTEGER,
                magic INTEGER,
                position_id INTEGER,
                reason INTEGER,
                volume REAL,
                price REAL,
                commission REAL,
                swap REAL,
                profit REAL,
                fee REAL,
                symbol TEXT,
                comment TEXT,
                raw_json TEXT
            )"""
        )
        con.execute(
            """CREATE TABLE trades (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                symbol TEXT NOT NULL,
                source_mode TEXT,
                open_time TEXT,
                close_time TEXT,
                entry_price REAL,
                exit_price REAL,
                volume REAL,
                sl REAL,
                tp REAL,
                gross_pnl REAL,
                commission REAL,
                swap REAL,
                net_pnl REAL,
                mfe REAL,
                mae REAL,
                exit_reason TEXT,
                mt5_position_id INTEGER UNIQUE,
                payload_json TEXT NOT NULL DEFAULT '{}'
            )"""
        )
        # Position 101: 1 Entry deal, 1 Exit deal
        con.execute(
            """INSERT INTO mt5_deals VALUES
            (1, 1, 1700000000, 1700000000000, 0, 0, 260904, 101, 0, 0.01, 2000.0, -0.05, 0.0, 0.0, 0.0, 'XAUUSD', 'system entry', '{}'),
            (2, 2, 1700001000, 1700001000000, 1, 1, 260904, 101, 0, 0.01, 2010.0, -0.05, 0.0, 10.0, 0.0, 'XAUUSD', 'system exit', '{}')"""
        )

    synced = sync_trades_from_deals(db_file)
    assert synced == 1

    with connect(db_file) as con:
        row = con.execute("SELECT * FROM trades WHERE mt5_position_id=101").fetchone()
        assert row is not None
        assert row["symbol"] == "XAUUSD"
        assert row["source_mode"] == "system"
        assert row["entry_price"] == 2000.0
        assert row["exit_price"] == 2010.0
        assert row["gross_pnl"] == 10.0
        assert row["net_pnl"] == 9.9
        previous = json.loads(row["payload_json"])
        assert previous["risk_evidence_status"] == "UNAVAILABLE"
        con.execute("CREATE TABLE order_intents_v1(candidate_id,broker_position_ticket,created_at_utc,intent_id,state)")
        con.execute("CREATE TABLE risk_decisions_v1(candidate_id,created_at_utc,approved,payload_json)")
        con.execute("INSERT INTO order_intents_v1 VALUES('a',101,'2023-11-14T22:13:20Z','id','FILLED')")
        con.execute("""INSERT INTO risk_decisions_v1 VALUES
                       ('a','2023-11-14T22:13:20.000001Z',1,'{"projected_loss_account_currency":99}')""")
    assert sync_trades_from_deals(db_file) == 0  # risk created after the intent
    with connect(db_file) as con:
        con.execute("""INSERT INTO risk_decisions_v1 VALUES
                       ('a','2023-11-14T22:13:19Z',1,'{"projected_loss_account_currency":5}')""")
    before = datetime.now(timezone.utc)
    assert sync_trades_from_deals(db_file) == 1
    assert sync_trades_from_deals(db_file) == 0
    with connect(db_file) as con:
        rows = con.execute("SELECT * FROM trades").fetchall()
        assert len(rows) == 1 and rows[0]["net_pnl"] == 9.9
        linked = json.loads(rows[0]["payload_json"])
        assert linked["deals_known_at_utc"] == previous["outcome_known_at_utc"]
        assert datetime.fromisoformat(linked["outcome_known_at_utc"]) >= before
        assert linked["initial_risk_amount"] == "5"
        assert linked["risk_evidence_status"] == "LINKED"

    # A late reconciliation attaches a second intent without changing any deal.
    with connect(db_file) as con:
        con.execute("INSERT INTO order_intents_v1 VALUES('b',101,'2023-11-14T22:13:20Z','id-b','FILLED')")
    before_correction = datetime.now(timezone.utc)
    assert sync_trades_from_deals(db_file) == 1
    assert sync_trades_from_deals(db_file) == 0
    with connect(db_file) as con:
        corrected = con.execute("SELECT * FROM trades").fetchone()
        unavailable = json.loads(corrected["payload_json"])
        assert unavailable["risk_evidence_status"] == "UNAVAILABLE"
        assert "initial_risk_amount" not in unavailable
        assert unavailable["deals_known_at_utc"] == previous["outcome_known_at_utc"]
        assert unavailable["deals_sha256"] == linked["deals_sha256"]
        assert datetime.fromisoformat(unavailable["outcome_known_at_utc"]) >= before_correction
        for field in ("gross_pnl", "net_pnl", "commission", "swap", "entry_price", "exit_price", "close_time"):
            assert corrected[field] == rows[0][field]
        con.execute("DELETE FROM order_intents_v1 WHERE intent_id='id-b'")

    # Resolving the ambiguity lets the same settled deals acquire risk evidence again.
    before_relink = datetime.now(timezone.utc)
    assert sync_trades_from_deals(db_file) == 1
    assert sync_trades_from_deals(db_file) == 0
    with connect(db_file) as con:
        relinked = json.loads(con.execute("SELECT payload_json FROM trades").fetchone()[0])
        assert relinked["deals_known_at_utc"] == previous["outcome_known_at_utc"]
        assert datetime.fromisoformat(relinked["outcome_known_at_utc"]) >= before_relink
        assert relinked["initial_risk_amount"] == "5"
        assert relinked["risk_evidence_status"] == "LINKED"


def test_reversal_reopens_position_and_only_settles_when_flat(tmp_path):
    import json
    from datetime import date, datetime, timezone

    from forex_ai.intelligence.daily_auditor import collect_daily_metrics
    from forex_ai.journal.db import initialize

    db = tmp_path / "journal.db"
    initialize(db)

    midnight = int(datetime(2026, 11, 5, tzinfo=timezone.utc).timestamp())

    def deal(ticket, entry, side, volume, price, profit, commission, *, swap=0, fee=0):
        stamp = midnight + ticket - 3
        with connect(db) as con:
            con.execute(
                """INSERT INTO mt5_deals
                   (ticket,position_id,symbol,time,time_msc,type,entry,volume,
                    price,profit,commission,swap,fee,magic,raw_json)
                   VALUES (?,101,'XAUUSD',?,?,?,?,?,?,?,?,?,?,260904,'{}')""",
                (ticket, stamp, stamp * 1000, side,
                 entry, volume, price, profit, commission, swap, fee),
            )

    deal(1, 0, 0, 1, 100, 0, -1)
    deal(2, 1, 1, 0.4, 110, 4, -0.4, swap=-0.1)
    assert sync_trades_from_deals(db) == 0
    first_day = collect_daily_metrics(db, date(2026, 11, 4))
    assert first_day.net_trading_pnl == Decimal("2.5")
    assert first_day.total_trades == 1
    deal(4, 1, 1, 0.6, 110, 6, -0.6)
    assert sync_trades_from_deals(db) == 1
    with connect(db) as con:
        con.execute("DELETE FROM mt5_deals WHERE ticket=4")
    deal(3, 2, 1, 0.9, 110, 6, -0.9, fee=-0.2)
    assert sync_trades_from_deals(db) == 0
    with connect(db) as con:
        row = con.execute("SELECT * FROM trades").fetchone()
        assert row["close_time"] is None and row["net_pnl"] is None
        assert "outcome_known_at_utc" not in json.loads(row["payload_json"])
    deal(5, 1, 0, 0.3, 100, 3, -0.3)
    assert sync_trades_from_deals(db) == 1
    assert sync_trades_from_deals(db) == 0
    with connect(db) as con:
        row = con.execute("SELECT * FROM trades").fetchone()
        payload = json.loads(row["payload_json"])
        assert row["volume"] == 1.3
        assert row["gross_pnl"] == 13 and row["net_pnl"] == 10.1
        assert row["source_mode"] == "mixed"
        assert payload["entry_tickets"] == [1, 3]
        assert payload["exit_tickets"] == [2, 3, 5]
        assert payload["risk_evidence_status"] == "UNAVAILABLE"

    second_day = collect_daily_metrics(db, date(2026, 11, 5))
    assert second_day.total_trades == 2
    assert second_day.net_trading_pnl == Decimal("7.6")
    assert first_day.net_trading_pnl + second_day.net_trading_pnl == Decimal(str(row["net_pnl"]))

    # An apparently balanced history is invalid if the closing side is wrong.
    with connect(db) as con:
        con.execute("UPDATE mt5_deals SET type=1 WHERE ticket=5")
    assert sync_trades_from_deals(db) == 0
    with connect(db) as con:
        invalid = con.execute("SELECT * FROM trades").fetchone()
        assert invalid["net_pnl"] is None and invalid["close_time"] is None
        assert json.loads(invalid["payload_json"])["position_lifecycle"] == "INCOMPLETE_DEAL_HISTORY"


def test_mixed_magic_manual_partial_close_is_mixed_with_realized_accounting(tmp_path):
    db = tmp_path / "journal.db"
    initialize(db)
    base = int(datetime(2026, 11, 5, tzinfo=UTC).timestamp())

    def deal(ticket, entry, side, volume, price, profit, magic):
        with connect(db) as con:
            con.execute(
                """INSERT INTO mt5_deals
                   (ticket,position_id,symbol,time,time_msc,type,entry,volume,
                    price,profit,commission,swap,fee,magic,comment,raw_json)
                   VALUES (?,201,'XAUUSD',?,?,?,?,?,?,?,0,0,0,?,'test','{}')""",
                (ticket, base + ticket, (base + ticket) * 1000, side, entry,
                 volume, price, profit, magic),
            )

    deal(1, 0, 0, 1.0, 100.0, 0.0, 260904)  # system entry
    deal(2, 1, 1, 0.4, 105.0, 4.0, 0)       # manual partial close
    deal(3, 1, 1, 0.6, 110.0, 7.0, 260904)  # system closes remainder
    assert sync_trades_from_deals(db) == 1
    with connect(db) as con:
        row = con.execute("SELECT * FROM trades WHERE mt5_position_id=201").fetchone()
        assert row is not None
        assert row["source_mode"] == "mixed"
        assert row["volume"] == 1.0
        assert row["entry_price"] == 100.0
        assert row["gross_pnl"] == 11.0
        assert row["net_pnl"] == 11.0
        assert row["close_time"] is not None


def test_mixed_magic_preserves_pure_system_and_manual_modes(tmp_path):
    db = tmp_path / "journal.db"
    initialize(db)
    base = int(datetime(2026, 11, 5, tzinfo=UTC).timestamp())

    def deal(position_id, ticket, entry, side, volume, price, profit, magic):
        with connect(db) as con:
            con.execute(
                """INSERT INTO mt5_deals
                   (ticket,position_id,symbol,time,time_msc,type,entry,volume,
                    price,profit,commission,swap,fee,magic,comment,raw_json)
                   VALUES (?,?,'XAUUSD',?,?,?,?,?,?,?,0,0,0,?,'test','{}')""",
                (ticket, position_id, base + ticket, (base + ticket) * 1000,
                 side, entry, volume, price, profit, magic),
            )

    # Manual entry + system exit is mixed in the other magic direction.
    deal(202, 1, 0, 0, 1.0, 100.0, 0.0, 0)
    deal(202, 2, 1, 1, 1.0, 105.0, 5.0, 260904)
    # Pure origins remain distinguishable so experience memory can filter system.
    deal(203, 3, 0, 0, 1.0, 100.0, 0.0, 260904)
    deal(203, 4, 1, 1, 1.0, 104.0, 4.0, 260904)
    deal(204, 5, 0, 0, 1.0, 100.0, 0.0, 0)
    deal(204, 6, 1, 1, 1.0, 103.0, 3.0, 0)

    assert sync_trades_from_deals(db) == 3
    with connect(db) as con:
        modes = dict(con.execute("SELECT mt5_position_id, source_mode FROM trades").fetchall())
    assert modes == {202: "mixed", 203: "system", 204: "manual"}


def _settled_fixture(db, exit_magic, *, entry_magic=260904):
    initialize(db)
    with connect(db) as con:
        con.executemany(
            """INSERT INTO mt5_deals
               (ticket,position_id,symbol,time,time_msc,type,entry,volume,
                price,profit,commission,swap,fee,magic,raw_json)
               VALUES (?,505,'XAUUSD',?,0,?,?,?,100,?,-0.2,0,0,?,'{}')""",
            [(1, 100, 0, 0, 1.0, 0, entry_magic),
             (2, 101, 1, 1, 0.4, 4, exit_magic),
             (3, 102, 1, 1, 0.6, 7, entry_magic)],
        )
    assert sync_trades_from_deals(db) == 1


def test_legacy_first_entry_label_repaired_once_without_changing_accounting(tmp_path):
    for old, entry, partial, expected in (
        ("system", 260904, 0, "mixed"),
        ("manual", 0, 260904, "mixed"),
        ("system", 260904, None, "unknown"),
    ):
        db = tmp_path / f"{old}-{partial}.db"
        _settled_fixture(db, partial, entry_magic=entry)
        with connect(db) as con:
            # Recreate a pre-fix row without touching the hashed deal evidence.
            con.execute("UPDATE trades SET source_mode=?", (old,))
            before = dict(con.execute("SELECT * FROM trades").fetchone())
        before_payload = json.loads(before.pop("payload_json"))
        before.pop("source_mode")
        lower_bound = datetime.now(UTC)
        assert sync_trades_from_deals(db) == 1
        assert sync_trades_from_deals(db) == 0
        with connect(db) as con:
            after = dict(con.execute("SELECT * FROM trades").fetchone())
            events = con.execute("SELECT payload_json FROM audit_events "
                                 "WHERE event_type='TRADE_SOURCE_CORRECTED'").fetchall()
        assert len(events) == 1
        receipt = json.loads(events[0][0])
        assert (receipt["previous"], receipt["current"]) == (old, expected)
        assert receipt["deals_sha256"] == before_payload["deals_sha256"]
        assert after.pop("source_mode") == expected
        payload = json.loads(after.pop("payload_json"))
        assert after == before
        assert payload["deals_known_at_utc"] == before_payload["outcome_known_at_utc"]
        assert datetime.fromisoformat(payload["outcome_known_at_utc"]) >= lower_bound
        for key in ("deals_sha256", "risk_evidence_status", "entry_tickets", "exit_tickets"):
            assert payload[key] == before_payload[key]


def test_unknown_exit_never_claims_bot_or_manual_authorship(tmp_path):
    db = tmp_path / "unknown.db"
    _settled_fixture(db, None)
    with connect(db) as con:
        assert con.execute("SELECT source_mode FROM trades").fetchone()[0] == "unknown"


def test_corrections_and_late_fees_never_promote_non_bot_rows(tmp_path):
    db = tmp_path / "manual.db"
    _settled_fixture(db, 260904)
    for fee, label in enumerate(("manual", "external", "unknown", "mixed", None), start=1):
        with connect(db) as con:
            con.execute("UPDATE trades SET source_mode=?", (label,))
        assert sync_trades_from_deals(db) == 0
        with connect(db) as con:
            con.execute("UPDATE mt5_deals SET fee=? WHERE ticket=3", (-fee,))
        assert sync_trades_from_deals(db) == 1
        assert sync_trades_from_deals(db) == 0
        with connect(db) as con:
            row = con.execute("SELECT source_mode,net_pnl FROM trades").fetchone()
            assert row["source_mode"] == label
            assert Decimal(str(row["net_pnl"])) == Decimal("10.4") - fee


def test_corrected_attribution_rollback_if_receipt_cannot_be_written(tmp_path):
    import sqlite3

    import pytest

    db = tmp_path / "audit_failure.db"
    _settled_fixture(db, 0)
    with connect(db) as con:
        con.execute("UPDATE trades SET source_mode='system'")
        before = dict(con.execute("SELECT * FROM trades").fetchone())
        con.execute("""CREATE TRIGGER fail_receipt BEFORE INSERT ON audit_events
                       WHEN NEW.event_type='TRADE_SOURCE_CORRECTED'
                       BEGIN SELECT RAISE(ABORT, 'receipt failure'); END""")
    with pytest.raises(sqlite3.IntegrityError, match="receipt failure"):
        sync_trades_from_deals(db)
    with connect(db) as con:
        assert dict(con.execute("SELECT * FROM trades").fetchone()) == before
        con.execute("DROP TRIGGER fail_receipt")
    assert sync_trades_from_deals(db) == 1
    assert sync_trades_from_deals(db) == 0


def test_reopening_and_reclosing_cannot_promote_a_manual_row(tmp_path):
    db = tmp_path / "partial.db"
    _settled_fixture(db, 260904)
    with connect(db) as con:
        con.execute("UPDATE trades SET source_mode='manual'")
        con.execute("UPDATE mt5_deals SET volume=0.5 WHERE ticket=3")
    assert sync_trades_from_deals(db) == 0
    with connect(db) as con:
        row = con.execute("SELECT source_mode,net_pnl,close_time FROM trades").fetchone()
        assert tuple(row) == ("manual", None, None)
        con.execute("UPDATE mt5_deals SET volume=0.6 WHERE ticket=3")
    assert sync_trades_from_deals(db) == 1
    with connect(db) as con:
        row = con.execute("SELECT source_mode,net_pnl FROM trades").fetchone()
        assert tuple(row) == ("manual", 10.4)
    assert sync_trades_from_deals(db) == 0


def test_concurrent_source_edit_wins_over_stale_repair(tmp_path, monkeypatch):
    from forex_ai.journal import trade_sync

    db = tmp_path / "cas.db"
    _settled_fixture(db, 0)
    with connect(db) as con:
        con.execute("UPDATE trades SET source_mode='system'")
    classify = trade_sync._position_source

    def edit(*args, **kwargs):
        result = classify(*args, **kwargs)
        with connect(db) as concurrent:
            concurrent.execute("UPDATE trades SET source_mode='external'")
        return result

    monkeypatch.setattr(trade_sync, "_position_source", edit)
    assert sync_trades_from_deals(db) == 0
    with connect(db) as con:
        assert con.execute("SELECT source_mode FROM trades").fetchone()[0] == "external"
        assert not con.execute("SELECT 1 FROM audit_events "
                               "WHERE event_type='TRADE_SOURCE_CORRECTED'").fetchall()
