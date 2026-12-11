from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from forex_ai.kernel.health import HealthState

from .db import session


@dataclass(frozen=True)
class RuntimeHeartbeat:
    timestamp_utc: datetime
    health_state: HealthState
    reason: str
    last_mt5_success_utc: datetime | None = None
    last_market_time_msc: int | None = None
    last_journal_success_utc: datetime | None = None
    payload: dict[str, Any] | None = None


def persist_heartbeat(db_path: Path, heartbeat: RuntimeHeartbeat) -> int:
    def iso(value: datetime | None) -> str | None:
        return value.astimezone(UTC).isoformat() if value is not None else None

    with session(db_path) as con:
        cur = con.execute(
            """INSERT INTO runtime_heartbeats(
                timestamp_utc,health_state,reason,last_mt5_success_utc,last_market_time_msc,last_journal_success_utc,payload_json
            ) VALUES(?,?,?,?,?,?,?)""",
            (
                iso(heartbeat.timestamp_utc), heartbeat.health_state.value, heartbeat.reason,
                iso(heartbeat.last_mt5_success_utc), heartbeat.last_market_time_msc,
                iso(heartbeat.last_journal_success_utc),
                json.dumps(heartbeat.payload or {}, ensure_ascii=False, default=str, sort_keys=True),
            ),
        )
        if cur.lastrowid is None:
            raise RuntimeError("HEARTBEAT_NOT_INSERTED")
        return cur.lastrowid


def read_broker_exposure_capture(con, *, account_fingerprint: str, currency: str,
                                 now: datetime, require_priced: bool = False) -> dict[str, Any] | None:
    """Use the newest complete broker readback, including explicitly empty inventories."""
    max_age = timedelta(seconds=30)
    try:
        rows = con.execute(
            "SELECT reason,payload_json FROM runtime_heartbeats WHERE timestamp_utc>=? "
            "ORDER BY julianday(timestamp_utc) DESC,id DESC LIMIT 256",
            ((now - max_age).isoformat(),),
        )
        latest_counts: tuple[int, int] | None = None
        for row in rows:
            reason, raw = row
            payload = json.loads(raw)
            inventory = payload.get("broker_exposure_inventory")
            if inventory is None:
                if reason not in {"CONNECTING", "SYNCING", "SYNC_COMPLETE"} and not reason.startswith((
                    "SYNC_BLOCKED:", "GAPPED_BARS:", "STALE_TICK:", "TICK_UNAVAILABLE:",
                    "BARS_UNAVAILABLE:", "SYMBOL_INFO_UNAVAILABLE:", "CLOCK_DRIFT_FUTURE_TICK:",
                    "SYMBOL_NOT_TRADEABLE:", "MARKET_ORDERS_NOT_ALLOWED:",
                )):
                    return None
                continue
            captured = datetime.fromisoformat(payload["account_captured_at_utc"])
            if (payload.get("account_identity_fingerprint") != account_fingerprint
                    or payload.get("account_currency") != currency
                    or captured.tzinfo is None or not timedelta(0) <= now - captured <= max_age
                    or any(type(inventory.get(key)) is not int or inventory[key] < 0
                           for key in ("positions", "pending_orders"))):
                return None
            if require_priced:
                attempted = inventory.get("pricing_attempted")
                if attempted is None:
                    # A worker that does not produce portfolio pricing (scanner/
                    # executor heartbeat) carries counts only; it is not newer
                    # evidence that inventory became unpriced, so keep looking.
                    if latest_counts is None:
                        latest_counts = (inventory["positions"], inventory["pending_orders"])
                    continue
                if attempted is not True:
                    # Explicitly attempted-and-unpriced: never fall back to older
                    # priced headroom.
                    return None
                if latest_counts is not None and latest_counts != (
                        inventory["positions"], inventory["pending_orders"]):
                    # A newer unpriced readback already saw a different exposure
                    # count, so this older priced set cannot be assumed current.
                    return None
            return {**inventory, "captured_at": captured}
    except (sqlite3.Error, ValueError, TypeError, AttributeError, KeyError):
        return None
    return None
