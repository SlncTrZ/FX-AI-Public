"""Keep new Macro entry authority within the published-news lifetime."""
from __future__ import annotations

import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path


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
            rows = con.execute("""SELECT macro_flow_id,published_at_utc,pass1_direction,asset,pass1_passed
                FROM macro_flows_v2 WHERE candidate_id=? LIMIT 2""", (candidate_id,)).fetchall()
    except sqlite3.Error as exc:
        raise ValueError("MACRO_SOURCE_UNAVAILABLE") from exc
    if len(rows) != 1:
        raise ValueError("MACRO_SOURCE_UNAVAILABLE")
    flow, published, direction, source_asset, approved = rows[0]
    if opportunity_key != f"macro-v2:{flow}" or direction != side or asset != source_asset or approved != 1:
        raise ValueError("MACRO_SOURCE_CHANGED")
    catalyst_deadline(published, max_age_minutes, now)
