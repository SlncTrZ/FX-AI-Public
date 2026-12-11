"""Broker readback timestamps for synthetic guarded-entry integration tests.

Risk/entry dispatch stamps use elapsed monotonic time, so readback fixtures
must be ordered *after the persisted dispatch receipt*, regardless of CI
runner latency. This helper does not relax any production freshness fence.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

from forex_ai.journal.db import session


@dataclass(frozen=True)
class BrokerReadbackTimes:
    fill: datetime
    restart: datetime
    exit: datetime
    exit_replay: datetime


def readback_times(db: Path, intent_id: str) -> BrokerReadbackTimes:
    with session(db) as con:
        row = con.execute(
            "SELECT timestamp_utc FROM execution_fill_risk_dispatch_v1 "
            "WHERE intent_id=?",
            (intent_id,),
        ).fetchone()
    if row is None:
        raise AssertionError("Synthetic broker readback requires a dispatch receipt")
    dispatch_at = datetime.fromisoformat(row["timestamp_utc"])
    if dispatch_at.tzinfo is None or dispatch_at.utcoffset() is None:
        raise AssertionError("Dispatch receipt timestamp must be timezone-aware")
    return BrokerReadbackTimes(
        fill=dispatch_at + timedelta(seconds=1),
        restart=dispatch_at + timedelta(seconds=2),
        exit=dispatch_at + timedelta(seconds=3),
        exit_replay=dispatch_at + timedelta(seconds=4),
    )
