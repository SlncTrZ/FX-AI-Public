"""News webhook ingest contract and Pass 1 runner without any chat daemon.

Wing: macro | Topic: news_ingest_tests | Updated: 2026-12-04 09:40
"""
from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from forex_ai.journal.db import initialize
from forex_ai.macro.news_ingest import IngestError, ingest_news
from forex_ai.macro.pass1 import run_cycle
from forex_ai.macro.two_phase import TwoPhaseMacroFlowStore

NOW = datetime(2026, 12, 4, 12, 0, tzinfo=UTC)


def _payload(**overrides):
    base = {
        "source_id": "fx_news",
        "external_id": "tg-1",
        "published_at_utc": (NOW - timedelta(minutes=5)).isoformat(),
        "title": "Gold jumps on safe-haven demand",
        "text": "Gold rose sharply as investors sought safety.",
    }
    base.update(overrides)
    return base


@pytest.fixture()
def db(tmp_path):
    path = tmp_path / "journal.db"
    initialize(path)
    return path


def _count(db, sql, *params):
    import sqlite3

    con = sqlite3.connect(db)
    try:
        return con.execute(sql, params).fetchone()[0]
    finally:
        con.close()


def test_accepts_new_news_atomically(db):
    result = ingest_news(db, _payload(), now=NOW)
    assert result["status"] == "ACCEPTED"
    assert result["news_id"].startswith("wb-20261204T115500-")
    assert _count(db, "SELECT COUNT(*) FROM macro_news_dedupe_v2 WHERE source_id='fx_news' AND external_id='tg-1'") == 1
    assert _count(db, "SELECT COUNT(*) FROM macro_flows_v2 WHERE news_id=?", result["news_id"]) == 3
    assert _count(db, "SELECT COUNT(*) FROM macro_pass1_pending_v2 WHERE news_id=?", result["news_id"]) == 1
    assert _count(db, "SELECT COUNT(*) FROM audit_events WHERE event_type='NEWS_D3_RELEVANCE' AND payload_json LIKE '%INGESTED%'") == 1


@pytest.mark.parametrize("overrides", [
    {"external_id": "research-example", "text": "Official publication; source and timestamp supplied."},
    {"title": "SCAN 12:00 UTC", "text": "No fresh driver in 1h."},
])
def test_research_is_visible_but_never_enqueued_for_macro(db, overrides):
    payload = _payload(**overrides)
    first = ingest_news(db, payload, now=NOW)
    assert ingest_news(db, payload, now=NOW)["news_id"] == first["news_id"]
    assert _count(db, "SELECT COUNT(*) FROM macro_flows_v2") == 0
    assert _count(db, "SELECT COUNT(*) FROM macro_pass1_pending_v2") == 0
    assert _count(db, "SELECT COUNT(*) FROM audit_events WHERE event_type='NEWS_D3_RELEVANCE' "
                      "AND json_extract(payload_json,'$.status')='RESEARCH_ONLY'") == 1


def test_duplicate_returns_same_news_id_without_new_rows(db):
    first = ingest_news(db, _payload(), now=NOW)
    second = ingest_news(db, _payload(), now=NOW + timedelta(minutes=1))
    assert second["status"] == "DUPLICATE"
    assert second["news_id"] == first["news_id"]
    assert _count(db, "SELECT COUNT(*) FROM macro_flows_v2") == 3
    assert _count(db, "SELECT COUNT(*) FROM macro_pass1_pending_v2") == 1


def test_same_key_different_content_is_conflict(db):
    ingest_news(db, _payload(), now=NOW)
    with pytest.raises(IngestError) as exc:
        ingest_news(db, _payload(text="Different verified text."), now=NOW)
    assert exc.value.code == "NEWS_INGEST_CONFLICT"
    assert exc.value.status == 409


@pytest.mark.parametrize("overrides,code", [
    ({"source_id": "BAD"}, "INVALID_SOURCE_ID"),
    ({"external_id": ""}, "INVALID_EXTERNAL_ID"),
    ({"title": ""}, "INVALID_TITLE"),
    ({"text": "x" * 20_001}, "INVALID_TEXT"),
    ({"published_at_utc": "not-a-date"}, "INVALID_PUBLISHED_AT"),
    ({"published_at_utc": "2026-12-04T12:00:00"}, "PUBLISHED_AT_REQUIRES_TIMEZONE"),
    ({"published_at_utc": (NOW + timedelta(minutes=10)).isoformat()}, "PUBLISHED_AT_IN_FUTURE"),
    ({"extra": 1}, "INVALID_FIELDS"),
])
def test_rejects_invalid_payloads(db, overrides, code):
    with pytest.raises(IngestError) as exc:
        ingest_news(db, _payload(**overrides), now=NOW)
    assert exc.value.code == code
    assert exc.value.status == 400


class _FakeProvider:
    fingerprint = "fake-model-fp"

    def __init__(self, fail: bool = False):
        self.fail = fail

    def decide_questions_with_meta(self, *, state, questions):
        if self.fail:
            raise RuntimeError("provider down")
        return (
            {
                "answers": {
                    "xau_relevance": {"type": "score", "score": 2},
                    "xau_bias": {"choice": "BUY", "confidence": 0.9},
                    "btc_relevance": {"type": "score", "score": 0},
                    "btc_bias": {"choice": "NONE", "confidence": 0.1},
                    "eur_relevance": {"type": "score", "score": 2},
                    "eur_bias": {"choice": "SELL", "confidence": 0.9},
                }
            },
            {"model_fingerprint": "fake-model-fp", "fallback_used": False},
        )


def test_pass1_runner_processes_pending_and_finishes(db):
    news = ingest_news(db, _payload(), now=NOW)
    processed = run_cycle(db, _FakeProvider(), now=NOW + timedelta(minutes=3))
    assert processed == 1
    assert _count(db, "SELECT COUNT(*) FROM macro_pass1_pending_v2") == 0
    assert _count(db, "SELECT COUNT(*) FROM macro_flows_v2 WHERE news_id=? AND pass1_status='REVIEWED'", news["news_id"]) == 3
    assert _count(db, "SELECT COUNT(*) FROM macro_flows_v2 WHERE news_id=? AND asset='EURUSD' AND pass1_passed=1", news["news_id"]) == 1
    assert _count(db, "SELECT COUNT(*) FROM macro_flows_v2 WHERE news_id=? AND pass1_passed=1", news["news_id"]) >= 1


def test_pass1_failure_keeps_item_for_retry(db):
    ingest_news(db, _payload(), now=NOW)
    assert run_cycle(db, _FakeProvider(fail=True), now=NOW + timedelta(minutes=3)) == 0
    assert _count(db, "SELECT COUNT(*) FROM macro_pass1_pending_v2") == 1


def test_pending_survives_store_restart(db):
    news = ingest_news(db, _payload(), now=NOW)
    restarted = TwoPhaseMacroFlowStore(db)
    pending = restarted.claim_pass1(news["news_id"], NOW + timedelta(minutes=3))
    assert pending is not None
    assert pending["source_id"] == "fx_news"
    assert pending["external_id"] == "tg-1"
    assert pending["chat_id"] is None


@pytest.mark.parametrize("research", [True, False])
def test_receipt_failure_rolls_back_dedupe_and_retry_is_atomic(db, research):
    import sqlite3
    from contextlib import closing

    payload = _payload(external_id="research-retry" if research else "normal-retry")
    with closing(sqlite3.connect(db)) as con, con:
        con.execute("""CREATE TRIGGER interrupt_receipt BEFORE INSERT ON audit_events
                       BEGIN SELECT RAISE(ABORT, 'receipt interrupted'); END""")
    with pytest.raises(sqlite3.IntegrityError, match="receipt interrupted"):
        ingest_news(db, payload, now=NOW)
    for table in ("macro_news_dedupe_v2", "macro_flows_v2", "macro_pass1_pending_v2", "audit_events"):
        assert _count(db, f"SELECT COUNT(*) FROM {table}") == 0
    with closing(sqlite3.connect(db)) as con, con:
        con.execute("DROP TRIGGER interrupt_receipt")
    assert ingest_news(db, payload, now=NOW)["status"] == "ACCEPTED"
    assert ingest_news(db, payload, now=NOW)["status"] == "DUPLICATE"
    assert _count(db, "SELECT COUNT(*) FROM audit_events") == 1
    assert _count(db, "SELECT COUNT(*) FROM macro_pass1_pending_v2") == (0 if research else 1)


def test_pass1_approval_audit_failure_preserves_pending_for_retry(db):
    import sqlite3
    from contextlib import closing

    news_id = ingest_news(db, _payload(), now=NOW)["news_id"]
    with closing(sqlite3.connect(db)) as con, con:
        con.execute("""CREATE TRIGGER interrupt_pass1_approval BEFORE INSERT ON audit_events
                       WHEN NEW.event_type='MACRO_PASS1_APPROVED' AND NEW.symbol='XAUUSD'
                       BEGIN SELECT RAISE(ABORT, 'approval interrupted'); END""")
    with pytest.raises(sqlite3.IntegrityError, match="approval interrupted"):
        run_cycle(db, _FakeProvider(), now=NOW + timedelta(minutes=3))

    assert _count(db, "SELECT COUNT(*) FROM macro_pass1_pending_v2 WHERE news_id=?", news_id) == 1
    assert _count(db, "SELECT COUNT(*) FROM macro_flows_v2 WHERE news_id=? AND asset='XAUUSD'"
                      " AND pass1_status='PENDING'", news_id) == 1
    assert _count(db, "SELECT COUNT(*) FROM audit_events WHERE symbol='XAUUSD'"
                      " AND event_type LIKE 'MACRO_PASS1_%'") == 0
    with closing(sqlite3.connect(db)) as con, con:
        con.execute("DROP TRIGGER interrupt_pass1_approval")

    assert run_cycle(db, _FakeProvider(), now=NOW + timedelta(minutes=6)) == 1
    assert run_cycle(db, _FakeProvider(), now=NOW + timedelta(minutes=10)) == 0
    assert _count(db, "SELECT COUNT(*) FROM macro_pass1_pending_v2 WHERE news_id=?", news_id) == 0
    assert _count(db, "SELECT COUNT(*) FROM audit_events WHERE event_type='MACRO_PASS1_APPROVED'"
                      " AND symbol='XAUUSD'") == 1
    assert _count(db, "SELECT COUNT(*) FROM audit_events WHERE event_type='MACRO_PASS1_DECISION'"
                      " AND symbol='XAUUSD'") == 1
