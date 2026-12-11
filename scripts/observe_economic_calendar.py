#!/usr/bin/env python3
"""Refresh the account-independent economic calendar from its structured feed.
Wing: macro | Topic: observe_economic_calendar | Updated: 2026-12-10 10:54
"""
from __future__ import annotations

import json
import sys
from datetime import UTC, datetime
from pathlib import Path


def main() -> int:
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
    from forex_ai.macro import calendar_snapshot
    from forex_ai.macro.economic_calendar import CalendarUnavailable

    try:
        rows = calendar_snapshot.fetch()
        data = calendar_snapshot.refresh(calendar_snapshot.store_path(), datetime.now(UTC), rows)
    except (CalendarUnavailable, OSError) as exc:
        print(json.dumps({"status": "ECONOMIC_CALENDAR_REFRESH_FAILED", "reason": (
            str(exc) if isinstance(exc, CalendarUnavailable) else "CALENDAR_STORE_UNAVAILABLE"
        )}))
        return 1
    print(json.dumps({"status": "ECONOMIC_CALENDAR_REFRESHED", "updated_at_utc": data["updated_at_utc"],
                      "total_events": len(data["events"]), "coverage_end_utc": data["coverage_end_utc"]}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
