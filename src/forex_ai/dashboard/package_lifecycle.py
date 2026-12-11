"""Owner-only logical lifecycle for sealed, SHADOW-only schema4 packages.

Reuse the existing config lock, crash barrier, audit, worker notification and
ACK projection. Nothing here calls a broker, changes the release pin index,
deletes source/history, or claims positive exposure drain.
"""
from __future__ import annotations

from collections.abc import Mapping
from contextlib import closing
import hashlib
import json
import math
from pathlib import Path
import re
import sqlite3
import time

import yaml

from forex_ai.config import load_runtime_config
from forex_ai.dashboard.control import ControlDenied
from forex_ai.journal.db import log_audit_event
from forex_ai.strategy.config import (
    SCHEMA_VERSION, _compile, last_good_path, load_strategy_snapshot,
    runtime_strategy_path,
)
from forex_ai.strategy.config_transaction import durable_config_update
from forex_ai.strategy.contracts import fingerprint

_ACTIONS = frozenset({"add", "pause", "resume", "remove", "retire", "upgrade", "uninstall"})
_STOP_ACTIONS = frozenset({"pause", "remove", "retire"})
_HASH = re.compile(r"[a-f0-9]{64}")
_TYPE = re.compile(r"[a-z][a-z0-9_]{1,79}")


def _hash(value):
    return isinstance(value, str) and _HASH.fullmatch(value) is not None


def _db_preview(db: Path, ids: tuple[str, ...], types: tuple[str, ...]) -> dict:
    """Conservative journal references, NOT a broker snapshot or drain proof.

    Include type-level records with missing/ambiguous instance attribution.
    Rows in terminal states remain in history. No reservation is released.
    """
    if not ids and not types:
        return {"nonterminal_intents": 0, "unknown_intents": 0,
                "unresolved_claims": 0, "active_reservations": 0,
                "unresolved_mutations": 0, "open_shadow": 0}
    i = ",".join("?" for _ in ids) or "NULL"
    t = ",".join("?" for _ in types) or "NULL"
    sql = f"""WITH affected AS (
        SELECT c.candidate_id FROM candidate_decisions c
        LEFT JOIN candidate_provenance_v1 p ON p.candidate_id=c.candidate_id
        WHERE p.instance_id IN ({i})
           OR (CASE WHEN json_valid(c.payload_json) THEN
                  json_extract(c.payload_json,'$.instance_id') END) IN ({i})
           OR (c.strategy_id IN ({t}) AND (p.instance_id IS NULL
                  OR p.provenance_status!='VERIFIED'))
    )
    SELECT
      (SELECT count(*) FROM order_intents_v1 o JOIN affected a USING(candidate_id)
        WHERE o.state NOT IN ('CLOSED','CANCELLED','REJECTED')),
      (SELECT count(*) FROM order_intents_v1 o JOIN affected a USING(candidate_id)
        WHERE o.state='UNKNOWN'),
      (SELECT count(*) FROM execution_claims_v1 c JOIN affected a USING(candidate_id)
        WHERE c.state NOT IN ('CLOSED','CANCELLED','REJECTED','RELEASED','RECONCILED')),
      (SELECT count(*) FROM risk_reservations_v1 r
        WHERE r.state IN ('PENDING','INFLIGHT','OPEN') AND
          (r.candidate_id IN (SELECT candidate_id FROM affected) OR
           (CASE WHEN json_valid(r.payload_json) THEN json_extract(r.payload_json,'$.instance_id') END) IN ({i}))),
      (SELECT count(*) FROM execution_mutations_v1 m JOIN order_intents_v1 o USING(intent_id)
        JOIN affected a USING(candidate_id)
        WHERE m.state NOT IN ('REJECTED','CANCELLED','RECONCILED','READBACK_VERIFIED')),
      (SELECT count(*) FROM shadow_trades_v3 WHERE status='OPEN' AND instance_id IN ({i}))
    """
    with closing(sqlite3.connect(db.resolve().as_uri()+"?mode=ro", uri=True, timeout=3)) as con:
        values = list(con.execute(sql, (*ids, *ids, *types, *ids, *ids)).fetchone())
        # Scoped SHADOW table is created lazily by the simulator.
        if con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='shadow_simulated_trades_v1'").fetchone():
            values[-1] += con.execute(
                f"SELECT count(*) FROM shadow_simulated_trades_v1 WHERE status='OPEN' AND instance_id IN ({i})", ids
            ).fetchone()[0]
        # Account candidate claims and execution reservations are separate ledgers.
        values[2] += con.execute(
            f"""SELECT count(*) FROM account_candidate_claims_v1
                WHERE claim_state IN ('CLAIMED','SEND_STARTED','UNKNOWN','SETTLED')
                  AND candidate_id IN (
                    SELECT candidate_id FROM candidate_provenance_v1 WHERE instance_id IN ({i})
                  )""", ids).fetchone()[0]
        values[3] += con.execute(
            f"""SELECT count(*) FROM execution_risk_reservations_v1
                WHERE status IN ('RESERVED','ACTIVE')
                  AND candidate_id IN (
                    SELECT candidate_id FROM candidate_provenance_v1 WHERE instance_id IN ({i})
                  )""", ids).fetchone()[0]
    return dict(zip(("nonterminal_intents", "unknown_intents", "unresolved_claims",
                     "active_reservations", "unresolved_mutations", "open_shadow"), values))


def _historical_id_used(db: Path, instance_id: str) -> bool:
    """An archived or rolled-back ID cannot silently acquire old lineage."""
    with closing(sqlite3.connect(db.resolve().as_uri()+"?mode=ro", uri=True, timeout=3)) as con:
        for sql in (
            "SELECT 1 FROM strategy_instances_v1 WHERE instance_id=? LIMIT 1",
            "SELECT 1 FROM candidate_provenance_v1 WHERE instance_id=? LIMIT 1",
            "SELECT 1 FROM shadow_trades_v3 WHERE instance_id=? LIMIT 1",
            """SELECT 1 FROM candidate_decisions WHERE
               (CASE WHEN json_valid(payload_json) THEN json_extract(payload_json,'$.instance_id') END)=? LIMIT 1""",
            """SELECT 1 FROM audit_events WHERE entity_id=? AND event_type IN
               ('OPERATOR_INSTANCE_CONFIG','OPERATOR_INSTANCE_CONFIG_ROLLBACK','OPERATOR_STRATEGY_MODE')
               LIMIT 1""",
        ):
            if con.execute(sql, (instance_id,)).fetchone():
                return True
        if con.execute("SELECT 1 FROM sqlite_master WHERE name='shadow_simulated_trades_v1' AND type='table'").fetchone():
            if con.execute("SELECT 1 FROM shadow_simulated_trades_v1 WHERE instance_id=? LIMIT 1", (instance_id,)).fetchone():
                return True
    return False


def _verified_broker_inventory(db: Path) -> dict | None:
    from datetime import UTC, datetime

    from forex_ai.dashboard.strategy_controls import _capital_account_evidence
    from forex_ai.journal.runtime_health import read_broker_exposure_capture

    now = datetime.now(UTC)
    try:
        with closing(sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True, timeout=3)) as con:
            con.row_factory = sqlite3.Row
            con.execute("BEGIN")
            acct_ctx, _ = _capital_account_evidence(con, now=now)
            if acct_ctx is None:
                return None
            return read_broker_exposure_capture(con, account_fingerprint=acct_ctx["account_fingerprint"],
                                                currency=acct_ctx["currency"], now=now)
    except (sqlite3.Error, OSError):
        return None


def evaluate_drain_status(
    journal_refs: Mapping[str, int],
    *,
    broker_open_positions: int | None = None,
    broker_pending_orders: int | None = None,
) -> tuple[str, tuple[str, ...]]:
    """Evaluate positive drain status from journal references and broker open positions.

    Returns ("DRAINED", ()) only when all journal exposure counts are 0 AND
    both broker counts are explicitly verified as 0.
    """
    reasons: list[str] = []
    for key in (
        "nonterminal_intents",
        "unknown_intents",
        "unresolved_claims",
        "active_reservations",
        "unresolved_mutations",
        "open_shadow",
    ):
        if int(journal_refs.get(key, 0)) > 0:
            reasons.append(f"JOURNAL_{key.upper()}_NONZERO")
    if broker_open_positions is not None and broker_open_positions > 0:
        reasons.append("BROKER_OPEN_POSITIONS_NONZERO")
    if broker_pending_orders is not None and broker_pending_orders > 0:
        reasons.append("BROKER_PENDING_ORDERS_NONZERO")
    if broker_open_positions is None or broker_pending_orders is None:
        return "UNVERIFIED", ("POSITIVE_BROKER_DRAIN_UNVERIFIED", *reasons)
    if min(broker_open_positions, broker_pending_orders) < 0:
        return "UNVERIFIED", ("INVALID_BROKER_EXPOSURE_COUNT",)
    if reasons:
        return "ACTIVE_EXPOSURE", tuple(reasons)
    return "DRAINED", ()


def _receipt(sid, spec, state):
    cfg = spec.config
    return {"instance_id": sid, "strategy_type": cfg.version.strategy_id,
            "version": cfg.version.version, "instance_fingerprint": cfg.fingerprint,
            "package_fingerprint": cfg.package_fingerprint, "preset_fingerprint": cfg.preset_fingerprint,
            "symbols": list(cfg.symbols), "decision_timeframe": cfg.parameters.get("decision_timeframe"),
            "state": state, "run_mode": spec.run_mode.value}


def _plan(payload, snapshot, raw, db):
    from forex_ai.strategy.v3.registry import REGISTRY
    from forex_ai.dashboard.owner_controls import validate_instance_id
    action = payload["action"]
    sid = payload.get("instance_id")
    kind = payload["strategy_type"]
    pin = payload["package_fingerprint"]
    package = REGISTRY.registered_package(kind)
    if package is None or package.descriptor.fingerprint != pin:
        raise ControlDenied("PACKAGE_PIN_CONFLICT", 409)
    lifecycle = raw.setdefault("lifecycle", {"inactive_instances": {}, "retired_packages": {}})
    inactive = lifecycle["inactive_instances"]
    retired = lifecycle["retired_packages"]
    active = raw["strategies"]
    affected = []
    if action in {"add", "pause", "resume", "remove"}:
        sid = validate_instance_id(sid)
        if REGISTRY.registered_package(sid) is not None:
            # One identity per strategy ID: an instance id cannot shadow a package.
            raise ControlDenied("PACKAGE_INSTANCE_ID_RESERVED", 400)
        if action == "add":
            if (payload["instance_fingerprint"] != "NEW" or sid in active or sid in inactive
                    or _historical_id_used(db, sid)):
                raise ControlDenied("PACKAGE_INSTANCE_ID_USED", 409)
            if kind in retired:
                raise ControlDenied("PACKAGE_RETIRED", 409)
            active[sid] = package.shadow_instance_spec()
        else:
            old = snapshot.strategies.get(sid)
            record = snapshot.inactive_instances.get(sid)
            spec = old if old is not None else record.spec if record is not None else None
            if (spec is None or spec.config.fingerprint != payload["instance_fingerprint"]
                    or spec.config.version.strategy_id != kind or spec.config.package_fingerprint != pin):
                raise ControlDenied("INSTANCE_FINGERPRINT_CONFLICT", 409)
            if old is None and record is None:
                raise ControlDenied("INSTANCE_FINGERPRINT_CONFLICT", 409)
            state = record.state if old is None and record is not None else "ACTIVE"
            affected.append(_receipt(sid, spec, state))
            if kind in retired or state == "RETIRED":
                raise ControlDenied("PACKAGE_RETIRED", 409)
            if action == "pause" and state == "ACTIVE":
                inactive[sid] = {"state":"PAUSED", "spec":active.pop(sid)}
            elif action == "resume" and state == "PAUSED":
                resumed_spec = dict(inactive.pop(sid)["spec"])
                resumed_spec["run_mode"] = "shadow"
                active[sid] = resumed_spec
            elif action == "remove" and state in {"ACTIVE", "PAUSED"}:
                original = active.pop(sid) if state == "ACTIVE" else inactive.pop(sid)["spec"]
                inactive[sid] = {"state":"DRAINING", "spec":original}
            else:
                raise ControlDenied("PACKAGE_LIFECYCLE_TRANSITION_INVALID", 409)
    else:
        for key, spec in snapshot.strategies.items():
            if spec.config.version.strategy_id == kind:
                affected.append(_receipt(key, spec, "ACTIVE"))
        for key, record in snapshot.inactive_instances.items():
            if record.spec.config.version.strategy_id == kind:
                affected.append(_receipt(key, record.spec, record.state))
        if action == "retire":
            if kind in retired:
                raise ControlDenied("PACKAGE_RETIRED", 409)
            retired[kind] = pin
            for row in affected:
                key = row["instance_id"]
                origin = active.pop(key) if key in active else inactive[key]["spec"]
                inactive[key] = {"state":"RETIRED", "spec":origin}

    blockers = []
    if action in {"upgrade", "uninstall"}:
        blockers = ["POSITIVE_BROKER_DRAIN_UNVERIFIED", "SEALED_RELEASE_CHANGE_REQUIRED",
                    "DEPENDENCY_AND_PROTECTIVE_HANDLER_ACCEPTANCE_REQUIRED"]
        if action == "uninstall" and kind not in retired:
            blockers.append("PACKAGE_NOT_RETIRED")
    # Preserve frozen origin for every inactive record; no archive/delete/upgrade
    # in an unqualified package runtime. Explicit later release migration needed.
    after = snapshot if blockers else _compile(raw, source_path=snapshot.source_path)
    if action == "add":
        affected.append(_receipt(sid, after.strategies[sid], "NEW"))
    affected.sort(key=lambda x:x["instance_id"])
    ids = tuple(row["instance_id"] for row in affected)
    counts = _db_preview(db, ids, (kind,))
    inventory = _verified_broker_inventory(db) or {}
    drain_status, drain_reasons = evaluate_drain_status(counts, broker_open_positions=inventory.get("positions"),
                                                        broker_pending_orders=inventory.get("pending_orders"))
    plan = {
        "action": action, "strategy_type":kind, "package_fingerprint":pin,
        "before_revision":snapshot.fingerprint, "proposed_revision":after.fingerprint,
        "catalog_fingerprint":snapshot.package_catalog_fingerprint,
        "affected_instances":affected, "journal_references":counts,
        "drain_status":drain_status, "drain_reasons":list(drain_reasons),
        "physical_uninstall_allowed":False,
        "blockers":blockers, "can_apply":not blockers,
    }
    # Dynamic journal counts are informational, not a positive drain receipt.
    # Bind the exact logical change, not a mutable absence of broker exposure.
    plan["preview_fingerprint"] = fingerprint({k:v for k,v in plan.items() if k not in {"journal_references", "drain_status", "drain_reasons"}})
    return plan, after


def apply_package_lifecycle(payload: Mapping, *, db_path: Path | None = None,
                            path: Path | None = None, ack_verifier=None,
                            ack_timeout_seconds: float | None = None) -> dict:
    from forex_ai.dashboard.owner_controls import validate_payload_size, assert_config_reset_isolated
    from forex_ai.dashboard.strategy_controls import _atomic_write, read_strategy_controls, strategy_mode_lock
    from forex_ai.runtime.strategy_worker import notify_workers

    validate_payload_size(payload)
    assert_config_reset_isolated(payload, context="config")
    if not isinstance(payload, Mapping) or payload.get("operation") != "package_lifecycle":
        raise ControlDenied("INVALID_PACKAGE_LIFECYCLE_REQUEST", 400)
    action = payload.get("action")
    if not isinstance(action,str) or action not in _ACTIONS or type(payload.get("preview")) is not bool:
        raise ControlDenied("INVALID_PACKAGE_LIFECYCLE_REQUEST", 400)
    common = {"operation","action","preview","revision","catalog_fingerprint","strategy_type","package_fingerprint"}
    required = common | ({"instance_id","instance_fingerprint"} if action in {"add","pause","resume","remove"} else set())
    if not payload["preview"]:
        required |= {"preview_fingerprint"}
    if (set(payload) != required or not _hash(payload["revision"])
            or not _hash(payload["catalog_fingerprint"]) or not _hash(payload["package_fingerprint"])
            or not isinstance(payload["strategy_type"],str) or not _TYPE.fullmatch(payload["strategy_type"])
            or (not payload["preview"] and not _hash(payload["preview_fingerprint"]))
            or ("instance_fingerprint" in required and
                not (payload["instance_fingerprint"]=="NEW" if action=="add" else _hash(payload["instance_fingerprint"])))):
        raise ControlDenied("INVALID_PACKAGE_LIFECYCLE_REQUEST", 400)
    timeout = 30.0 if ack_timeout_seconds is None else ack_timeout_seconds
    if type(timeout) not in (int,float) or not math.isfinite(timeout) or not 0 <= timeout <= 60:
        raise ControlDenied("INVALID_PACKAGE_LIFECYCLE_REQUEST", 400)
    db = db_path or load_runtime_config().db_path
    active = path or runtime_strategy_path()
    if not db.is_file() or not active.is_file():
        raise ControlDenied("STRATEGY_CONTROL_UNAVAILABLE", 503)
    with strategy_mode_lock(active, exclusive=True):
        # HTTP release gating alone cannot fence a request already waiting
        # for the config lock when the cutover marker becomes durable.
        from forex_ai.release_identity import cutover_marker
        if cutover_marker().exists():
            raise ControlDenied("RELEASE_CUTOVER_IN_PROGRESS", 503)
        before = load_strategy_snapshot(active, allow_last_good=False)
        if before.schema_version != SCHEMA_VERSION or before.package_catalog_fingerprint is None:
            raise ControlDenied("PACKAGE_LIFECYCLE_REQUIRES_SEALED_SCHEMA4", 409)
        if payload["revision"] != before.fingerprint or payload["catalog_fingerprint"] != before.package_catalog_fingerprint:
            raise ControlDenied("STRATEGY_REVISION_CONFLICT", 409)
        fallback = last_good_path(active)
        if fallback.is_file():
            previous_good = yaml.safe_load(fallback.read_bytes())
            if not isinstance(previous_good,dict) or previous_good.get("schema_version") != SCHEMA_VERSION:
                raise ControlDenied("PACKAGE_LAST_GOOD_SCHEMA_MISMATCH", 409)
        previous = active.read_bytes()
        raw = yaml.safe_load(previous)
        plan, after = _plan(payload, before, raw, db)
        if payload["preview"]:
            return plan
        if not plan["can_apply"]:
            raise ControlDenied("PACKAGE_RELEASE_CHANGE_REQUIRED", 409)
        if payload["preview_fingerprint"] != plan["preview_fingerprint"]:
            raise ControlDenied("PACKAGE_PREVIEW_CONFLICT", 409)
        encoded = yaml.safe_dump(raw, sort_keys=False, allow_unicode=True).encode()
        entity = payload.get("instance_id", payload["strategy_type"])
        receipt = {**plan, "operation":"package_lifecycle", "revision":after.fingerprint,
                   "before_file_sha256":hashlib.sha256(previous).hexdigest(),
                   "after_file_sha256":hashlib.sha256(encoded).hexdigest(),
                   "actor":"unix_socket_local_principal"}
        with durable_config_update(active, encoded, revision=after.fingerprint):
            try:
                _atomic_write(active, encoded)
                log_audit_event(db, event_type="OPERATOR_INSTANCE_CONFIG", source="owner_controls",
                                entity_id=entity, payload=receipt)
            except BaseException:
                _atomic_write(active, previous)
                raise
        # No synthetic ACK; errors must never undo a committed stop/retirement.
        notified = {}
        ack_ok = False
        try:
            notified = notify_workers(config_path=active)
            if ack_verifier is not None:
                ack_ok, _ = ack_verifier(after, active)
            else:
                deadline = time.monotonic() + timeout
                while True:
                    current = read_strategy_controls(db_path=db, path=active)
                    if current["applied"] and current["revision"] == after.fingerprint:
                        ack_ok = True
                        break
                    if time.monotonic() >= deadline:
                        break
                    time.sleep(.05)
        except Exception:
            ack_ok = False
        if not ack_ok and action not in _STOP_ACTIONS:
            # Add/resume may be rolled back; a stop must not be undone by an
            # ACK timeout. Neither path promotes SHADOW to TRADE.
            with durable_config_update(active, previous, revision=before.fingerprint):
                _atomic_write(active, previous)
                log_audit_event(db, event_type="OPERATOR_INSTANCE_CONFIG_ROLLBACK",
                    source="owner_controls", entity_id=entity, payload={
                        "operation":"package_lifecycle","action":action,"restored_revision":before.fingerprint,
                        "rejected_revision":after.fingerprint,"reason":"WORKER_ACK_MISMATCH",
                        "actor":"unix_socket_local_principal"})
            notify_workers(config_path=active)
            raise ControlDenied("WORKER_ACK_MISMATCH_ROLLED_BACK", 409)
        result = read_strategy_controls(db_path=db, path=active)
        result["reload_notified"] = notified
        result["ack_verified"] = bool(result["applied"] and result["revision"] == after.fingerprint)
        result["lifecycle_result"] = "APPLIED" if result["ack_verified"] else "SAVED_PENDING_ACK"
        return result
