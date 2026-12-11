from datetime import UTC, datetime, timedelta

import pytest

from forex_ai.journal.db import initialize
from forex_ai.macro.entry_deadline import assert_catalyst_current, catalyst_deadline
from forex_ai.macro.two_pass import MacroFlowStore


def test_exact_catalyst_keeps_publication_deadline_through_dispatch(tmp_path):
    db = tmp_path / "macro.db"
    initialize(db)
    published = datetime(2026, 12, 3, 10, tzinfo=UTC)
    generated = published + timedelta(minutes=119)
    deadline = published + timedelta(hours=2)
    assert catalyst_deadline(published.isoformat(), 120, generated) == deadline
    store = MacroFlowStore(db)
    flow = store.record_pass1_asset(
        news_id="fixture", asset="XAUUSD", published_at_utc=published,
        ingested_at_utc=generated, headline="Verified fixture", source_title="Fixture",
        direction="BUY", impact_score=.9, direction_confidence=.9, status="REVIEWED",
        passed=True, reason="PASS1_APPROVED", model_fingerprint="fixture", latency_ms=0,
    )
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
