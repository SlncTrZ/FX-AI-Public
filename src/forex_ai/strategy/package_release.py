"""Release-owned package allowlist, separate from package self-declarations.

No code is imported here. Trust is inherited from the existing reviewed,
immutable release artifact; hashes are integrity, not signatures or research
certification. Operator YAML cannot choose an index, root or import path.
"""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
import re
from types import MappingProxyType
from typing import Mapping

from forex_ai.release_identity import artifact_hash, bundle_fingerprint
from forex_ai.strategy.package_manifest import PackageManifestError, _read, verify_package

PIN_INDEX = "deploy/strategy-package-pins.json"
PACKAGE_ROOT = "deploy/strategies"
PIN_FIELD = "strategy_package_pins_sha256"
_MAX_INDEX_BYTES = 131072
_MAX_PACKAGES = 256
_PIN = re.compile(r"[0-9a-f]{64}")
_PATH = re.compile(r"[A-Z][A-Z0-9]{2,19}/(?:MN|M|H|D|W)[1-9][0-9]*_[A-Za-z0-9_]{1,120}")


class PackageReleaseError(ValueError):
    pass


@dataclass(frozen=True)
class PackagePinIndex:
    root: Path
    fingerprint: str
    pins: Mapping[str, str]


def _strict_json(data: bytes) -> dict:
    def pairs(items):
        result = {}
        for key, value in items:
            if key in result:
                raise PackageReleaseError("PACKAGE_INDEX_DUPLICATE_KEY")
            result[key] = value
        return result

    try:
        value = json.loads(data.decode("utf-8"), object_pairs_hook=pairs)
    except (UnicodeError, json.JSONDecodeError, RecursionError) as exc:
        raise PackageReleaseError("PACKAGE_RELEASE_JSON_INVALID") from exc
    if not isinstance(value, dict):
        raise PackageReleaseError("PACKAGE_RELEASE_JSON_INVALID")
    return value


def read_reviewed_pin_index(release_root: Path) -> PackagePinIndex | None:
    """Read a reviewed explicit allowlist; never synthesize pins from files."""
    root = Path(release_root).resolve(strict=True)
    deploy = root / "deploy"
    path = root / PIN_INDEX
    packages = root / PACKAGE_ROOT
    if any(p.is_symlink() or p.is_junction() for p in (deploy, packages, path)):
        raise PackageReleaseError("PACKAGE_RELEASE_PATH_UNSAFE")
    if not path.exists():
        if packages.exists():
            raise PackageReleaseError("PACKAGE_PIN_INDEX_MISSING")
        return None  # historical releases only
    try:
        data = _read(path, _MAX_INDEX_BYTES)
    except (OSError, PackageManifestError) as exc:
        raise PackageReleaseError("PACKAGE_PIN_INDEX_UNREADABLE") from exc
    raw = _strict_json(data)
    if (set(raw) != {"schema_version", "packages"}
            or type(raw["schema_version"]) is not int or raw["schema_version"] != 1
            or not isinstance(raw["packages"], dict)
            or len(raw["packages"]) > _MAX_PACKAGES):
        raise PackageReleaseError("PACKAGE_PIN_INDEX_SCHEMA_INVALID")
    pins = raw["packages"]
    if any(not _PATH.fullmatch(name) or not isinstance(pin, str) or not _PIN.fullmatch(pin)
           for name, pin in pins.items()):
        raise PackageReleaseError("PACKAGE_PIN_INDEX_ENTRY_INVALID")
    if (pins or packages.exists()) and not packages.is_dir():
        raise PackageReleaseError("PACKAGE_RELEASE_ROOT_MISSING")
    return PackagePinIndex(packages, hashlib.sha256(data).hexdigest(),
                           MappingProxyType(dict(sorted(pins.items()))))


def validate_reviewed_packages(index: PackagePinIndex) -> None:
    """Inert validation for release construction, before any code executes.

    Authority is the reviewed pin index itself: a package is admitted only when
    its complete byte inventory matches its own pinned manifest SHA-256. The only
    reserved identity rule is that a package ID must be unique in the index.
    """
    if not index.pins:
        return
    seen = set()
    for relative, pin in index.pins.items():
        verified = verify_package(index.root, index.root / relative,
                                  approved_fingerprints=(pin,),
                                  dependency_root=index.root.parents[1])
        desc = verified.descriptor
        if not desc.approved:
            raise PackageReleaseError("PACKAGE_NOT_APPROVED")
        if desc.strategy_id in seen:
            raise PackageReleaseError("PACKAGE_ID_CONFLICT")
        seen.add(desc.strategy_id)


def validate_release_pin_index(release_root: Path, release: Mapping,
                               *, verify_packages: bool = True) -> PackagePinIndex | None:
    index = read_reviewed_pin_index(release_root)
    expected = release.get(PIN_FIELD)
    if (index.fingerprint if index is not None else None) != expected:
        raise PackageReleaseError("PACKAGE_RELEASE_PIN_INDEX_MISMATCH")
    if index is not None and verify_packages:
        validate_reviewed_packages(index)
    return index


def read_sealed_pin_index(release_root: Path) -> tuple[PackagePinIndex, str]:
    """Verify the package-bearing release before first schema4 compilation.

    The existing artifact seal covers deploy (including the index and packages)
    and source (including shared evaluator libraries). It is intentionally not
    a replacement for installer dependency verification or OS isolation.
    """
    root = Path(release_root).resolve(strict=True)
    try:
        release = _strict_json(_read(root / "release_manifest.json", _MAX_INDEX_BYTES))
        bundle = _strict_json(_read(root / "release_bundle.json", _MAX_INDEX_BYTES))
    except (OSError, PackageManifestError) as exc:
        raise PackageReleaseError("PACKAGE_RELEASE_SEAL_REQUIRED") from exc
    index = validate_release_pin_index(root, release, verify_packages=False)
    if index is None:
        raise PackageReleaseError("PACKAGE_PIN_INDEX_MISSING")
    identity = bundle.get("bundle_fingerprint")
    tag, sha = release.get("release_tag"), release.get("git_sha")
    expected_id = release.get("release_id") or (f"{tag}:{sha}" if tag and sha else None)
    artifacts = bundle.get("artifacts")
    if (not isinstance(identity, str) or identity != bundle_fingerprint(bundle)
            or not expected_id or bundle.get("release_id") != expected_id
            or bundle.get("release_fingerprint") != release.get("release_fingerprint")
            or bundle.get(PIN_FIELD) != index.fingerprint
            or not isinstance(artifacts, dict)
            or artifacts.get("deploy") != artifact_hash(root / "deploy")
            or artifacts.get("src") != artifact_hash(root / "src")):
        raise PackageReleaseError("PACKAGE_RELEASE_SEAL_MISMATCH")
    return index, identity
