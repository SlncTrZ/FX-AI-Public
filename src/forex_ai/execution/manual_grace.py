"""Pure manual-position grace decision against fresh broker readback.
Wing: code | Topic: manual-watchdog | Updated: 2026-11-21 14:58
"""
from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
from decimal import Decimal, InvalidOperation
from math import isfinite
from typing import Any

from forex_ai.execution.manual_trade_watchdog import GRACE_SECONDS


def decide_manual_close(
    *,
    detected: Mapping[str, Any],
    fresh: Mapping[str, Any],
    first_seen_utc: datetime,
    now_utc: datetime,
    owned_tickets: set[int],
    owned_comments: set[str],
) -> str:
    """Allow close only after grace and a matching, still-unprotected position."""
    if first_seen_utc.tzinfo is None or now_utc.tzinfo is None:
        return "UNVERIFIED"
    try:
        ticket = int(detected["ticket"])
        if ticket <= 0 or int(fresh["ticket"]) != ticket:
            return "UNVERIFIED"
        old_volume = Decimal(str(detected["volume"]))
        new_volume = Decimal(str(fresh["volume"]))
        if (str(fresh["symbol"]) != str(detected["symbol"])
                or fresh.get("identifier") != detected.get("identifier")
                or fresh.get("price_open") != detected.get("price_open")
                or int(fresh["type"]) != int(detected["type"])
                or not old_volume.is_finite() or old_volume <= 0
                or new_volume != old_volume):
            return "UNVERIFIED"
        if int(detected["magic"]) != 0 or int(fresh["magic"]) != 0:
            return "UNVERIFIED"
        comment = str(fresh.get("comment") or "")
        if comment != str(detected.get("comment") or ""):
            return "UNVERIFIED"
        if ticket in owned_tickets or (comment and comment in owned_comments):
            return "UNVERIFIED"
        sl, tp = float(fresh["sl"]), float(fresh["tp"])
        if not isfinite(sl) or not isfinite(tp) or sl < 0 or tp < 0:
            return "UNVERIFIED"
    except (KeyError, TypeError, ValueError, OverflowError, InvalidOperation):
        return "UNVERIFIED"
    if sl > 0 and tp > 0:
        return "PROTECTED"
    if (now_utc - first_seen_utc).total_seconds() < GRACE_SECONDS:
        return "GRACE"
    return "CLOSE_ELIGIBLE"
