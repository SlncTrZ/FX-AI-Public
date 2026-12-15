import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta

import pytest

from forex_ai.journal.db import initialize
from forex_ai.macro.entry_deadline import assert_catalyst_current, catalyst_deadline
from forex_ai.macro.news_ingest import ingest_news
from forex_ai.macro.pass1 import run_cycle
from forex_ai.macro.two_pass import MacroFlowStore, make_macro_flow_id


def test_exact_catalyst_keeps_publication_deadline_through_dispatch(tmp_path):
    db = tmp_path / "macro.db"
    initialize(db)
    published = datetime(2026, 12, 3, 10, tzinfo=UTC)
    generated = published + timedelta(minutes=119)
    deadline = published + timedelta(hours=2)
    assert catalyst_deadline(published.isoformat(), 120, generated) == deadline
    store = MacroFlowStore(db)
    class Provider:
        fingerprint = "fixture"

        def decide_questions(self, **kwargs):
            return {"answers": {"xau_relevance": {"impact_score": .9},
                                "xau_bias": {"choice": "BUY", "confidence": .8}}}

    news = ingest_news(db, {"source_id": "fx_news", "external_id": "genuine",
                            "published_at_utc": published.isoformat(), "title": "Gold", "text": "Gold news"},
                       now=generated)
    assert run_cycle(db, Provider(), now=generated) == 1
    flow = make_macro_flow_id(news["news_id"], "XAUUSD")
    store.record_candidate_prepared(macro_flow_id=flow, candidate_id="candidate", candles_sha256="candles",
                                    snapshot_fingerprint="snapshot", proposed_order={}, as_of_utc=generated)
    def verify(now: datetime, *, side: str = "BUY", candidate_id: str = "candidate") -> None:
        assert_catalyst_current(db, candidate_id=candidate_id, opportunity_key=f"macro-v2:{flow}",
                                side=side, asset="XAUUSD", max_age_minutes=120, now=now)

    verify(generated)
    with pytest.raises(ValueError, match="MACRO_SIGNAL_EXPIRED"):
        verify(deadline)
    with pytest.raises(ValueError, match="MACRO_SOURCE_CHANGED"):
        verify(generated, side="SELL")
    with pytest.raises(ValueError, match="MACRO_SOURCE_UNAVAILABLE"):
        verify(generated, candidate_id="other")

    with closing(sqlite3.connect(db)) as con, con:
        con.execute("UPDATE macro_flows_v2 SET pass1_direction_confidence=.81 WHERE asset='XAUUSD'")
    with pytest.raises(ValueError, match="MACRO_PROVENANCE_UNAVAILABLE"):
        verify(generated)

    with closing(sqlite3.connect(db)) as con, con:
        con.execute("UPDATE macro_flows_v2 SET pass1_direction_confidence=NULL")
    with pytest.raises(ValueError, match="MACRO_SOURCE_CHANGED"):
        verify(generated)


@pytest.mark.parametrize("confidence", [.8, .9])
def test_legacy_approval_without_provenance_is_not_entry_evidence(tmp_path, confidence):
    db = tmp_path / "legacy.db"
    initialize(db)
    now = datetime(2026, 12, 3, 10, tzinfo=UTC)
    store = MacroFlowStore(db)
    flow = store.record_pass1_asset(
        news_id="legacy", asset="XAUUSD", published_at_utc=now,
        ingested_at_utc=now, headline="Legacy", source_title="Fixture", direction="BUY",
        impact_score=.9, direction_confidence=confidence, status="REVIEWED",
        passed=True, reason="PASS1_APPROVED", model_fingerprint="fixture", latency_ms=0,
    )
    store.record_candidate_prepared(macro_flow_id=flow, candidate_id="legacy", candles_sha256="candles",
                                    snapshot_fingerprint="snapshot", proposed_order={}, as_of_utc=now)
    with closing(sqlite3.connect(db)) as con, con:
        con.execute("UPDATE audit_events SET source='fx_news' WHERE event_type='MACRO_PASS1_APPROVED'")
    with pytest.raises(ValueError, match="MACRO_PROVENANCE_UNAVAILABLE"):
        assert_catalyst_current(db, candidate_id="legacy", opportunity_key=f"macro-v2:{flow}",
                                side="BUY", asset="XAUUSD", max_age_minutes=120, now=now)
