"""Inspect complete strategy packages as data; never import their Python code.

The caller must supply a trusted, independently approved fingerprint set.
A structurally valid descriptor is not a research certificate or trade grant.
"""
from __future__ import annotations

import hashlib
import os
import re
import stat
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from types import MappingProxyType
from typing import Collection, Mapping

import yaml
from yaml.events import AliasEvent


class PackageManifestError(ValueError):
    pass


class _StrictLoader(yaml.SafeLoader):
    def compose_node(self, parent, index):
        if self.check_event(AliasEvent):
            raise PackageManifestError("YAML_ALIAS_FORBIDDEN")
        return super().compose_node(parent, index)

    def construct_mapping(self, node, deep=False):
        result = {}
        for key_node, value_node in node.value:
            key = self.construct_object(key_node, deep=deep)
            if not isinstance(key, str) or key in result:
                raise PackageManifestError("YAML_DUPLICATE_OR_INVALID_KEY")
            result[key] = self.construct_object(value_node, deep=deep)
        return result


@dataclass(frozen=True)
class PackageDescriptor:
    strategy_id: str
    version: str
    instrument: str
    decision_timeframe: str
    signal_clock: str
    directory: Path
    fingerprint: str
    preset_fingerprint: str
    files: tuple[tuple[str, str], ...]
    approved: bool


@dataclass(frozen=True)
class VerifiedPackage:
    """Verified immutable production bytes, not an execution permission."""
    descriptor: PackageDescriptor
    contents: Mapping[str, bytes]


_MAX_YAML = 65536
_MAX_FILE = 4 * 1024 * 1024
_MAX_TOTAL = 16 * 1024 * 1024
_MAX_ENTRIES = 128
_REQUIRED_FILES = {"strategy.py", "parameters.py", "config.yaml"}
DEPENDENCY_PINS = "evidence/shared_dependencies.json"
_FIELDS = {"schema_version", "strategy_id", "version", "instrument",
           "decision_timeframe", "signal_clock", "files"}


def _read(path: Path, limit: int) -> bytes:
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_size > limit:
        raise PackageManifestError("INVALID_FILE_OR_SIZE")
    # Reject final-component replacement and symlink traversal at open.
    # The parent directory remains a caller-controlled trusted release root.
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    fd = os.open(path, flags)
    with os.fdopen(fd, "rb") as handle:
        actual = os.fstat(handle.fileno())
        if (not stat.S_ISREG(actual.st_mode)
                or (info.st_dev, info.st_ino) != (actual.st_dev, actual.st_ino)
                or actual.st_size > limit):
            raise PackageManifestError("PACKAGE_FILE_CHANGED")
        data = handle.read(limit + 1)
    if len(data) > limit:
        raise PackageManifestError("FILE_TOO_LARGE")
    return data


def _yaml(data: bytes):
    try:
        return yaml.load(data.decode("utf-8"), Loader=_StrictLoader)
    except PackageManifestError:
        raise
    except (yaml.YAMLError, UnicodeError, RecursionError) as exc:
        raise PackageManifestError("INVALID_YAML") from exc


def _valid_path(value: str) -> bool:
    if not isinstance(value, str) or not value or len(value) > 240:
        return False
    if "\\" in value or ":" in value or "\x00" in value:
        return False
    parts = value.split("/")
    return (not PurePosixPath(value).is_absolute()
            and len(parts) <= 8
            and all(p not in ("", ".", "..") and not p.startswith(".")
                    for p in parts))


def _inventory(directory: Path) -> dict[str, Path]:
    found = {}
    pending = [directory]
    entries = 0
    while pending:
        parent = pending.pop()
        for child in parent.iterdir():
            entries += 1
            if entries > _MAX_ENTRIES:
                raise PackageManifestError("PACKAGE_TOO_MANY_ENTRIES")
            relative = child.relative_to(directory).as_posix()
            if not _valid_path(relative) or child.is_symlink() or child.is_junction():
                raise PackageManifestError("UNSAFE_PACKAGE_PATH")
            mode = child.lstat().st_mode
            if stat.S_ISDIR(mode):
                # Bytecode caches are interpreter artifacts, not package payload:
                # running the shipped tests in place must never alter the pinned inventory.
                if child.name == "__pycache__":
                    continue
                pending.append(child)
            elif stat.S_ISREG(mode):
                found[relative] = child
            else:
                raise PackageManifestError("INVALID_PACKAGE_ENTRY")
    return found


def verify_dependency_pins(data: bytes, dependency_root: Path | None) -> None:
    """Check declared shared release inputs, not complete transitive closure."""
    if dependency_root is None:
        raise PackageManifestError("PACKAGE_DEPENDENCY_ROOT_REQUIRED")
    raw = _yaml(data)
    if (not isinstance(raw, dict) or set(raw) != {"schema_version", "files"}
            or type(raw["schema_version"]) is not int or raw["schema_version"] != 1
            or not isinstance(raw["files"], dict) or not 1 <= len(raw["files"]) <= _MAX_ENTRIES):
        raise PackageManifestError("PACKAGE_DEPENDENCY_SCHEMA_INVALID")
    root = Path(dependency_root).resolve(strict=True)
    for name, pin in raw["files"].items():
        if (not _valid_path(name)
                or not (name == "requirements.lock"
                        or (name.startswith("src/forex_ai/") and name.endswith(".py")))
                or not isinstance(pin, str) or not re.fullmatch(r"[a-f0-9]{64}", pin)):
            raise PackageManifestError("PACKAGE_DEPENDENCY_PATH_INVALID")
        parts = PurePosixPath(name).parts
        if any(p.is_symlink() or p.is_junction() for p in
               (root / Path(*parts[:n]) for n in range(1, len(parts) + 1))):
            raise PackageManifestError("PACKAGE_DEPENDENCY_PATH_UNSAFE")
        try:
            actual = hashlib.sha256(_read(root / Path(*parts), _MAX_FILE)).hexdigest()
        except OSError as exc:
            raise PackageManifestError("PACKAGE_DEPENDENCY_UNAVAILABLE") from exc
        if actual != pin:
            raise PackageManifestError("PACKAGE_DEPENDENCY_HASH_MISMATCH")


def verify_package(
    root: Path,
    directory: Path,
    *,
    approved_fingerprints: Collection[str] = (),
    retired_ids: Collection[str] = (),
    dependency_root: Path | None = None,
) -> VerifiedPackage:
    """Capture verified immutable source/preset bytes before any import.

    The root is a caller-selected trust boundary. Installation/loading must
    revalidate the pinned bytes in an immutable location before executing code.
    """
    try:
        root_abs = Path(root).absolute()
        root = Path(root).resolve(strict=True)
        directory = Path(directory).absolute()
        try:
            relative = directory.relative_to(root)
        except ValueError:
            try:
                relative = directory.relative_to(root_abs)
            except ValueError as exc:
                # Windows 8.3 short names (e.g. RUNNER~1 vs runneradmin) can differ
                # between unresolved TEMP paths and Path.resolve(); check layout
                # without resolving symlinks under root.
                if (directory.exists()
                        and not directory.is_symlink() and not directory.is_junction()
                        and not directory.parent.is_symlink() and not directory.parent.is_junction()
                        and directory.parent.parent.exists()
                        and directory.parent.parent.resolve(strict=True) == root):
                    relative = Path(directory.parent.name, directory.name)
                else:
                    raise PackageManifestError("INVALID_PACKAGE_LAYOUT") from exc
        if len(relative.parts) != 2 or not _valid_path(relative.as_posix()):
            raise PackageManifestError("INVALID_PACKAGE_LAYOUT")
        if (any(p.is_symlink() or p.is_junction() for p in
                (root / Path(*relative.parts[:n]) for n in (1, 2)))
                or any(p.is_symlink() or p.is_junction() for p in
                       (root_abs / Path(*relative.parts[:n]) for n in (1, 2)))
                or not directory.is_dir()):
            raise PackageManifestError("UNSAFE_PACKAGE_PATH")
        directory = root / relative
        files = _inventory(directory)
        if "manifest.yaml" not in files:
            raise PackageManifestError("MANIFEST_MISSING")
        manifest_bytes = _read(files.pop("manifest.yaml"), _MAX_YAML)
        raw = _yaml(manifest_bytes)
        if (not isinstance(raw, dict) or set(raw) != _FIELDS
                or type(raw["schema_version"]) is not int
                or raw["schema_version"] != 1):
            raise PackageManifestError("INVALID_MANIFEST_SCHEMA")
        sid, version, instrument, tf, clock = (
            raw[k] for k in ("strategy_id", "version", "instrument",
                             "decision_timeframe", "signal_clock"))
        if (not all(isinstance(x, str) for x in (sid, version, instrument, tf, clock))
                or not re.fullmatch(r"[a-z][a-z0-9_]{1,79}", sid)
                or not re.fullmatch(r"[0-9]+(?:\.[0-9]+){2}(?:[-+][A-Za-z0-9.-]+)?", version)
                or not re.fullmatch(r"[A-Z][A-Z0-9]{2,19}", instrument)
                or not re.fullmatch(r"(?:MN|M|H|D|W)[1-9][0-9]*", tf)
                or clock != "closed_bar"):
            raise PackageManifestError("INVALID_MANIFEST_IDENTITY")
        if sid in retired_ids:
            raise PackageManifestError("RETIRED_STRATEGY")
        if relative.parts[0] != instrument or not re.fullmatch(
                re.escape(tf) + r"_[A-Za-z0-9_]+", relative.parts[1]):
            raise PackageManifestError("FOLDER_SCOPE_MISMATCH")
        declared = raw["files"]
        if (not isinstance(declared, dict)
                or not _REQUIRED_FILES <= set(declared)
                or set(declared) != set(files)
                or not any(p.startswith("tests/") and p.endswith(".py") for p in files)
                or not any(p.startswith("evidence/") for p in files)):
            raise PackageManifestError("PACKAGE_INVENTORY_MISMATCH")
        total = 0
        hashes = {}
        production_bytes = {}
        for name, expected in sorted(declared.items()):
            if not _valid_path(name) or not isinstance(expected, str) or not re.fullmatch(
                    r"[a-f0-9]{64}", expected):
                raise PackageManifestError("INVALID_FILE_DECLARATION")
            data = _read(files[name], _MAX_YAML if name == "config.yaml" else _MAX_FILE)
            total += len(data)
            if total > _MAX_TOTAL:
                raise PackageManifestError("PACKAGE_TOO_LARGE")
            actual = hashlib.sha256(data).hexdigest()
            if actual != expected:
                raise PackageManifestError("FILE_HASH_MISMATCH")
            hashes[name] = actual
            if name in _REQUIRED_FILES:
                production_bytes[name] = data
            if name == DEPENDENCY_PINS:
                verify_dependency_pins(data, dependency_root)
            if name == "config.yaml":
                preset = _yaml(data)
                if (not isinstance(preset, dict) or set(preset) != {"parameters"}
                        or not isinstance(preset["parameters"], dict)
                        or preset["parameters"].get("decision_timeframe") != tf):
                    raise PackageManifestError("PRESET_SCOPE_MISMATCH")
        # Manifest commits to the exact inventory and each verified file digest.
        fingerprint = hashlib.sha256(manifest_bytes).hexdigest()
        descriptor = PackageDescriptor(sid, version, instrument, tf, clock, directory,
                                       fingerprint, hashes["config.yaml"],
                                       tuple(sorted(hashes.items())),
                                       fingerprint in approved_fingerprints)
        return VerifiedPackage(descriptor, MappingProxyType(production_bytes))
    except PackageManifestError:
        raise
    except (OSError, ValueError, TypeError, RecursionError) as exc:
        raise PackageManifestError("PACKAGE_UNREADABLE") from exc


def inspect_package(
    root: Path, directory: Path, *,
    approved_fingerprints: Collection[str] = (),
    retired_ids: Collection[str] = (),
    dependency_root: Path | None = None,
) -> PackageDescriptor:
    """Compatibility API: inspection never imports strategy code."""
    return verify_package(root, directory, approved_fingerprints=approved_fingerprints,
                          retired_ids=retired_ids, dependency_root=dependency_root).descriptor
