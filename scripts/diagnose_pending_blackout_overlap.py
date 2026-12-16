#!/usr/bin/env python3
"""Offline diagnostic: active pending-order expiry vs known future blackout windows.

Wing: ops | Topic: pending_blackout_overlap | Updated: 2026-12-16 21:45

Read-only over the journal and calendar snapshot. It does not change order,
risk, expiry or calendar behavior. A pending limit order is represented by an
unfilled ``order_intents_v1`` row in ``ACCEPTED`` state with a broker ticket;
its lifetime is bounded by ``candidate_decisions.expires_at_utc`` (the expiry
sent to the broker by ``execute_pending.py``). The diagnostic reports any
critical blackout window for the same canonical symbol that starts before that
expiry and has not ended before ``now``.

Exit codes: 0 = CLEAN, 2 = OVERLAP_DETECTED, 1 = INCOMPLETE/UNAVAILABLE.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sqlite3
import sys
from contextlib import closing
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

_REPO_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_REPO_SRC) not in sys.path:
    sys.path.insert(0, str(_REPO_SRC))

from forex_ai.macro import calendar_snapshot
from forex_ai.macro.economic_calendar import canonical_calendar_symbol

_SCOPE = "OFFLINE_DIAGNOSTIC_ONLY_NO_ORDER_RISK_EXPIRY_BEHAVIOR_CHANGE"
_RESIDUAL_DECISION = (
    "DETECTION_ONLY: runtime order/risk/expiry behavior intentionally unchanged "
    "pending Owner policy confirmation; no external interpretation of broker/High Stakes rules."
)
_MAX_SNAPSHOT_BYTES = 512 * 1024


def _intent_ref(intent_id: str) -> str:
    return hashlib.sha256(intent_id.encode("utf-8")).hexdigest()[:12]


def _utc_aware(value: str) -> datetime:
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError("NAIVE_TIMESTAMP")
    return parsed.astimezone(UTC)


def _snapshot_windows(path: Path) -> dict[str, list[tuple[datetime, datetime]]]:
    raw = path.read_bytes()
    if len(raw) > _MAX_SNAPSHOT_BYTES:
        raise ValueError("SNAPSHOT_TOO_LARGE")
    data = json.loads(raw)
    events = data.get("events") if isinstance(data, dict) else None
    if not isinstance(events, list):
        raise TypeError("SNAPSHOT_EVENTS_INVALID")
    windows: dict[str, set[tuple[datetime, datetime]]] = {}
    for event in events:
        if not isinstance(event, dict):
            continue
        assets = event.get("affected_assets")
        start = event.get("blackout_start_utc")
        end = event.get("blackout_end_utc")
        if not isinstance(assets, list) or not start or not end:
            continue
        start_dt = _utc_aware(str(start))
        end_dt = _utc_aware(str(end))
        if end_dt < start_dt:
            continue
        for asset in assets:
            symbol = canonical_calendar_symbol(str(asset))
            windows.setdefault(symbol, set()).add((start_dt, end_dt))
    return {symbol: sorted(spans) for symbol, spans in windows.items()}


def _pending_rows(
    db_path: Path,
) -> tuple[list[dict[str, Any]], dict[str, Any] | None]:
    """Return unfilled broker-ticket ACCEPTED intents via a read-only connection."""
    if not db_path.is_file():
        return [], {"reason": "JOURNAL_MISSING"}
    uri = db_path.resolve().as_uri() + "?mode=ro"
    try:
        with closing(sqlite3.connect(uri, uri=True, timeout=2)) as con:
            con.row_factory = sqlite3.Row
            tables = {
                row[0]
                for row in con.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                )
            }
            required = {"order_intents_v1", "candidate_decisions"}
            if not required <= tables:
                return [], {"reason": "JOURNAL_SCHEMA_INCOMPLETE"}
            rows = con.execute(
                """SELECT i.intent_id, i.symbol, i.side, i.broker_order_ticket,
                          i.filled_volume, c.expires_at_utc
                   FROM order_intents_v1 i
                   LEFT JOIN candidate_decisions c ON c.candidate_id = i.candidate_id
                   WHERE i.state = 'ACCEPTED' AND i.broker_order_ticket IS NOT NULL
                   ORDER BY i.intent_id"""
            ).fetchall()
    except sqlite3.Error as exc:
        return [], {"reason": "JOURNAL_UNREADABLE", "error": type(exc).__name__}
    pending: list[dict[str, Any]] = []
    for row in rows:
        try:
            filled = Decimal(str(row["filled_volume"]))
        except (InvalidOperation, ValueError):
            continue
        if not filled.is_finite() or filled != 0:
            continue
        pending.append(dict(row))
    return pending, None


def diagnose_pending_blackout_overlap(
    db_path: Path,
    *,
    calendar_path: Path | None = None,
    now_utc: datetime | None = None,
) -> dict[str, Any]:
    """Diagnose overlap without mutating the journal or calendar snapshot."""
    if now_utc is not None:
        if now_utc.tzinfo is None or now_utc.utcoffset() is None:
            raise ValueError("NOW_MUST_BE_TIMEZONE_AWARE")
        now = now_utc.astimezone(UTC)
    else:
        now = datetime.now(UTC)
    cal_path = calendar_path or calendar_snapshot.store_path()
    report: dict[str, Any] = {
        "scope": _SCOPE,
        "as_of_utc": now.isoformat(),
        "status": "INCOMPLETE",
        "policy": {
            "calendar_state": None,
            "pre_minutes": None,
            "post_minutes": None,
            "coverage_end_utc": None,
        },
        "journal": {
            "read_only": True,
            "active_pending_unfilled": 0,
            "expired_pending_unreconciled": 0,
        },
        "overlaps": [],
        "failures": [],
        "residual_decision": _RESIDUAL_DECISION,
    }
    pending, db_error = _pending_rows(Path(db_path))
    if db_error is not None:
        report["failures"].append(db_error)
        return report

    expired: list[dict[str, Any]] = []
    active: list[dict[str, Any]] = []
    for row in pending:
        if not row.get("expires_at_utc"):
            report["failures"].append(
                {
                    "intent_ref": _intent_ref(str(row["intent_id"])),
                    "reason": "CANDIDATE_EXPIRY_MISSING",
                }
            )
            continue
        try:
            expiry = _utc_aware(str(row["expires_at_utc"]))
        except (ValueError, TypeError):
            report["failures"].append(
                {
                    "intent_ref": _intent_ref(str(row["intent_id"])),
                    "reason": "CANDIDATE_EXPIRY_INVALID",
                }
            )
            continue
        item = {**row, "expiry": expiry}
        if expiry <= now:
            expired.append(item)
        else:
            active.append(item)

    report["journal"]["active_pending_unfilled"] = len(active)
    report["journal"]["expired_pending_unreconciled"] = len(expired)

    status = calendar_snapshot.status(now, path=cal_path)
    state = status.get("state")
    report["policy"].update(
        {
            "calendar_state": state,
            "pre_minutes": status.get("pre_minutes"),
            "post_minutes": status.get("post_minutes"),
            "coverage_end_utc": status.get("coverage_end_utc"),
        }
    )
    if not active:
        report["status"] = "INCOMPLETE" if report["failures"] else "CLEAN"
        return report
    if state != "FRESH":
        report["failures"].append({"reason": f"CALENDAR_{state}_UNAVAILABLE"})
        return report
    try:
        windows_by_symbol = _snapshot_windows(Path(cal_path))
    except (OSError, ValueError, TypeError) as exc:
        report["failures"].append(
            {"reason": "CALENDAR_SNAPSHOT_UNREADABLE", "error": type(exc).__name__}
        )
        return report

    for item in active:
        symbol = canonical_calendar_symbol(str(item["symbol"]))
        expiry = item["expiry"]
        ref = _intent_ref(str(item["intent_id"]))
        for start, end in windows_by_symbol.get(symbol, []):
            if start < expiry and end >= now:
                report["overlaps"].append(
                    {
                        "intent_ref": ref,
                        "symbol": symbol,
                        "side": str(item["side"]),
                        "expires_at_utc": expiry.isoformat(),
                        "blackout_start_utc": start.isoformat(),
                        "blackout_end_utc": end.isoformat(),
                        "blackout_active_now": start <= now <= end,
                    }
                )
    report["overlaps"].sort(
        key=lambda entry: (
            entry["symbol"],
            entry["expires_at_utc"],
            entry["blackout_start_utc"],
            entry["intent_ref"],
        )
    )
    if report["failures"]:
        report["status"] = "INCOMPLETE"
    elif report["overlaps"]:
        report["status"] = "OVERLAP_DETECTED"
    else:
        report["status"] = "CLEAN"
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Read-only diagnostic: pending order expiry vs future calendar blackout"
    )
    parser.add_argument("--db", required=True, type=Path, help="journal SQLite path (read-only)")
    parser.add_argument("--calendar", type=Path, default=None, help="market calendar snapshot JSON")
    parser.add_argument("--now", default=None, help="override current UTC time (ISO-8601)")
    args = parser.parse_args(argv)
    try:
        now = _utc_aware(args.now) if args.now else datetime.now(UTC)
        report = diagnose_pending_blackout_overlap(
            args.db, calendar_path=args.calendar, now_utc=now
        )
    except (OSError, ValueError, TypeError) as exc:
        print(json.dumps({"status": "INCOMPLETE", "error": type(exc).__name__}, sort_keys=True))
        return 1
    print(json.dumps(report, sort_keys=True))
    if report["status"] == "CLEAN":
        return 0
    if report["status"] == "OVERLAP_DETECTED":
        return 2
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
