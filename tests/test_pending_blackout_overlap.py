import json
from datetime import UTC, datetime, timedelta

from forex_ai.journal.db import initialize, session
from forex_ai.macro import calendar_snapshot as snapshot
from scripts.diagnose_pending_blackout_overlap import (
    diagnose_pending_blackout_overlap,
    main,
)

NOW = datetime(2026, 12, 10, 11, 51, tzinfo=UTC)
REFRESH = NOW - timedelta(minutes=1)
FEED = [{"date": "2026-12-10T07:05:00-05:00", "title": "CPI", "country": "USD", "impact": "High"}]


def _seed(tmp_path, rows):
    tmp_path.mkdir(parents=True, exist_ok=True)
    db = tmp_path / "journal.db"
    initialize(db)
    with session(db) as con:
        for intent_id, candidate_id, symbol, expiry, state, filled, ticket in rows:
            con.execute(
                """INSERT OR IGNORE INTO candidate_decisions(
                   candidate_id,correlation_id,strategy_id,strategy_version,
                   strategy_config_fingerprint,symbol,side,generated_at_utc,expires_at_utc,
                   evidence_hash,market_snapshot_fingerprint,payload_json)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    candidate_id, "corr", "fixture", "1", "", symbol, "BUY",
                    (NOW - timedelta(minutes=10)).isoformat(), expiry.isoformat(),
                    "e", "m", "{}",
                ),
            )
            con.execute(
                """INSERT INTO order_intents_v1(
                   intent_id,candidate_id,idempotency_key,symbol,side,volume,entry,
                   stop_loss,take_profit,state,created_at_utc,broker_order_ticket,
                   filled_volume,last_reason,updated_at_utc)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    intent_id, candidate_id, f"key-{intent_id}", symbol, "BUY", "0.10",
                    "3000", "2990", "3010", state, (NOW - timedelta(minutes=10)).isoformat(),
                    ticket, str(filled), None, NOW.isoformat(),
                ),
            )
    return db


def _calendar(tmp_path, *, pre=5, post=3, refresh=REFRESH, feed=FEED):
    store = tmp_path / "calendar.json"
    snapshot.refresh(store, refresh, feed)
    return store


def test_detects_pending_expiry_overlap_with_future_configured_blackout(tmp_path, monkeypatch):
    monkeypatch.setenv("FOREX_AI_CALENDAR_BLACKOUT_PRE_MINUTES", "12")
    monkeypatch.setenv("FOREX_AI_CALENDAR_BLACKOUT_POST_MINUTES", "3")
    calendar = _calendar(tmp_path, pre=12, post=3)
    # Event 12:05 UTC -> overridden blackout 11:53..12:08 UTC.
    db = _seed(
        tmp_path,
        [("intent-secret-1", "cand-secret-1", "XAUUSDm", datetime(2026, 12, 10, 11, 55, tzinfo=UTC),
          "ACCEPTED", 0, 987654)],
    )
    before_db = db.read_bytes()
    before_calendar = calendar.read_bytes()
    report = diagnose_pending_blackout_overlap(db, calendar_path=calendar, now_utc=NOW)
    assert report["status"] == "OVERLAP_DETECTED"
    assert report["policy"]["pre_minutes"] == 12
    assert report["policy"]["post_minutes"] == 3
    assert report["journal"]["active_pending_unfilled"] == 1
    assert len(report["overlaps"]) == 1
    overlap = report["overlaps"][0]
    assert overlap["symbol"] == "XAUUSD"
    assert overlap["blackout_start_utc"] == "2026-12-10T11:53:00+00:00"
    assert overlap["blackout_end_utc"] == "2026-12-10T12:08:00+00:00"
    assert overlap["blackout_active_now"] is False
    rendered = json.dumps(report)
    assert "intent-secret-1" not in rendered and "cand-secret-1" not in rendered
    assert "987654" not in rendered and str(tmp_path) not in rendered
    assert db.read_bytes() == before_db
    assert calendar.read_bytes() == before_calendar
    assert main(["--db", str(db), "--calendar", str(calendar), "--now", NOW.isoformat()]) == 2


def test_no_overlap_before_blackout_and_non_matching_symbol(tmp_path):
    # Default 5/5 window for 12:05 UTC USD event is 12:00..12:10 UTC.
    calendar = _calendar(tmp_path)
    early_db = _seed(
        tmp_path / "early",
        [("intent-early", "cand-early", "XAUUSDm", datetime(2026, 12, 10, 11, 59, tzinfo=UTC),
          "ACCEPTED", 0, 111)],
    )
    early = diagnose_pending_blackout_overlap(early_db, calendar_path=calendar, now_utc=NOW)
    assert early["status"] == "CLEAN"
    assert early["overlaps"] == []
    assert main(["--db", str(early_db), "--calendar", str(calendar), "--now", NOW.isoformat()]) == 0

    feed_eur = [{"date": "2026-12-10T07:05:00-05:00", "title": "ECB", "country": "EUR", "impact": "High"}]
    calendar_eur = tmp_path / "calendar-eur.json"
    snapshot.refresh(calendar_eur, REFRESH, feed_eur)
    symbol_db = _seed(
        tmp_path / "symbol",
        [
            ("intent-xau", "cand-xau", "XAUUSDm", datetime(2026, 12, 10, 12, 7, tzinfo=UTC),
             "ACCEPTED", 0, 222),
            ("intent-eur", "cand-eur", "EURUSDm", datetime(2026, 12, 10, 12, 7, tzinfo=UTC),
             "ACCEPTED", 0, 223),
        ],
    )
    report = diagnose_pending_blackout_overlap(symbol_db, calendar_path=calendar_eur, now_utc=NOW)
    assert report["status"] == "OVERLAP_DETECTED"
    assert [item["symbol"] for item in report["overlaps"]] == ["EURUSD"]


def test_pending_live_across_entire_blackout_is_flagged_and_ignores_filled_or_terminal(tmp_path):
    calendar = _calendar(tmp_path)
    db = _seed(
        tmp_path,
        [
            ("intent-across", "cand-across", "XAUUSD", datetime(2026, 12, 10, 12, 30, tzinfo=UTC),
             "ACCEPTED", 0, 333),
            ("intent-filled", "cand-filled", "XAUUSD", datetime(2026, 12, 10, 12, 30, tzinfo=UTC),
             "ACCEPTED", "0.10", 444),
            ("intent-cancelled", "cand-cancelled", "XAUUSD", datetime(2026, 12, 10, 12, 30, tzinfo=UTC),
             "CANCELLED", 0, 555),
            ("intent-expired", "cand-expired", "XAUUSD", datetime(2026, 12, 10, 11, 40, tzinfo=UTC),
             "ACCEPTED", 0, 666),
        ],
    )
    report = diagnose_pending_blackout_overlap(db, calendar_path=calendar, now_utc=NOW)
    assert report["status"] == "OVERLAP_DETECTED"
    assert report["journal"]["active_pending_unfilled"] == 1
    assert report["journal"]["expired_pending_unreconciled"] == 1
    assert [item["side"] for item in report["overlaps"]] == ["BUY"]
    assert report["overlaps"][0]["blackout_active_now"] is False


def test_missing_or_stale_calendar_is_incomplete_not_clean(tmp_path):
    db = _seed(
        tmp_path,
        [("intent-live", "cand-live", "XAUUSD", datetime(2026, 12, 10, 12, 30, tzinfo=UTC),
          "ACCEPTED", 0, 777)],
    )
    missing = tmp_path / "missing-calendar.json"
    report = diagnose_pending_blackout_overlap(db, calendar_path=missing, now_utc=NOW)
    assert report["status"] == "INCOMPLETE"
    assert report["failures"] == [{"reason": "CALENDAR_MISSING_UNAVAILABLE"}]
    assert main(["--db", str(db), "--calendar", str(missing), "--now", NOW.isoformat()]) == 1

    stale = _calendar(tmp_path, refresh=NOW - timedelta(minutes=60))
    report_stale = diagnose_pending_blackout_overlap(db, calendar_path=stale, now_utc=NOW)
    assert report_stale["status"] == "INCOMPLETE"
    assert report_stale["failures"] == [{"reason": "CALENDAR_STALE_UNAVAILABLE"}]


def test_missing_journal_is_incomplete_and_creates_nothing(tmp_path):
    db = tmp_path / "absent.db"
    calendar = _calendar(tmp_path)
    report = diagnose_pending_blackout_overlap(db, calendar_path=calendar, now_utc=NOW)
    assert report["status"] == "INCOMPLETE"
    assert report["failures"] == [{"reason": "JOURNAL_MISSING"}]
    assert not db.exists()
