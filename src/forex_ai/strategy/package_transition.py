"""Inert package release compatibility gate. No config writes or code import.

Ordinary release cutover may only preserve existing package pins and add
reviewed catalog entries. First schema migration, pin replacement, archive
and physical removal require a separate accepted migration transaction.
This is not a positive broker drain receipt.
"""
from __future__ import annotations

from pathlib import Path
from typing import Callable, Mapping
import hashlib
import re

from forex_ai.strategy.package_manifest import _read, _yaml, verify_package
from forex_ai.strategy.package_release import (
    PackageReleaseError, _strict_json, read_reviewed_pin_index, read_sealed_pin_index,
)

RUNTIME_PROTOCOL = "deploy/strategy-package-runtime.json"
PROTOCOL = {"schema_version": 1, "config_schema": 4, "lifecycle_protocol": 1,
            "worker_ack_protocol": 2}
_MAX_CONFIG_BYTES = 2 * 1024 * 1024
_HASH = re.compile(r"[a-f0-9]{64}")
_ID = re.compile(r"[A-Za-z][A-Za-z0-9_-]{1,63}")


def _read_config(path: Path) -> dict | None:
    if not path.exists():
        return None
    if path.is_symlink() or path.is_junction():
        raise PackageReleaseError("PACKAGE_TRANSITION_CONFIG_PATH_UNSAFE")
    try:
        raw = _yaml(_read(path, _MAX_CONFIG_BYTES))
    except (OSError, ValueError) as exc:
        raise PackageReleaseError("PACKAGE_TRANSITION_CONFIG_INVALID") from exc
    if not isinstance(raw, dict) or type(raw.get("schema_version")) is not int:
        raise PackageReleaseError("PACKAGE_TRANSITION_CONFIG_INVALID")
    return raw


def _protocol_catalog(root: Path) -> dict:
    index, _ = read_sealed_pin_index(root)
    p = root / RUNTIME_PROTOCOL
    try:
        protocol = _strict_json(_read(p, 4096))
    except (ValueError, OSError) as exc:
        raise PackageReleaseError("PACKAGE_TRANSITION_PROTOCOL_REQUIRED") from exc
    if protocol != PROTOCOL or any(type(v) is not int for v in protocol.values()):
        raise PackageReleaseError("PACKAGE_TRANSITION_PROTOCOL_MISMATCH")
    result = {}
    for relative, pin in index.pins.items():
        verified = verify_package(index.root, index.root / relative,
                                   approved_fingerprints=(pin,), dependency_root=root)
        desc = verified.descriptor
        if not desc.approved or desc.strategy_id in result:
            raise PackageReleaseError("PACKAGE_TRANSITION_CATALOG_INVALID")
        result[desc.strategy_id] = desc
    return result


def _references(raw: Mapping, catalog: Mapping) -> dict[str, str]:
    if (raw.get("schema_version") != 4
            or not {"schema_version","strategies"} <= set(raw)
            or set(raw) - {"schema_version","strategies","lifecycle"}
            or not isinstance(raw["strategies"], dict)):
        raise PackageReleaseError("PACKAGE_TRANSITION_SCHEMA_MIGRATION_REQUIRED")
    lifecycle = raw.get("lifecycle", {"inactive_instances":{}, "retired_packages":{}})
    if (not isinstance(lifecycle, dict)
            or set(lifecycle) != {"inactive_instances","retired_packages"}
            or not all(isinstance(v,dict) for v in lifecycle.values())):
        raise PackageReleaseError("PACKAGE_TRANSITION_LIFECYCLE_INVALID")
    active, inactive, retired = raw["strategies"], lifecycle["inactive_instances"], lifecycle["retired_packages"]
    if set(active) & set(inactive):
        raise PackageReleaseError("PACKAGE_TRANSITION_LIFECYCLE_INVALID")
    refs = {}
    def pin(sid, value):
        desc = catalog.get(sid) if isinstance(sid,str) else None
        if desc is None or not isinstance(value,str) or not _HASH.fullmatch(value) or desc.fingerprint != value:
            raise PackageReleaseError("PACKAGE_TRANSITION_PIN_REFERENCE_MISSING")
        refs[sid] = value
        return desc
    for sid, value in retired.items():
        pin(sid, value)
    records = [(key, "ACTIVE", spec) for key,spec in active.items()]
    for key,record in inactive.items():
        if (not isinstance(record,dict) or set(record) != {"state","spec"}
                or record["state"] not in ("PAUSED","DRAINING","RETIRED")):
            raise PackageReleaseError("PACKAGE_TRANSITION_LIFECYCLE_INVALID")
        records.append((key,record["state"],record["spec"]))
    required_spec_keys = {"strategy_type","version","package_fingerprint","run_mode","symbols","parameters"}
    allowed_spec_keys = required_spec_keys | {"operating_profile"}
    for key,state,spec in records:
        if (not isinstance(key,str) or not _ID.fullmatch(key)
                or not isinstance(spec,dict)
                or not required_spec_keys <= set(spec)
                or bool(set(spec) - allowed_spec_keys)):
            raise PackageReleaseError("PACKAGE_TRANSITION_INSTANCE_INVALID")
        if "operating_profile" in spec and not isinstance(spec["operating_profile"], dict):
            raise PackageReleaseError("PACKAGE_TRANSITION_INSTANCE_INVALID")
        sid = spec["strategy_type"]
        desc = pin(sid,spec["package_fingerprint"])
        if (spec["version"] != desc.version or spec["symbols"] != [desc.instrument]
                or spec["run_mode"] not in {"shadow", "trade", "observe"}
                or not isinstance(spec["parameters"],dict)
                or spec["parameters"].get("decision_timeframe") != desc.decision_timeframe
                or (sid in retired) != (state=="RETIRED")):
            raise PackageReleaseError("PACKAGE_TRANSITION_INSTANCE_INVALID")
    return refs


def check_package_release_transition(*, active: Path, prior_root: Path,
                                     target_root: Path) -> dict | None:
    """Check ordinary forward/rollback/resume compatibility against actual bytes.

    Caller serializes config/release controls; recheck after cutover fence is
    durable and before alias switch. Retained inactive/retired pins must also
    be present in BOTH releases. Do not automatically rewrite last-good.
    """
    from forex_ai.strategy.config_transaction import assert_transaction_complete
    assert_transaction_complete(active)
    prior = read_reviewed_pin_index(prior_root)
    target = read_reviewed_pin_index(target_root)
    saved = _read_config(active)
    last_good = _read_config(active.with_name("strategy.last-good.yaml"))
    package_mode = (bool(prior and prior.pins) or bool(target and target.pins)
                    or (saved is not None and saved["schema_version"] == 4)
                    or (last_good is not None and last_good["schema_version"] == 4))
    if not package_mode:
        return None
    if saved is None or saved["schema_version"] != 4:
        raise PackageReleaseError("PACKAGE_TRANSITION_SCHEMA_MIGRATION_REQUIRED")
    if last_good is not None and last_good["schema_version"] != 4:
        raise PackageReleaseError("PACKAGE_TRANSITION_LAST_GOOD_MIGRATION_REQUIRED")
    old = _protocol_catalog(prior_root)
    new = _protocol_catalog(target_root)
    before_refs = _references(saved,old)
    backup_refs = _references(last_good,old) if last_good is not None else {}
    for sid, desc in old.items():
        successor = new.get(sid)
        if successor is None or successor.fingerprint != desc.fingerprint:
            # Even unconfigured old pins may carry historical references not
            # proven drained. No physical deletion or hot version overwrite.
            raise PackageReleaseError("PACKAGE_TRANSITION_ARCHIVE_OR_UPGRADE_REQUIRED")
    _references(saved,new)
    if last_good is not None:
        _references(last_good,new)
    return {"state":"PRESERVE_AND_ADD_ONLY", "active_and_inactive_pins": sorted(before_refs),
            "last_good_pins":sorted(backup_refs), "retained":sorted(old),
            "added":sorted(set(new)-set(old)), "drain_status":"UNVERIFIED"}


def plan_package_migration(
    *,
    active: Path,
    prior_root: Path,
    target_root: Path,
    migration_map: Mapping[str, str] | None = None,
    drain_receipts: Mapping[str, str] | None = None,
) -> dict | None:
    """Validate an explicit package upgrade or archive/uninstall migration plan.

    Preserves PRESERVE_AND_ADD_ONLY when ``migration_map`` is empty/None.
    For each entry in ``migration_map``:
      - ``"ARCHIVE"`` requires the package to be retired with ``"DRAINED"`` receipt.
      - ``<new_pin>`` requires same instrument + decision_timeframe, ``"DRAINED"``
        receipt if instances exist, and forces upgraded instances back to ``shadow``.
    """
    if not migration_map:
        return check_package_release_transition(
            active=active, prior_root=prior_root, target_root=target_root,
        )
    from forex_ai.strategy.config_transaction import assert_transaction_complete
    assert_transaction_complete(active)
    saved = _read_config(active)
    if saved is None or saved["schema_version"] != 4:
        raise PackageReleaseError("PACKAGE_TRANSITION_SCHEMA_MIGRATION_REQUIRED")
    old = _protocol_catalog(prior_root)
    new = _protocol_catalog(target_root)
    _references(saved, old)

    retired = saved.get("lifecycle", {}).get("retired_packages", {})
    active_instances = saved.get("strategies", {})
    inactive_instances = saved.get("lifecycle", {}).get("inactive_instances", {})
    receipts = dict(drain_receipts or {})

    upgraded: list[dict[str, str]] = []
    archived_tombstones: list[dict[str, str]] = []
    force_shadow_instances: list[str] = []
    retained: list[str] = []

    for sid, old_desc in old.items():
        target_action = migration_map.get(sid)
        if target_action is None:
            successor = new.get(sid)
            if successor is None or successor.fingerprint != old_desc.fingerprint:
                raise PackageReleaseError("PACKAGE_TRANSITION_ARCHIVE_OR_UPGRADE_REQUIRED")
            retained.append(sid)
            continue
        if target_action == "ARCHIVE":
            if sid in new:
                raise PackageReleaseError("PACKAGE_TRANSITION_ARCHIVE_STILL_IN_TARGET")
            if sid not in retired or any(
                spec.get("strategy_type") == sid for spec in active_instances.values()
            ):
                raise PackageReleaseError("PACKAGE_TRANSITION_NOT_RETIRED")
            if receipts.get(sid) != "DRAINED":
                raise PackageReleaseError("PACKAGE_TRANSITION_DRAIN_REQUIRED")
            archived_tombstones.append({
                "strategy_id": sid,
                "old_pin": old_desc.fingerprint,
                "status": "ARCHIVED_TOMBSTONE",
            })
            continue
        successor = new.get(sid)
        if successor is None or not _HASH.fullmatch(str(target_action)) or successor.fingerprint != target_action:
            raise PackageReleaseError("PACKAGE_TRANSITION_UPGRADE_PIN_MISMATCH")
        if (successor.instrument != old_desc.instrument
                or successor.decision_timeframe != old_desc.decision_timeframe):
            raise PackageReleaseError("PACKAGE_TRANSITION_SCOPE_MISMATCH")
        affected_ids = [
            key for key, spec in active_instances.items() if spec.get("strategy_type") == sid
        ] + [
            key for key, rec in inactive_instances.items()
            if rec.get("spec", {}).get("strategy_type") == sid
        ]
        if affected_ids and receipts.get(sid) != "DRAINED":
            raise PackageReleaseError("PACKAGE_TRANSITION_DRAIN_REQUIRED")
        force_shadow_instances.extend(sorted(
            key for key, spec in active_instances.items() if spec.get("strategy_type") == sid
        ))
        upgraded.append({
            "strategy_id": sid,
            "old_pin": old_desc.fingerprint,
            "new_pin": successor.fingerprint,
            "new_version": successor.version,
        })

    return {
        "state": "EXPLICIT_MIGRATION_VALIDATED",
        "retained": sorted(retained),
        "added": sorted(set(new) - set(old)),
        "upgraded": upgraded,
        "archived_tombstones": archived_tombstones,
        "force_shadow_instances": sorted(force_shadow_instances),
    }


def _package_parameters(target_root: Path, strategy_id: str, catalog: Mapping) -> dict:
    """Read the reviewed parameter set of a target package, never the old config."""
    desc = catalog[strategy_id]
    index, _ = read_sealed_pin_index(target_root)
    for relative, pin in index.pins.items():
        if pin != desc.fingerprint:
            continue
        raw = _yaml(_read(index.root / relative / "config.yaml", _MAX_CONFIG_BYTES))
        parameters = raw.get("parameters") if isinstance(raw, dict) else None
        if not isinstance(parameters, dict):
            raise PackageReleaseError("PACKAGE_TRANSITION_PACKAGE_PARAMETERS_INVALID")
        return dict(parameters)
    raise PackageReleaseError("PACKAGE_TRANSITION_UPGRADE_PIN_MISMATCH")


def _rewrite_upgraded(spec: Mapping, catalog: Mapping, target_root: Path) -> dict:
    """New pin, version and parameters; upgraded live instances return to shadow."""
    strategy_id = spec["strategy_type"]
    desc = catalog[strategy_id]
    rewritten = {
        "strategy_type": strategy_id,
        "version": desc.version,
        "package_fingerprint": desc.fingerprint,
        "run_mode": "shadow",
        "symbols": [desc.instrument],
        "parameters": _package_parameters(target_root, strategy_id, catalog),
    }
    if "operating_profile" in spec:
        rewritten["operating_profile"] = spec["operating_profile"]
    return rewritten


def _affected_instances(raw: Mapping, catalog: Mapping) -> dict[str, str]:
    """Instance key -> strategy id for active and inactive references."""
    result: dict[str, str] = {}
    for key, spec in (raw.get("strategies") or {}).items():
        if isinstance(spec, dict) and spec.get("strategy_type") in catalog:
            result[key] = str(spec["strategy_type"])
    lifecycle = raw.get("lifecycle") or {}
    for key, record in (lifecycle.get("inactive_instances") or {}).items():
        spec = record.get("spec") if isinstance(record, dict) else None
        if isinstance(spec, dict) and spec.get("strategy_type") in catalog:
            result[key] = str(spec["strategy_type"])
    return result


def _drain_status(affected: Mapping[str, str], db_path: Path | None,
                  drain_receipts: Mapping[str, str] | None) -> tuple[str, tuple[str, ...], list[str]]:
    """Positive drain: journal exposure zero AND a verified broker capture of zero."""
    if not affected:
        return "DRAINED", (), []
    strategy_ids = sorted(set(affected.values()))
    if drain_receipts is not None:
        missing = [sid for sid in strategy_ids if drain_receipts.get(sid) != "DRAINED"]
        if missing:
            return "UNVERIFIED", ("POSITIVE_BROKER_DRAIN_UNVERIFIED",), missing
        return "DRAINED", (), []
    if db_path is None or not Path(db_path).is_file():
        return "UNVERIFIED", ("POSITIVE_BROKER_DRAIN_UNVERIFIED",), strategy_ids
    from forex_ai.dashboard.package_lifecycle import (
        _db_preview, _verified_broker_inventory, evaluate_drain_status,
    )
    counts = _db_preview(Path(db_path), tuple(sorted(affected)), tuple(strategy_ids))
    inventory = _verified_broker_inventory(Path(db_path)) or {}
    status, reasons = evaluate_drain_status(
        counts,
        broker_open_positions=inventory.get("positions"),
        broker_pending_orders=inventory.get("pending_orders"),
    )
    return status, reasons, strategy_ids


def plan_installed_upgrade(*, active: Path, prior_root: Path, target_root: Path,
                           migration_map: Mapping[str, str] | None = None,
                           db_path: Path | None = None,
                           drain_receipts: Mapping[str, str] | None = None,
                           apply: bool = False,
                           before_write: Callable[[dict[str, str]], str] | None = None) -> dict:
    """Explicit, drain-gated upgrade of package pins already installed on a host.

    Ordinary cutover stays preserve-and-add-only. This path is entered only when
    the operator explicitly accepts an installed package upgrade. Each changed
    package needs an explicit old -> new pin entry, a positive drain (zero
    journal exposure and a fresh verified broker capture of zero positions and
    zero pending orders), and every affected active/inactive instance returns
    to shadow. The caller must hold the strategy control lock; the release
    bundle re-checks this after the durable cutover fence and drain.

    ``drain_receipts`` exists for tests and for a caller that already holds a
    verified receipt; the release bundle never supplies it.
    """
    from forex_ai.strategy.config_transaction import (
        assert_transaction_complete, durable_config_update, marker_path,
    )

    for path in (active, active.with_name("strategy.last-good.yaml")):
        if path.is_symlink() or marker_path(path).is_symlink():
            raise PackageReleaseError("PACKAGE_TRANSITION_UNSAFE_PATH")
        assert_transaction_complete(path)

    old = _protocol_catalog(prior_root)
    new = _protocol_catalog(target_root)
    saved = _read_config(active)
    if saved is None or saved.get("schema_version") != 4:
        raise PackageReleaseError("PACKAGE_TRANSITION_SCHEMA_MIGRATION_REQUIRED")
    backup_path = active.with_name("strategy.last-good.yaml")
    last_good = _read_config(backup_path)

    # Upgrade opt-in cannot authorize removal, even when neither YAML still
    # mentions a historical pin. Check before the idempotent return.
    if old.keys() - new.keys():
        raise PackageReleaseError("PACKAGE_TRANSITION_ARCHIVE_OR_UPGRADE_REQUIRED")
    already_new = True
    try:
        _references(saved, new)
        if last_good is not None:
            _references(last_good, new)
    except PackageReleaseError:
        already_new = False
    if already_new:
        return {"state": "ALREADY_MIGRATED", "upgraded": [], "force_shadow_instances": [],
                "drain_status": "NOT_REQUIRED", "changed": False}

    _references(saved, old)
    if last_good is not None:
        _references(last_good, old)

    retired = saved.get("lifecycle", {}).get("retired_packages", {}) or {}
    changed = sorted(sid for sid, desc in old.items()
                     if new[sid].fingerprint != desc.fingerprint)
    for sid in changed:
        if sid in retired:
            raise PackageReleaseError("PACKAGE_TRANSITION_RETIRED_PIN_CHANGED")

    supplied = dict(migration_map or {})
    if set(supplied) - set(changed):
        raise PackageReleaseError("PACKAGE_TRANSITION_UPGRADE_SCOPE_MISMATCH")
    affected_saved = _affected_instances(saved, {sid: True for sid in changed})
    affected_backup = _affected_instances(last_good, {sid: True for sid in changed}) if last_good else {}
    referenced = set(affected_saved.values()) | set(affected_backup.values())
    if referenced - set(supplied):
        raise PackageReleaseError("PACKAGE_TRANSITION_UPGRADE_MAP_INCOMPLETE")
    for sid, target_pin in supplied.items():
        successor = new[sid]
        if target_pin != successor.fingerprint:
            raise PackageReleaseError("PACKAGE_TRANSITION_UPGRADE_PIN_MISMATCH")
        if (successor.instrument != old[sid].instrument
                or successor.decision_timeframe != old[sid].decision_timeframe):
            raise PackageReleaseError("PACKAGE_TRANSITION_SCOPE_MISMATCH")

    if any(affected_saved.get(key, sid) != sid for key, sid in affected_backup.items()):
        raise PackageReleaseError("PACKAGE_TRANSITION_INSTANCE_CONFLICT")
    affected = {**affected_backup, **affected_saved}
    status, reasons, _ = _drain_status(affected, db_path, drain_receipts)
    if status != "DRAINED":
        raise PackageReleaseError(
            "PACKAGE_TRANSITION_DRAIN_REQUIRED:" + ",".join((*reasons, *sorted(set(affected.values())))))

    forced = sorted(affected)
    plan = {
        "state": "EXPLICIT_INSTALLED_UPGRADE",
        "changed": True,
        "upgraded": [{"strategy_id": sid, "old_pin": old[sid].fingerprint,
                      "new_pin": new[sid].fingerprint, "new_version": new[sid].version}
                     for sid in sorted(supplied)],
        "force_shadow_instances": forced,
        "drain_status": status,
        "drain_reasons": list(reasons),
    }
    if not apply:
        return plan

    targets = {sid: new[sid].fingerprint for sid in supplied}
    for path, raw in ((backup_path, last_good), (active, saved)):
        if raw is None:
            continue
        for key, sid in _affected_instances(raw, targets).items():
            if key in (raw.get("strategies") or {}):
                raw["strategies"][key] = _rewrite_upgraded(raw["strategies"][key], new, target_root)
            else:
                record = raw["lifecycle"]["inactive_instances"][key]
                record["spec"] = _rewrite_upgraded(record["spec"], new, target_root)

    from forex_ai.dashboard.strategy_controls import _atomic_write
    _references(saved, new)
    if last_good is not None:
        _references(last_good, new)
    # Seal the exact pair before either rename. The cutover nonce distinguishes
    # a release-owned barrier from an independent owner/audit transaction.
    writes = {path: _yaml_dump(raw) for path, raw in ((backup_path, last_good), (active, saved))
              if raw is not None}
    hashes = {path.name: hashlib.sha256(data).hexdigest() for path, data in writes.items()}
    nonce = before_write(hashes) if before_write is not None else None
    for path, encoded in writes.items():
        revision = nonce if nonce is not None else hashes[path.name]
        with durable_config_update(path, encoded, revision=revision):
            _atomic_write(path, encoded)

    if db_path is not None and Path(db_path).is_file():
        from forex_ai.journal.db import log_audit_event
        log_audit_event(Path(db_path), event_type="RELEASE_PACKAGE_UPGRADE", source="release_bundle",
                        entity_id=",".join(sorted(supplied)), payload={
                            "upgraded": plan["upgraded"],
                            "force_shadow_instances": forced,
                            "drain_status": status,
                            "actor": "release_bundle_operator_opt_in",
                        })
    plan["applied"] = True
    return plan


def _yaml_dump(raw: Mapping) -> bytes:
    """Stable schema4 YAML bytes for a durable config update."""
    import yaml
    return yaml.safe_dump(dict(raw), sort_keys=False, allow_unicode=True).encode()
