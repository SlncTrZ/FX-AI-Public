import json
from datetime import UTC, datetime, timedelta

from forex_ai.journal.db import initialize, session
from forex_ai.macro.news_ingest import ingest_news
from forex_ai.macro.pass1 import parse_d3_results, run_cycle

NOW = datetime(2026, 12, 16, 10, 0, tzinfo=UTC)


def _provider(answer: dict, *, model: str, fallback: bool):
    class Provider:
        fingerprint = model

        def decide_questions_with_meta(self, *, state, questions):
            return (
                {"answers": {"xau_relevance": {"impact_score": .95}, "xau_bias": answer}},
                {"model_fingerprint": model, "fallback_used": fallback, "fallback_reason": "PRIMARY_DOWN"},
            )

    return Provider()


def test_pass1_accepts_only_explicit_provider_confidence_or_distribution():
    explicit = parse_d3_results({"answers": {
        "xau_relevance": {"impact_score": .95},
        "xau_bias": {"choice": "BUY", "confidence": .8},
    }})["pass1"]["xau"]
    assert (explicit["passed"], explicit["confidence_origin"]) == (True, "provider-confidence-v1")

    distribution = parse_d3_results({"answers": {
        "xau_relevance": {"impact_score": .95},
        "xau_bias": {"choice": "BUY", "probabilities": {"BUY": .82, "SELL": .18}},
    }})["pass1"]["xau"]
    assert (distribution["passed"], distribution["confidence_origin"]) == (True, "provider-distribution-v1")

    missing = parse_d3_results({"answers": {
        "xau_relevance": {"impact_score": .95},
        "xau_bias": {"choice": "BUY"},
    }})["pass1"]["xau"]
    assert (missing["passed"], missing["confidence_origin"], missing["reason"]) == (
        False, None, "PASS1_INVALID_SCORE",
    )


def test_pass1_missing_confidence_fails_closed_on_primary_and_fallback(tmp_path):
    db = tmp_path / "macro.db"
    initialize(db)
    for index, (model, fallback) in enumerate((("primary", False), ("fallback", True))):
        published = NOW + timedelta(hours=index)
        ingest_news(db, {
            "source_id": "fx_news", "external_id": f"missing-{index}",
            "published_at_utc": published.isoformat(), "title": "Gold news",
            "text": "Gold news without model confidence.",
        }, now=published)
        provider = _provider({"choice": "BUY"}, model=model, fallback=fallback)
        assert run_cycle(db, provider, now=published + timedelta(minutes=3)) == 1
    with session(db) as con:
        flows = con.execute(
            "SELECT pass1_passed, pass1_direction_confidence, pass1_reason, pass1_model_fp "
            "FROM macro_flows_v2 WHERE asset='XAUUSD' ORDER BY published_at_utc"
        ).fetchall()
        receipts = con.execute(
            "SELECT payload_json FROM audit_events WHERE event_type='MACRO_PASS1_DECISION' "
            "AND entity_id LIKE '%:XAUUSD' ORDER BY id"
        ).fetchall()
        relevance = con.execute(
            "SELECT payload_json FROM audit_events WHERE event_type='NEWS_D3_RELEVANCE' ORDER BY id"
        ).fetchall()
    assert [tuple(row) for row in flows] == [
        (0, None, "PASS1_INVALID_SCORE", "primary"),
        (0, None, "PASS1_INVALID_SCORE", "fallback"),
    ]
    receipt_payloads = [json.loads(row["payload_json"]) for row in receipts]
    assert [(item["confidence_origin"], item["passed"]) for item in receipt_payloads] == [
        (None, False), (None, False),
    ]
    relevance_payloads = [
        json.loads(row["payload_json"]) for row in relevance
        if json.loads(row["payload_json"]).get("status") == "REVIEWED"
    ]
    assert [(item["model_fingerprint"], item["fallback_used"]) for item in relevance_payloads] == [
        ("primary", False), ("fallback", True),
    ]
