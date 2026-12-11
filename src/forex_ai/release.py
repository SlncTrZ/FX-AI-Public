from __future__ import annotations

import hashlib
import json
import re
import subprocess
import tomllib
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path

import yaml

from forex_ai import __version__ as PACKAGE_VERSION
from forex_ai.intelligence.prompts import PROMPT_VERSION
from forex_ai.journal.db import SCHEMA_VERSION
from forex_ai.versioning import _TAG, assert_release_tag, release_tag_or_empty

def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def combined_sha256(paths: tuple[Path, ...]) -> str:
    digest = hashlib.sha256()
    for path in sorted(paths, key=lambda item: item.as_posix()):
        digest.update(path.name.encode("utf-8"))
        digest.update(b"\0")
        digest.update(path.read_bytes())
        digest.update(b"\0")
    return digest.hexdigest()


def git_output(repo_root: Path, *args: str) -> str:
    return subprocess.check_output(["git", "-C", str(repo_root), *args], text=True).strip()


def assert_clean_source(repo_root: Path) -> None:
    status = git_output(repo_root, "status", "--porcelain")
    if status:
        raise RuntimeError("production release requires a clean Git working tree")


def assert_synced_with_upstream(repo_root: Path) -> None:
    branch = subprocess.run(["git", "-C", str(repo_root), "symbolic-ref", "-q", "HEAD"],
                            capture_output=True, text=True)
    if branch.returncode == 1:
        tag = assert_release_tag(repo_root)
        remote = git_output(repo_root, "ls-remote", "--tags", "origin", f"refs/tags/{tag}^{{}}")
        expected = git_output(repo_root, "rev-parse", "HEAD")
        if not remote or remote.split()[0] != expected:
            raise RuntimeError("Detached release requires an exact published remote annotated tag")
        return
    if branch.returncode != 0:
        raise RuntimeError("Cannot determine release branch")
    upstream = git_output(repo_root, "rev-parse", "--abbrev-ref", "@{upstream}")
    ahead = git_output(repo_root, "rev-list", "--count", f"{upstream}..HEAD")
    behind = git_output(repo_root, "rev-list", "--count", f"HEAD..{upstream}")
    if ahead != "0" or behind != "0":
        raise RuntimeError(f"production release requires source synchronized with {upstream}; ahead={ahead} behind={behind}")


@dataclass(frozen=True)
class ReleaseManifest:
    release_tag: str
    git_sha: str
    config_sha256: str
    dependency_lock_sha256: str
    database_schema_version: int
    prompt_version: str
    llm_provider: str
    llm_model: str
    mt5_image: str
    release_timestamp_utc: str
    package_version: str = PACKAGE_VERSION
    strategy_package_pins_sha256: str | None = None

    @property
    def fingerprint(self) -> str:
        payload = asdict(self)
        if self.strategy_package_pins_sha256 is None:
            payload.pop("strategy_package_pins_sha256")
        raw = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
        return hashlib.sha256(raw).hexdigest()

    def as_dict(self) -> dict[str, object]:
        payload = asdict(self)
        if self.strategy_package_pins_sha256 is None:
            payload.pop("strategy_package_pins_sha256")
        payload["version"] = self.release_tag
        payload["release_fingerprint"] = self.fingerprint
        return payload


def read_pyproject_version(repo_root: Path) -> str:
    data = tomllib.loads((repo_root / "pyproject.toml").read_text(encoding="utf-8"))
    project = data.get("project") if isinstance(data, dict) else None
    version = project.get("version") if isinstance(project, dict) else None
    if not isinstance(version, str) or not version.strip():
        raise ValueError("PYPROJECT_VERSION_MISSING")
    return version.strip()


def _read_init_version(repo_root: Path) -> str:
    init_file = repo_root / "src" / "forex_ai" / "__init__.py"
    if init_file.is_file():
        match = re.search(r'(?m)^__version__\s*=\s*"([^"]+)"', init_file.read_text(encoding="utf-8"))
        if match:
            return match.group(1).strip()
    return PACKAGE_VERSION


def validate_release_identity_parity(
    repo_root: Path,
    *,
    expected_tag: str | None = None,
    ui_dist: Path | None = None,
) -> dict[str, object]:
    """Verify single release metadata contract across packaging, manifests, and UI stamp."""
    pyproject_version = read_pyproject_version(repo_root)
    init_version = _read_init_version(repo_root)
    if pyproject_version != init_version:
        raise ValueError(
            f"RELEASE_PACKAGE_VERSION_MISMATCH: pyproject={pyproject_version} != forex_ai.__version__={init_version}"
        )

    release_path = repo_root / "release_manifest.json"
    owner_path = repo_root / "owner_manifest.json"
    release_doc = json.loads(release_path.read_text(encoding="utf-8"))
    owner_doc = json.loads(owner_path.read_text(encoding="utf-8"))

    tag = release_doc.get("release_tag")
    if not isinstance(tag, str) or not _TAG.fullmatch(tag):
        raise ValueError(f"RELEASE_MANIFEST_TAG_INVALID: {tag!r}")
    if expected_tag is not None and tag != expected_tag:
        raise ValueError(f"RELEASE_TAG_MISMATCH: expected={expected_tag} != manifest={tag}")

    expected_pkg_ver = tag.removeprefix("v")
    if pyproject_version != expected_pkg_ver:
        raise ValueError(
            f"RELEASE_TAG_PACKAGE_MISMATCH: tag={tag} expects package_version={expected_pkg_ver}, got {pyproject_version}"
        )

    manifest_pkg = release_doc.get("package_version")
    if manifest_pkg is not None and str(manifest_pkg).strip() != pyproject_version:
        raise ValueError(
            f"RELEASE_MANIFEST_PACKAGE_MISMATCH: manifest={manifest_pkg} != pyproject={pyproject_version}"
        )

    expected_owner = {
        "release_tag": tag,
        "backend_release": tag,
        "monitor_release": tag,
    }
    if owner_doc != expected_owner:
        raise ValueError(f"OWNER_MANIFEST_MISMATCH: got={owner_doc} expected={expected_owner}")

    ui_release_id: str | None = None
    if ui_dist is not None:
        stamp_path = ui_dist / "build-integrity.json"
        if not stamp_path.is_file():
            raise FileNotFoundError(f"UI_BUILD_INTEGRITY_MISSING: {stamp_path}")
        stamp = json.loads(stamp_path.read_text(encoding="utf-8"))
        ui_release_id = str(stamp.get("release_id") or "")
        git_sha = str(release_doc.get("git_sha") or "").strip()
        if git_sha:
            expected_rid = f"{tag}:{git_sha}"
            if ui_release_id != expected_rid:
                raise ValueError(f"UI_RELEASE_ID_MISMATCH: got={ui_release_id!r} expected={expected_rid!r}")
        elif not ui_release_id.startswith(f"{tag}:"):
            raise ValueError(f"UI_RELEASE_TAG_MISMATCH: got={ui_release_id!r} expected prefix={tag + ':'!r}")

    return {
        "release_tag": tag,
        "package_version": pyproject_version,
        "git_sha": str(release_doc.get("git_sha") or ""),
        "ui_release_id": ui_release_id,
    }


def sync_version_metadata(repo_root: Path, tag: str) -> dict[str, str]:
    """Synchronize pyproject.toml, __init__.py, release_manifest.json, and owner_manifest.json to tag."""
    if not _TAG.fullmatch(tag):
        raise ValueError(f"INVALID_RELEASE_TAG: {tag!r}")
    pkg_ver = tag.removeprefix("v")

    pyproject_path = repo_root / "pyproject.toml"
    pyproject_text = pyproject_path.read_text(encoding="utf-8")
    updated_pyproject, count = re.subn(
        r'(?m)^version\s*=\s*"[^"]+"',
        f'version = "{pkg_ver}"',
        pyproject_text,
        count=1,
    )
    if count != 1:
        raise ValueError("PYPROJECT_VERSION_FIELD_NOT_FOUND")
    pyproject_path.write_text(updated_pyproject, encoding="utf-8")

    init_path = repo_root / "src" / "forex_ai" / "__init__.py"
    init_path.write_text(f'__version__ = "{pkg_ver}"\n', encoding="utf-8")

    rel_path = repo_root / "release_manifest.json"
    rel_doc = json.loads(rel_path.read_text(encoding="utf-8")) if rel_path.is_file() else {}
    rel_doc["release_tag"] = tag
    rel_doc["version"] = tag
    rel_doc["package_version"] = pkg_ver
    rel_path.write_text(json.dumps(rel_doc, indent=2) + "\n", encoding="utf-8")

    owner_path = repo_root / "owner_manifest.json"
    owner_doc = {
        "release_tag": tag,
        "backend_release": tag,
        "monitor_release": tag,
    }
    owner_path.write_text(json.dumps(owner_doc, indent=2) + "\n", encoding="utf-8")
    return {"release_tag": tag, "package_version": pkg_ver}


def build_release_manifest(repo_root: Path, *, now_utc: datetime | None = None,
                           require_tag: bool = False) -> ReleaseManifest:
    lock = repo_root / "requirements.lock"
    config_paths = tuple(repo_root / "config" / name for name in ("app.yaml", "risk.yaml", "llm.yaml", "mt5_image.txt", "strategy.yaml", "sizing-policy.json", "observation-worker.json", "scan-archive.json"))
    image_file = repo_root / "config" / "mt5_image.txt"
    missing = [str(path) for path in (lock, *config_paths) if not path.is_file()]
    if missing:
        raise FileNotFoundError(f"release inputs missing: {missing}")
    llm = yaml.safe_load((repo_root / "config" / "llm.yaml").read_text(encoding="utf-8")) or {}
    from forex_ai.strategy.package_release import read_reviewed_pin_index, validate_reviewed_packages
    package_index = read_reviewed_pin_index(repo_root)
    if package_index is not None:
        validate_reviewed_packages(package_index)
    now = (now_utc or datetime.now(timezone.utc)).astimezone(timezone.utc)
    return ReleaseManifest(
        release_tag=assert_release_tag(repo_root) if require_tag else release_tag_or_empty(repo_root),
        git_sha=git_output(repo_root, "rev-parse", "HEAD"),
        config_sha256=combined_sha256(config_paths),
        dependency_lock_sha256=sha256_file(lock),
        database_schema_version=SCHEMA_VERSION,
        prompt_version=PROMPT_VERSION,
        llm_provider=str(llm.get("provider") or ""),
        llm_model=str(llm.get("model") or ""),
        mt5_image=image_file.read_text(encoding="utf-8").strip(),
        release_timestamp_utc=now.isoformat(timespec="seconds"),
        strategy_package_pins_sha256=package_index.fingerprint if package_index else None,
    )


def write_release_manifest(repo_root: Path, output_path: Path, *,
                           now_utc: datetime | None = None,
                           require_tag: bool = False) -> ReleaseManifest:
    manifest = build_release_manifest(repo_root, now_utc=now_utc, require_tag=require_tag)
    output_path.write_text(json.dumps(manifest.as_dict(), indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return manifest


PRIVATE_CONTROL_FILES = (
    "01_PROJECT_BRIEF.md",
    "02_CURRENT_STATE_AND_CODE_MAP.md",
    "03_TARGET_CONTRACTS_AND_DATA.md",
    "04_IMPLEMENTATION_WORKPLAN.md",
    "05_TESTS_OPERATIONS_AND_HANDOFF.md",
)


def private_control_manifest(directory: Path) -> dict:
    """Validate the current five control authorities; do not include audit reports."""
    import re
    from datetime import date
    actual = sorted(p.name for p in directory.glob("*.md"))
    if actual != list(PRIVATE_CONTROL_FILES):
        raise ValueError(f"Five current private control documents required; found {actual}")
    hashes, revisions = {}, {}
    for name in PRIVATE_CONTROL_FILES:
        data = (directory / name).read_bytes()
        revision = re.search(rb"Revision: (20\d{2}-\d{2}-\d{2})", data[:1024])
        if not data or b"PRIVATE CONTROL DOCUMENT" not in data[:1024] or not revision:
            raise ValueError(f"Private control revision missing: {name}")
        parsed = date.fromisoformat(revision.group(1).decode("ascii"))
        if parsed < date(2026, 10, 31):
            raise ValueError(f"Private control revision is stale: {name}")
        if parsed > datetime.now(timezone.utc).date():
            raise ValueError(f"Private control revision is in the future: {name}")
        revisions[name] = parsed.isoformat()
        hashes[name] = hashlib.sha256(data).hexdigest()
    return {"schema": "forex-ai-private-controls-v2", "sha256": hashes,
            "revisions": revisions}
