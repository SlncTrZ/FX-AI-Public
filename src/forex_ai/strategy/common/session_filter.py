"""Session and rollover filtering helpers."""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Mapping

from forex_ai.runtime.market_schedule import new_entries_allowed


def check_session_filter(now_utc: datetime, symbol: str, p: Mapping[str, Any]) -> tuple[bool, dict[str, Any]]:
    """Kiểm tra điều kiện phiên giao dịch thích ứng theo tài sản và chế độ cấu hình."""
    t = now_utc.astimezone(timezone.utc)
    hour = t.hour + t.minute / 60.0
    is_crypto = "BTC" in symbol.upper()
    default_mode = "session" if ("session_start_hour" in p or not is_crypto) else "market_open"
    mode = str(p.get("session_mode", default_mode)).lower()

    if mode not in ("session", "market_open"):
        return False, {"hour": hour, "session_mode": mode, "reason": "INVALID_SESSION_MODE"}
    if not is_crypto and not new_entries_allowed(t, symbol):
        return False, {"hour": hour, "session_mode": mode, "reason": "WEEKEND_ENTRY_CUTOFF"}

    if mode == "session":
        s_start = float(p.get("session_start_hour", 6.0))
        s_end = float(p.get("session_end_hour", 16.5))
        if t.hour in {21, 22} or hour < s_start or hour > s_end:
            reason = "ROLLOVER_HOUR_BLACKOUT" if t.hour in {21, 22} else "SESSION_OR_ROLLOVER_BLACKOUT"
            return False, {"hour": hour, "start": s_start, "end": s_end, "session_mode": mode, "reason": reason}
        return True, {"hour": hour, "session_mode": mode}
    if not is_crypto and t.hour in {21, 22}:
        return False, {"hour": hour, "session_mode": mode, "reason": "ROLLOVER_HOUR_BLACKOUT"}
    return True, {"hour": hour, "session_mode": mode}
