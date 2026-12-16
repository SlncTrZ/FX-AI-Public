"""Durable offline archive staging, paired rollback and crash recovery.

Wing: strategy | Topic: archive_transaction | Updated: 2026-12-16 19:55

Only validates and persists pure package removal already proven by
``archive_preflight.rehearse_archive`` (trusted predecessor, both worker ACKs,
positive drain, identical retired active/last-good copies).  Staging writes
immutable hash-addressed copies under an explicit offline directory; applying
or rolling back touches both strategy files under the strategy control lock and
the existing config transaction barrier.  Crash recovery is hash-guarded and
never accepts unknown content or bypasses a pending barrier.
"""
from __future__ import annotations

import hashlib
import json
import os
import secrets
import stat
import tempfile
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from forex_ai.strategy.config_transaction import (
    assert_transaction_complete,
    marker_path,
)
from forex_ai.strategy.package_manifest import _read
from forex_ai.strategy.package_release import PackageReleaseError
from forex_ai.strategy.package_transition import _MAX_CONFIG_BYTES

STAGE_SCHEMA_VERSION = 1
TRANSACTION_SCHEMA_VERSION = 1
STAGE_MANIFEST = "archive-stage.json"
_MARKER_SUFFIX = ".archive-transaction.json"
_MAX_MANIFEST_BYTES = 64 * 1024
_HASH = frozenset("0123456789abcdef")
_KEYS = ("active", "last_good")
_STAGE_FILES = {
    ("original", "active"): "original-active.yaml",
    ("original", "last_good"): "original-last-good.yaml",
    ("staged", "active"): "staged-active.yaml",
    ("staged", "last_good"): "staged-last-good.yaml",
}
_MANIFEST_KEYS = {"schema_version", "stage_id", "removed_pins", "original", "staged"}
_MARKER_KEYS = {
    "schema_version", "action", "stage_id", "revision", "phase",
    "removed_pins", "before", "after",
}


def archive_marker_path(active: Path) -> Path:
    return active.with_name(active.name + _MARKER_SUFFIX)


def _sha(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def _is_hash(value: object) -> bool:
    return (isinstance(value, str) and len(value) == 64
            and all(ch in _HASH for ch in value))


def _sync_directory(directory: Path) -> None:
    flag = getattr(os, "O_DIRECTORY", None)
    if flag is not None:
        descriptor = os.open(directory, flag)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)


def _reject_unsafe(path: Path, error: str) -> None:
    if path.is_symlink() or path.is_junction():
        raise PackageReleaseError(error)


def _strict_object(data: bytes, error: str) -> dict:
    def pairs(items):
        result = {}
        for key, value in items:
            if key in result:
                raise PackageReleaseError(error)
            result[key] = value
        return result

    try:
        value = json.loads(data.decode("utf-8"), object_pairs_hook=pairs)
    except (UnicodeError, json.JSONDecodeError, RecursionError) as exc:
        raise PackageReleaseError(error) from exc
    if not isinstance(value, dict):
        raise PackageReleaseError(error)
    return value


def _read_limited(path: Path, limit: int, error: str) -> bytes:
    _reject_unsafe(path, error)
    if not path.is_file():
        raise PackageReleaseError(error)
    try:
        return _read(path, limit)
    except (OSError, ValueError) as exc:
        raise PackageReleaseError(error) from exc


def _atomic_write(path: Path, data: bytes) -> None:
    _reject_unsafe(path, "ARCHIVE_PATH_UNSAFE")
    mode = stat.S_IMODE(path.stat().st_mode) if path.exists() else 0o600
    fd, name = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=path.parent)
    temporary = Path(name)
    try:
        with os.fdopen(fd, "wb") as handle:
            fchmod = getattr(os, "fchmod", None)
            if fchmod is not None:
                fchmod(handle.fileno(), mode)
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
        _sync_directory(path.parent)
    finally:
        temporary.unlink(missing_ok=True)


def _write_new(path: Path, data: bytes) -> None:
    _reject_unsafe(path, "ARCHIVE_PATH_UNSAFE")
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    descriptor = os.open(path, flags, 0o600)
    with os.fdopen(descriptor, "wb") as handle:
        handle.write(data)
        handle.flush()
        os.fsync(handle.fileno())
    _sync_directory(path.parent)


def _encoded_json(payload: Mapping) -> bytes:
    return (json.dumps(dict(payload), sort_keys=True, separators=(",", ":")) + "\n").encode()


def _write_json_new(path: Path, payload: Mapping) -> None:
    _write_new(path, _encoded_json(payload))


def _replace_json(path: Path, payload: Mapping) -> None:
    _atomic_write(path, _encoded_json(payload))


def _clear_marker(marker: Path, error: str = "ARCHIVE_RECOVERY_MARKER_INVALID") -> None:
    _reject_unsafe(marker, error)
    if not marker.is_file():
        raise PackageReleaseError(error)
    marker.unlink()
    _sync_directory(marker.parent)


def _validate_hash_map(value: object, error: str) -> dict[str, str]:
    if (not isinstance(value, dict) or set(value) != set(_KEYS)
            or any(not _is_hash(value[key]) for key in _KEYS)):
        raise PackageReleaseError(error)
    return {key: value[key] for key in _KEYS}


def _validate_pins(value: object, error: str) -> dict[str, str]:
    if (not isinstance(value, dict) or not value
            or any(not isinstance(key, str) or not key or not _is_hash(pin)
                   for key, pin in value.items())):
        raise PackageReleaseError(error)
    return {key: value[key] for key in sorted(value)}


@dataclass(frozen=True)
class ArchiveStage:
    stage_dir: Path
    stage_id: str
    removed_pins: dict[str, str]
    original_sha256: dict[str, str]
    staged_sha256: dict[str, str]
    original: tuple[bytes, bytes]
    staged: tuple[bytes, bytes]


def _stage_id(original: Mapping[str, str], staged: Mapping[str, str],
              removed_pins: Mapping[str, str]) -> str:
    core = {
        "schema_version": STAGE_SCHEMA_VERSION,
        "removed_pins": dict(sorted(removed_pins.items())),
        "original": {key: original[key] for key in _KEYS},
        "staged": {key: staged[key] for key in _KEYS},
    }
    encoded = json.dumps(core, sort_keys=True, separators=(",", ":")).encode()
    return _sha(encoded)


def _validate_manifest(raw: dict) -> dict:
    error = "ARCHIVE_STAGE_INVALID"
    if set(raw) != _MANIFEST_KEYS or raw.get("schema_version") != STAGE_SCHEMA_VERSION:
        raise PackageReleaseError(error)
    original = _validate_hash_map(raw.get("original"), error)
    staged = _validate_hash_map(raw.get("staged"), error)
    pins = _validate_pins(raw.get("removed_pins"), error)
    if not _is_hash(raw.get("stage_id")) or raw["stage_id"] != _stage_id(original, staged, pins):
        raise PackageReleaseError(error)
    return {
        "stage_id": raw["stage_id"],
        "removed_pins": pins,
        "original_sha256": original,
        "staged_sha256": staged,
    }


def load_archive_stage(stage_dir: Path) -> ArchiveStage:
    """Read and hash-verify an immutable durable archive stage."""
    root = Path(stage_dir)
    _reject_unsafe(root, "ARCHIVE_STAGE_INVALID")
    if not root.is_dir():
        raise PackageReleaseError("ARCHIVE_STAGE_INVALID")
    manifest_raw = _read_limited(root / STAGE_MANIFEST, _MAX_MANIFEST_BYTES,
                                 "ARCHIVE_STAGE_INVALID")
    meta = _validate_manifest(_strict_object(manifest_raw, "ARCHIVE_STAGE_INVALID"))
    contents: dict[tuple[str, str], bytes] = {}
    for (side, key), filename in _STAGE_FILES.items():
        data = _read_limited(root / filename, _MAX_CONFIG_BYTES, "ARCHIVE_STAGE_CHANGED")
        hashes = meta["original_sha256"] if side == "original" else meta["staged_sha256"]
        if _sha(data) != hashes[key]:
            raise PackageReleaseError("ARCHIVE_STAGE_CHANGED")
        contents[(side, key)] = data
    return ArchiveStage(
        stage_dir=root,
        stage_id=meta["stage_id"],
        removed_pins=meta["removed_pins"],
        original_sha256=meta["original_sha256"],
        staged_sha256=meta["staged_sha256"],
        original=(contents[("original", "active")], contents[("original", "last_good")]),
        staged=(contents[("staged", "active")], contents[("staged", "last_good")]),
    )


def stage_archive(*, active: Path, prior_root: Path, target_root: Path,
                  db: Path, pins: dict[str, str], stage_dir: Path) -> ArchiveStage:
    """Run the offline rehearsal and persist its immutable staged pair.

    The live active/last-good files are only read.  Stage files and the
    manifest are fsynced; the manifest is written last as the commit point.
    """
    from forex_ai.strategy.archive_preflight import rehearse_archive

    root = Path(stage_dir)
    _reject_unsafe(root, "ARCHIVE_PATH_UNSAFE")
    if root.exists():
        if not root.is_dir() or any(root.iterdir()):
            raise PackageReleaseError("ARCHIVE_STAGE_EXISTS")
    else:
        root.mkdir(parents=True, mode=0o700)
    rehearsal = rehearse_archive(
        active=active, prior_root=prior_root, target_root=target_root,
        db=db, pins=pins,
    )
    original = rehearsal.original
    staged = rehearsal.staged
    original_hashes = {key: _sha(data) for key, data in zip(_KEYS, original, strict=True)}
    staged_hashes = {key: _sha(data) for key, data in zip(_KEYS, staged, strict=True)}
    removed_pins = {sid: pin for sid, pin in sorted(pins.items())}
    stage_id = _stage_id(original_hashes, staged_hashes, removed_pins)
    for side, pair in (("original", original), ("staged", staged)):
        for key, data in zip(_KEYS, pair, strict=True):
            _write_new(root / _STAGE_FILES[(side, key)], data)
    manifest = {
        "schema_version": STAGE_SCHEMA_VERSION,
        "stage_id": stage_id,
        "removed_pins": removed_pins,
        "original": original_hashes,
        "staged": staged_hashes,
    }
    _write_json_new(root / STAGE_MANIFEST, manifest)
    _sync_directory(root)
    return load_archive_stage(root)


def _validate_pair_paths(active: Path) -> tuple[Path, Path]:
    active = Path(active)
    backup = active.with_name("strategy.last-good.yaml")
    if active == backup:
        raise PackageReleaseError("ARCHIVE_PATH_UNSAFE")
    _reject_unsafe(active, "ARCHIVE_PATH_UNSAFE")
    _reject_unsafe(backup, "ARCHIVE_PATH_UNSAFE")
    return active, backup


def _current_hashes(active: Path, backup: Path) -> dict[str, str]:
    return {
        "active": _sha(_read_limited(active, _MAX_CONFIG_BYTES, "ARCHIVE_SOURCE_UNAVAILABLE")),
        "last_good": _sha(_read_limited(backup, _MAX_CONFIG_BYTES, "ARCHIVE_SOURCE_UNAVAILABLE")),
    }


def _validate_transaction_marker(path: Path, expected_before: str,
                                 expected_after: str, revision: str) -> None:
    error = "ARCHIVE_RECOVERY_MARKER_INVALID"
    _reject_unsafe(path, error)
    raw = _read_limited(path, _MAX_MANIFEST_BYTES, error)
    data = _strict_object(raw, error)
    if (set(data) != {"schema_version", "before_sha256", "after_sha256", "revision"}
            or data.get("schema_version") != 1
            or not _is_hash(data.get("before_sha256"))
            or not _is_hash(data.get("after_sha256"))
            or not isinstance(data.get("revision"), str)
            or data["revision"] != revision
            or data["before_sha256"] != expected_before
            or data["after_sha256"] != expected_after):
        raise PackageReleaseError(error)


def _validate_archive_marker(active: Path) -> dict:
    error = "ARCHIVE_RECOVERY_MARKER_INVALID"
    path = archive_marker_path(active)
    _reject_unsafe(path, error)
    raw = _read_limited(path, _MAX_MANIFEST_BYTES, "ARCHIVE_RECOVERY_MARKER_UNAVAILABLE")
    data = _strict_object(raw, error)
    if (set(data) != _MARKER_KEYS
            or data.get("schema_version") != TRANSACTION_SCHEMA_VERSION
            or data.get("action") not in ("ARCHIVE", "ROLLBACK")
            or data.get("phase") not in ("PREPARED", "CONFIG_APPLIED")
            or not _is_hash(data.get("stage_id"))
            or not _is_hash(data.get("revision"))):
        raise PackageReleaseError(error)
    before = _validate_hash_map(data.get("before"), error)
    after = _validate_hash_map(data.get("after"), error)
    pins = _validate_pins(data.get("removed_pins"), error)
    if before["active"] == after["active"] or before["last_good"] == after["last_good"]:
        raise PackageReleaseError(error)
    return {
        "action": data["action"],
        "stage_id": data["stage_id"],
        "revision": data["revision"],
        "phase": data["phase"],
        "before": before,
        "after": after,
        "removed_pins": pins,
    }


def _marker_payload(*, action: str, stage: ArchiveStage, before: Mapping[str, str],
                    after: Mapping[str, str], revision: str, phase: str) -> dict:
    return {
        "schema_version": TRANSACTION_SCHEMA_VERSION,
        "action": action,
        "stage_id": stage.stage_id,
        "revision": revision,
        "phase": phase,
        "removed_pins": dict(stage.removed_pins),
        "before": {key: before[key] for key in _KEYS},
        "after": {key: after[key] for key in _KEYS},
    }


def _validate_db(db: Path | None) -> Path | None:
    if db is None:
        return None
    database = Path(db)
    _reject_unsafe(database, "ARCHIVE_DATABASE_UNAVAILABLE")
    if not database.is_file():
        raise PackageReleaseError("ARCHIVE_DATABASE_UNAVAILABLE")
    return database


def _log_receipt(db: Path, *, event: str, stage: ArchiveStage, action: str,
                 revision: str) -> None:
    from forex_ai.journal.db import log_audit_event
    log_audit_event(
        db, event_type=event, source="archive_transaction",
        entity_id=",".join(sorted(stage.removed_pins)),
        payload={
            "action": action,
            "stage_id": stage.stage_id,
            "revision": revision,
            "removed_pins": dict(stage.removed_pins),
            "before": dict(stage.original_sha256 if action == "ARCHIVE" else stage.staged_sha256),
            "after": dict(stage.staged_sha256 if action == "ARCHIVE" else stage.original_sha256),
            "actor": "archive_transaction_operator",
        },
    )


def _write_config_barrier(path: Path, *, before_sha: str, after_sha: str,
                          revision: str) -> None:
    barrier = marker_path(path)
    _reject_unsafe(barrier, "ARCHIVE_PATH_UNSAFE")
    _write_json_new(barrier, {
        "schema_version": 1,
        "before_sha256": before_sha,
        "after_sha256": after_sha,
        "revision": revision,
    })


def _write_pair_barriers(active: Path, backup: Path, *,
                         before_hashes: Mapping[str, str],
                         after_hashes: Mapping[str, str], revision: str) -> None:
    _write_config_barrier(
        active, before_sha=before_hashes["active"],
        after_sha=after_hashes["active"], revision=revision,
    )
    _write_config_barrier(
        backup, before_sha=before_hashes["last_good"],
        after_sha=after_hashes["last_good"], revision=revision,
    )


def _rollback_uncommitted_pair(
    active: Path, backup: Path, *, before_bytes: tuple[bytes, bytes],
    before_hashes: Mapping[str, str], after_hashes: Mapping[str, str],
    revision: str,
) -> bool:
    """Restore predecessor and clear matching barriers only after verification."""
    try:
        for path, key, data in (
            (active, "active", before_bytes[0]),
            (backup, "last_good", before_bytes[1]),
        ):
            if _sha(_read_limited(path, _MAX_CONFIG_BYTES,
                                  "ARCHIVE_SOURCE_UNAVAILABLE")) != _sha(data):
                _atomic_write(path, data)
        if _current_hashes(active, backup) != {
            key: before_hashes[key] for key in _KEYS
        }:
            return False
        for path, key in ((active, "active"), (backup, "last_good")):
            barrier = marker_path(path)
            if barrier.exists():
                _validate_transaction_marker(
                    barrier, before_hashes[key], after_hashes[key], revision,
                )
                _clear_marker(barrier, "ARCHIVE_RECOVERY_MARKER_INVALID")
        return True
    except (OSError, ValueError, PackageReleaseError):
        return False


def _clear_pair_barriers_after_receipt(
    active: Path, backup: Path, *, before_hashes: Mapping[str, str],
    after_hashes: Mapping[str, str], revision: str,
) -> None:
    for path, key in ((active, "active"), (backup, "last_good")):
        barrier = marker_path(path)
        _validate_transaction_marker(
            barrier, before_hashes[key], after_hashes[key], revision,
        )
        if _sha(_read_limited(path, _MAX_CONFIG_BYTES,
                              "ARCHIVE_SOURCE_UNAVAILABLE")) != after_hashes[key]:
            raise PackageReleaseError("ARCHIVE_RECOVERY_CONTENT_UNKNOWN")
        _clear_marker(barrier, "ARCHIVE_RECOVERY_MARKER_INVALID")


def _apply_pair(active: Path, backup: Path, *, action: str, stage: ArchiveStage,
                before_hashes: Mapping[str, str], after_hashes: Mapping[str, str],
                before_bytes: tuple[bytes, bytes], after_bytes: tuple[bytes, bytes],
                db: Path | None) -> None:
    marker = archive_marker_path(active)
    if marker.exists() or marker.is_symlink():
        raise PackageReleaseError("ARCHIVE_RECOVERY_REQUIRED")
    assert_transaction_complete(active)
    assert_transaction_complete(backup)
    if _current_hashes(active, backup) != {key: before_hashes[key] for key in _KEYS}:
        raise PackageReleaseError("ARCHIVE_SOURCE_CHANGED")
    database = _require_db(db)
    revision = secrets.token_hex(32)
    payload = _marker_payload(
        action=action, stage=stage, before=before_hashes,
        after=after_hashes, revision=revision, phase="PREPARED",
    )
    _write_json_new(marker, payload)
    files_committed = False
    receipt_committed = False
    try:
        _write_pair_barriers(
            active, backup, before_hashes=before_hashes,
            after_hashes=after_hashes, revision=revision,
        )
        _atomic_write(active, after_bytes[0])
        _atomic_write(backup, after_bytes[1])
        files_committed = True
        _replace_json(marker, {**payload, "phase": "CONFIG_APPLIED"})
        _log_receipt(
            database,
            event=("RELEASE_PACKAGE_ARCHIVE" if action == "ARCHIVE"
                   else "RELEASE_PACKAGE_ARCHIVE_ROLLBACK"),
            stage=stage, action=action, revision=revision,
        )
        receipt_committed = True
        _clear_pair_barriers_after_receipt(
            active, backup, before_hashes=before_hashes,
            after_hashes=after_hashes, revision=revision,
        )
        _clear_marker(marker)
    except BaseException as exc:
        if receipt_committed or files_committed:
            # The receipt is durable (or the successor pair is committed and
            # blocked by both per-file barriers).  Preserve the archive marker
            # and any remaining barriers for explicit, hash-guarded recovery.
            raise RuntimeError("ARCHIVE_RECOVERY_REQUIRED") from exc
        if _rollback_uncommitted_pair(
            active, backup, before_bytes=before_bytes,
            before_hashes=before_hashes, after_hashes=after_hashes,
            revision=revision,
        ):
            try:
                _clear_marker(marker)
            except (OSError, ValueError, PackageReleaseError):
                pass
            raise
        raise RuntimeError("ARCHIVE_RECOVERY_REQUIRED") from exc


def _require_db(db: Path | None) -> Path:
    database = _validate_db(db)
    if database is None:
        raise PackageReleaseError("ARCHIVE_DATABASE_UNAVAILABLE")
    return database


_RECEIPT_EVENT_BY_ACTION = {
    "ARCHIVE": "RELEASE_PACKAGE_ARCHIVE",
    "ROLLBACK": "RELEASE_PACKAGE_ARCHIVE_ROLLBACK",
}


def _has_matching_receipt(db: Path, *, action: str, stage_id: str,
                          removed_pins: Mapping[str, str],
                          before: Mapping[str, str],
                          after: Mapping[str, str],
                          revision: str | None) -> bool:
    """Return whether the journal contains the exact anchored transaction receipt.

    A supplied ``revision`` binds recovery to one attempt nonce so a repeated
    archive/rollback of the same stage cannot reuse an older receipt.
    """
    import sqlite3

    event = _RECEIPT_EVENT_BY_ACTION.get(action)
    if event is None:
        return False
    try:
        con = sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True)
        try:
            rows = con.execute(
                "SELECT payload_json FROM audit_events "
                "WHERE event_type=? AND source='archive_transaction' ORDER BY id DESC",
                (event,),
            ).fetchall()
        finally:
            con.close()
    except sqlite3.Error as exc:
        raise PackageReleaseError("ARCHIVE_DATABASE_UNAVAILABLE") from exc
    expected_pins = {key: removed_pins[key] for key in sorted(removed_pins)}
    expected_before = {key: before[key] for key in _KEYS}
    expected_after = {key: after[key] for key in _KEYS}
    for (raw,) in rows:
        try:
            payload = json.loads(raw)
        except (TypeError, ValueError):
            continue
        receipt_revision = payload.get("revision") if isinstance(payload, dict) else None
        if (isinstance(payload, dict)
                and _is_hash(receipt_revision)
                and (revision is None or receipt_revision == revision)
                and payload.get("action") == action
                and payload.get("stage_id") == stage_id
                and payload.get("removed_pins") == expected_pins
                and payload.get("before") == expected_before
                and payload.get("after") == expected_after
                and payload.get("actor") == "archive_transaction_operator"):
            return True
    return False


def _verify_archive_anchor(db: Path, stage: ArchiveStage) -> None:
    """Require the journal receipt written only after trusted revalidation."""
    if not _has_matching_receipt(
        db, action="ARCHIVE", stage_id=stage.stage_id,
        removed_pins=stage.removed_pins,
        before=stage.original_sha256, after=stage.staged_sha256,
        revision=None,
    ):
        raise PackageReleaseError("ARCHIVE_ROLLBACK_ANCHOR_REQUIRED")


def _verified_recovery_stage(data: Mapping, stage_dir: Path | None) -> dict[str, bytes]:
    """Return predecessor bytes only from a stage that exactly matches the marker."""
    if stage_dir is None:
        raise PackageReleaseError("ARCHIVE_RECOVERY_ANCHOR_REQUIRED")
    try:
        stage = load_archive_stage(Path(stage_dir))
    except PackageReleaseError as exc:
        raise PackageReleaseError("ARCHIVE_RECOVERY_ANCHOR_REQUIRED") from exc
    if data.get("action") == "ARCHIVE":
        expected_before, expected_after = stage.original_sha256, stage.staged_sha256
        predecessor = stage.original
    elif data.get("action") == "ROLLBACK":
        expected_before, expected_after = stage.staged_sha256, stage.original_sha256
        predecessor = stage.staged
    else:
        raise PackageReleaseError("ARCHIVE_RECOVERY_ANCHOR_REQUIRED")
    if (stage.stage_id != data.get("stage_id")
            or stage.removed_pins != data.get("removed_pins")
            or expected_before != data.get("before")
            or expected_after != data.get("after")
            or len(predecessor) != len(_KEYS)):
        raise PackageReleaseError("ARCHIVE_RECOVERY_ANCHOR_REQUIRED")
    return dict(zip(_KEYS, predecessor, strict=True))


def _validate_rollback_predecessor(stage: ArchiveStage, *, prior_root: Path,
                                   target_root: Path) -> None:
    """Prove the anchored predecessor only removes retired tombstones."""
    from forex_ai.strategy.package_manifest import _yaml
    from forex_ai.strategy.package_transition import (
        _protocol_catalog,
        _references,
        _yaml_dump,
    )

    try:
        old_raw = _yaml(stage.original[0])
        new_raw = _yaml(stage.staged[0])
        old_catalog = _protocol_catalog(Path(prior_root))
        new_catalog = _protocol_catalog(Path(target_root))
        _references(old_raw, old_catalog)
        _references(new_raw, new_catalog)
    except (OSError, ValueError, TypeError, KeyError) as exc:
        raise PackageReleaseError("ARCHIVE_ROLLBACK_ANCHOR_REQUIRED") from exc
    if stage.original[0] != stage.original[1] or stage.staged[0] != stage.staged[1]:
        raise PackageReleaseError("ARCHIVE_ROLLBACK_ANCHOR_REQUIRED")
    pinned = stage.removed_pins
    old_strategies = old_raw.get("strategies")
    new_strategies = new_raw.get("strategies")
    if old_strategies != new_strategies:
        raise PackageReleaseError("ARCHIVE_ROLLBACK_ACCESS_REVIVAL_FORBIDDEN")
    lifecycle = old_raw.get("lifecycle") or {}
    retired = lifecycle.get("retired_packages") or {}
    inactive = lifecycle.get("inactive_instances") or {}
    for sid, pin in pinned.items():
        if retired.get(sid) != pin:
            raise PackageReleaseError("ARCHIVE_ROLLBACK_ANCHOR_REQUIRED")
        if any(isinstance(spec, dict) and spec.get("strategy_type") == sid
               for spec in (old_strategies or {}).values()):
            raise PackageReleaseError("ARCHIVE_ROLLBACK_ACCESS_REVIVAL_FORBIDDEN")
        for record in inactive.values():
            spec = record.get("spec") if isinstance(record, dict) else None
            if (isinstance(record, dict)
                    and isinstance(spec, dict)
                    and spec.get("strategy_type") == sid
                    and record.get("state") != "RETIRED"):
                raise PackageReleaseError("ARCHIVE_ROLLBACK_ACCESS_REVIVAL_FORBIDDEN")
    expected = _yaml(stage.original[0])
    exp_lifecycle = expected.get("lifecycle") or {}
    for sid in pinned:
        (exp_lifecycle.get("retired_packages") or {}).pop(sid, None)
    for key, record in list((exp_lifecycle.get("inactive_instances") or {}).items()):
        spec = record.get("spec") if isinstance(record, dict) else None
        if isinstance(spec, dict) and spec.get("strategy_type") in pinned:
            del exp_lifecycle["inactive_instances"][key]
    try:
        rebuilt = _yaml_dump(expected)
    except (TypeError, ValueError) as exc:
        raise PackageReleaseError("ARCHIVE_ROLLBACK_ANCHOR_REQUIRED") from exc
    if rebuilt != stage.staged[0] or rebuilt != stage.staged[1]:
        raise PackageReleaseError("ARCHIVE_ROLLBACK_ANCHOR_REQUIRED")


def apply_staged_archive(stage_dir: Path, *, active: Path, prior_root: Path,
                         target_root: Path, db: Path | None, pins: dict[str, str],
                         apply: bool = False) -> dict:
    """Revalidate the stage under lock and optionally apply the paired archive.

    The stage manifest is never authority: rehearsal is recomputed from the
    trusted sealed roots, current active/last-good bytes, and current journal
    ACKs/drain under the control lock, and must match the stage byte-for-byte.
    """
    from forex_ai.execution.locking import file_lock
    from forex_ai.strategy.archive_preflight import rehearse_archive

    stage = load_archive_stage(stage_dir)
    database = _require_db(db)
    if not isinstance(pins, dict) or dict(sorted(pins.items())) != stage.removed_pins:
        raise PackageReleaseError("ARCHIVE_STAGE_NOT_REVALIDATED")
    active, backup = _validate_pair_paths(active)
    with file_lock(active.with_name(active.name + ".control.lock"),
                   exclusive=True, timeout_seconds=5):
        marker = archive_marker_path(active)
        if marker.exists() or marker.is_symlink():
            raise PackageReleaseError("ARCHIVE_RECOVERY_REQUIRED")
        assert_transaction_complete(active)
        assert_transaction_complete(backup)
        fresh = rehearse_archive(
            active=active, prior_root=Path(prior_root), target_root=Path(target_root),
            db=database, pins=dict(pins),
        )
        if fresh.original != stage.original or fresh.staged != stage.staged:
            raise PackageReleaseError("ARCHIVE_STAGE_NOT_REVALIDATED")
        if _current_hashes(active, backup) != stage.original_sha256:
            raise PackageReleaseError("ARCHIVE_SOURCE_CHANGED")
        report = {
            "state": "ARCHIVE_STAGE_VALIDATED",
            "stage_id": stage.stage_id,
            "removed_pins": dict(stage.removed_pins),
            "original_sha256": dict(stage.original_sha256),
            "staged_sha256": dict(stage.staged_sha256),
            "applied": False,
        }
        if not apply:
            return report
        _apply_pair(
            active, backup, action="ARCHIVE", stage=stage,
            before_hashes=stage.original_sha256, after_hashes=stage.staged_sha256,
            before_bytes=stage.original, after_bytes=fresh.staged, db=database,
        )
        report["applied"] = True
        return report


def rollback_staged_archive(stage_dir: Path, *, active: Path, prior_root: Path,
                            target_root: Path, db: Path | None, pins: dict[str, str],
                            apply: bool = False) -> dict:
    """Restore an externally anchored archive stage without reviving access."""
    from forex_ai.execution.locking import file_lock

    stage = load_archive_stage(stage_dir)
    database = _require_db(db)
    if not isinstance(pins, dict) or dict(sorted(pins.items())) != stage.removed_pins:
        raise PackageReleaseError("ARCHIVE_ROLLBACK_ANCHOR_REQUIRED")
    active, backup = _validate_pair_paths(active)
    with file_lock(active.with_name(active.name + ".control.lock"),
                   exclusive=True, timeout_seconds=5):
        marker = archive_marker_path(active)
        if marker.exists() or marker.is_symlink():
            raise PackageReleaseError("ARCHIVE_RECOVERY_REQUIRED")
        assert_transaction_complete(active)
        assert_transaction_complete(backup)
        if _current_hashes(active, backup) != stage.staged_sha256:
            raise PackageReleaseError("ARCHIVE_ROLLBACK_SOURCE_CHANGED")
        _verify_archive_anchor(database, stage)
        _validate_rollback_predecessor(
            stage, prior_root=Path(prior_root), target_root=Path(target_root),
        )
        report = {
            "state": "ARCHIVE_ROLLBACK_VALIDATED",
            "stage_id": stage.stage_id,
            "removed_pins": dict(stage.removed_pins),
            "original_sha256": dict(stage.original_sha256),
            "staged_sha256": dict(stage.staged_sha256),
            "rolled_back": False,
        }
        if not apply:
            return report
        _apply_pair(
            active, backup, action="ROLLBACK", stage=stage,
            before_hashes=stage.staged_sha256, after_hashes=stage.original_sha256,
            before_bytes=stage.staged, after_bytes=stage.original, db=database,
        )
        report["rolled_back"] = True
        return report


def recover_archive_transaction(active: Path, *, db: Path | None = None,
                                stage_dir: Path | None = None,
                                apply: bool = False) -> str:
    """Classify and optionally clear an interrupted paired archive barrier.

    * Both files at ``after`` -> committed successor, accepted only when the
      journal contains the matching receipt; otherwise fail closed
      (``ARCHIVE_RECOVERY_COMMIT_UNPROVEN``), including when the barrier cleared
      before the receipt was written.
    * Both files at ``before`` -> predecessor verified.
    * Mixed pair -> incomplete write; ``apply=True`` restores ``before`` bytes
      only from a stage that exactly matches the marker's hashes and pins.
    Never writes configuration or lifts barriers from an unanchored marker.
    Any content outside the two recorded hash pairs or a mismatched barrier
    fails closed and keeps the marker for explicit operator review.
    """
    from forex_ai.execution.locking import file_lock

    active, backup = _validate_pair_paths(active)
    with file_lock(active.with_name(active.name + ".control.lock"),
                   exclusive=True, timeout_seconds=5):
        marker = archive_marker_path(active)
        if not marker.exists():
            raise PackageReleaseError("ARCHIVE_RECOVERY_MARKER_UNAVAILABLE")
        data = _validate_archive_marker(active)
        before, after, revision = data["before"], data["after"], data["revision"]
        for path, key in ((active, "active"), (backup, "last_good")):
            file_marker = marker_path(path)
            if file_marker.exists():
                _validate_transaction_marker(file_marker, before[key], after[key], revision)
        current = _current_hashes(active, backup)
        for key in _KEYS:
            if current[key] not in (before[key], after[key]):
                raise PackageReleaseError("ARCHIVE_RECOVERY_CONTENT_UNKNOWN")
        at_before = all(current[key] == before[key] for key in _KEYS)
        at_after = all(current[key] == after[key] for key in _KEYS)
        if at_after:
            outcome = "COMMITTED_SUCCESSOR_VERIFIED"
            target = after
        elif at_before:
            outcome = "RESTORED_PREDECESSOR_VERIFIED"
            target = before
        else:
            outcome = "MIXED_RESTORED_PREDECESSOR" if apply else "MIXED_RESTORE_REQUIRED"
            target = before

        if outcome == "COMMITTED_SUCCESSOR_VERIFIED":
            if db is None:
                raise PackageReleaseError("ARCHIVE_RECOVERY_COMMIT_UNPROVEN")
            database = _require_db(db)
            if not _has_matching_receipt(
                database, action=data["action"], stage_id=data["stage_id"],
                removed_pins=data["removed_pins"], before=before, after=after,
                revision=revision,
            ):
                raise PackageReleaseError("ARCHIVE_RECOVERY_COMMIT_UNPROVEN")

        if not apply:
            return outcome

        anchored_stage: dict[str, bytes] | None = None
        if outcome != "COMMITTED_SUCCESSOR_VERIFIED":
            anchored_stage = _verified_recovery_stage(data, stage_dir)

        if outcome == "MIXED_RESTORED_PREDECESSOR":
            assert anchored_stage is not None
            for path, key in ((active, "active"), (backup, "last_good")):
                if current[key] != before[key]:
                    candidate = anchored_stage[key]
                    if _sha(candidate) != before[key]:
                        raise PackageReleaseError("ARCHIVE_RECOVERY_CONTENT_UNKNOWN")
                    _atomic_write(path, candidate)
            if _current_hashes(active, backup) != before:
                raise PackageReleaseError("ARCHIVE_RECOVERY_CONTENT_UNKNOWN")
        for path, key in ((active, "active"), (backup, "last_good")):
            file_marker = marker_path(path)
            if not file_marker.exists():
                continue
            _validate_transaction_marker(file_marker, before[key], after[key], revision)
            if _sha(_read_limited(path, _MAX_CONFIG_BYTES,
                                  "ARCHIVE_SOURCE_UNAVAILABLE")) != target[key]:
                raise PackageReleaseError("ARCHIVE_RECOVERY_CONTENT_UNKNOWN")
            _clear_marker(file_marker)
        _clear_marker(marker)
        return outcome
