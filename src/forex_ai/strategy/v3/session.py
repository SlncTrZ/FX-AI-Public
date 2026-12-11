"""Centralized timezone-aware trading session evaluator for Strategy V3.

Implements IANA timezones, DST transitions, multiple daily windows,
overnight window spanning, and weekend market boundaries.
"""
from __future__ import annotations

from datetime import datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo
from typing import Any, Mapping, Sequence

from forex_ai.runtime.market_schedule import new_entries_allowed

WEEKDAY_NAMES = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")


def _parse_time(t_str: str) -> time:
    """Parse 'HH:MM' string to datetime.time."""
    parts = t_str.strip().split(":")
    if len(parts) != 2:
        raise ValueError(f"invalid time format '{t_str}'; expected 'HH:MM'")
    hour, minute = int(parts[0]), int(parts[1])
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        raise ValueError(f"invalid hour or minute in '{t_str}'")
    return time(hour, minute)


def validate_session_spec(session: Mapping[str, Any]) -> dict[str, Any]:
    """Strictly validate session specification schema. Raises ValueError on malformed specification."""
    if not isinstance(session, Mapping):
        raise ValueError("session must be a mapping")
    allowed_keys = {"timezone", "days", "windows"}
    unknown = set(session.keys()) - allowed_keys
    if unknown:
        raise ValueError(f"session has unsupported keys: {sorted(unknown)}")

    if "timezone" in session:
        tz_name = session["timezone"]
        if not isinstance(tz_name, str):
            raise ValueError("session timezone must be a string")
        try:
            ZoneInfo(tz_name.strip())
        except Exception as exc:
            raise ValueError(f"invalid IANA timezone '{tz_name}'") from exc

    if "days" in session:
        days = session["days"]
        if not isinstance(days, (list, tuple)):
            raise ValueError("session days must be a list")
        for d in days:
            if not isinstance(d, str) or str(d).lower().strip() not in WEEKDAY_NAMES:
                raise ValueError(f"invalid session day: {d}; must be one of {WEEKDAY_NAMES}")

    if "windows" in session:
        windows = session["windows"]
        if not isinstance(windows, (list, tuple)):
            raise ValueError("session windows must be a list")
        for w in windows:
            if not isinstance(w, Mapping):
                raise ValueError("session window must be a mapping")
            if "start" not in w or "end" not in w:
                raise ValueError("session window must have 'start' and 'end'")
            st = str(w["start"]).strip()
            et = str(w["end"]).strip()
            start_t = _parse_time(st)
            end_t = _parse_time(et)
            if start_t == end_t:
                raise ValueError(f"session window start and end cannot be identical: {st}")

    return dict(session)



def is_session_open(
    now_utc: datetime,
    session_spec: Mapping[str, Any] | None,
    symbol: str,
) -> tuple[bool, dict[str, Any]]:
    """Determine whether new trade entries are permitted at now_utc for symbol.

    Precedence:
      1. If session_spec is provided: evaluated in specified IANA timezone and windows.
      2. If session_spec is None: falls back to broker market calendar (new_entries_allowed).

    Invariants:
      - Checks NEW ENTRIES only. Position protections (CLOSE, SL/TP, CANCEL) ignore this check.
      - BTC/Crypto runs 24/7 on weekends if broker allows.
    """
    if now_utc.tzinfo is None:
        raise ValueError("timezone-aware now_utc required")
    utc_dt = now_utc.astimezone(timezone.utc)
    is_crypto = "BTC" in symbol.upper()

    # If no custom session is defined, fall back to general market schedule
    if not session_spec:
        if not is_crypto and not new_entries_allowed(utc_dt, symbol):
            return False, {"reason": "WEEKEND_MARKET_CLOSED", "symbol": symbol}
        return True, {"session_mode": "market_open"}

    # Evaluate explicit session specification
    tz_name = str(session_spec.get("timezone", "UTC")).strip()
    try:
        local_tz = ZoneInfo(tz_name)
    except Exception as exc:
        raise ValueError(f"invalid IANA timezone '{tz_name}'") from exc

    local_dt = utc_dt.astimezone(local_tz)
    local_time = local_dt.time()
    weekday_idx = local_dt.weekday()
    weekday_name = WEEKDAY_NAMES[weekday_idx]

    allowed_days = session_spec.get("days")
    windows = session_spec.get("windows", [])
    has_overnight_window = any(
        _parse_time(str(w["start"])) > _parse_time(str(w["end"]))
        for w in windows
    ) if windows else False

    if allowed_days is not None:
        norm_days = {str(d).lower().strip() for d in allowed_days}
        if weekday_name not in norm_days:
            # Only consider previous day if an overnight window exists that could spill into today
            if not has_overnight_window:
                return False, {
                    "reason": "OUTSIDE_SESSION_DAY",
                    "day": weekday_name,
                    "timezone": tz_name,
                }
            prev_weekday_idx = (weekday_idx - 1) % 7
            prev_weekday_name = WEEKDAY_NAMES[prev_weekday_idx]
            if prev_weekday_name not in norm_days:
                return False, {
                    "reason": "OUTSIDE_SESSION_DAY",
                    "day": weekday_name,
                    "timezone": tz_name,
                }
    if not windows:
        # If days match but no windows, open all day
        return True, {"timezone": tz_name, "day": weekday_name}

    in_window = False
    active_window = None

    for win in windows:
        start_t = _parse_time(str(win["start"]))
        end_t = _parse_time(str(win["end"]))

        if start_t <= end_t:
            # Regular intra-day window [start, end)
            if start_t <= local_time < end_t:
                # Must be on an allowed day
                if allowed_days is None or weekday_name in {str(d).lower().strip() for d in allowed_days}:
                    in_window = True
                    active_window = win
                    break
        else:
            # Overnight window spanning midnight (e.g. 22:00 -> 02:00)
            # Case A: local_time >= start_t (we are in the start-day evening portion)
            if local_time >= start_t:
                if allowed_days is None or weekday_name in {str(d).lower().strip() for d in allowed_days}:
                    in_window = True
                    active_window = win
                    break
            # Case B: local_time < end_t (we are in the following-day morning portion)
            elif local_time < end_t:
                prev_weekday_idx = (weekday_idx - 1) % 7
                prev_weekday_name = WEEKDAY_NAMES[prev_weekday_idx]
                if allowed_days is None or prev_weekday_name in {str(d).lower().strip() for d in allowed_days}:
                    in_window = True
                    active_window = win
                    break

    if not in_window:
        return False, {
            "reason": "OUTSIDE_SESSION_WINDOW",
            "local_time": local_time.strftime("%H:%M"),
            "timezone": tz_name,
            "day": weekday_name,
        }

    # Final broker weekend barrier check for non-crypto
    if not is_crypto and not new_entries_allowed(utc_dt, symbol):
        return False, {"reason": "WEEKEND_MARKET_CLOSED", "symbol": symbol}

    return True, {
        "timezone": tz_name,
        "local_time": local_time.strftime("%H:%M"),
        "day": weekday_name,
        "window": active_window,
    }
