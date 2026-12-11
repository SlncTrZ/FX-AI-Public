"""Read-only broker-account equity/balance chart observations at fixed UTC 4h boundaries.

Chart sampling is independent of closed deals, strategy candidates, and execution.
The observer supplies a fresh broker account readback; this module never calls MT5.
"""
from __future__ import annotations

import math
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Mapping

from forex_ai.journal.db import session
from forex_ai.risk.account_guard import account_fingerprint, account_matches

UTC = timezone.utc
INTERVAL_SECONDS = 4 * 60 * 60
CAPTURE_WINDOW_SECONDS = 5 * 60
HISTORY_DAYS = 30


def _as_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        raise ValueError("EQUITY_SAMPLE_TIMEZONE_REQUIRED")
    return value.astimezone(UTC)


def _bucket_start(value: datetime) -> datetime:
    observed = _as_utc(value)
    return datetime.fromtimestamp(
        int(observed.timestamp()) // INTERVAL_SECONDS * INTERVAL_SECONDS, UTC
    )


def _iso(value: datetime) -> str:
    return _as_utc(value).isoformat(timespec="seconds").replace("+00:00", "Z")


def _finite_amount(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        result = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return result if math.isfinite(result) else None


def record_equity_4h_sample(
    db_path: Path,
    account: Mapping[str, Any],
    *,
    observed_at_utc: datetime,
    source: str = "observer",
) -> bool:
    """Insert at most one actual broker observation per bound account per 4h slot.

    Only observations within the first 5 minutes of a UTC boundary qualify.
    Missing slots are never backfilled from a later account readback. A retry
    cannot overwrite the first accepted sample. Never sends or modifies trades.
    """
    if source not in ("observer", "live_account"):
        raise ValueError("EQUITY_SAMPLE_UNTRUSTED_SOURCE")
    observed = _as_utc(observed_at_utc)
    bucket = _bucket_start(observed)
    if not 0 <= (observed - bucket).total_seconds() < CAPTURE_WINDOW_SECONDS:
        return False
    if not account_matches(account):
        return False
    balance = _finite_amount(account.get("balance"))
    equity = _finite_amount(account.get("equity"))
    if balance is None or equity is None:
        return False
    currency = account.get("currency")
    if not isinstance(currency, str) or not currency.strip():
        return False
    identity = account_fingerprint(account)
    with session(db_path) as con:
        cur = con.execute(
            """INSERT INTO equity_4h_samples_v1(
                   account_fingerprint, bucket_start_utc, captured_at_utc,
                   currency, balance, equity, source
               ) VALUES(?,?,?,?,?,?,?)
               ON CONFLICT(account_fingerprint, bucket_start_utc) DO NOTHING""",
            (identity, _iso(bucket), _iso(observed), currency, balance, equity, source),
        )
        return cur.rowcount == 1


def read_equity_4h_series(
    con: sqlite3.Connection,
    account_fingerprint_value: str,
    *,
    now_utc: datetime,
    retention_days: int = HISTORY_DAYS,
) -> dict[str, Any]:
    """Return ordered real samples and UTC gaps for exactly one account identity."""
    now = _as_utc(now_utc)
    if not 1 <= retention_days <= 366:
        raise ValueError("EQUITY_SAMPLE_INVALID_RETENTION")
    end = _bucket_start(now)
    start = _bucket_start(now - timedelta(days=retention_days))
    rows = con.execute(
        """SELECT bucket_start_utc,captured_at_utc,balance,equity,currency,source
           FROM equity_4h_samples_v1
           WHERE account_fingerprint=? AND bucket_start_utc>=? AND bucket_start_utc<=?
           ORDER BY bucket_start_utc ASC""",
        (account_fingerprint_value, _iso(start), _iso(end)),
    ).fetchall()
    points = [
        {
            "bucket_start_utc": str(row["bucket_start_utc"]),
            "captured_at_utc": str(row["captured_at_utc"]),
            "balance": float(row["balance"]),
            "equity": float(row["equity"]),
            "currency": str(row["currency"]),
            "status": "OBSERVED",
            "capture_source": str(row["source"]),
        }
        for row in rows
    ]
    missing: list[str] = []
    if points:
        observed_buckets = {p["bucket_start_utc"] for p in points}
        start_present = datetime.fromisoformat(points[0]["bucket_start_utc"].replace("Z", "+00:00"))
        # The current 4h interval is still PENDING during its 5-minute capture window.
        last_completed = end if (now - end).total_seconds() >= CAPTURE_WINDOW_SECONDS else end - timedelta(seconds=INTERVAL_SECONDS)
        cursor = start_present
        while cursor <= last_completed:
            key = _iso(cursor)
            if key not in observed_buckets:
                missing.append(key)
            cursor += timedelta(seconds=INTERVAL_SECONDS)
    return {
        "sampling": {
            "interval_seconds": INTERVAL_SECONDS,
            "timezone": "UTC",
            "source_kind": "broker_account",
            "retention_days": retention_days,
            "state": "OBSERVED" if points else "NO_SAMPLES",
        },
        "sampled_points": points,
        "missing_buckets": missing,
    }
