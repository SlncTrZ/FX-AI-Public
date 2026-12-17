"""Steward Owner control, scanner ACK and read-only advisory history.

Wing: learning | Topic: steward_config | Updated: 2026-12-17 21:43

The Owner control is a durable, CAS-fenced JSON revision next to the runtime
strategy configuration. ``SHADOW`` is the fail-safe default. Opt-in ``ACTIVE``
requires the pre-existing deployment ceiling ``FOREX_AI_STEWARD_MODE=RANKING_ACTIVE``,
an authenticated Owner apply record matching the exact revision, a matching
scanner ACK for that exact revision, and sufficient scoped real outcome
evidence; otherwise runtime fails closed to ``SHADOW_ONLY``. Switching to
SHADOW fences old active advisory snapshots immediately, including late
receipts. This module never places orders or changes position/risk policy.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import sqlite3
import stat
import tempfile
import time
from collections.abc import Callable, Mapping
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from forex_ai.dashboard.control import ControlDenied
from forex_ai.execution.locking import file_lock
from forex_ai.strategy.config import runtime_strategy_path

STEWARD_CONFIG_FILENAME = "steward-config.json"
STEWARD_CONFIG_SCHEMA_VERSION = 1
STEWARD_MODE_SHADOW = "SHADOW"
STEWARD_MODE_ACTIVE = "ACTIVE"
SHADOW_ONLY = "SHADOW_ONLY"
RANKING_ACTIVE = "RANKING_ACTIVE"
PUBLIC_TO_INTERNAL = {
    STEWARD_MODE_SHADOW: SHADOW_ONLY,
    STEWARD_MODE_ACTIVE: RANKING_ACTIVE,
    SHADOW_ONLY: SHADOW_ONLY,
    RANKING_ACTIVE: RANKING_ACTIVE,
}
INTERNAL_TO_PUBLIC = {SHADOW_ONLY: STEWARD_MODE_SHADOW, RANKING_ACTIVE: STEWARD_MODE_ACTIVE}
ACK_EVENT = "STEWARD_CONFIG_APPLIED"
OWNER_EVENT = "OWNER_STEWARD_CONFIG"
OWNER_ROLLBACK_EVENT = "OWNER_STEWARD_CONFIG_ROLLBACK"
OWNER_SOURCE = "owner_controls"
ADVISORY_EVENT = "STEWARD_ADVISORY_DECISION"
INTERVENTION_EVENT = "STEWARD_INTERVENTION"
SCANNER_SOURCE = "candidate_scanner"
MIN_ACTIVATION_REAL_OUTCOMES = 5
EVIDENCE_WINDOW = timedelta(days=30)
DEFAULT_REVISION = hashlib.sha256(
    b"steward-config:v1:default:SHADOW_ONLY"
).hexdigest()
_STEWARD_KEYS = frozenset({
    "operation", "mode", "requested_mode", "revision", "preview",
    "preview_fingerprint", "verify_ack", "ack_timeout_seconds",
})
_MAX_PAYLOAD_BYTES = 2048


def steward_config_path(
    path: Path | str | None = None,
    *,
    strategy_path: Path | str | None = None,
) -> Path:
    """Resolve the durable Steward config adjacent to the runtime strategy config."""
    if path is not None:
        return Path(path).expanduser()
    selected = os.getenv("FOREX_AI_STEWARD_CONFIG")
    if selected:
        return Path(selected).expanduser()
    strategy = Path(strategy_path).expanduser() if strategy_path is not None else runtime_strategy_path()
    return strategy.with_name(STEWARD_CONFIG_FILENAME)


def canonical_public_mode(value: Any) -> str:
    """Validate public/internal labels and return the public label."""
    if not isinstance(value, str):
        raise ValueError("INVALID_STEWARD_MODE")  # noqa: TRY004
    raw = value.strip().upper()
    if raw not in PUBLIC_TO_INTERNAL:
        raise ValueError("INVALID_STEWARD_MODE")
    return INTERNAL_TO_PUBLIC[PUBLIC_TO_INTERNAL[raw]]


def internal_mode(public_mode: str) -> str:
    return PUBLIC_TO_INTERNAL[canonical_public_mode(public_mode)]


def public_mode(internal: Any, *, default: str = STEWARD_MODE_SHADOW) -> str:
    value = INTERNAL_TO_PUBLIC.get(str(internal or ""))
    return value if value is not None else default


def _canonical_revision_body(
    *,
    requested_mode: str,
    updated_at_utc: str,
    previous_revision: str | None,
    actor: str,
) -> dict[str, Any]:
    return {
        "schema_version": STEWARD_CONFIG_SCHEMA_VERSION,
        "requested_mode": requested_mode,
        "updated_at_utc": updated_at_utc,
        "previous_revision": previous_revision,
        "actor": actor,
    }


def _revision_for(body: Mapping[str, Any]) -> str:
    encoded = json.dumps(dict(body), sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _preview_fingerprint(
    *,
    before_revision: str,
    requested_mode: str,
    internal: str,
) -> str:
    body = {
        "operation": "steward_config",
        "before_revision": before_revision,
        "requested_mode": requested_mode,
        "internal_mode": internal,
    }
    return hashlib.sha256(
        json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    ).hexdigest()


def _latest_owner_events(db_path: Path | str | None, *, latest_only: bool = False) -> list[tuple[str, dict[str, Any]]]:
    if db_path is None or not Path(db_path).is_file():
        return []
    try:
        with closing(sqlite3.connect(Path(db_path).resolve().as_uri() + "?mode=ro", uri=True, timeout=3)) as con:
            rows = con.execute(
                "SELECT event_type, payload_json FROM audit_events "
                "WHERE event_type IN (?,?) AND source=? AND entity_id='steward' ORDER BY id"
                + (" DESC LIMIT 1" if latest_only else ""),
                (OWNER_EVENT, OWNER_ROLLBACK_EVENT, OWNER_SOURCE),
            ).fetchall()
    except sqlite3.Error:
        return []
    return [(row[0], _parse_json_object(row[1])) for row in rows]


def _owner_apply_verified(db_path: Path | str | None, cfg: Mapping[str, Any], *, latest_only: bool = False) -> bool:
    """Verify a durable ACTIVE config revision was written by authenticated Owner apply."""
    revision = cfg.get("revision")
    requested = cfg.get("requested_mode")
    internal = cfg.get("mode")
    previous = cfg.get("previous_revision")
    actor = cfg.get("actor")
    updated = cfg.get("updated_at_utc")
    if not all((
        isinstance(revision, str) and revision,
        requested == STEWARD_MODE_ACTIVE,
        internal == RANKING_ACTIVE,
        isinstance(actor, str) and actor,
        isinstance(updated, str) and updated,
    )):
        return False
    approved = False
    for event_type, payload in _latest_owner_events(db_path, latest_only=latest_only):
        if event_type == OWNER_ROLLBACK_EVENT:
            if payload.get("rejected_revision") == revision:
                approved = False
            continue
        if (
            payload.get("revision") == revision
            and payload.get("requested_mode") == requested
            and payload.get("internal_mode") == internal
            and payload.get("previous_revision") == previous
            and payload.get("actor") == actor
            and payload.get("updated_at_utc") == updated
        ):
            approved = True
    return approved


def read_steward_config(
    path: Path | str | None = None,
    *,
    db_path: Path | str | None = None,
    strategy_path: Path | str | None = None,
    latest_only: bool = False,
) -> dict[str, Any]:
    """Read and validate the durable config. Invalid content fails closed to SHADOW."""
    target = steward_config_path(path, strategy_path=strategy_path)
    base = {
        "present": False,
        "valid": True,
        "requested_mode": STEWARD_MODE_SHADOW,
        "mode": SHADOW_ONLY,
        "revision": DEFAULT_REVISION,
        "updated_at_utc": None,
        "previous_revision": None,
        "actor": None,
        "owner_verified": False,
        "reason": None,
    }
    if target.is_symlink() or (target.exists() and not target.is_file()):
        return {**base, "present": True, "valid": False, "reason": "STEWARD_CONFIG_INVALID"}
    if not target.exists():
        # Once a verified Owner CAS has been journaled, loss of its config
        # cannot silently restore environment authority. A missing/unreadable
        # journal is not evidence that this deployment was never provisioned.
        if db_path is not None:
            try:
                with closing(sqlite3.connect(Path(db_path).resolve().as_uri() + "?mode=ro", uri=True, timeout=3)) as con:
                    provisioned = con.execute(
                        "SELECT 1 FROM audit_events WHERE event_type IN (?,?) "
                        "AND source=? AND entity_id='steward' LIMIT 1",
                        (OWNER_EVENT, OWNER_ROLLBACK_EVENT, OWNER_SOURCE),
                    ).fetchone()
            except (sqlite3.Error, OSError):
                return {**base, "present": True, "valid": False, "reason": "STEWARD_OWNER_HISTORY_UNAVAILABLE"}
            if provisioned and not target.exists():
                return {**base, "present": True, "valid": False, "reason": "STEWARD_CONFIG_MISSING_AFTER_OWNER_APPLY"}
        return base
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError):
        return {**base, "present": True, "valid": False, "reason": "STEWARD_CONFIG_INVALID"}
    if not isinstance(raw, dict):
        return {**base, "present": True, "valid": False, "reason": "STEWARD_CONFIG_INVALID"}
    required = {"schema_version", "requested_mode", "revision", "updated_at_utc", "previous_revision", "actor"}
    if set(raw) != required:
        return {**base, "present": True, "valid": False, "reason": "STEWARD_CONFIG_INVALID"}
    if type(raw.get("schema_version")) is not int or raw["schema_version"] != STEWARD_CONFIG_SCHEMA_VERSION:
        return {**base, "present": True, "valid": False, "reason": "STEWARD_CONFIG_INVALID"}
    try:
        requested = canonical_public_mode(raw.get("requested_mode"))
    except ValueError:
        return {**base, "present": True, "valid": False, "reason": "STEWARD_CONFIG_INVALID"}
    updated = raw.get("updated_at_utc")
    previous = raw.get("previous_revision")
    actor = raw.get("actor")
    revision = raw.get("revision")
    if (
        not isinstance(updated, str) or not updated or _instant(updated) is None
        or not (previous is None or (isinstance(previous, str) and 0 < len(previous) <= 128))
        or not isinstance(actor, str) or not actor
        or not isinstance(revision, str) or len(revision) != 64
    ):
        return {**base, "present": True, "valid": False, "reason": "STEWARD_CONFIG_INVALID"}
    body = _canonical_revision_body(
        requested_mode=requested, updated_at_utc=updated,
        previous_revision=previous, actor=actor,
    )
    if _revision_for(body) != revision:
        return {**base, "present": True, "valid": False, "reason": "STEWARD_CONFIG_HASH_MISMATCH"}
    parsed = {
        **base,
        "present": True,
        "valid": True,
        "requested_mode": requested,
        "mode": PUBLIC_TO_INTERNAL[requested],
        "revision": revision,
        "updated_at_utc": updated,
        "previous_revision": previous,
        "actor": actor,
        "owner_verified": False,
    }
    if requested == STEWARD_MODE_ACTIVE:
        if not _owner_apply_verified(db_path, parsed, latest_only=latest_only):
            return {
                **base,
                "present": True,
                "valid": False,
                "revision": revision,
                "updated_at_utc": updated,
                "previous_revision": previous,
                "actor": actor,
                "reason": "STEWARD_ACTIVE_OWNER_APPROVAL_MISSING",
            }
        parsed["owner_verified"] = True
    return parsed


def _atomic_write_config(path: Path, data: bytes) -> None:
    if path.parent.is_symlink() or not path.parent.is_dir():
        raise ControlDenied("STEWARD_CONFIG_ROOT_INVALID", 409)
    if path.is_symlink() or (path.exists() and not path.is_file()):
        raise ControlDenied("STEWARD_CONFIG_PATH_INVALID", 409)
    fd, name = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=path.parent)
    temporary = Path(name)
    try:
        with os.fdopen(fd, "wb") as handle:
            fchmod = getattr(os, "fchmod", None)
            if callable(fchmod):
                fchmod(handle.fileno(), stat.S_IRUSR | stat.S_IWUSR)
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def _parse_json_object(raw: Any) -> dict[str, Any]:
    try:
        data = json.loads(raw or "{}")
        return data if isinstance(data, dict) else {}
    except (TypeError, ValueError):
        return {}


def _ack_from_row(row: Any) -> dict[str, Any] | None:
    if row is None:
        return None
    payload = _parse_json_object(row[1])
    if not payload:
        return None
    return {
        "timestamp_utc": row[0],
        "revision": payload.get("revision"),
        "requested_mode": payload.get("requested_mode"),
        "mode": payload.get("mode"),
        "protocol": payload.get("protocol"),
    }


def _latest_ack(db_path: Path) -> dict[str, Any] | None:
    if not Path(db_path).is_file():
        return None
    try:
        with closing(sqlite3.connect(Path(db_path).resolve().as_uri() + "?mode=ro", uri=True, timeout=3)) as con:
            row = con.execute(
                "SELECT timestamp_utc, payload_json FROM audit_events "
                "WHERE event_type=? AND source=? ORDER BY id DESC LIMIT 1",
                (ACK_EVENT, SCANNER_SOURCE),
            ).fetchone()
    except sqlite3.Error:
        return None
    return _ack_from_row(row)


def ack_matches(ack: Mapping[str, Any] | None, config: Mapping[str, Any]) -> bool:
    if not isinstance(ack, Mapping) or not config.get("present") or not config.get("valid"):
        return False
    return (
        ack.get("revision") == config.get("revision")
        and ack.get("requested_mode") == config.get("requested_mode")
        and ack.get("mode") == config.get("mode")
    )


def _apply_payload_matches(payload: Mapping[str, Any], cfg: Mapping[str, Any]) -> bool:
    return (
        payload.get("revision") == cfg.get("revision")
        and payload.get("requested_mode") == cfg.get("requested_mode")
        and payload.get("internal_mode") == cfg.get("mode")
        and payload.get("previous_revision") == cfg.get("previous_revision")
        and payload.get("actor") == cfg.get("actor")
        and payload.get("updated_at_utc") == cfg.get("updated_at_utc")
    )


def _rollback_restores_current(
    con: sqlite3.Connection,
    latest_row_id: int,
    rollback_payload: Mapping[str, Any],
    cfg: Mapping[str, Any],
) -> bool:
    """Verify a real ACTIVE-apply rollback restored this exact SHADOW config.

    The latest Owner event must be the SCANNER_ACK_MISMATCH rollback whose
    rejected revision is a distinct, newer ACTIVE Owner apply (previous
    revision is this config, same actor, written after the original apply).
    SHADOW is restored only; ACTIVE never authorizes via rollback.
    """
    revision = cfg.get("revision")
    if (
        cfg.get("requested_mode") != STEWARD_MODE_SHADOW
        or cfg.get("mode") != SHADOW_ONLY
        or rollback_payload.get("reason") != "SCANNER_ACK_MISMATCH"
        or rollback_payload.get("restored_revision") != revision
        or rollback_payload.get("actor") != cfg.get("actor")
    ):
        return False
    rejected = rollback_payload.get("rejected_revision")
    if not isinstance(rejected, str) or not rejected or rejected == revision:
        return False
    apply_row = con.execute(
        "SELECT id, payload_json FROM audit_events WHERE event_type=? AND source=? "
        "AND entity_id='steward' AND json_extract(payload_json,'$.revision')=? "
        "ORDER BY id DESC LIMIT 1",
        (OWNER_EVENT, OWNER_SOURCE, revision),
    ).fetchone()
    if apply_row is None or not _apply_payload_matches(
        _parse_json_object(apply_row[1]), cfg,
    ):
        return False
    rejected_row = con.execute(
        "SELECT id, payload_json, event_type FROM audit_events WHERE event_type IN (?,?) AND source=? "
        "AND entity_id='steward' AND id < ? "
        "ORDER BY id DESC LIMIT 1",
        (OWNER_EVENT, OWNER_ROLLBACK_EVENT, OWNER_SOURCE, latest_row_id),
    ).fetchone()
    if rejected_row is None or rejected_row[2] != OWNER_EVENT:
        return False
    rejected_payload = _parse_json_object(rejected_row[1])
    return bool(
        rejected_payload.get('revision') == rejected
        and rejected_payload.get("requested_mode") == STEWARD_MODE_ACTIVE
        and rejected_payload.get("internal_mode") == RANKING_ACTIVE
        and rejected_payload.get("previous_revision") == revision
        and rejected_payload.get("actor") == cfg.get("actor")
        and apply_row[0] < rejected_row[0] < latest_row_id
    )


def _owner_event_matches_current(con: sqlite3.Connection, cfg: Mapping[str, Any]) -> bool:
    """True only when the latest Owner event is the exact apply for cfg.

    A real ACTIVE-apply rollback (SCANNER_ACK_MISMATCH) also authorizes the
    restored SHADOW config it re-applied, never ACTIVE or an unrelated config.
    """
    row = con.execute(
        "SELECT id, event_type, payload_json FROM audit_events "
        "WHERE event_type IN (?,?) AND source=? AND entity_id='steward' ORDER BY id DESC LIMIT 1",
        (OWNER_EVENT, OWNER_ROLLBACK_EVENT, OWNER_SOURCE),
    ).fetchone()
    if row is None:
        return False
    payload = _parse_json_object(row[2])
    if row[1] == OWNER_EVENT:
        return _apply_payload_matches(payload, cfg)
    return _rollback_restores_current(con, int(row[0]), payload, cfg)


def record_steward_config_applied(
    db_path: Path,
    config: Mapping[str, Any],
    *,
    now_utc: datetime | None = None,
) -> bool:
    """Atomically validate the current Owner apply and record this revision ACK."""
    if (
        not config.get("present")
        or not config.get("valid")
        or not config.get("revision")
        or (config.get("requested_mode"), config.get("mode")) not in {
            (STEWARD_MODE_SHADOW, SHADOW_ONLY),
            (STEWARD_MODE_ACTIVE, RANKING_ACTIVE),
        }
    ):
        return False
    payload = {
        "revision": config["revision"],
        "previous_revision": config.get("previous_revision"),
        "requested_mode": config["requested_mode"],
        "mode": config["mode"],
        "protocol": 1,
        "activation_scope": "RANKING_AND_SHADOW_DEMOTION_ONLY",
        "intervenes_positions": False,
        "intervenes_risk": False,
    }
    from forex_ai.journal.db import utc_now_parts, write_session

    # The common case needs no write lock. This read can only suppress a
    # redundant ACK; every insertion still revalidates inside the transaction.
    if ack_matches(_latest_ack(db_path), config):
        return False
    with write_session(Path(db_path)) as con:
        # BEGIN IMMEDIATE serializes validation and INSERT with Owner
        # apply/revoke and rejects stale SHADOW or ACTIVE receipts.
        if not _owner_event_matches_current(con, config):
            return False
        latest = con.execute(
            "SELECT timestamp_utc, payload_json FROM audit_events "
            "WHERE event_type=? AND source=? ORDER BY id DESC LIMIT 1",
            (ACK_EVENT, SCANNER_SOURCE),
        ).fetchone()
        if ack_matches(_ack_from_row(latest), config):
            return False
        timestamp_utc, epoch_ms = utc_now_parts()
        con.execute(
            "INSERT INTO audit_events("
            "timestamp_utc,epoch_ms,correlation_id,event_type,source,symbol,"
            "entity_id,market_time_msc,payload_json"
            ") VALUES(?,?,?,?,?,?,?,?,?)",
            (
                timestamp_utc, epoch_ms, None, ACK_EVENT, SCANNER_SOURCE, None,
                config["revision"], None,
                json.dumps(payload, ensure_ascii=False, default=str),
            ),
        )
    return True


def _env_mode() -> str:
    raw = os.getenv("FOREX_AI_STEWARD_MODE", SHADOW_ONLY)
    try:
        return internal_mode(raw)
    except ValueError:
        return SHADOW_ONLY


def active_ceiling_allowed() -> bool:
    """Explicit pre-existing deployment permission ceiling for durable ACTIVE."""
    return _env_mode() == RANKING_ACTIVE


def _real_outcome_qualifies(item: Mapping[str, Any], *, now: datetime) -> bool:
    if item.get("stream") != "real":
        return False
    scope = item.get("scope")
    if not (
        isinstance(scope, (list, tuple))
        and len(scope) == 3
        and all(isinstance(part, str) and part.strip() for part in scope)
    ):
        return False
    if not isinstance(item.get("candidate_id"), str) or not item["candidate_id"]:
        return False
    if item.get("classification") == "EXECUTION_OR_NEWS_DRAG":
        return False
    realized_r = item.get("realized_r")
    if (
        isinstance(realized_r, bool)
        or not isinstance(realized_r, (int, float))
        or not math.isfinite(float(realized_r))
    ):
        return False
    generated_at = item.get("generated_at")
    known_at = item.get("known_at")
    if not (isinstance(generated_at, datetime) and isinstance(known_at, datetime)):
        return False
    if not (generated_at <= known_at <= now):
        return False
    return known_at >= now - EVIDENCE_WINDOW


def evaluate_activation_evidence(
    db_path: Path,
    *,
    now_utc: datetime | None = None,
) -> dict[str, Any]:
    """Evaluate scoped, matured real broker-reconciled outcomes only.

    Fixture rows, unscoped legacy trade rows and shadow simulations never count.
    Evidence is always re-read from the journal instead of a file/snapshot.
    """
    now = (now_utc or datetime.now(UTC)).astimezone(UTC)
    insufficient = {
        "state": "INSUFFICIENT_EVIDENCE",
        "reason": "INSUFFICIENT_SCOPED_REAL_OUTCOMES",
        "label": "INSUFFICIENT_REAL_OUTCOME_EVIDENCE",
        "owner_activation_policy": "EXPLICIT_OWNER_DECISION_REQUIRED",
        "ranking_activation_from_fixture_allowed": False,
        "real_and_shadow_sources_separated": True,
        "qualifying_real_outcomes": 0,
        "required_real_outcomes": MIN_ACTIVATION_REAL_OUTCOMES,
        "qualifying_scopes": 0,
        "window_days": EVIDENCE_WINDOW.days,
    }
    if not Path(db_path).is_file():
        return insufficient
    try:
        from forex_ai.learning.steward_attribution import read_outcomes

        outcomes = read_outcomes(Path(db_path), now_utc=now)
    except (sqlite3.Error, OSError, ValueError, TypeError):
        return {**insufficient, "reason": "STEWARD_EVIDENCE_UNAVAILABLE"}
    unique: dict[str, Mapping[str, Any]] = {}
    for item in outcomes:
        if not isinstance(item, Mapping) or not _real_outcome_qualifies(item, now=now):
            continue
        candidate_id = item["candidate_id"]
        previous = unique.get(candidate_id)
        if previous is None or item["known_at"] > previous["known_at"]:
            unique[candidate_id] = item
    count = len(unique)
    scopes = {tuple(item["scope"]) for item in unique.values()}
    if count < MIN_ACTIVATION_REAL_OUTCOMES:
        return {
            **insufficient,
            "qualifying_real_outcomes": count,
            "qualifying_scopes": len(scopes),
        }
    return {
        "state": "VALID_SCOPED_REAL_EVIDENCE",
        "reason": "SCOPED_REAL_OUTCOMES_SUFFICIENT",
        "label": "VALID_SCOPED_REAL_OUTCOME_EVIDENCE",
        "owner_activation_policy": "EXPLICIT_OWNER_DECISION_REQUIRED",
        "ranking_activation_from_fixture_allowed": False,
        "real_and_shadow_sources_separated": True,
        "qualifying_real_outcomes": count,
        "required_real_outcomes": MIN_ACTIVATION_REAL_OUTCOMES,
        "qualifying_scopes": len(scopes),
        "window_days": EVIDENCE_WINDOW.days,
    }


def _active_runtime_gate_reason(
    db_path: Path,
    cfg: Mapping[str, Any],
    *,
    now_utc: datetime | None = None,
) -> str | None:
    if not active_ceiling_allowed():
        return "STEWARD_ACTIVE_CEILING_REQUIRED"
    if not _owner_apply_verified(db_path, cfg):
        return "STEWARD_ACTIVE_OWNER_APPROVAL_MISSING"
    if not ack_matches(_latest_ack(Path(db_path)), cfg):
        return "STEWARD_SCANNER_ACK_REQUIRED"
    evidence = evaluate_activation_evidence(Path(db_path), now_utc=now_utc)
    if evidence["state"] != "VALID_SCOPED_REAL_EVIDENCE":
        return "STEWARD_ACTIVE_EVIDENCE_INSUFFICIENT"
    return None


def resolve_runtime_mode(
    db_path: Path,
    config: Mapping[str, Any] | None = None,
    *,
    config_path: Path | str | None = None,
    now_utc: datetime | None = None,
) -> dict[str, Any]:
    """Return configured/effective mode for the Steward timer.

    A durable config is the sole authority. SHADOW is fail-safe. ACTIVE is
    effective only while the pre-existing env ceiling, authenticated Owner
    apply record, current-revision scanner ACK and scoped real outcome evidence
    all remain valid; otherwise runtime falls back to SHADOW_ONLY.
    """
    cfg = config if config is not None else read_steward_config(config_path, db_path=db_path)
    if cfg.get("present"):
        if not cfg.get("valid"):
            return {
                "configured_mode": SHADOW_ONLY,
                "effective_mode": SHADOW_ONLY,
                "reason": cfg.get("reason") or "STEWARD_CONFIG_INVALID",
                "config_revision": None,
                "requested_mode": STEWARD_MODE_SHADOW,
            }
        if cfg.get("requested_mode") == STEWARD_MODE_SHADOW and cfg.get("mode") == SHADOW_ONLY:
            return {
                "configured_mode": SHADOW_ONLY,
                "effective_mode": SHADOW_ONLY,
                "reason": None,
                "config_revision": cfg["revision"],
                "requested_mode": STEWARD_MODE_SHADOW,
            }
        if cfg.get("requested_mode") == STEWARD_MODE_ACTIVE and cfg.get("mode") == RANKING_ACTIVE:
            gate_reason = _active_runtime_gate_reason(db_path, cfg, now_utc=now_utc)
            return {
                "configured_mode": RANKING_ACTIVE,
                "effective_mode": SHADOW_ONLY if gate_reason else RANKING_ACTIVE,
                "reason": gate_reason,
                "config_revision": cfg.get("revision"),
                "requested_mode": STEWARD_MODE_ACTIVE,
            }
        return {
            "configured_mode": SHADOW_ONLY,
            "effective_mode": SHADOW_ONLY,
            "reason": "STEWARD_CONFIG_INVALID",
            "config_revision": cfg.get("revision"),
            "requested_mode": STEWARD_MODE_SHADOW,
        }
    env = _env_mode()
    return {
        "configured_mode": env,
        "effective_mode": env,
        "reason": None,
        "config_revision": None,
        "requested_mode": public_mode(env),
    }


def _latest_advisory(db_path: Path) -> dict[str, Any] | None:
    if not Path(db_path).is_file():
        return None
    try:
        with closing(sqlite3.connect(Path(db_path).resolve().as_uri() + "?mode=ro", uri=True, timeout=3)) as con:
            row = con.execute(
                "SELECT timestamp_utc, payload_json FROM audit_events "
                "WHERE event_type=? AND source='steward_agent' AND symbol='PORTFOLIO' "
                "ORDER BY id DESC LIMIT 1",
                (ADVISORY_EVENT,),
            ).fetchone()
    except sqlite3.Error:
        return None
    if row is None:
        return None
    payload = _parse_json_object(row[1])
    if not payload:
        return None
    payload["_audit_timestamp_utc"] = row[0]
    return payload


def _instant(value: Any) -> datetime | None:
    try:
        dt = datetime.fromisoformat(str(value))
        return (dt if dt.tzinfo else dt.replace(tzinfo=UTC)).astimezone(UTC)
    except (TypeError, ValueError):
        return None


def advisory_is_active(
    db_path: Path,
    snapshot: Mapping[str, Any] | None,
    *,
    now_utc: datetime | None = None,
    config_path: Path | str | None = None,
) -> bool:
    """True only for a current, unexpired active advisory allowed by all gates."""
    if not isinstance(snapshot, Mapping) or snapshot.get("effective_mode") != RANKING_ACTIVE:
        return False
    now = (now_utc or datetime.now(UTC)).astimezone(UTC)
    start = _instant(snapshot.get("generated_at_utc"))
    end = _instant(snapshot.get("expires_at_utc"))
    if not (start and end and start <= now < end):
        return False
    cfg = read_steward_config(config_path, db_path=db_path)
    if cfg.get("present"):
        if (
            not cfg.get("valid")
            or cfg.get("requested_mode") != STEWARD_MODE_ACTIVE
            or cfg.get("mode") != RANKING_ACTIVE
        ):
            return False
        if snapshot.get("steward_config_revision") != cfg.get("revision"):
            return False
        return _active_runtime_gate_reason(db_path, cfg, now_utc=now) is None
    # Legacy no-config consumption still needs the pre-existing explicit env
    # ceiling; permission is never inferred from an old snapshot alone.
    return snapshot.get("steward_config_revision") is None and active_ceiling_allowed()


def steward_generation_current(
    db_path: Path,
    snapshot: Mapping[str, Any],
    *,
    now_utc: datetime,
    config_path: Path | str | None = None,
) -> bool:
    """Revalidate an already admitted snapshot, never grant initial authority.

    Require the latest authenticated Owner event itself (including DB-only
    revocation), exact scanner ACK and an unexpired, unsuperseded snapshot.
    No outcome replay or unbounded Owner history per candidate.
    """
    if not active_ceiling_allowed() or snapshot.get("effective_mode") != RANKING_ACTIVE:
        return False
    start = _instant(snapshot.get("generated_at_utc"))
    end = _instant(snapshot.get("expires_at_utc"))
    if not (start and end and start <= now_utc < end):
        return False
    try:
        cfg = read_steward_config(config_path, db_path=db_path, latest_only=True)
        if not cfg.get("valid"):
            return False
        revision = snapshot.get("steward_config_revision")
        if cfg.get("present"):
            if not (cfg.get("owner_verified") is True and cfg["mode"] == RANKING_ACTIVE
                    and cfg["revision"] == revision):
                return False
        elif revision is not None:
            return False

        # Linearize at the single SQLite read snapshot, bracketed by matching
        # configuration reads. Do not mix an old advisory with a newer ACK.
        with closing(sqlite3.connect(Path(db_path).resolve().as_uri() + "?mode=ro", uri=True, timeout=0.1)) as con:
            con.execute("BEGIN")
            latest = con.execute(
                "SELECT payload_json FROM audit_events WHERE event_type='STEWARD_ADVISORY_DECISION' "
                "AND source='steward_agent' AND symbol='PORTFOLIO' ORDER BY id DESC LIMIT 1"
            ).fetchone()
            if not latest or _parse_json_object(latest[0]) != snapshot:
                return False
            owner = con.execute(
                "SELECT event_type, payload_json FROM audit_events WHERE event_type IN (?,?) "
                "AND source=? AND entity_id='steward' ORDER BY id DESC LIMIT 1",
                (OWNER_EVENT, OWNER_ROLLBACK_EVENT, OWNER_SOURCE),
            ).fetchone()
            if cfg.get("present"):
                if not owner or owner[0] != OWNER_EVENT or _parse_json_object(owner[1]).get("revision") != revision:
                    return False
                ack = con.execute(
                    "SELECT payload_json FROM audit_events WHERE event_type=? AND source=? ORDER BY id DESC LIMIT 1",
                    (ACK_EVENT, SCANNER_SOURCE),
                ).fetchone()
                if not ack or not ack_matches(_parse_json_object(ack[0]), cfg):
                    return False
            elif owner:
                return False
        return active_ceiling_allowed() and cfg == read_steward_config(
            config_path, db_path=db_path, latest_only=True,
        )
    except (OSError, sqlite3.Error, ValueError, TypeError):
        return False


def read_steward_history(
    db_path: Path,
    *,
    page: int = 1,
    page_size: int = 25,
    max_snapshots: int = 500,
) -> dict[str, Any]:
    """Read-only paginated advisory history; never mutates the journal."""
    if type(page) is not int or page < 1:
        raise ValueError("INVALID_STEWARD_HISTORY_PAGE")
    if type(page_size) is not int or not 1 <= page_size <= 100:
        raise ValueError("INVALID_STEWARD_HISTORY_PAGE_SIZE")
    if not Path(db_path).is_file():
        return {
            "read_only": True, "page": page, "page_size": page_size,
            "total": 0, "pages": 0, "items": [], "truncated": False,
        }
    snapshots: list[tuple[str, dict[str, Any]]] = []
    try:
        with closing(sqlite3.connect(Path(db_path).resolve().as_uri() + "?mode=ro", uri=True, timeout=3)) as con:
            rows = con.execute(
                "SELECT timestamp_utc, payload_json FROM audit_events "
                "WHERE event_type=? AND source='steward_agent' AND symbol='PORTFOLIO' "
                "ORDER BY id DESC LIMIT ?",
                (ADVISORY_EVENT, max_snapshots + 1),
            ).fetchall()
    except sqlite3.Error:
        rows = []
    truncated = len(rows) > max_snapshots
    for timestamp, raw in rows[:max_snapshots]:
        payload = _parse_json_object(raw)
        if payload:
            snapshots.append((timestamp, payload))
    entries: list[dict[str, Any]] = []
    for timestamp, snap in snapshots:
        at = snap.get("generated_at_utc") or timestamp
        effective = snap.get("effective_mode") or SHADOW_ONLY
        configured = snap.get("configured_mode") or effective
        snapshot_reason = snap.get("reason")
        for bucket in snap.get("buckets") or []:
            if not isinstance(bucket, dict):
                continue
            total = int(bucket.get("total_samples") or 0)
            real_count = int(bucket.get("real_count") or 0)
            shadow_count = int(bucket.get("shadow_count") or 0)
            delta = bucket.get("priority_delta") or 0
            shadow_first = bool(bucket.get("shadow_first"))
            try:
                delta_num = float(delta)
            except (TypeError, ValueError):
                delta_num = 0.0
            if shadow_first:
                recommendation, reason, change = "SHADOW_FIRST", "NEGATIVE_STRUCTURAL_EXPECTANCY", "SHADOW_DEMOTION"
            elif delta_num > 0:
                recommendation, reason, change = "PRIORITY_UP", "POSITIVE_EXPECTANCY", "PRIORITY_SCORE_UP"
            elif delta_num < 0:
                recommendation, reason, change = "PRIORITY_DOWN", "NEGATIVE_EXPECTANCY", "PRIORITY_SCORE_DOWN"
            else:
                recommendation, reason, change = "NO_CHANGE", "INSUFFICIENT_EVIDENCE_OR_NEUTRAL", "NONE"
            applied = effective == RANKING_ACTIVE
            if not applied:
                change = "NOT_APPLIED_SHADOW_ONLY"
            entries.append({
                "at_utc": at,
                "snapshot_effective_mode": public_mode(effective),
                "snapshot_configured_mode": public_mode(configured),
                "snapshot_reason": snapshot_reason,
                "symbol": bucket.get("symbol"),
                "strategy_id": bucket.get("strategy_id"),
                "regime": bucket.get("regime"),
                "session": bucket.get("session"),
                "evidence_count": total,
                "evidence_origin": {
                    "real": real_count,
                    "shadow": shadow_count,
                    "sufficient_for_ranking": total >= 5,
                },
                "recommendation": recommendation,
                "reason": reason,
                "priority_delta": delta_num,
                "shadow_first": shadow_first,
                "admission_change": change,
                "applied": applied,
            })
    entries.sort(key=lambda item: str(item.get("at_utc") or ""), reverse=True)
    total = len(entries)
    pages = (total + page_size - 1) // page_size if total else 0
    offset = (page - 1) * page_size
    return {
        "read_only": True,
        "page": page,
        "page_size": page_size,
        "total": total,
        "pages": pages,
        "items": entries[offset:offset + page_size],
        "truncated": truncated,
    }


def read_steward_projection(
    db_path: Path,
    *,
    config_path: Path | str | None = None,
    now_utc: datetime | None = None,
    page: int = 1,
    page_size: int = 25,
) -> dict[str, Any]:
    """Project requested/applied/scanner-ACK/effective state and read-only history."""
    now = (now_utc or datetime.now(UTC)).astimezone(UTC)
    cfg = read_steward_config(config_path, db_path=Path(db_path))
    ack = _latest_ack(Path(db_path)) if cfg.get("present") and cfg.get("valid") else None
    matched = ack_matches(ack, cfg)
    runtime = resolve_runtime_mode(Path(db_path), cfg, now_utc=now)
    snapshot = _latest_advisory(Path(db_path))
    snapshot_mode = snapshot.get("effective_mode") if snapshot else None
    snapshot_at = snapshot.get("generated_at_utc") if snapshot else None
    snapshot_expires = snapshot.get("expires_at_utc") if snapshot else None
    snapshot_end = _instant(snapshot_expires) if snapshot_expires else None
    snapshot_expired = snapshot_end is not None and now >= snapshot_end
    snapshot_active = advisory_is_active(Path(db_path), snapshot, now_utc=now, config_path=config_path)

    if cfg.get("present"):
        requested = cfg["requested_mode"] if cfg.get("valid") else STEWARD_MODE_SHADOW
        if not cfg.get("valid"):
            applied = "PENDING"
        elif matched:
            applied = requested
        else:
            applied = "PENDING"
        if not cfg.get("valid"):
            ack_projection = {
                "state": "INVALID_CONFIG", "acknowledged": False, "applied": False,
                "revision": ack.get("revision") if ack else None,
                "mode": public_mode(ack.get("mode")) if ack else None,
                "internal_mode": ack.get("mode") if ack else None,
                "at_utc": ack.get("timestamp_utc") if ack else None,
                "matches_revision": False,
            }
        else:
            ack_projection = {
                "state": "ACKNOWLEDGED" if matched else "PENDING",
                "acknowledged": bool(matched),
                "applied": bool(matched),
                "revision": ack.get("revision") if ack else None,
                "requested_revision": cfg["revision"],
                "mode": public_mode(ack.get("mode")) if ack else None,
                "internal_mode": ack.get("mode") if ack else None,
                "at_utc": ack.get("timestamp_utc") if ack else None,
                "matches_revision": bool(matched),
            }
        config_state = "VALID" if cfg.get("valid") else "INVALID"
    else:
        requested = public_mode(_env_mode())
        applied = requested
        config_state = "DEFAULT"
        ack_projection = {
            "state": "NO_CONFIG",
            "acknowledged": False,
            "applied": False,
            "revision": None,
            "requested_revision": None,
            "mode": None,
            "internal_mode": None,
            "at_utc": None,
            "matches_revision": False,
        }

    effective_internal = runtime["effective_mode"]
    effective_reason = runtime.get("reason")
    if effective_internal == RANKING_ACTIVE:
        if snapshot_active:
            effective_reason = snapshot.get("reason") if snapshot and snapshot_mode == SHADOW_ONLY else None
        else:
            effective_internal = SHADOW_ONLY
            if not snapshot:
                effective_reason = "STEWARD_ADVISORY_UNAVAILABLE"
            elif snapshot_end is None or now >= snapshot_end:
                effective_reason = "STEWARD_ADVISORY_EXPIRED"
            elif snapshot_mode != RANKING_ACTIVE:
                effective_reason = snapshot.get("reason") or "STEWARD_ADVISORY_SHADOW_ONLY"
            elif cfg.get("present") and snapshot.get("steward_config_revision") != cfg.get("revision"):
                effective_reason = "STEWARD_ADVISORY_STALE_REVISION"
            else:
                effective_reason = "STEWARD_ADVISORY_UNAVAILABLE"
    elif not cfg.get("present") and snapshot_active:
        effective_internal = RANKING_ACTIVE
        effective_reason = "STEWARD_LEGACY_ADVISORY_ACTIVE"
    elif cfg.get("present") and cfg.get("valid") and cfg.get("requested_mode") == STEWARD_MODE_SHADOW:
        effective_reason = "STEWARD_CONFIG_SHADOW"
    elif cfg.get("present") and not cfg.get("valid"):
        effective_reason = cfg.get("reason") or "STEWARD_CONFIG_INVALID"
    elif cfg.get("present") and cfg.get("valid") and cfg.get("requested_mode") == STEWARD_MODE_ACTIVE:
        # Keep the explicit runtime gate reason (ceiling/ACK/evidence fallback).
        effective_reason = runtime.get("reason") or "STEWARD_ADVISORY_UNAVAILABLE"
    elif not cfg.get("present") and requested == STEWARD_MODE_SHADOW:
        effective_reason = "STEWARD_FAIL_SAFE_SHADOW"

    advisory_state = "NONE"
    if snapshot:
        if snapshot_expired:
            advisory_state = "EXPIRED"
        elif snapshot_mode == RANKING_ACTIVE and not snapshot_active:
            advisory_state = "FENCED"
        else:
            advisory_state = snapshot_mode or "UNKNOWN"

    history = read_steward_history(Path(db_path), page=page, page_size=page_size)
    bucket_rows = snapshot.get("buckets") if isinstance(snapshot, dict) else None
    buckets = [b for b in (bucket_rows or []) if isinstance(b, dict)]
    source_breakdown = {
        "real_outcomes": sum(int(b.get("real_count") or 0) for b in buckets),
        "shadow_outcomes": sum(int(b.get("shadow_count") or 0) for b in buckets),
        "advisory_buckets": len(buckets),
        "sources_separated": True,
    }
    evidence_eval = evaluate_activation_evidence(Path(db_path), now_utc=now)
    evidence = {
        **evidence_eval,
        "source_breakdown": source_breakdown,
        "required_real_comparison": [
            "same_eligible_candidates",
            "same_slot_exposure_state",
            "no_op_vs_admission_change",
            "matured_net_outcome_by_source",
        ],
    }
    return {
        "source": "forex_ai_steward_control",
        "observed_at": now.isoformat(),
        "config_state": config_state,
        "default_mode": STEWARD_MODE_SHADOW,
        "default_fail_safe": SHADOW_ONLY,
        "revision": cfg.get("revision") if cfg.get("present") and cfg.get("valid") else DEFAULT_REVISION,
        "previous_revision": cfg.get("previous_revision") if cfg.get("valid") else None,
        "updated_at_utc": cfg.get("updated_at_utc") if cfg.get("valid") else None,
        "requested_mode": requested,
        "requested_internal_mode": PUBLIC_TO_INTERNAL.get(requested, SHADOW_ONLY),
        "applied_mode": applied,
        "scanner_ack": ack_projection,
        "effective_mode": effective_internal,
        "effective_label": public_mode(effective_internal),
        "effective_reason": effective_reason,
        "advisory": {
            "state": advisory_state,
            "generated_at_utc": snapshot_at,
            "expires_at_utc": snapshot_expires,
            "snapshot_mode": snapshot_mode,
            "snapshot_reason": snapshot.get("reason") if snapshot else None,
            "config_revision": snapshot.get("steward_config_revision") if snapshot else None,
            "expired": bool(advisory_state == "EXPIRED"),
            "fenced": bool(advisory_state == "FENCED"),
        },
        "scope": {
            "ranking_and_shadow_demotion_only": True,
            "intervenes_positions": False,
            "intervenes_risk": False,
        },
        "evidence": evidence,
        "history": history,
    }


def _validate_payload_size(payload: Mapping[str, Any]) -> None:
    try:
        encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")
    except (TypeError, ValueError):
        raise ControlDenied("INVALID_OWNER_CONFIG_REQUEST", 400) from None
    if len(encoded) > _MAX_PAYLOAD_BYTES:
        raise ControlDenied("INVALID_BODY_SIZE", 413)


def _wait_for_ack(
    db_path: Path,
    target: Mapping[str, Any],
    *,
    timeout_s: float,
    clock: Any,
) -> tuple[bool, dict[str, Any] | None]:
    deadline = clock.monotonic() + timeout_s
    while True:
        ack = _latest_ack(db_path)
        if ack_matches(ack, target):
            return True, None
        if ack and ack.get("revision") not in (target.get("revision"), target.get("previous_revision")):
            return False, {"reason": "SCANNER_ACK_MISMATCH", "scanner_ack": ack}
        remaining = deadline - clock.monotonic()
        if remaining <= 0:
            return False, {"reason": "ACK_TIMEOUT_OR_MISMATCH", "scanner_ack": ack}
        clock.sleep(min(0.05, remaining))


def apply_steward_config(
    payload: Mapping[str, Any],
    *,
    db_path: Path | None = None,
    config_path: Path | str | None = None,
    active_path: Path | str | None = None,
    ack_verifier: Callable[[dict[str, Any], Path], tuple[bool, Any]] | None = None,
    verify_ack: bool | None = None,
    ack_timeout_seconds: float | None = None,
) -> dict[str, Any]:
    """Preview or CAS-apply Owner Steward mode with scanner ACK fencing."""
    if not isinstance(payload, Mapping):
        raise ControlDenied("INVALID_BODY", 400)
    _validate_payload_size(payload)
    if not set(payload) <= _STEWARD_KEYS or payload.get("operation") != "steward_config":
        raise ControlDenied("INVALID_OWNER_CONFIG_REQUEST", 400)
    preview = payload.get("preview")
    if type(preview) is not bool:
        raise ControlDenied("INVALID_OWNER_CONFIG_REQUEST", 400)
    mode_fields = [key for key in ("mode", "requested_mode") if key in payload]
    if len(mode_fields) != 1:
        raise ControlDenied("INVALID_OWNER_CONFIG_REQUEST", 400)
    try:
        requested = canonical_public_mode(payload[mode_fields[0]])
    except ValueError:
        raise ControlDenied("INVALID_STEWARD_MODE", 400) from None
    if requested == STEWARD_MODE_ACTIVE and not active_ceiling_allowed():
        # Durable ACTIVE is allowed only under the pre-existing explicit
        # deployment ceiling; never inferred from UI/file/snapshot.
        raise ControlDenied("STEWARD_ACTIVE_NOT_ALLOWED", 400)
    proposed_internal = PUBLIC_TO_INTERNAL[requested]
    revision = payload.get("revision")
    if not isinstance(revision, str) or not 1 <= len(revision) <= 128:
        raise ControlDenied("MISSING_CAS_IDENTITY", 400)

    from forex_ai.config import load_runtime_config
    db = Path(db_path) if db_path is not None else Path(load_runtime_config().db_path)
    if not db.is_file():
        raise ControlDenied("STEWARD_CONTROL_UNAVAILABLE", 503)
    target_path = steward_config_path(config_path, strategy_path=active_path)
    lock_path = target_path.with_name(target_path.name + ".control.lock")
    with file_lock(lock_path, exclusive=True, timeout_seconds=10.0):
        current = read_steward_config(target_path, db_path=db)
        if current.get("present") and not current.get("valid"):
            raise ControlDenied(current.get("reason") or "STEWARD_CONFIG_INVALID", 409)
        current_revision = current["revision"]
        if revision != current_revision:
            raise ControlDenied("STEWARD_REVISION_CONFLICT", 409)

        preview_fp = _preview_fingerprint(
            before_revision=current_revision,
            requested_mode=requested,
            internal=proposed_internal,
        )
        blockers: list[str] = []
        if proposed_internal == RANKING_ACTIVE:
            evidence = evaluate_activation_evidence(db)
            if evidence["state"] != "VALID_SCOPED_REAL_EVIDENCE":
                blockers.append("STEWARD_ACTIVE_EVIDENCE_INSUFFICIENT")
        plan = {
            "operation": "steward_config",
            "preview": True,
            "can_apply": not blockers,
            "blockers": blockers,
            "current_revision": current_revision,
            "before_mode": current["requested_mode"],
            "before_internal_mode": current["mode"],
            "requested_mode": requested,
            "mode": requested,
            "internal_mode": proposed_internal,
            "proposed_revision": None,
            "preview_fingerprint": preview_fp,
            "fail_safe_default": SHADOW_ONLY,
            "scope": {
                "ranking_and_shadow_demotion_only": True,
                "intervenes_positions": False,
                "intervenes_risk": False,
            },
            "warnings": (
                ["RANKING_ACTIVE_REQUIRES_SCANNER_ACK", "RANKING_ACTIVE_REQUIRES_SCOPED_REAL_EVIDENCE"]
                if proposed_internal == RANKING_ACTIVE
                else ["SHADOW_FENCES_EXISTING_ACTIVE_ADVICE"]
            ),
        }
        if preview:
            return plan
        if payload.get("preview_fingerprint") != preview_fp:
            raise ControlDenied("STEWARD_PREVIEW_MISMATCH", 409)
        if blockers:
            raise ControlDenied(blockers[0], 409)

        do_verify_ack = bool(verify_ack if verify_ack is not None else payload.get("verify_ack", True))
        raw_timeout = ack_timeout_seconds if ack_timeout_seconds is not None else payload.get(
            "ack_timeout_seconds", 30.0 if do_verify_ack else 0.0
        )
        if (
            isinstance(raw_timeout, bool)
            or not isinstance(raw_timeout, (int, float))
            or not math.isfinite(raw_timeout)
            or not 0 <= float(raw_timeout) <= 60.0
        ):
            raise ControlDenied("INVALID_OWNER_CONFIG_REQUEST", 400)
        timeout_s = float(raw_timeout)

        now = datetime.now(UTC)
        updated_at = now.isoformat()
        actor = "unix_socket_local_principal"
        body = _canonical_revision_body(
            requested_mode=requested,
            updated_at_utc=updated_at,
            previous_revision=current_revision if current.get("present") else None,
            actor=actor,
        )
        new_revision = _revision_for(body)
        new_config = {
            **body,
            "revision": new_revision,
            "present": True,
            "valid": True,
            "requested_mode": requested,
            "mode": proposed_internal,
        }
        previous = target_path.read_bytes() if target_path.is_file() and not target_path.is_symlink() else None
        encoded = (json.dumps({
            "schema_version": body["schema_version"],
            "requested_mode": body["requested_mode"],
            "revision": new_revision,
            "updated_at_utc": body["updated_at_utc"],
            "previous_revision": body["previous_revision"],
            "actor": body["actor"],
        }, sort_keys=True, indent=2) + "\n").encode("utf-8")

        from forex_ai.journal.db import log_audit_event
        from forex_ai.runtime.strategy_worker import notify_workers

        _atomic_write_config(target_path, encoded)
        try:
            log_audit_event(
                db,
                event_type=OWNER_EVENT,
                source=OWNER_SOURCE,
                entity_id="steward",
                payload={
                    "before_revision": current_revision,
                    "before_mode": current["requested_mode"],
                    "before_internal_mode": current["mode"],
                    "requested_mode": requested,
                    "internal_mode": proposed_internal,
                    "revision": new_revision,
                    "updated_at_utc": body["updated_at_utc"],
                    "previous_revision": body["previous_revision"],
                    "preview_fingerprint": preview_fp,
                    "actor": actor,
                    "scope": plan["scope"],
                },
            )
        except BaseException:
            if previous is None:
                target_path.unlink(missing_ok=True)
            else:
                _atomic_write_config(target_path, previous)
            raise

        notify_path = Path(active_path).expanduser() if active_path is not None else runtime_strategy_path()
        notified = notify_workers(config_path=notify_path)
        ack_ok = False
        ack_details: Any = None
        # SHADOW is fail-safe and fences old ACTIVE advice immediately: apply it
        # without waiting for a scanner receipt. ACTIVE always requires a matching
        # ACK for the exact new revision before it can ever become effective.
        if proposed_internal == RANKING_ACTIVE:
            if ack_verifier is not None:
                ack_ok, ack_details = ack_verifier(new_config, target_path)
            else:
                ack_ok, ack_details = _wait_for_ack(db, new_config, timeout_s=timeout_s, clock=time)
            if ack_ok and not ack_matches(_latest_ack(db), new_config):
                ack_ok, ack_details = False, {
                    "reason": "SCANNER_ACK_NOT_PERSISTED",
                    "scanner_ack": _latest_ack(db),
                }

        if not ack_ok and proposed_internal == RANKING_ACTIVE:
            # ACTIVE never activates without ACK; restore the predecessor bytes.
            if previous is None:
                target_path.unlink(missing_ok=True)
            else:
                _atomic_write_config(target_path, previous)
            try:
                log_audit_event(
                    db,
                    event_type=OWNER_ROLLBACK_EVENT,
                    source=OWNER_SOURCE,
                    entity_id="steward",
                    payload={
                        "reason": "SCANNER_ACK_MISMATCH",
                        "rejected_revision": new_revision,
                        "restored_revision": current_revision,
                        "details": ack_details,
                        "actor": actor,
                    },
                )
            finally:
                notify_workers(config_path=notify_path)
            raise ControlDenied("WORKER_ACK_MISMATCH_ROLLED_BACK", 409)

    projection = read_steward_projection(db, config_path=target_path, now_utc=now)
    projection.update({
        "preview": False,
        "reload_notified": notified,
        "ack_verified": bool(ack_matches(_latest_ack(db), new_config)),
        "applied_revision": new_revision,
    })
    if proposed_internal == SHADOW_ONLY or requested == STEWARD_MODE_SHADOW:
        projection["fenced_active_advice_immediately"] = True
    return projection
