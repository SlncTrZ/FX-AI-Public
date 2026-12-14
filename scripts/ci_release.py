#!/usr/bin/env python3
"""Build and verify a tagged FX-AI release archive (stdlib only).

CI owns artifact construction. The deploy host verifies the archive before
copying its built UI and wheel to an immutable tag checkout. This script never
activates services, migrates a database, or contacts a broker.
"""
from __future__ import annotations

import argparse
import hashlib
import io
import json
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import tomllib
import zipfile

# Keep the verifier stdlib-only, including before the wheel is installed.
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from forex_ai.versioning import _TAG, assert_release_tag

_FIXED_UI = (
    "index.html", "package.json", "package-lock.json", "tsconfig.json",
    "vite.config.ts", "tailwind.config.js", "postcss.config.js",
)


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def check_package_pin_index(root: Path, manifest: dict) -> None:
    """Bind the independently reviewed index into CI's verified archive."""
    index = root / "deploy/strategy-package-pins.json"
    if index.is_symlink():
        raise ValueError("CI_RELEASE_PACKAGE_INDEX_UNSAFE")
    if not index.is_file() and (root / "deploy/strategies").exists():
        raise ValueError("CI_RELEASE_PACKAGE_INDEX_MISSING")
    actual = sha256(index) if index.is_file() else None
    if manifest.get("strategy_package_pins_sha256") != actual:
        raise ValueError("CI_RELEASE_PACKAGE_INDEX_MISMATCH")


def git(repo: Path, *args: str) -> str:
    return subprocess.check_output(
        ["git", "-C", str(repo), *args], text=True, stderr=subprocess.PIPE, timeout=60,
    ).strip()


def check_tag(repo: Path, tag: str, expected_sha: str | None = None) -> str:
    """Reject mutable/lightweight/non-HEAD tag and stale package metadata."""
    if not _TAG.fullmatch(tag):
        raise ValueError("CI_RELEASE_TAG_INVALID")
    if git(repo, "cat-file", "-t", f"refs/tags/{tag}") != "tag":
        raise ValueError("CI_RELEASE_TAG_NOT_ANNOTATED")
    sha = git(repo, "rev-parse", "HEAD")
    if git(repo, "status", "--porcelain"):
        raise ValueError("CI_RELEASE_SOURCE_DIRTY")
    if git(repo, "rev-list", "-n", "1", f"refs/tags/{tag}") != sha:
        raise ValueError("CI_RELEASE_TAG_COMMIT_MISMATCH")
    if expected_sha is not None and sha != expected_sha:
        raise ValueError("CI_RELEASE_EXPECTED_SHA_MISMATCH")
    if assert_release_tag(repo) != tag:
        raise ValueError("CI_RELEASE_NOT_LATEST_TAG")
    version = tag.removeprefix("v")
    pkg = tomllib.loads((repo / "pyproject.toml").read_text())["project"]["version"]
    init = (repo / "src/forex_ai/__init__.py").read_text()
    actual_init = re.search(r'(?m)^__version__\s*=\s*"([^"]+)"', init)
    release = json.loads((repo / "release_manifest.json").read_text())
    owner = json.loads((repo / "owner_manifest.json").read_text())
    if pkg != version or actual_init is None or actual_init.group(1) != version:
        raise ValueError("CI_RELEASE_PACKAGE_VERSION_MISMATCH")
    if (release.get("release_tag") != tag
            or release.get("package_version") != version
            or release.get("version") not in (tag, version)):
        raise ValueError("CI_RELEASE_SOURCE_MANIFEST_MISMATCH")
    if owner != {"release_tag": tag, "backend_release": tag, "monitor_release": tag}:
        raise ValueError("CI_RELEASE_OWNER_MANIFEST_MISMATCH")
    return sha


def ui_hash(source: Path) -> str:
    ui = source / "dashboard/ui"
    files = list(_FIXED_UI) + [
        file.relative_to(ui).as_posix() for file in (ui / "src").rglob("*") if file.is_file()
    ]
    digest = hashlib.sha256()
    for name in sorted(files):
        digest.update(name.encode())
        digest.update(b"\0")
        digest.update((ui / name).read_bytes())
        digest.update(b"\0")
    return digest.hexdigest()


def check_assets(source: Path, dist: Path, wheel: Path, tag: str, sha: str) -> None:
    release_id = f"{tag}:{sha}"
    stamp = json.loads((dist / "build-integrity.json").read_text())
    if stamp.get("release_id") != release_id:
        raise ValueError("CI_RELEASE_UI_ID_MISMATCH")
    if stamp.get("source_sha256") != ui_hash(source):
        raise ValueError("CI_RELEASE_UI_SOURCE_MISMATCH")
    if not (dist / "index.html").is_file():
        raise ValueError("CI_RELEASE_UI_INDEX_MISSING")
    assets = dist / "assets"
    if not assets.is_dir() or not any(
        release_id.encode() in asset.read_bytes() for asset in assets.glob("*.js")
    ):
        raise ValueError("CI_RELEASE_UI_BUNDLE_ID_MISSING")
    if not wheel.is_file() or wheel.suffix != ".whl":
        raise ValueError("CI_RELEASE_WHEEL_MISSING")
    with zipfile.ZipFile(wheel) as archive:
        infos = [x for x in archive.namelist() if x.endswith(".dist-info/METADATA")]
        if len(infos) != 1:
            raise ValueError("CI_RELEASE_WHEEL_METADATA_MISSING")
        metadata = archive.read(infos[0]).decode("utf-8")
        name_ok = re.search(r"(?mi)^Name:\s*fx-ai\s*$", metadata)
        version_ok = re.search(rf"(?mi)^Version:\s*{re.escape(tag[1:])}\s*$", metadata)
        if not name_ok or not version_ok:
            raise ValueError("CI_RELEASE_WHEEL_VERSION_MISMATCH")


def _manifest_files(root: Path) -> dict[str, str]:
    return {
        path.relative_to(root).as_posix(): sha256(path)
        for path in sorted(root.rglob("*")) if path.is_file()
        and path.name != "ci-artifact.json"
    }


def pack(repo: Path, tag: str, sha: str, dist: Path, wheel: Path,
         manifest: Path, archive: Path) -> None:
    check_tag(repo, tag, sha)
    check_assets(repo, dist, wheel, tag, sha)
    generated = json.loads(manifest.read_text())
    if (generated.get("release_tag") != tag or generated.get("git_sha") != sha
            or generated.get("package_version") != tag[1:]):
        raise ValueError("CI_RELEASE_GENERATED_MANIFEST_MISMATCH")
    check_package_pin_index(repo, generated)
    if archive.exists():
        raise FileExistsError("CI_RELEASE_ARCHIVE_EXISTS")
    with tempfile.TemporaryDirectory(prefix="fx-ai-release-") as temp:
        stage = Path(temp) / "source"
        stage.mkdir()
        # A Git archive includes only published, tracked source; never _private,
        # local .env, live databases, node_modules, or the CI runner's checkout.
        raw = subprocess.check_output(["git", "-C", str(repo), "archive", "--format=tar", sha])
        with tarfile.open(fileobj=io.BytesIO(raw), mode="r:") as source:
            for member in source:
                parts = Path(member.name).parts
                if (not parts or parts[0] in {'_private', '.git'}
                        or any(part.startswith('.env') for part in parts)
                        or member.name.endswith(('.db', '.db-wal', '.db-shm'))
                        or member.issym() or member.islnk() or member.isdev()):
                    raise ValueError('CI_RELEASE_FORBIDDEN_SOURCE_ASSET')
            source.extractall(stage, filter="data")
        shutil.copytree(dist, stage / "dashboard/ui/dist", dirs_exist_ok=False)
        (stage / "wheels").mkdir()
        shutil.copy2(wheel, stage / "wheels" / wheel.name)
        shutil.copy2(manifest, stage / "release_manifest.json")
        receipt = {
            "schema_version": 1,
            "release_tag": tag, "git_sha": sha,
            "release_id": f"{tag}:{sha}",
            "wheel": f"wheels/{wheel.name}",
            "wheel_sha256": sha256(wheel),
            "files": _manifest_files(stage),
        }
        (stage / "ci-artifact.json").write_text(
            json.dumps(receipt, sort_keys=True, indent=2) + "\n"
        )
        archive.parent.mkdir(parents=True, exist_ok=True)
        with tarfile.open(archive, "w:gz") as out:
            out.add(stage, arcname="fx-ai", recursive=True)
    digest = sha256(archive)
    (archive.parent / (archive.name + ".sha256")).write_text(
        f"{digest}  {archive.name}\n", encoding="utf-8"
    )


def verify(archive: Path, checksum: Path, tag: str, expected_sha: str,
           destination: Path) -> dict:
    if destination.exists():
        raise FileExistsError("CI_RELEASE_DESTINATION_EXISTS")
    expected = checksum.read_text().strip().split()
    if len(expected) != 2 or expected[1] != archive.name or expected[0] != sha256(archive):
        raise ValueError("CI_RELEASE_ARCHIVE_SHA256_MISMATCH")
    with tempfile.TemporaryDirectory(prefix="fx-ai-verify-") as temp:
        with tarfile.open(archive, "r:gz") as tar:
            for member in tar:
                parts = Path(member.name).parts
                if (not parts or parts[0] != "fx-ai"
                        or any(part == ".." for part in parts)
                        or member.issym() or member.islnk() or member.isdev()):
                    raise ValueError("CI_RELEASE_ARCHIVE_UNSAFE_MEMBER")
            tar.extractall(temp, filter="data")
        root = Path(temp) / "fx-ai"
        receipt = verify_tree(root, tag, expected_sha)
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copytree(root, destination)
        return {
            "release_id": receipt["release_id"],
            "wheel": str(destination / receipt["wheel"]),
            "wheel_sha256": receipt["wheel_sha256"],
        }


def verify_tree(root: Path, tag: str, expected_sha: str) -> dict:
    """Verify the exact bytes of an extracted release before installation."""
    if not _TAG.fullmatch(tag) or not re.fullmatch(r"[0-9a-f]{40}", expected_sha) or expected_sha == "0" * 40:
        raise ValueError("CI_RELEASE_RECEIPT_ID_MISMATCH")
    if any(path.is_symlink() or not (path.is_file() or path.is_dir()) for path in root.rglob("*")):
        raise ValueError("CI_RELEASE_ARCHIVE_UNSAFE_MEMBER")
    receipt = json.loads((root / "ci-artifact.json").read_text(encoding="utf-8"))
    if (receipt.get("release_tag") != tag or receipt.get("git_sha") != expected_sha
            or receipt.get("release_id") != f"{tag}:{expected_sha}"):
        raise ValueError("CI_RELEASE_RECEIPT_ID_MISMATCH")
    if receipt.get("files") != _manifest_files(root):
        raise ValueError("CI_RELEASE_FILE_HASH_MISMATCH")
    wheel_name = receipt.get("wheel")
    if not isinstance(wheel_name, str) or not re.fullmatch(r"wheels/[A-Za-z0-9_.-]+\.whl", wheel_name):
        raise ValueError("CI_RELEASE_WHEEL_PATH_INVALID")
    wheel = root / wheel_name
    if not wheel.is_file() or sha256(wheel) != receipt.get("wheel_sha256"):
        raise ValueError("CI_RELEASE_WHEEL_SHA256_MISMATCH")
    generated = json.loads((root / "release_manifest.json").read_text(encoding="utf-8"))
    if generated.get("release_tag") != tag or generated.get("git_sha") != expected_sha:
        raise ValueError("CI_RELEASE_MANIFEST_ID_MISMATCH")
    check_package_pin_index(root, generated)
    check_assets(root, root / "dashboard/ui/dist", wheel, tag, expected_sha)
    return receipt


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    subs = parser.add_subparsers(dest="command", required=True)
    for operation in ("check-tag", "pack", "verify"):
        sub = subs.add_parser(operation)
        sub.add_argument("--tag", required=True)
        sub.add_argument("--sha", required=True)
        if operation != "verify":
            sub.add_argument("--repo", type=Path, default=Path.cwd())
        if operation == "pack":
            for field in ("dist", "wheel", "manifest", "archive"):
                sub.add_argument("--" + field, type=Path, required=True)
        if operation == "verify":
            for field in ("archive", "checksum", "destination"):
                sub.add_argument("--" + field, type=Path, required=True)
    args = parser.parse_args()
    if args.command == "check-tag":
        print(check_tag(args.repo, args.tag, args.sha))
    elif args.command == "pack":
        pack(args.repo, args.tag, args.sha, args.dist, args.wheel,
             args.manifest, args.archive)
        print("CI_RELEASE_PACKED", args.tag)
    else:
        print(json.dumps(verify(args.archive, args.checksum, args.tag,
                                args.sha, args.destination), sort_keys=True))


if __name__ == "__main__":
    main()
