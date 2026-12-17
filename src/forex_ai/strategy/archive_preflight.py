"""Read-only inventory of predecessor pins absent from a sealed target."""
from __future__ import annotations

import argparse
import json
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from forex_ai.strategy.config_transaction import assert_transaction_complete
from forex_ai.strategy.package_manifest import _read, _yaml
from forex_ai.strategy.package_release import (
    PackageReleaseError,
    _strict_json,
    read_sealed_pin_index,
)
from forex_ai.strategy.package_transition import (
    _MAX_CONFIG_BYTES,
    _affected_instances,
    _protocol_catalog,
    _read_config,
    _references,
    _rewrite_upgraded,
    _yaml_dump,
)


def _usage(raw: dict | None, sid: str) -> dict | None:
    if raw is None:
        return None
    lifecycle = raw.get("lifecycle", {})
    instances = {key: "ACTIVE" for key, spec in raw["strategies"].items()
                 if spec["strategy_type"] == sid}
    instances.update({key: record["state"]
                      for key, record in lifecycle.get("inactive_instances", {}).items()
                      if record["spec"]["strategy_type"] == sid})
    return {"retired": sid in lifecycle.get("retired_packages", {}), "instances": instances}


def inventory(*, active: Path, prior_root: Path, target_root: Path) -> dict:
    """Inspect immutable offline copies. Never infer retirement from absent refs."""
    backup = active.with_name("strategy.last-good.yaml")
    if active == backup:
        raise PackageReleaseError("PACKAGE_TRANSITION_CONFIG_PATH_UNSAFE")
    for path in (active, backup):
        assert_transaction_complete(path)
        if path.is_symlink() or path.is_junction():
            raise PackageReleaseError("PACKAGE_TRANSITION_CONFIG_PATH_UNSAFE")
    saved, last_good = _read_config(active), _read_config(backup)
    if saved is None:
        raise PackageReleaseError("PACKAGE_TRANSITION_SCHEMA_MIGRATION_REQUIRED")
    old, new = _protocol_catalog(prior_root), _protocol_catalog(target_root)
    _references(saved, old)
    if last_good is not None:
        _references(last_good, old)
    removed = [{"strategy_id": sid, "old_pin": old[sid].fingerprint,
                "version": old[sid].version, "instrument": old[sid].instrument,
                "decision_timeframe": old[sid].decision_timeframe,
                "active": _usage(saved, sid), "last_good": _usage(last_good, sid)}
               for sid in sorted(old.keys() - new.keys())]
    changed = sorted(sid for sid in old.keys() & new.keys()
                     if old[sid].fingerprint != new[sid].fingerprint)
    changes = [{
        "strategy_id": sid, "old_pin": old[sid].fingerprint, "new_pin": new[sid].fingerprint,
        "active": _usage(saved, sid), "last_good": _usage(last_good, sid),
        "same_scope": (old[sid].instrument, old[sid].decision_timeframe)
                      == (new[sid].instrument, new[sid].decision_timeframe),
    } for sid in changed]
    state = "ARCHIVE_REQUIRED" if removed else "UPGRADE_REQUIRED" if changed else "NO_PIN_LOSS"
    return {"state": state, "removed": removed, "changed_pins": changed,
            "changes": changes, "mixed": bool(removed and changed),
            "last_good_present": last_good is not None,
            "worker_acks": "UNVERIFIED", "drain_status": "UNVERIFIED"}


@dataclass(frozen=True, repr=False)
class ArchiveRehearsal:
    """In-memory active/last-good pairs only; no install or persistence method."""

    staged: tuple[bytes, bytes]
    _original: tuple[bytes, bytes]

    @property
    def original(self) -> tuple[bytes, bytes]:
        """Predecessor active/last-good bytes for an explicit durable stage."""
        return self._original

    def rollback(self, current: tuple[bytes, bytes]) -> tuple[bytes, bytes]:
        if current != self.staged:
            raise PackageReleaseError("ARCHIVE_STAGE_CHANGED")
        return self._original


def rehearse_archive(*, active: Path, prior_root: Path, target_root: Path,
                     db: Path, pins: dict[str, str],
                     upgrade_pins: dict[str, tuple[str, str]] | None = None) -> ArchiveRehearsal:
    """Sandbox only: use an already loaded trusted predecessor and isolated home.

    Require immutable copies, including a self-contained journal and the bound
    account fingerprint. Never load executable packages from CLI input. Only
    rehearse with byte-identical stopped rollback copies. Mixed rehearsals
    require every changed predecessor/successor pin and are in-memory only.
    The durable archive writer does not opt in to mixed transitions.
    """
    from forex_ai.dashboard import strategy_controls as controls
    from forex_ai.risk.account_guard import DEFAULT_FINGERPRINT_PATH
    from forex_ai.strategy import config
    from forex_ai.strategy.package_transition import _drain_status
    from forex_ai.strategy.v3.registry import REGISTRY

    report = inventory(active=active, prior_root=prior_root, target_root=target_root)
    expected = {item['strategy_id']: item['old_pin'] for item in report['removed']}
    changed = {item["strategy_id"]: (item["old_pin"], item["new_pin"])
               for item in report["changes"]}
    if not expected or pins != expected or (upgrade_pins or {}) != changed:
        raise PackageReleaseError('ARCHIVE_PIN_SCOPE_MISMATCH')
    if any(not item["same_scope"] for item in report["changes"]):
        raise PackageReleaseError("ARCHIVE_UPGRADE_SCOPE_MISMATCH")
    backup = active.with_name('strategy.last-good.yaml')
    if not report['last_good_present'] or any(
        item['decision_timeframe'] not in {'M30', 'H1'} or not item['active']['retired']
        or item['active'] != item['last_good'] for item in report['removed']
    ):
        raise PackageReleaseError('ARCHIVE_RETIREMENT_REQUIRED')
    original = _read(active, _MAX_CONFIG_BYTES), _read(backup, _MAX_CONFIG_BYTES)
    if original[0] != original[1]:
        raise PackageReleaseError('ARCHIVE_RETIREMENT_REQUIRED')
    index, _ = read_sealed_pin_index(prior_root)
    if (config.PROJECT_ROOT.resolve() != prior_root.resolve()
            or REGISTRY.release_catalog_fingerprint != index.fingerprint
            or DEFAULT_FINGERPRINT_PATH.parent.resolve() != active.parent.resolve()
            or db.parent.resolve() != active.parent.resolve() or not db.is_file()
            or db.is_symlink() or DEFAULT_FINGERPRINT_PATH.is_symlink()):
        raise PackageReleaseError('ARCHIVE_ISOLATED_PREDECESSOR_REQUIRED')
    raw = _yaml(original[0])
    snapshot = config.compile_loaded(raw, source_path=active)
    expected_ack = controls.strategy_applied_payload(snapshot)
    with closing(sqlite3.connect(db.resolve().as_uri() + '?mode=ro', uri=True)) as con:
        con.execute('BEGIN')
        now = datetime.now(UTC)
        for worker in controls.WORKERS:
            row = con.execute(
                "SELECT timestamp_utc,entity_id,payload_json FROM audit_events "
                "WHERE event_type='STRATEGY_CONFIG_APPLIED' AND source=? ORDER BY id DESC LIMIT 1",
                (worker,),
            ).fetchone()
            if (not row or row[1] != snapshot.fingerprint
                    or not 0 <= (now - datetime.fromisoformat(row[0])).total_seconds() <= 180
                    or _strict_json(row[2].encode()) != expected_ack):
                raise PackageReleaseError('ARCHIVE_ACK_REQUIRED')
    lifecycle = raw['lifecycle']
    affected = {key: record['spec']['strategy_type']
                for key, record in lifecycle['inactive_instances'].items()
                if record['spec']['strategy_type'] in expected}
    upgraded = _affected_instances(raw, changed)
    if set(changed).intersection(lifecycle["retired_packages"]):
        raise PackageReleaseError("ARCHIVE_RETIRED_PIN_CHANGED")
    if (set(affected.values()) != set(expected)
            or any(snapshot.retired_packages.get(sid) != pin for sid, pin in expected.items())
            or _drain_status({**affected, **upgraded}, db, None)[0] != 'DRAINED'):
        raise PackageReleaseError('ARCHIVE_DRAIN_REQUIRED')
    for sid in expected:
        del lifecycle['retired_packages'][sid]
    for key in affected:
        del lifecycle['inactive_instances'][key]
    target = _protocol_catalog(target_root)
    for sid, (_, successor) in changed.items():
        if sid not in target or target[sid].fingerprint != successor:
            raise PackageReleaseError("ARCHIVE_UPGRADE_SCOPE_MISMATCH")
    for key in upgraded:
        if key in raw["strategies"]:
            raw["strategies"][key] = _rewrite_upgraded(raw["strategies"][key], target, target_root)
        else:
            record = lifecycle["inactive_instances"][key]
            record["spec"] = _rewrite_upgraded(record["spec"], target, target_root)
    staged = _yaml_dump(raw)
    _references(_yaml(staged), target)
    for path, data in zip((active, backup), original, strict=True):
        assert_transaction_complete(path)
        if _read(path, _MAX_CONFIG_BYTES) != data:
            raise PackageReleaseError('ARCHIVE_SOURCE_CHANGED')
    return ArchiveRehearsal((staged, staged), original)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    for option in ("--active", "--prior-root", "--target-root"):
        parser.add_argument(option, type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        report = inventory(**vars(args))
    except (OSError, ValueError, TypeError, RecursionError) as exc:
        # Never echo YAML, paths or parser diagnostics from installed data.
        print(json.dumps({"state": "INVALID_SNAPSHOT", "error": type(exc).__name__}))
        return 1
    print(json.dumps(report, sort_keys=True, indent=2))
    return 0 if report["state"] == "NO_PIN_LOSS" else 2


if __name__ == "__main__":
    raise SystemExit(main())
