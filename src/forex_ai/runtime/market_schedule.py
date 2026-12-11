from __future__ import annotations

from datetime import datetime, time
from zoneinfo import ZoneInfo

NEW_YORK = ZoneInfo("America/New_York")
FRIDAY = 4
SATURDAY = 5
SUNDAY = 6
WEEK_OPEN = time(17, 5)
ENTRY_CUTOFF = time(16, 0)
FORCE_CLOSE = time(16, 30)
MARKET_CLOSE = time(17, 0)


def _new_york(now_utc: datetime) -> datetime:
    if now_utc.tzinfo is None:
        raise ValueError("now_utc must be timezone-aware")
    return now_utc.astimezone(NEW_YORK)


def new_entries_allowed(now_utc: datetime, symbol: str = "XAUUSD") -> bool:
    # Crypto can trade over the FX weekend: this only removes the FX calendar
    # veto; broker trade_allowed/tick freshness and every risk guard remain.
    if symbol.upper().startswith("BTC"):
        _new_york(now_utc)  # reject naive timestamps
        return True
    local = _new_york(now_utc)
    weekday = local.weekday()
    clock = local.time().replace(tzinfo=None)
    if weekday == SATURDAY:
        return False
    if weekday == SUNDAY:
        return clock >= WEEK_OPEN
    if weekday == FRIDAY and clock >= ENTRY_CUTOFF:
        return False
    return True


def weekend_force_close_due(now_utc: datetime) -> bool:
    local = _new_york(now_utc)
    return local.weekday() == FRIDAY and local.time().replace(tzinfo=None) >= FORCE_CLOSE


def is_weekend_market_closed(now_utc: datetime, symbol: str) -> bool:
    if symbol.upper().startswith(("BTC", "ETH", "LTC", "XRP")):
        _new_york(now_utc)
        return False
    local = _new_york(now_utc)
    weekday = local.weekday()
    clock = local.time().replace(tzinfo=None)
    if weekday == SATURDAY:
        return True
    if weekday == SUNDAY:
        return clock < WEEK_OPEN
    if weekday == FRIDAY and clock >= MARKET_CLOSE:
        return True
    return False
