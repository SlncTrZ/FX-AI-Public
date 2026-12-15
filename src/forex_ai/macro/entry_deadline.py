"""Keep new Macro entry authority within the published-news lifetime."""
from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path

from forex_ai.macro.two_pass import EVENT_MACRO_PASS1_APPROVED, evaluate_pass1_gate


def catalyst_deadline(published_at: str, max_age_minutes: int, now: datetime) -> datetime:
    published = datetime.fromisoformat(published_at)
    if published.tzinfo is None or now.tzinfo is None or published > now:
        raise ValueError("MACRO_SOURCE_TIME_INVALID")
    deadline = published.astimezone(UTC) + timedelta(minutes=max_age_minutes)
    if deadline <= now:
        raise ValueError("MACRO_SIGNAL_EXPIRED")
    return deadline


def assert_catalyst_current(db_path: Path, *, candidate_id: str, opportunity_key: str,
                            side: str, asset: str, max_age_minutes: int, now: datetime) -> None:
    """Re-read the exact candidate's approved catalyst without mutating the journal."""
    try:
        with closing(sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True, timeout=2)) as con:
            con.execute("BEGIN")  # read flow and approval from one snapshot
            rows = con.execute("""SELECT macro_flow_id,published_at_utc,pass1_direction,asset,pass1_passed,
                pass1_status,pass1_impact_score,pass1_direction_confidence,news_id,pass1_model_fp
                FROM macro_flows_v2 WHERE candidate_id=? LIMIT 2""", (candidate_id,)).fetchall()
            if len(rows) != 1:
                raise ValueError("MACRO_SOURCE_UNAVAILABLE")
            approvals = con.execute("""SELECT payload_json FROM audit_events
                WHERE event_type=? AND entity_id=? AND source='fx_news' AND symbol=? LIMIT 2""",
                (EVENT_MACRO_PASS1_APPROVED, rows[0][0], asset)).fetchall()
    except sqlite3.Error as exc:
        raise ValueError("MACRO_SOURCE_UNAVAILABLE") from exc
    flow, published, direction, source_asset, approved, status, impact, confidence, news, model = rows[0]
    passed, _ = evaluate_pass1_gate(direction=direction, impact_score=impact, direction_confidence=confidence)
    if status != "REVIEWED" or not passed:
        raise ValueError("MACRO_SOURCE_CHANGED")
    if opportunity_key != f"macro-v2:{flow}" or direction != side or asset != source_asset or approved != 1:
        raise ValueError("MACRO_SOURCE_CHANGED")
    # Pre-cutover approvals may contain a synthesized number. Never infer
    # its origin from the value, even when the legacy threshold still passes.
    if len(approvals) != 1 or not model or model == "UNCONFIGURED":
        raise ValueError("MACRO_PROVENANCE_UNAVAILABLE")
    try:
        receipt = json.loads(approvals[0][0])
    except (ValueError, TypeError, RecursionError) as exc:
        raise ValueError("MACRO_PROVENANCE_UNAVAILABLE") from exc
    expected = {
        "macro_flow_id": flow, "news_id": news, "asset": asset, "direction": direction,
        "published_at_utc": published, "model_fingerprint": model, "status": "REVIEWED",
        "direction_confidence": confidence, "impact_score": impact,
    }
    if (not isinstance(receipt, dict) or receipt.get("passed") is not True
            or receipt.get("confidence_origin") not in ("provider-confidence-v1", "provider-distribution-v1")
            or any(type(receipt.get(k)) is not type(v) or receipt[k] != v for k, v in expected.items())):
        raise ValueError("MACRO_PROVENANCE_UNAVAILABLE")
    catalyst_deadline(published, max_age_minutes, now)
