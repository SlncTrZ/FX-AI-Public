#!/usr/bin/env python3
"""Read-only, fail-closed update decision for an already provisioned FX-AI host.

This intentionally does not fetch, install, start services, change controls or
modify any file. Activation remains in deploy_local.sh -> release_bundle.py.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from forex_ai.versioning import _TAG

SHA = re.compile(r"^[0-9a-f]{40}$")


class UpdateBlocked(RuntimeError):
    """Release cannot safely proceed; the current installation stays intact."""


def version(tag: str) -> tuple[int, int, int]:
    if not isinstance(tag, str) or not _TAG.fullmatch(tag):
        raise UpdateBlocked("UPDATE_TAG_INVALID")
    major, minor, patch = map(int, tag[1:].split("."))
    return major, minor, patch


def decide(*, home: Path, runtime_root: Path, runtime_venv: Path,
           target_tag: str, target_sha: str) -> str:
    target_version = version(target_tag)
    if not SHA.fullmatch(target_sha):
        raise UpdateBlocked("UPDATE_SHA_INVALID")
    marker = home / ".local/state/forex-ai/release-maintenance"
    if marker.exists():
        raise UpdateBlocked("UPDATE_RECOVERY_REQUIRED")
    links = {
        "core": runtime_root / "current",
        "owner": runtime_root.with_name(runtime_root.name + "-owner") / "current",
        "monitor": runtime_root.with_name(runtime_root.name + "-monitor") / "current",
        "venv": runtime_venv,
    }
    if not all(link.is_symlink() for link in links.values()):
        raise UpdateBlocked("UPDATE_EXISTING_INSTALL_REQUIRED")
    try:
        paths = {name: link.resolve(strict=True) for name, link in links.items()}
    except (OSError, RuntimeError):
        raise UpdateBlocked("UPDATE_ALIAS_BROKEN") from None
    if not (paths["core"] == paths["owner"] == paths["monitor"]):
        raise UpdateBlocked("UPDATE_COMPONENTS_OUT_OF_SYNC")
    if not paths["venv"].is_dir():
        raise UpdateBlocked("UPDATE_VENV_UNAVAILABLE")
    try:
        manifest = json.loads((paths["core"] / "release_manifest.json").read_text())
        bundle = json.loads((paths["core"] / "release_bundle.json").read_text())
        active_tag = manifest["release_tag"]
        active_sha = manifest["git_sha"]
    except (OSError, ValueError, KeyError, TypeError):
        raise UpdateBlocked("UPDATE_ACTIVE_RELEASE_UNVERIFIED") from None
    if (not isinstance(active_sha, str) or not SHA.fullmatch(active_sha)
            or bundle.get("release_tag") != active_tag
            or bundle.get("git_sha") != active_sha
            or bundle.get("release_id") != f"{active_tag}:{active_sha}"):
        raise UpdateBlocked("UPDATE_ACTIVE_RELEASE_MISMATCH")
    active_version = version(active_tag)
    if active_version > target_version:
        raise UpdateBlocked("UPDATE_DOWNGRADE_REFUSED")
    if active_version == target_version:
        if active_sha != target_sha:
            raise UpdateBlocked("UPDATE_IMMUTABLE_TAG_CONFLICT")
        return "ALREADY_CURRENT"
    return "UPDATE_REQUIRED"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--home", type=Path, required=True)
    parser.add_argument("--runtime-root", type=Path, required=True)
    parser.add_argument("--runtime-venv", type=Path, required=True)
    parser.add_argument("--tag", required=True)
    parser.add_argument("--sha", required=True)
    args = parser.parse_args()
    try:
        print(decide(home=args.home, runtime_root=args.runtime_root,
                     runtime_venv=args.runtime_venv,
                     target_tag=args.tag, target_sha=args.sha))
    except UpdateBlocked as exc:
        parser.exit(2, f"{exc}\n")


if __name__ == "__main__":
    main()
