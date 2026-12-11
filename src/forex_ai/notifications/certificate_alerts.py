"""Retired certificate expiry alert outbox (no-op under unified package model)."""
from __future__ import annotations

from datetime import datetime
from pathlib import Path


async def deliver_expiry_alerts(
    db_path: Path,
    *,
    send,
    now_utc: datetime | None = None,
    path: Path | None = None,
) -> int:
    """Unified pinned packages do not issue expiring certificates; returns 0."""
    return 0
