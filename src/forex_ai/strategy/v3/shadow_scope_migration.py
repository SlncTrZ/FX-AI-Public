"""Operator-only offline migration for obsolete OPEN SHADOW virtual rows.

Wing: strategy | Topic: shadow_scope_migration | Updated: 2026-12-16 22:05

Normal scans and dashboard reads are inventory-only and never close or reassign
virtual positions. This module is an explicit operator tool (preview/apply)
for reviewed obsolete rows: it requires exact account + instance + old
config fingerprint + reviewed row IDs, confirms the current strategy config no
longer contains the scope, revalidates the plan at apply time, and atomically
terminates only those still-OPEN rows with a deterministic explicit terminal
status and audit count/reason. Apply holds the existing strategy control lock
from config reload through DB commit so a config restore cannot make the
target scope current while waiting on the journal. It never writes PnL, never
reassigns positions, and is not wired to any dashboard endpoint or background
worker.
"""
from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from forex_ai.execution.locking import file_lock
from forex_ai.journal.db import read_session, utc_now_parts, write_session
from forex_ai.strategy.config import (
    VALID_TIMEFRAMES,
    StrategyConfigSnapshot,
    load_strategy_snapshot,
)
from forex_ai.strategy.v3.simulator import scope_id_for

MIGRATION_EVENT = "SHADOW_SCOPE_MIGRATION_APPLIED"
MIGRATION_TERMINAL_STATUS = "CLOSED_PIN_CHANGED"
MIGRATION_REASON = "OPERATOR_SUPERSEDED_SCOPE_MIGRATION"
MIGRATION_SOURCE = "shadow_scope_migration"


def _require_text(name: str, value: Any) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > 256:
        raise ValueError(f"SHADOW_SCOPE_MIGRATION_{name}_INVALID")
    return value


def _reviewed_ids(reviewed_row_ids: Iterable[str]) -> tuple[str, ...]:
    if isinstance(reviewed_row_ids, (str, bytes)):
        raise TypeError("SHADOW_SCOPE_MIGRATION_REVIEWED_ROWS_INVALID")
    if not isinstance(reviewed_row_ids, Iterable):
        raise TypeError("SHADOW_SCOPE_MIGRATION_REVIEWED_ROWS_INVALID")
    ids = tuple(reviewed_row_ids)
    if not ids or any(
        not isinstance(item, str) or not item.strip() or len(item) > 256
        for item in ids
    ):
        raise ValueError("SHADOW_SCOPE_MIGRATION_REVIEWED_ROWS_INVALID")
    if len(set(ids)) != len(ids):
        raise ValueError("SHADOW_SCOPE_MIGRATION_REVIEWED_ROWS_INVALID")
    return tuple(sorted(ids))


def _load_current_snapshot(config_path: Path | str) -> StrategyConfigSnapshot:
    try:
        return load_strategy_snapshot(Path(config_path), allow_last_good=False)
    except FileNotFoundError:
        raise ValueError("SHADOW_SCOPE_MIGRATION_CONFIG_UNAVAILABLE") from None
    except (OSError, ValueError) as exc:
        raise ValueError("SHADOW_SCOPE_MIGRATION_CONFIG_INVALID") from exc


def _known_scope_tuples(snapshot: StrategyConfigSnapshot) -> tuple[tuple[str, str, str], ...]:
    configs = [spec.config for spec in snapshot.strategies.values()]
    configs.extend(record.spec.config for record in snapshot.inactive_instances.values())
    return tuple(sorted(
        (cfg.resolved_instance_id, cfg.fingerprint,
         str(cfg.parameters.get("decision_timeframe", "M15")))
        for cfg in configs
    ))


def _build_plan(
    con,
    *,
    snapshot: StrategyConfigSnapshot,
    account_fingerprint: str,
    instance_id: str,
    config_fingerprint: str,
    reviewed_row_ids: tuple[str, ...],
) -> dict[str, Any]:
    if con.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='shadow_simulated_trades_v1'"
    ).fetchone() is None:
        raise ValueError("SHADOW_SCOPE_MIGRATION_ROWS_UNAVAILABLE")
    known_scopes = _known_scope_tuples(snapshot)
    known_scope_ids = {
        scope_id_for(account_fingerprint, known_instance, known_fingerprint, timeframe)
        for known_instance, known_fingerprint, timeframe in known_scopes
    }
    possible_scope_ids = tuple(sorted({
        scope_id_for(account_fingerprint, instance_id, config_fingerprint, timeframe)
        for timeframe in VALID_TIMEFRAMES
    }))
    if not possible_scope_ids:
        raise ValueError("SHADOW_SCOPE_MIGRATION_SCOPE_INVALID")
    scope_placeholders = ",".join("?" for _ in possible_scope_ids)
    row_placeholders = ",".join("?" for _ in reviewed_row_ids)
    rows = con.execute(
        "SELECT candidate_id, instance_id, strategy_id, symbol, side, entry_price, "
        "sl_price, tp_price, volume, status, opened_at_utc, expires_at_utc, "
        "closed_at_utc, close_price, pnl_gross, pnl_net, config_fingerprint, scope_id "
        "FROM shadow_simulated_trades_v1 "
        f"WHERE scope_id IN ({scope_placeholders}) AND candidate_id IN ({row_placeholders}) "
        "ORDER BY candidate_id, scope_id",
        (*possible_scope_ids, *reviewed_row_ids),
    ).fetchall()
    grouped: dict[str, list[Any]] = {}
    for row in rows:
        grouped.setdefault(row["candidate_id"], []).append(row)
    if any(row_id not in grouped for row_id in reviewed_row_ids):
        raise ValueError("SHADOW_SCOPE_MIGRATION_ROWS_NOT_FOUND")
    items: list[dict[str, Any]] = []
    for row_id in reviewed_row_ids:
        matches = grouped[row_id]
        if len(matches) != 1:
            raise ValueError("SHADOW_SCOPE_MIGRATION_ROWS_AMBIGUOUS")
        row = matches[0]
        if (row["instance_id"] != instance_id
                or row["config_fingerprint"] != config_fingerprint
                or row["scope_id"] not in possible_scope_ids):
            raise ValueError("SHADOW_SCOPE_MIGRATION_SCOPE_MISMATCH")
        if row["scope_id"] in known_scope_ids:
            raise ValueError("SHADOW_SCOPE_MIGRATION_NOT_SUPERSEDED")
        if (
            row["status"] != "OPEN"
            or row["closed_at_utc"] is not None
            or row["close_price"] is not None
            or row["pnl_gross"] is not None
            or row["pnl_net"] is not None
        ):
            raise ValueError("SHADOW_SCOPE_MIGRATION_ROW_NOT_OPEN")
        items.append({
            "candidate_id": row["candidate_id"],
            "scope_id": row["scope_id"],
            "instance_id": row["instance_id"],
            "strategy_id": row["strategy_id"],
            "symbol": row["symbol"],
            "side": row["side"],
            "volume": row["volume"],
            "entry_price": row["entry_price"],
            "sl_price": row["sl_price"],
            "tp_price": row["tp_price"],
            "opened_at_utc": row["opened_at_utc"],
            "expires_at_utc": row["expires_at_utc"],
            "status": "OPEN",
        })
    body = {
        "schema_version": 1,
        "operation": "shadow_scope_migration",
        "account_fingerprint": account_fingerprint,
        "instance_id": instance_id,
        "config_fingerprint": config_fingerprint,
        "current_config_fingerprint": snapshot.fingerprint,
        "current_known_scopes": [list(item) for item in known_scopes],
        "terminal_status": MIGRATION_TERMINAL_STATUS,
        "reason": MIGRATION_REASON,
        "rows": items,
    }
    plan_fingerprint = hashlib.sha256(
        json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    ).hexdigest()
    return {
        "source": "forex_ai_shadow_scope_migration",
        "mode": "PREVIEW",
        "read_only": True,
        "can_apply": True,
        "plan_fingerprint": plan_fingerprint,
        "reason": MIGRATION_REASON,
        "terminal_status": MIGRATION_TERMINAL_STATUS,
        "account_fingerprint": account_fingerprint,
        "instance_id": instance_id,
        "config_fingerprint": config_fingerprint,
        "current_config_fingerprint": snapshot.fingerprint,
        "scope_ids": sorted({item["scope_id"] for item in items}),
        "reviewed_row_ids": list(reviewed_row_ids),
        "count": len(items),
        "rows": items,
        "audit_event": MIGRATION_EVENT,
        "no_pnl": True,
        "no_reassignment": True,
    }


def preview_shadow_scope_migration(
    db_path: Path | str,
    *,
    config_path: Path | str,
    account_fingerprint: str,
    instance_id: str,
    config_fingerprint: str,
    reviewed_row_ids: Iterable[str],
) -> dict[str, Any]:
    """Read-only preview for explicitly reviewed obsolete SHADOW rows."""
    path = Path(db_path)
    if not path.is_file():
        raise ValueError("SHADOW_SCOPE_MIGRATION_DB_UNAVAILABLE")
    account = _require_text("ACCOUNT_FINGERPRINT", account_fingerprint)
    instance = _require_text("INSTANCE_ID", instance_id)
    old_fingerprint = _require_text("CONFIG_FINGERPRINT", config_fingerprint)
    row_ids = _reviewed_ids(reviewed_row_ids)
    snapshot = _load_current_snapshot(config_path)
    with read_session(path) as con:
        return _build_plan(
            con, snapshot=snapshot, account_fingerprint=account,
            instance_id=instance, config_fingerprint=old_fingerprint,
            reviewed_row_ids=row_ids,
        )


def apply_shadow_scope_migration(
    db_path: Path | str,
    *,
    config_path: Path | str,
    account_fingerprint: str,
    instance_id: str,
    config_fingerprint: str,
    reviewed_row_ids: Iterable[str],
    preview_fingerprint: str,
    now_utc: datetime | None = None,
) -> dict[str, Any]:
    """Apply a previously previewed migration atomically, rejecting stale plans."""
    path = Path(db_path)
    if not path.is_file():
        raise ValueError("SHADOW_SCOPE_MIGRATION_DB_UNAVAILABLE")
    account = _require_text("ACCOUNT_FINGERPRINT", account_fingerprint)
    instance = _require_text("INSTANCE_ID", instance_id)
    old_fingerprint = _require_text("CONFIG_FINGERPRINT", config_fingerprint)
    row_ids = _reviewed_ids(reviewed_row_ids)
    if (
        not isinstance(preview_fingerprint, str)
        or len(preview_fingerprint) != 64
        or any(ch not in "0123456789abcdef" for ch in preview_fingerprint)
    ):
        raise ValueError("SHADOW_SCOPE_MIGRATION_PLAN_FINGERPRINT_INVALID")
    now = now_utc or datetime.now(UTC)
    if now.tzinfo is None:
        raise ValueError("SHADOW_SCOPE_MIGRATION_CLOCK_INVALID")
    closed_at = now.astimezone(UTC).isoformat(timespec="seconds")
    config = Path(config_path)
    lock_path = config.with_name(config.name + ".control.lock")
    # Lock order: strategy config control lock first, then journal write lock.
    with file_lock(lock_path, exclusive=True, timeout_seconds=None,
                   allow_exclusive_fallback=True):
        snapshot = _load_current_snapshot(config)
        with write_session(path) as con:
            try:
                plan = _build_plan(
                    con, snapshot=snapshot, account_fingerprint=account,
                    instance_id=instance, config_fingerprint=old_fingerprint,
                    reviewed_row_ids=row_ids,
                )
            except ValueError as exc:
                raise ValueError("SHADOW_SCOPE_MIGRATION_PLAN_STALE") from exc
            if plan["plan_fingerprint"] != preview_fingerprint:
                raise ValueError("SHADOW_SCOPE_MIGRATION_PLAN_STALE")
            for item in plan["rows"]:
                changed = con.execute(
                    "UPDATE shadow_simulated_trades_v1 SET status=?, closed_at_utc=?, "
                    "close_price=NULL, pnl_gross=NULL, pnl_net=NULL "
                    "WHERE scope_id=? AND candidate_id=? AND status='OPEN' "
                    "AND closed_at_utc IS NULL AND close_price IS NULL "
                    "AND pnl_gross IS NULL AND pnl_net IS NULL",
                    (MIGRATION_TERMINAL_STATUS, closed_at, item["scope_id"], item["candidate_id"]),
                ).rowcount
                if changed != 1:
                    raise ValueError("SHADOW_SCOPE_MIGRATION_PLAN_STALE")
            timestamp_utc, epoch_ms = utc_now_parts()
            symbols = {item["symbol"] for item in plan["rows"]}
            audit_payload = {
                "operation": "shadow_scope_migration",
                "reason": MIGRATION_REASON,
                "terminal_status": MIGRATION_TERMINAL_STATUS,
                "migrated_count": len(plan["rows"]),
                "reviewed_row_ids": [item["candidate_id"] for item in plan["rows"]],
                "scope_ids": plan["scope_ids"],
                "account_fingerprint": account,
                "instance_id": instance,
                "config_fingerprint": old_fingerprint,
                "current_config_fingerprint": snapshot.fingerprint,
                "plan_fingerprint": plan["plan_fingerprint"],
                "closed_at_utc": closed_at,
                "no_pnl": True,
                "no_reassignment": True,
                "pnl_fields": "NULL",
            }
            con.execute(
                "INSERT INTO audit_events(timestamp_utc,epoch_ms,correlation_id,event_type,"
                "source,symbol,entity_id,market_time_msc,payload_json) "
                "VALUES(?,?,?,?,?,?,?,?,?)",
                (
                    timestamp_utc, epoch_ms, plan["plan_fingerprint"], MIGRATION_EVENT,
                    MIGRATION_SOURCE, next(iter(symbols)) if len(symbols) == 1 else None,
                    plan["plan_fingerprint"], None,
                    json.dumps(audit_payload, sort_keys=True, ensure_ascii=False),
                ),
            )
    return {
        **plan,
        "mode": "APPLIED",
        "read_only": False,
        "can_apply": False,
        "applied_count": len(plan["rows"]),
        "closed_at_utc": closed_at,
        "audit_payload": audit_payload,
    }
