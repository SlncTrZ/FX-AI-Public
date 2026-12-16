"""Owner strategy mode changes, worker acknowledgement and send fencing.

Updated: 2026-11-10 15:55.
The active YAML remains the single authority. Desired modes never alter ARM,
risk, account binding or protection of existing positions.
"""
from __future__ import annotations

from collections import Counter
from collections.abc import Callable
from contextlib import closing, contextmanager
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import stat
import tempfile
import time
from typing import Any

import yaml

from forex_ai.config import load_execution_enabled, load_runtime_config, load_risk_profile
from forex_ai.dashboard.control import ControlDenied
from forex_ai.execution.locking import file_lock
from forex_ai.strategy.config_transaction import durable_config_update
from forex_ai.strategy.scope import configured_scope_reason
from forex_ai.journal.db import log_audit_event
from forex_ai.journal.integration_repository import load_trading_control
from forex_ai.strategy.config import (
    RunMode,
    SCHEMA_VERSION,
    StrategyConfigSnapshot,
    _compile, load_strategy_snapshot, runtime_strategy_path,
)

UTC = timezone.utc
WORKERS = ("candidate_scanner", "execution_worker")
# Last invariant signature per (worker, instance) so identical per-poll
# attestations do not flood the audit table (OBS-01). The in-process cache is
# only a fast path: each timer run is a fresh process on Linux, so the newest
# persisted row is also compared within a bounded audit tail window.
_FINANCIAL_ACK_LAST: dict[tuple[str, str], tuple[tuple, str | None]] = {}
_FINANCIAL_ACK_SCAN_ROWS = 1500
# Refresh non-empty attestations well before _CAPITAL_EVIDENCE_MAX_AGE (30s)
# so live FINANCIAL_ACKNOWLEDGED never expires between 15s/30s timer runs,
# while empty ({}) market-closed attestations stay deduplicated indefinitely.
_FINANCIAL_ACK_REFRESH_SECONDS = 10.0


def _attestation_key(evidence: dict | None) -> tuple:
    return tuple(sorted((str(k), str(v)) for k, v in (evidence or {}).items()
                        if k != "account_captured_at_utc")) or (("__empty__", ""),)


def _parse_utc_iso(raw: Any) -> datetime | None:
    if not isinstance(raw, str) or not raw:
        return None
    try:
        dt = datetime.fromisoformat(raw)
        return dt if dt.tzinfo is not None else None
    except ValueError:
        return None


def _attestation_should_skip(
    cached: tuple[tuple, str | None] | None,
    key: tuple,
    evidence: dict,
    now: datetime,
) -> bool:
    if cached is None or cached[0] != key:
        return False
    if not evidence:
        return True
    prev_captured = _parse_utc_iso(cached[1])
    if prev_captured is None:
        return False
    curr_captured = _parse_utc_iso(evidence.get("account_captured_at_utc")) or now
    age = (curr_captured - prev_captured).total_seconds()
    return 0.0 <= age < _FINANCIAL_ACK_REFRESH_SECONDS


def _latest_attestation_records(
    db_path: Path, worker: str, sids: list[str],
) -> dict[str, tuple[tuple, str | None]]:
    """Latest (signature, captured_at_iso) per sid within one bounded RO scan."""
    if not sids:
        return {}
    wanted = set(sids)
    found: dict[str, tuple[tuple, str | None]] = {}
    con = None
    try:
        con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=5)
        con.execute("PRAGMA busy_timeout=5000")
        max_id = con.execute("SELECT COALESCE(MAX(id), 0) FROM audit_events").fetchone()[0]
        if not max_id:
            return {}
        rows = con.execute(
            "SELECT entity_id, payload_json FROM audit_events "
            "WHERE id>? AND event_type=? AND source=? ORDER BY id DESC",
            (max(0, int(max_id) - _FINANCIAL_ACK_SCAN_ROWS),
             "STRATEGY_FINANCIAL_POLICY_APPLIED", worker),
        )
        for entity_id, payload_json in rows:
            sid = str(entity_id or "")
            if sid not in wanted or sid in found:
                continue
            try:
                payload = json.loads(payload_json or "{}")
            except ValueError:
                continue
            if not isinstance(payload, dict):
                payload = {}
            captured = payload.get("account_captured_at_utc")
            found[sid] = (_attestation_key(payload), captured if isinstance(captured, str) else None)
            if len(found) == len(wanted):
                break
    except sqlite3.Error:
        return {}
    finally:
        if con is not None:
            con.close()
    return found
_CAPITAL_EVIDENCE_MAX_AGE = timedelta(seconds=30)
_SAFE_INSTANCE_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_-]{1,63}$")
_CANONICAL_SYMBOL_MAP = {
    "XAUUSDm": "XAUUSD", "XAUUSDc": "XAUUSD",
    "BTCUSDm": "BTCUSD", "BTCUSDc": "BTCUSD",
    "EURUSDm": "EURUSD", "EURUSDc": "EURUSD",
    "USDJPYm": "USDJPY", "USDJPYc": "USDJPY",
}


def _canonical_symbol(symbol: str | None) -> str:
    raw = str(symbol or "").strip()
    return _CANONICAL_SYMBOL_MAP.get(raw, raw)


@contextmanager
def strategy_mode_lock(path: Path | None = None, *, exclusive: bool = False):
    """Serialize an Owner mode change against the final broker send boundary."""
    active = path or runtime_strategy_path()
    lock = active.with_name(active.name + ".control.lock")
    with file_lock(lock, exclusive=exclusive, timeout_seconds=None, allow_exclusive_fallback=True):
        yield


def _inactive_receipts(snapshot: StrategyConfigSnapshot) -> dict:
    return {sid: {"state": record.state, "fingerprint": record.spec.config.fingerprint}
            for sid, record in snapshot.inactive_instances.items()}


def record_strategy_applied(db_path: Path, snapshot, *, worker: str) -> None:
    """Record worker acknowledgment for exact compiled strategy snapshot. 2026-11-10 15:55."""
    if worker not in WORKERS:
        raise ValueError("UNKNOWN_STRATEGY_WORKER")
    if snapshot.loaded_from_last_good or snapshot.rejected_error:
        return
    log_audit_event(db_path, event_type="STRATEGY_CONFIG_APPLIED", source=worker,
        entity_id=snapshot.fingerprint, payload=strategy_applied_payload(snapshot))


def strategy_applied_payload(snapshot: StrategyConfigSnapshot) -> dict:
    """Exact protocol payload shared by worker receipts and offline verification."""
    return {
        "revision": snapshot.fingerprint,
        "protocol": 2,
        "package_catalog_fingerprint": snapshot.package_catalog_fingerprint,
        "inactive_instances": _inactive_receipts(snapshot),
        "retired_packages": dict(snapshot.retired_packages),
        "registered_ids": list(snapshot.strategies),
        "strategy_types": {sid: spec.config.version.strategy_id for sid, spec in snapshot.strategies.items()},
        "instance_fingerprints": {sid: spec.config.fingerprint for sid, spec in snapshot.strategies.items()},
        "modes": {sid: spec.run_mode.value for sid, spec in snapshot.strategies.items()},
    }


def record_financial_policy_applied(db_path: Path, snapshot, *, worker: str,
                                    canonical_symbol: str, outcome, now: datetime) -> None:
    """Attest the policy resolved by a worker for its current bound broker account."""
    from forex_ai.risk.account_guard import account_fingerprint, account_matches
    from forex_ai.risk.capital_profile import (
        CapitalProfileError, blocking_capital_policy_violations, resolve_instance_capital_policy,
    )

    if worker not in WORKERS:
        raise ValueError("UNKNOWN_STRATEGY_WORKER")
    scoped = [(sid, spec.config) for sid, spec in snapshot.strategies.items()
              if spec.config.symbols == (canonical_symbol,)]
    if not scoped or snapshot.loaded_from_last_good or snapshot.rejected_error:
        return

    broker_symbol = outcome.symbol_mapping.get(canonical_symbol)
    broker = outcome.broker_state
    account = broker.account if broker is not None else None
    raw_account = outcome.raw_account or {}
    payload = None
    try:
        if (outcome.ready and account is not None and broker_symbol
                and timedelta(0) <= now - account.captured_at_utc <= _CAPITAL_EVIDENCE_MAX_AGE
                and account_matches(raw_account)
                and account_fingerprint(raw_account) == account_fingerprint({
                    "login": account.login, "server": account.server, "currency": account.currency})
                and any(contract.symbol == broker_symbol for contract in broker.contracts)):
            profile = load_risk_profile(symbol=broker_symbol, canonical_symbol=canonical_symbol)
            payload = {
                "revision": snapshot.fingerprint,
                "account_fingerprint": account.identity_fingerprint,
                "account_captured_at_utc": account.captured_at_utc.isoformat(),
                "broker_symbol": broker_symbol,
                "risk_profile_fingerprint": profile.fingerprint,
            }
    except (OSError, ValueError, TypeError):
        pass
    db_records: dict[str, tuple[tuple, str | None]] | None = None
    for sid, config in scoped:
        evidence = {}
        if payload is not None:
            try:
                policy = resolve_instance_capital_policy(config, snapshot.operating_profile_for(sid),
                    account_fingerprint=account.identity_fingerprint, risk_profile=profile)
                if not blocking_capital_policy_violations(policy.violations):
                    evidence = {**payload, "effective_fingerprint": policy.fingerprint}
            except (CapitalProfileError, ValueError, TypeError):
                pass
        try:
            key = _attestation_key(evidence)
            cache_key = (worker, sid)
            cached = _FINANCIAL_ACK_LAST.get(cache_key)
            if _attestation_should_skip(cached, key, evidence, now):
                continue
            if cached is None:
                if db_records is None:
                    db_records = _latest_attestation_records(
                        db_path, worker, [item_sid for item_sid, _ in scoped]
                    )
                cached = db_records.get(sid)
                if cached is not None:
                    _FINANCIAL_ACK_LAST[cache_key] = cached
                if _attestation_should_skip(cached, key, evidence, now):
                    continue
            log_audit_event(db_path, event_type="STRATEGY_FINANCIAL_POLICY_APPLIED", source=worker,
                            entity_id=sid, payload=evidence)
            captured_iso = evidence.get("account_captured_at_utc")
            _FINANCIAL_ACK_LAST[cache_key] = (key, captured_iso if isinstance(captured_iso, str) else None)
        except sqlite3.Error:
            # Financial status is advisory; an unavailable audit write cannot affect entry/protection.
            return


def _atomic_write(path: Path, data: bytes) -> None:
    mode = stat.S_IMODE(path.stat().st_mode)
    fd, name = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=path.parent)
    temporary = Path(name)
    try:
        with os.fdopen(fd, "wb") as handle:
            fchmod_fn = getattr(os, "fchmod", None)
            if fchmod_fn is not None:
                fchmod_fn(handle.fileno(), mode)
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
        o_directory = getattr(os, "O_DIRECTORY", None)
        if o_directory is not None:
            directory = os.open(path.parent, o_directory)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
    finally:
        temporary.unlink(missing_ok=True)


def _package_catalog_projection(snapshot: StrategyConfigSnapshot, *, acknowledged: bool) -> dict:
    """Viewer-safe catalog metadata, not package contents or certification."""
    from forex_ai.strategy.v3.registry import REGISTRY

    if snapshot.schema_version != SCHEMA_VERSION:
        return {"state": "UNAVAILABLE", "fingerprint": None, "packages": []}
    fp = snapshot.package_catalog_fingerprint
    if fp is None or fp != REGISTRY.release_catalog_fingerprint:
        return {"state": "UNAVAILABLE", "fingerprint": None, "packages": []}
    rows = []
    for package in REGISTRY.release_catalog():
        desc = package.descriptor
        instances = sorted(sid for sid, spec in snapshot.strategies.items()
                           if spec.config.version.strategy_id == desc.strategy_id
                           and spec.config.package_fingerprint == desc.fingerprint)
        inactive = [
            {"instance_id": sid, "state": record.state,
             "instance_fingerprint": record.spec.config.fingerprint}
            for sid, record in sorted(snapshot.inactive_instances.items())
            if record.spec.config.version.strategy_id == desc.strategy_id
            and record.spec.config.package_fingerprint == desc.fingerprint
        ]
        active_rows = [
            {"instance_id": sid, "state": "ACTIVE",
             "instance_fingerprint": snapshot.strategies[sid].config.fingerprint}
            for sid in instances
        ]
        retired = desc.strategy_id in snapshot.retired_packages
        rows.append({
            "strategy_id": desc.strategy_id, "version": desc.version,
            "instrument": desc.instrument, "decision_timeframe": desc.decision_timeframe,
            "signal_clock": desc.signal_clock,
            "package_fingerprint": desc.fingerprint,
            "preset_fingerprint": desc.preset_fingerprint,
            "configured_instances": instances,
            "instances": active_rows + inactive,
            "state": "RETIRED" if retired else "CONFIGURED" if instances else "REGISTERED",
            "trade_allowed": False, "qualification": "NOT_ESTABLISHED",
            "worker_applied": bool((instances or inactive or retired) and acknowledged),
        })
    return {"state": "SEALED_VERIFIED_PINS", "fingerprint": fp,
            "packages": sorted(rows, key=lambda row: (
                row["instrument"], row["decision_timeframe"], row["strategy_id"]))}


def _capital_account_evidence(con, *, now: datetime) -> tuple[dict | None, str | None]:
    """Read current owner-bound account and symbol mapping without an MT5 connection.

    A historical account row alone is not a verified current mapping. Require
    a successful account-scoped heartbeat at the same freshness boundary used
    by risk evaluation. Never infer broker suffixes or use an artificial account.
    """
    from forex_ai.mt5.contracts import canonical_fingerprint
    from forex_ai.risk.account_guard import account_matches
    try:
        row=con.execute("SELECT login,server,currency FROM accounts ORDER BY snapshot_id DESC LIMIT 1").fetchone()
    except sqlite3.OperationalError:
        # A journal without account evidence is unavailable, never fabricated.
        return None,"CAPITAL_ACCOUNT_UNAVAILABLE"
    if row is None:
        return None,"CAPITAL_ACCOUNT_UNAVAILABLE"
    identity={k:row[k] for k in ("login","server","currency")}
    try:
        bound=(type(identity["login"]) is int and identity["login"]>0
            and all(isinstance(identity[k],str) and identity[k].strip() for k in ("server","currency"))
            and account_matches(identity))
    except OSError:
        bound=False
    if not bound:
        return None,"CAPITAL_ACCOUNT_BINDING_UNVERIFIED"
    fp=canonical_fingerprint(identity)
    mappings={}
    try:
        rows=con.execute("""SELECT payload_json FROM runtime_heartbeats
            WHERE timestamp_utc>=? AND reason='SYNC_COMPLETE' ORDER BY id DESC LIMIT 256""",
            ((now-_CAPITAL_EVIDENCE_MAX_AGE).isoformat(),)).fetchall()
    except sqlite3.OperationalError:
        return None,"CAPITAL_ACCOUNT_MAPPING_UNAVAILABLE"
    for item in rows:
        try:
            data=json.loads(item["payload_json"])
            if data.get("account_identity_fingerprint")!=fp or data.get("account_currency")!=identity["currency"]:
                continue
            captured=datetime.fromisoformat(data["account_captured_at_utc"])
            if captured.tzinfo is None or not timedelta(0) <= now-captured <= _CAPITAL_EVIDENCE_MAX_AGE:
                continue
            symbols=data.get("symbols")
            if not isinstance(symbols,dict):
                continue
            for base,broker in symbols.items():
                if isinstance(base,str) and isinstance(broker,str) and base and broker:
                    mappings.setdefault(base,(broker,captured.isoformat()))
        except (ValueError,TypeError,KeyError,AttributeError):
            continue
    if not mappings:
        return None,"CAPITAL_ACCOUNT_MAPPING_UNAVAILABLE"
    return {"account_fingerprint":fp,"currency":identity["currency"],"mappings":mappings},None


def _stale_shadow_inventory_projection(db, snapshot, *, account_context, account_reason):
    """Read-only dashboard projection of stale OPEN SHADOW scopes.

    Inventory is scoped to the verified current account and the active +
    retained inactive configuration. It never closes, reassigns or values a
    position and never writes audit events from the dashboard read path.
    """
    base = {
        "read_only": True,
        "policy": "INVENTORY_ONLY_NO_CLOSE_OR_REASSIGN",
        "state": "UNAVAILABLE",
        "reason": None,
        "count": 0,
        "items": [],
    }
    if account_context is None:
        return {**base, "reason": account_reason or "ACCOUNT_IDENTITY_UNAVAILABLE"}
    configs = [spec.config for spec in snapshot.strategies.values()]
    configs.extend(record.spec.config for record in snapshot.inactive_instances.values())
    known_scopes = [
        (cfg.resolved_instance_id, cfg.fingerprint,
         str(cfg.parameters.get("decision_timeframe", "M15")))
        for cfg in configs
    ]
    try:
        from forex_ai.strategy.v3.simulator import inventory_stale_shadow_scopes

        items = inventory_stale_shadow_scopes(
            Path(db),
            account_fingerprint=account_context["account_fingerprint"],
            known_scopes=known_scopes,
            include_absent_instances=True,
        )
    except (sqlite3.Error, OSError, ValueError):
        return {**base, "reason": "STALE_SHADOW_INVENTORY_UNAVAILABLE"}
    return {**base, "state": "AVAILABLE", "count": len(items), "items": items}


def _capital_profile_projection(config, op_raw, *, account_context, account_reason, revision, acknowledged,
                                financial_receipts, now):
    """Saved preview and worker-acknowledged effective profile are distinct."""
    out={"status":"UNAVAILABLE","reason":account_reason,
         "taxonomy":str(op_raw.get("taxonomy","personal")) if op_raw else "original",
         "operating_profile":op_raw,"saved_revision":revision,
         "config_acknowledged":bool(acknowledged),"financial_acknowledged":False}
    if account_context is None:
        return out
    if len(config.symbols)!=1 or config.symbols[0] not in account_context["mappings"]:
        return {**out,"reason":"CAPITAL_SYMBOL_MAPPING_UNAVAILABLE"}
    canonical=config.symbols[0]
    broker,captured=account_context["mappings"][canonical]
    from forex_ai.risk.capital_profile import (
        CapitalProfileError, blocking_capital_policy_violations, resolve_instance_capital_policy,
    )
    try:
        risk_profile=load_risk_profile(symbol=broker,canonical_symbol=canonical)
        eff=resolve_instance_capital_policy(config,op_raw,
            account_fingerprint=account_context["account_fingerprint"],risk_profile=risk_profile)
    except (CapitalProfileError,ValueError,TypeError,OSError) as exc:
        return {**out,"reason":getattr(exc,"code","CAPITAL_POLICY_UNAVAILABLE")}
    expected = {"revision": revision, "account_fingerprint": account_context["account_fingerprint"],
                "broker_symbol": broker, "risk_profile_fingerprint": risk_profile.fingerprint,
                "effective_fingerprint": eff.fingerprint}
    confirmed = acknowledged and not blocking_capital_policy_violations(eff.violations) and all(
        _financial_receipt_matches(financial_receipts.get(worker), expected, now=now) for worker in WORKERS)
    status = "FINANCIAL_ACKNOWLEDGED" if confirmed else "CONFIG_ACKNOWLEDGED" if acknowledged else "SAVED_PREVIEW"
    return {**out,"status":status,"financial_acknowledged":confirmed,
        "reason":None,
        "account_fingerprint":account_context["account_fingerprint"],
        "account_currency":account_context["currency"],"broker_symbol":broker,
        "account_captured_at_utc":captured,
        "risk_profile_fingerprint":risk_profile.fingerprint,
         "risk_per_trade_pct":float(eff.risk_per_trade_pct) if eff.risk_per_trade_pct is not None else None,
         "owner_sizing_budget":eff.owner_sizing_budget,
        "sizing_mode":eff.sizing_mode.value,"capital_basis":eff.capital_basis.value,
        "min_lot_floor":eff.min_lot_floor.value,"level_policy":eff.level_policy.value,
        "fixed_volume":float(eff.fixed_volume) if eff.fixed_volume is not None else None,
        "allocated_capital_amount":str(eff.allocated_capital_amount) if eff.allocated_capital_amount is not None else None,
        "derisk":eff.derisk.as_dict(),"caps":eff.caps.as_dict(),
        "violations":list(eff.violations),
        "original_fingerprint":eff.original_fingerprint,
        "operating_fingerprint":eff.operating_fingerprint,
        "effective_fingerprint":eff.fingerprint}


def _financial_receipt_matches(receipt, expected, *, now):
    if not isinstance(receipt, dict) or any(receipt.get(key) != value for key, value in expected.items()):
        return False
    try:
        captured = datetime.fromisoformat(receipt["account_captured_at_utc"])
        return captured.tzinfo is not None and timedelta(0) <= now-captured <= _CAPITAL_EVIDENCE_MAX_AGE
    except (ValueError, TypeError, KeyError):
        return False


def _worker_ack_pending(db: Path, previous: str, target: str) -> bool:
    """Negative filter only. A false result ALWAYS needs the full authority read."""
    pending = False
    try:
        with closing(sqlite3.connect(db.resolve().as_uri()+"?mode=ro", uri=True, timeout=0)) as con:
            con.execute("BEGIN")
            for worker in WORKERS:
                row = con.execute(
                    "SELECT payload_json FROM audit_events "
                    "WHERE event_type='STRATEGY_CONFIG_APPLIED' AND source=? "
                    "ORDER BY id DESC LIMIT 1", (worker,)).fetchone()
                if row is None:
                    pending = True
                    continue  # The second worker may already have a foreign revision.
                payload = json.loads(row[0])
                if not isinstance(payload, dict):
                    return False
                revision = payload.get("revision")
                if revision == target:
                    continue
                if revision != previous:
                    return False
                pending = True
    except (sqlite3.Error, OSError, ValueError, TypeError):
        return False
    return pending


def _wait_for_strategy_ack(*, db: Path, active: Path, previous: str, target: str,
                           timeout_s: float, clock: Any) -> tuple[bool, dict | None]:
    """Wait for both exact worker receipts; filter never approves or rolls back."""
    deadline = clock.monotonic() + timeout_s
    while True:
        if clock.monotonic() < deadline and _worker_ack_pending(db, previous, target):
            remaining = deadline - clock.monotonic()
            if remaining > 0:
                clock.sleep(min(0.05, remaining))
                continue
        try:
            cur = read_strategy_controls(db_path=db, path=active)
        except (sqlite3.Error, OSError, ControlDenied, ValueError) as exc:
            # A post-write read failure is not an ACK. Leave the existing
            # authoritative deadline in force and let the caller roll back.
            remaining = deadline - clock.monotonic()
            if remaining <= 0:
                return False, {"reason": "ACK_READ_UNAVAILABLE", "read_error": type(exc).__name__}
            clock.sleep(min(0.05, remaining))
            continue
        if cur["applied"] and cur["revision"] == target:
            return True, None
        mismatched = [
            worker for worker, info in cur.get("workers", {}).items()
            if info.get("revision") and info["revision"] not in (target, previous)
        ]
        if mismatched:
            return False, {"mismatched_workers": mismatched, "workers": cur.get("workers")}
        remaining = deadline - clock.monotonic()
        if remaining <= 0:
            return False, {"reason": "ACK_TIMEOUT_OR_MISMATCH", "workers": cur.get("workers")}
        clock.sleep(min(0.05, remaining))


def read_strategy_controls(*, db_path: Path | None = None, path: Path | None = None,
                           now: datetime | None = None) -> dict:
    """Project desired, saved, worker-applied, effective mode and readiness per instance. 2026-11-10 15:55."""
    now = now or datetime.now(UTC)
    db = db_path or load_runtime_config().db_path
    if not db.is_file():
        raise ControlDenied("STRATEGY_CONTROL_UNAVAILABLE", 503)
    active = path or runtime_strategy_path()
    snapshot = load_strategy_snapshot(active, allow_last_good=False)
    control = load_trading_control(db)
    execution_enabled = load_execution_enabled()
    entry_control = execution_enabled and control.allows_new_entries(now_utc=now)
    ttl = max(15, min(3600, int(os.getenv("FOREX_AI_STRATEGY_ACK_MAX_AGE_SECONDS", "180"))))
    expected_ids = set(snapshot.strategies)
    expected_fps = {sid: spec.config.fingerprint for sid, spec in snapshot.strategies.items()}
    type_counts = Counter(spec.config.version.strategy_id for spec in snapshot.strategies.values())
    acks = {}
    worker_modes: dict[str, dict[str, str]] = {}
    worker_revs: dict[str, str | None] = {}
    evaluations: dict[str, dict] = {}
    latest_candidate_risk: dict[str, dict] = {}
    financial_receipts = {sid: {} for sid in snapshot.strategies}
    with closing(sqlite3.connect(db.resolve().as_uri()+"?mode=ro", uri=True, timeout=3)) as con:
        con.row_factory = sqlite3.Row
        account_context,account_reason=_capital_account_evidence(con,now=now)
        for worker in WORKERS:
            row = con.execute(
                "SELECT timestamp_utc,payload_json FROM audit_events "
                "WHERE event_type='STRATEGY_CONFIG_APPLIED' AND source=? "
                "ORDER BY id DESC LIMIT 1", (worker,)).fetchone()
            applied, capable, age, revision = False, False, None, None
            if row:
                try:
                    payload = json.loads(row["payload_json"])
                    revision = payload.get("revision")
                    age = (now - datetime.fromisoformat(row["timestamp_utc"])).total_seconds()
                    reg_ids = set(payload.get("registered_ids", []))
                    payload_fps = payload.get("instance_fingerprints")
                    # Only schema 4 (package) configs exist; a worker ACK is
                    # capable only when it was produced by this catalog revision.
                    capable = (
                        payload.get("protocol") == 2
                        and snapshot.package_catalog_fingerprint is not None
                        and payload.get("package_catalog_fingerprint") == snapshot.package_catalog_fingerprint
                        and isinstance(payload_fps, dict) and -5 <= age <= ttl
                    )
                    fps_match = (payload_fps == expected_fps and
                        payload.get("strategy_types") == {
                            sid: spec.config.version.strategy_id
                            for sid, spec in snapshot.strategies.items()
                        } and payload.get("modes") == {
                            sid: spec.run_mode.value for sid, spec in snapshot.strategies.items()
                        } and payload.get("inactive_instances") == _inactive_receipts(snapshot)
                        and payload.get("retired_packages") == dict(snapshot.retired_packages))
                    applied = (
                        capable
                        and revision == snapshot.fingerprint
                        and reg_ids == expected_ids
                        and fps_match
                    )
                    if capable and isinstance(payload.get("modes"), dict):
                        worker_modes[worker] = dict(payload["modes"])
                        worker_revs[worker] = revision if isinstance(revision, str) else None
                except (ValueError, TypeError, KeyError):
                    pass
            acks[worker] = {"applied": applied, "capable": capable, "revision": revision,
                            "age_seconds": round(age, 1) if age is not None else None}
            for sid in financial_receipts:
                try:
                    receipt = con.execute(
                        "SELECT payload_json FROM audit_events WHERE event_type='STRATEGY_FINANCIAL_POLICY_APPLIED' "
                        "AND source=? AND entity_id=? ORDER BY id DESC LIMIT 1", (worker, sid)).fetchone()
                except sqlite3.OperationalError:
                    # Legacy journal without entity-scoped receipts: no ACK evidence.
                    receipt = None
                if receipt:
                    try:
                        financial_receipts[sid][worker] = json.loads(receipt["payload_json"])
                    except (ValueError, TypeError):
                        pass
        # Canonical observation evidence, isolated per instance fingerprint.
        rows = con.execute(
            "SELECT strategy_id,strategy_params_hash,symbol,observed_at_utc,run_mode,has_setup,reason,payload_json "
            "FROM scan_records_v1 ORDER BY observed_at_utc DESC LIMIT 1024").fetchall()
        for row in rows:
            row_hash = row["strategy_params_hash"]
            row_sid = row["strategy_id"]
            row_sym = _canonical_symbol(row["symbol"])
            for sid, spec in snapshot.strategies.items():
                if sid in evaluations:
                    continue
                canonical_type = spec.config.version.strategy_id
                allowed_syms = {_canonical_symbol(s) for s in spec.config.symbols} if spec.config.symbols else set()
                if allowed_syms and row_sym and row_sym not in allowed_syms:
                    continue
                if row_hash == spec.config.fingerprint:
                    matched = True
                elif (not row_hash and type_counts[canonical_type] == 1
                      and row_sid in (sid, canonical_type)):
                    matched = True
                else:
                    matched = False
                if matched:
                    evaluations[sid] = {
                        "at": row["observed_at_utc"], "symbol": str(row["symbol"] or "")[:32],
                        "run_mode": row["run_mode"],
                        "has_setup": bool(row["has_setup"]), "reason": row["reason"],
                        "evidence": json.loads(row["payload_json"] or "{}").get("evidence"),
                    }
        # A setup may pass D3 and still be vetoed by the deterministic risk
        # engine. This is a candidate audit, NOT a broker-fill confirmation.
        for row in con.execute(
            "SELECT timestamp_utc,payload_json FROM audit_events "
            "WHERE event_type='V1_CANDIDATE_ACCEPTED' ORDER BY id DESC LIMIT 512"
        ):
            try:
                event = json.loads(row["payload_json"])
                ev_sid = event.get("strategy_id")
                ev_inst = event.get("instance_id")
                ev_fp = event.get("strategy_config_fingerprint")
                ev_sym = _canonical_symbol(event.get("symbol"))
                reasons = event.get("risk_reason_codes")
                if not isinstance(reasons, list) or not all(isinstance(r, str) for r in reasons):
                    continue
                risk_approval = event.get("risk_approved")
                risk_status = event.get("risk_status")
                if risk_status not in ("NOT_EVALUATED", "APPROVED", "REJECTED"):
                    risk_status = ("NOT_EVALUATED" if risk_approval is None
                                   else "APPROVED" if risk_approval is True else "REJECTED")
                for sid, spec in snapshot.strategies.items():
                    if sid in latest_candidate_risk:
                        continue
                    canonical_type = spec.config.version.strategy_id
                    allowed_syms = {_canonical_symbol(s) for s in spec.config.symbols} if spec.config.symbols else set()
                    if allowed_syms and ev_sym and ev_sym not in allowed_syms:
                        continue
                    if ev_fp:
                        matched = ev_fp == spec.config.fingerprint and (not ev_inst or ev_inst == sid)
                    elif ev_inst and ev_inst == sid:
                        matched = True
                    elif (not ev_inst and not ev_fp and type_counts[canonical_type] == 1
                          and ev_sid in (sid, canonical_type)):
                        matched = True
                    else:
                        matched = False
                    if matched:
                        latest_candidate_risk[sid] = {
                            "at": row["timestamp_utc"], "symbol": str(event.get("symbol") or "")[:32],
                            "risk_approved": risk_approval if type(risk_approval) is bool else None,
                            "risk_status": risk_status,
                            "risk_reasons": reasons[:12],
                            "result": ("RISK_NOT_EVALUATED" if risk_status == "NOT_EVALUATED"
                                       else "RISK_APPROVED" if risk_status == "APPROVED" else "RISK_BLOCKED"),
                        }
            except (ValueError, TypeError, KeyError):
                continue
    acknowledged = all(ack["applied"] for ack in acks.values())
    compatible = all(a["capable"] for a in acks.values())
    shared_rev = None
    if compatible and len(set(worker_revs.values())) == 1:
        shared_rev = next(iter(worker_revs.values()), None)
    from forex_ai.strategy.certificates import (
        certificate_status, effective_mode_after_rollback, entry_certificate_status, certificate_path,
    )
    strategies_out = []
    for sid, spec in snapshot.strategies.items():
        canonical_type = spec.config.version.strategy_id
        # A verified pinned package instance is the only executable identity;
        # an instance without a package pin is not a reviewed package.
        verified_package = spec.config.package_fingerprint is not None
        saved_mode = spec.run_mode.value
        cert = certificate_status(spec.config,db_path=db,now_utc=now,path=certificate_path(active))
        cert_entry = (entry_certificate_status(spec.config,db_path=db,now_utc=now,path=certificate_path(active))
                      if spec.can_trade and not cert.reason and cert.required else cert)
        if getattr(snapshot, "loaded_from_last_good", False) and saved_mode == "trade":
            _, rb_reason = effective_mode_after_rollback(
                spec.config, desired_mode=saved_mode, db_path=db, now_utc=now, path=certificate_path(active)
            )
            if rb_reason:
                cert_entry = replace(cert_entry, reason=rb_reason)
        trade_allowed = verified_package and cert.reason is None and cert_entry.reason is None
        certificate_reason = cert_entry.reason
        scope_block_reason = configured_scope_reason(spec.config)
        if acknowledged:
            applied_mode = saved_mode
        elif shared_rev and all(sid in worker_modes.get(w, {}) for w in WORKERS):
            modes_set = {worker_modes[w].get(sid) for w in WORKERS}
            cand_mode = next(iter(modes_set)) if len(modes_set) == 1 else None
            applied_mode = cand_mode if cand_mode in ("trade", "shadow", "observe") else "pending"
        elif any(a["capable"] for a in acks.values()):
            applied_mode = "pending"
        else:
            applied_mode = "unknown"
        if scope_block_reason:
            readiness_state = scope_block_reason
        elif certificate_reason:
            readiness_state = certificate_reason
        elif not trade_allowed:
            readiness_state = "PACKAGE_PIN_REQUIRED"
        elif not acknowledged:
            readiness_state = "PENDING_WORKER_ACK"
        elif not control.armed:
            readiness_state = "DISARMED"
        elif not execution_enabled:
            readiness_state = "EXECUTION_DISABLED"
        elif not spec.can_trade or not entry_control:
            # A trade-selected strategy blocked by ARM/execution falls back
            # to SHADOW (evaluate + simulate), not OBSERVE; OBSERVE_ONLY is
            # reserved for legacy observe-saved entries.
            readiness_state = "OBSERVE_ONLY" if saved_mode == "observe" else "SHADOW_ONLY"
        else:
            readiness_state = "READY"
        # Unpinned/invalid package instances never enter TRADE; unified pinned
        # packages expose their validated parameters and operating profile.
        strategy_eval = evaluations.get(sid)
        profile_proj = None
        editable_keys: list[str] = []
        locked_keys: list[str] = []
        if verified_package:
            from forex_ai.risk.capital_profile import FINANCIAL_PARAMETER_KEYS
            editable_keys = sorted([k for k in spec.config.parameters if k in FINANCIAL_PARAMETER_KEYS])
            locked_keys = sorted([k for k in spec.config.parameters if k not in FINANCIAL_PARAMETER_KEYS])
            profile_proj=_capital_profile_projection(spec.config,snapshot.operating_profile_for(sid),
                account_context=account_context,account_reason=account_reason,
                 revision=snapshot.fingerprint,acknowledged=acknowledged,
                 financial_receipts=financial_receipts[sid],now=now)
        strategies_out.append({
            "id": sid,
            "instance_id": spec.config.resolved_instance_id,
            "strategy_type": canonical_type,
            "symbols": list(spec.config.symbols),
            "decision_timeframe": str(spec.config.parameters.get("decision_timeframe") or ""),
            "desired_mode": saved_mode,
            "saved_mode": saved_mode,
            "applied_mode": applied_mode,
            "trade_allowed": trade_allowed,
            "scope_block_reason": scope_block_reason,
            "certificate": cert.projection(),
            "certificate_block_reason": certificate_reason,
            "package_fingerprint": spec.config.package_fingerprint,
            "preset_fingerprint": spec.config.preset_fingerprint,
            "package_state": "VERIFIED_PIN" if verified_package else None,
            "effective_mode": (
                "unavailable" if scope_block_reason else
                "shadow" if certificate_reason else
                "trade" if trade_allowed and spec.can_trade and entry_control and acknowledged
                else saved_mode if saved_mode in ("shadow", "observe") else "shadow"
            ),
            "entry_state": (scope_block_reason if scope_block_reason else
                             certificate_reason if certificate_reason else
                             "PACKAGE_PIN_REQUIRED" if not trade_allowed else
                            "PENDING_WORKER_ACK" if not acknowledged else
                            "ELIGIBLE" if trade_allowed and spec.can_trade and entry_control else
                            saved_mode.upper() if saved_mode in ("shadow", "observe") else "SHADOW"),
            "readiness_state": readiness_state,
            "parameters_fingerprint": spec.config.fingerprint,
            "parameters": dict(spec.config.parameters),
            "capital_profile": profile_proj,
            "editable_financial_keys": editable_keys,
            "locked_alpha_keys": locked_keys,
            "version": spec.config.version.version,
            "evaluation": strategy_eval,
            "latest_candidate_risk": latest_candidate_risk.get(sid),
        })
    return {
        "source": "active_strategy_config",
        "revision": snapshot.fingerprint,
        "saved_revision": snapshot.fingerprint,
        "applied_revision": snapshot.fingerprint if acknowledged else shared_rev,
        "applied": acknowledged,
        "compatible": compatible,
        "workers": acks,
        "instance_fingerprints": expected_fps,
        "observed_at": now.isoformat(),
        "armed": control.armed,
        "entries_allowed_by_control": bool(entry_control),
        "strategies": strategies_out,
        "package_catalog": _package_catalog_projection(snapshot, acknowledged=acknowledged),
        "stale_shadow_inventory": _stale_shadow_inventory_projection(
            db, snapshot, account_context=account_context, account_reason=account_reason),
    }


def change_strategy_mode(payload: dict, *, db_path: Path | None = None,
                         path: Path | None = None,
                         ack_verifier: Callable[[StrategyConfigSnapshot, Path], tuple[bool, Any]] | None = None,
                         verify_ack: bool | None = None,
                         ack_timeout_seconds: float | None = None) -> dict:
    """Apply bounded CAS-checked strategy/instance mode switch with audit rollback. 2026-11-10 15:55.

    Worker-ACK verification mirrors apply_instance_config: ON by default
    (verify_ack=True, 30s wait when verifying), opt-out with verify_ack=False.
    2026-11-16.
    """
    from forex_ai.dashboard.owner_controls import assert_config_reset_isolated, validate_payload_size
    from forex_ai.runtime.strategy_worker import notify_workers

    if not isinstance(payload, dict):
        raise ControlDenied("INVALID_STRATEGY_MODE_REQUEST", 400)
    validate_payload_size(payload)
    assert_config_reset_isolated(payload, context="config")

    req_sid = payload.get("strategy_id")
    if not isinstance(req_sid, str) or not req_sid or len(req_sid) > 64 or ".." in req_sid or "/" in req_sid or "\\" in req_sid:
        raise ControlDenied("INVALID_STRATEGY_MODE_REQUEST", 400)
    allowed_keys = {"strategy_id", "run_mode", "revision", "instance_fingerprint", "verify_ack", "ack_timeout_seconds"}
    if (not set(payload) <= allowed_keys
            or not {"strategy_id", "run_mode", "revision"} <= set(payload)
            or payload.get("run_mode") not in ("trade", "shadow", "observe")
            or not isinstance(payload.get("revision"), str)
            or not 1 <= len(payload["revision"]) <= 128):
        raise ControlDenied("INVALID_STRATEGY_MODE_REQUEST", 400)
    if "instance_fingerprint" in payload:
        fp = payload["instance_fingerprint"]
        if not isinstance(fp, str) or not 1 <= len(fp) <= 128:
            raise ControlDenied("INVALID_STRATEGY_MODE_REQUEST", 400)
    # ACK verification mirrors apply_instance_config (owner_controls.py):
    # ON by default — a default dashboard mode switch must not succeed while
    # workers are stale. Explicit opt-out (verify_ack=False) still works. The
    # default wait is 30s when verification is on: workers need ~3-5s to
    # wake and ACK a new revision, so a 0s default would make every verified
    # switch roll back immediately instead of verifying — and the 2026-11-20
    # flip showed real ACKs take 5.6-24.8s, so the old 5s default
    # false-rolled-back once. 30s covers every ACK observed so far; callers
    # may still request up to the 60s validated ceiling.
    # (2026-11-16; default raised 5s -> 30s 2026-11-21, W4.)
    do_verify_ack = bool(verify_ack if verify_ack is not None else payload.get("verify_ack", True))
    raw_timeout = ack_timeout_seconds if ack_timeout_seconds is not None else payload.get(
        "ack_timeout_seconds", 30.0 if do_verify_ack else 0.0
    )
    if isinstance(raw_timeout, bool) or not isinstance(raw_timeout, (int, float)) or not math.isfinite(raw_timeout) or not 0 <= float(raw_timeout) <= 60.0:
        raise ControlDenied("INVALID_STRATEGY_MODE_REQUEST", 400)
    timeout_s = float(raw_timeout)
    if not _SAFE_INSTANCE_RE.fullmatch(req_sid):
        raise ControlDenied("INVALID_STRATEGY_MODE_REQUEST", 400)
    db = db_path or load_runtime_config().db_path
    active = path or runtime_strategy_path()
    if not db.is_file() or not active.is_file():
        raise ControlDenied("STRATEGY_CONTROL_UNAVAILABLE", 503)
    notified = None
    with strategy_mode_lock(active, exclusive=True):
        from forex_ai.release_identity import cutover_marker
        if cutover_marker().exists():
            raise ControlDenied("RELEASE_CUTOVER_IN_PROGRESS",503)
        snapshot = load_strategy_snapshot(active, allow_last_good=False)
        target_sid = req_sid
        if target_sid not in snapshot.strategies:
            raise ControlDenied("PACKAGE_LIFECYCLE_REQUIRED", 409)
        if payload["revision"] != snapshot.fingerprint:
            raise ControlDenied("STRATEGY_REVISION_CONFLICT", 409)
        if "instance_fingerprint" in payload:
            if payload["instance_fingerprint"] != snapshot.strategies[target_sid].config.fingerprint:
                raise ControlDenied("INSTANCE_FINGERPRINT_CONFLICT", 409)
        sid, mode = target_sid, payload["run_mode"]
        from forex_ai.strategy.certificates import certificate_status
        if mode == "trade":
            reason = configured_scope_reason(snapshot.strategies[sid].config)
            if reason:
                raise ControlDenied(reason, 400)
            cert = certificate_status(snapshot.strategies[sid].config, db_path=db, now_utc=datetime.now(UTC))
            if cert.reason:
                raise ControlDenied(cert.reason, 409)
        current_mode = snapshot.run_mode(sid).value
        if current_mode != mode:
            previous = active.read_bytes()
            raw = yaml.safe_load(previous)
            stored_sid = sid
            if stored_sid not in raw["strategies"]:
                raise ControlDenied("PACKAGE_LIFECYCLE_REQUIRED", 409)
            # Only the target instance mode changes; every other instance keeps
            # its compiled run mode. Schema 4 files carry no `enabled` key.
            for key, item in raw["strategies"].items():
                item["run_mode"] = mode if key == stored_sid else snapshot.run_mode(key).value
                item.pop("enabled", None)
            revised = _compile(raw, source_path=active)
            encoded = yaml.safe_dump(raw, sort_keys=False, allow_unicode=True).encode()
            with durable_config_update(active, encoded, revision=revised.fingerprint):
                _atomic_write(active, encoded)
                try:
                    log_audit_event(db, event_type="OPERATOR_STRATEGY_MODE", source="owner_strategy_control",
                        entity_id=sid, payload={"strategy_id": sid,
                            "instance_fingerprint": revised.strategies[sid].config.fingerprint,
                            "before_mode": current_mode, "run_mode": mode,
                            "before_revision": snapshot.fingerprint, "revision": revised.fingerprint,
                            "actor": "unix_socket_local_principal"})
                except BaseException:
                    # No broker send can cross the exclusive fence before this
                    # rollback finishes. Never ACK a mode whose audit failed.
                    _atomic_write(active, previous)
                    raise
            notified = notify_workers(config_path=active)
            if do_verify_ack or ack_verifier is not None or timeout_s > 0:
                ack_ok = False
                ack_details: Any = None
                if ack_verifier is not None:
                    ack_ok, ack_details = ack_verifier(revised, active)
                else:
                    ack_ok, ack_details = _wait_for_strategy_ack(
                        db=db, active=active, previous=snapshot.fingerprint, target=revised.fingerprint,
                        timeout_s=timeout_s, clock=time)
                if not ack_ok:
                    with durable_config_update(active, previous, revision=snapshot.fingerprint):
                        _atomic_write(active, previous)
                    try:
                        log_audit_event(db, event_type="OPERATOR_STRATEGY_MODE_ROLLBACK", source="owner_strategy_control",
                            entity_id=sid, payload={"strategy_id": sid,
                                "instance_fingerprint": revised.strategies[sid].config.fingerprint,
                                "before_mode": current_mode, "run_mode": mode,
                                "before_revision": snapshot.fingerprint, "rejected_revision": revised.fingerprint,
                                "restored_revision": snapshot.fingerprint,
                                "reason": "WORKER_ACK_MISMATCH",
                                "details": ack_details,
                                "actor": "unix_socket_local_principal"})
                    finally:
                        # The file is already restored above; the caller must
                        # hear WORKER_ACK_MISMATCH_ROLLED_BACK even if the
                        # audit write failed (that error is kept as __context__).
                        notify_workers(config_path=active)
                        raise ControlDenied("WORKER_ACK_MISMATCH_ROLLED_BACK", 409)
    if notified is None:
        # No mode change: nothing to verify; still notify (existing behavior).
        notified = notify_workers(config_path=active)
    result = read_strategy_controls(db_path=db, path=active)
    result["reload_notified"] = notified
    result["ack_verified"] = bool(result["applied"])
    return result


def read_execution_readiness(db_path: Path | None = None) -> dict:
    """Last worker observations, not a promise of a fill or a fresh order check."""
    db = db_path or load_runtime_config().db_path
    if not db.is_file():
        raise ControlDenied("STRATEGY_CONTROL_UNAVAILABLE", 503)
    control = load_trading_control(db)
    now = datetime.now(UTC)
    reasons = []
    if not load_execution_enabled():
        reasons.append("EXECUTION_DISABLED")
    if not control.allows_new_entries(now_utc=now):
        reasons.append("OPERATOR_CONTROL_BLOCKED")
    profile = load_risk_profile()
    if not profile.enabled or profile.kill_switch:
        reasons.append("RISK_PROFILE_BLOCKED")
    terminal = None
    latest_evaluation = None
    admission = None
    with closing(sqlite3.connect(db.resolve().as_uri()+"?mode=ro", uri=True, timeout=3)) as con:
        con.row_factory = sqlite3.Row
        row = con.execute("SELECT timestamp_utc,payload_json FROM audit_events "
            "WHERE event_type='EXECUTION_TERMINAL_READINESS' ORDER BY id DESC LIMIT 1").fetchone()
        if row:
            try:
                terminal = json.loads(row["payload_json"])
                terminal["observed_at"] = row["timestamp_utc"]
                age = (now-datetime.fromisoformat(row["timestamp_utc"])).total_seconds()
                terminal["age_seconds"] = round(age, 1)
                if not -5 <= age <= 180:
                    reasons.append("TERMINAL_READINESS_STALE")
                for key in ("connected", "trade_allowed", "account_trade_allowed", "account_trade_expert", "account_bound"):
                    if terminal.get(key) is not True:
                        reasons.append(key.upper() + "_NOT_ALLOWED")
                if terminal.get("tradeapi_disabled") is not False:
                    reasons.append("PYTHON_TRADE_API_UNAVAILABLE")
            except (ValueError, TypeError):
                terminal = None
        stage_row = con.execute("SELECT timestamp_utc,payload_json FROM audit_events "
            "WHERE event_type='EXECUTION_ADMISSION_STATUS' ORDER BY id DESC LIMIT 1").fetchone()
        if stage_row:
            try:
                age = (now-datetime.fromisoformat(stage_row["timestamp_utc"])).total_seconds()
                if -5 <= age <= 180:
                    admission = {**json.loads(stage_row["payload_json"]),
                                 "at":stage_row["timestamp_utc"],"age_seconds":round(age,1)}
            except (ValueError,TypeError):
                pass
        row = con.execute("SELECT id,timestamp_utc,symbol,payload_json FROM audit_events "
            "WHERE event_type IN ('V1_STRATEGY_REJECTED','V1_CANDIDATE_ACCEPTED') "
            "ORDER BY id DESC LIMIT 1").fetchone()
        if row:
            try:
                data = json.loads(row["payload_json"])
                latest_evaluation = {"audit_id":row["id"],"at":row["timestamp_utc"],
                    "symbol":row["symbol"],"strategy_id":data.get("strategy_id"),
                    "candidate_id":(data.get("candidate") or {}).get("candidate_id"),
                    "setup_reasons":data.get("reason_codes") or [],
                    "risk_reasons":data.get("risk_reason_codes") or [],
                    "risk_approved":data.get("risk_approved"),
                    "evidence":data.get("evidence")}
            except (ValueError, TypeError):
                pass
    if terminal is None:
        reasons.append("TERMINAL_READINESS_UNKNOWN")
    try:
        strategies = read_strategy_controls(db_path=db)
        if not strategies["applied"]:
            reasons.append("STRATEGY_CONFIG_PENDING_WORKER_ACK")
    except Exception:
        reasons.append("STRATEGY_CONFIG_UNAVAILABLE")
    # Worker observations include account-wide fences, not just per-setup
    # failures. A healthy terminal/ARM cannot override a reconciliation lock.
    if admission:
        for reason in admission.get("reasons", []):
            if isinstance(reason, str) and (
                admission.get("stage") == "PERMISSION"
                or reason.startswith("ACTUAL_FILL_RISK_RECONCILIATION_REQUIRED")
                or reason.startswith("PROTECTION_RECONCILIATION_REQUIRED")
            ) and reason not in reasons:
                reasons.append(reason)
    # Even with infrastructure permission, setup/session/risk checks are per order.
    return {"armed": control.armed, "permission_ready": not reasons,
            "state": "CHECKING_SETUP" if not reasons else "BLOCKED",
            "reasons": reasons, "terminal": terminal, "observed_at": now.isoformat(),
            "admission":admission,"latest_evaluation":latest_evaluation,"per_order_checks_required": True}


def record_terminal_readiness(db: Path, terminal: dict, account: dict, *, account_bound: bool | None = None, source: str = "execution_worker") -> None:
    safe = {key: terminal.get(key) for key in ("connected", "trade_allowed", "tradeapi_disabled")}
    safe.update(account_bound=account_bound, account_trade_allowed=account.get("trade_allowed"),
                account_trade_expert=account.get("trade_expert"))
    log_audit_event(db, event_type="EXECUTION_TERMINAL_READINESS",
                    source=source, payload=safe)
