"""Two-phase Telegram ingestion: immediate receipt, later D3 Pass 1."""
from __future__ import annotations

from datetime import UTC, datetime, timedelta

from forex_ai.journal.db import initialize, session
from forex_ai.macro.two_phase import TwoPhaseMacroFlowStore

NOW = datetime(2026, 11, 27, 3, 0, tzinfo=UTC)


def test_receipt_rows_are_visible_before_d3_and_replaced_after(tmp_path):
    db = tmp_path / "news.db"
    initialize(db)
    store = TwoPhaseMacroFlowStore(db)
    assert store.register_news_ingested(
        news_id="news-1", content_hash="a" * 64, source_title="Fixture",
        published_at_utc=NOW - timedelta(seconds=2), ingested_at_utc=NOW,
        headline="Gold headline",
    )
    assert not store.register_news_ingested(
        news_id="news-1", content_hash="a" * 64, source_title="Fixture",
        published_at_utc=NOW - timedelta(seconds=2), ingested_at_utc=NOW,
        headline="Gold headline",
    )
    with session(db) as con:
        pending = con.execute(
            "SELECT asset,pass1_status,pass1_passed,stage FROM macro_flows_v2 "
            "ORDER BY asset").fetchall()
    assert [(r["asset"], r["pass1_status"], r["pass1_passed"], r["stage"])
            for r in pending] == [
        ("BTCUSD", "PENDING", 0, "NEWS_INGESTED"),
        ("EURUSD", "PENDING", 0, "NEWS_INGESTED"),
        ("XAUUSD", "PENDING", 0, "NEWS_INGESTED"),
    ]

    for asset in ("XAUUSD", "BTCUSD", "EURUSD"):
        store.record_pass1_asset(
            news_id="news-1", asset=asset,
            published_at_utc=NOW - timedelta(seconds=2), ingested_at_utc=NOW,
            headline="Gold headline", source_title="Fixture",
            direction="BUY" if asset == "XAUUSD" else "NONE",
            impact_score=0.9 if asset == "XAUUSD" else 0.1,
            direction_confidence=0.8 if asset == "XAUUSD" else None,
            status="REVIEWED", passed=asset == "XAUUSD", reason="FIXTURE",
            model_fingerprint="model", latency_ms=12,
        )
    with session(db) as con:
        rows = con.execute(
            "SELECT asset,pass1_status,pass1_passed,stage FROM macro_flows_v2 "
            "ORDER BY asset").fetchall()
    assert [(r["asset"], r["pass1_status"], r["pass1_passed"], r["stage"])
            for r in rows] == [
        ("BTCUSD", "REVIEWED", 0, "PASS1_REJECTED"),
        ("EURUSD", "REVIEWED", 0, "PASS1_REJECTED"),
        ("XAUUSD", "REVIEWED", 1, "PASS1_APPROVED"),
    ]
    with session(db) as con:
        events = con.execute(
            "SELECT COUNT(*) FROM audit_events WHERE event_type='MACRO_PASS1_DECISION'"
        ).fetchone()[0]
    assert events == 3
