"""Safe, read-only update decision and replay/rollback boundaries."""
from __future__ import annotations

import json
from pathlib import Path
import sys

import pytest

from scripts.update_policy import UpdateBlocked, decide

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="requires symlink creation privilege on Windows")


@pytest.fixture
def installed(tmp_path):
    home = tmp_path / "operator"
    runtime_root = home / "apps/forex-ai"
    release = runtime_root / "releases/older"
    release.mkdir(parents=True)
    venv = runtime_root / "venvs/older"
    venv.mkdir(parents=True)
    active_tag, active_sha = "v0.0.11", "a" * 40
    (release / "release_manifest.json").write_text(json.dumps({
        "release_tag": active_tag, "git_sha": active_sha,
    }))
    (release / "release_bundle.json").write_text(json.dumps({
        "release_tag": active_tag, "git_sha": active_sha,
        "release_id": f"{active_tag}:{active_sha}",
    }))
    for link in (
        runtime_root / "current",
        runtime_root.with_name("forex-ai-owner") / "current",
        runtime_root.with_name("forex-ai-monitor") / "current",
    ):
        link.parent.mkdir(parents=True, exist_ok=True)
        link.symlink_to(release, target_is_directory=True)
    venv_link = home / ".venvs/forex-ai-runtime"
    venv_link.parent.mkdir(parents=True)
    venv_link.symlink_to(venv, target_is_directory=True)
    return home, runtime_root, venv_link, release


def evaluate(installed, tag="v0.0.12", sha="b" * 40):
    home, root, venv, _ = installed
    return decide(home=home, runtime_root=root,
                  runtime_venv=venv, target_tag=tag, target_sha=sha)


def test_next_tag_requires_update_without_touching_active_install(installed):
    _, _, _, release = installed
    old_manifest = (release / "release_manifest.json").read_bytes()
    old_bundle = (release / "release_bundle.json").read_bytes()
    assert evaluate(installed) == "UPDATE_REQUIRED"
    assert (release / "release_manifest.json").read_bytes() == old_manifest
    assert (release / "release_bundle.json").read_bytes() == old_bundle


def test_exact_active_tag_is_noop(installed):
    assert evaluate(installed, "v0.0.11", "a" * 40) == "ALREADY_CURRENT"


def test_tag_mutation_or_downgrade_rejected(installed):
    with pytest.raises(UpdateBlocked, match="UPDATE_IMMUTABLE_TAG_CONFLICT"):
        evaluate(installed, "v0.0.11", "b" * 40)
    with pytest.raises(UpdateBlocked, match="UPDATE_DOWNGRADE_REFUSED"):
        evaluate(installed, "v0.0.10", "b" * 40)


def test_pending_cutover_blocks_update(installed):
    home, _, _, _ = installed
    marker = home / ".local/state/forex-ai/release-maintenance"
    marker.parent.mkdir(parents=True)
    marker.write_text("{}")
    with pytest.raises(UpdateBlocked, match="UPDATE_RECOVERY_REQUIRED"):
        evaluate(installed)


def test_missing_or_diverged_alias_blocks_update(installed):
    home, root, _, release = installed
    owner_link = root.with_name("forex-ai-owner") / "current"
    owner_link.unlink()
    with pytest.raises(UpdateBlocked, match="UPDATE_EXISTING_INSTALL_REQUIRED"):
        evaluate(installed)
    other = root / "releases/unrelated"
    other.mkdir(parents=True)
    owner_link.symlink_to(other, target_is_directory=True)
    with pytest.raises(UpdateBlocked, match="UPDATE_COMPONENTS_OUT_OF_SYNC"):
        evaluate(installed)


def test_unsealed_installation_blocks_update(installed):
    _, _, _, release = installed
    (release / "release_bundle.json").unlink()
    with pytest.raises(UpdateBlocked, match="UPDATE_ACTIVE_RELEASE_UNVERIFIED"):
        evaluate(installed)


def test_invalid_target_rejected(installed):
    with pytest.raises(UpdateBlocked, match="UPDATE_TAG_INVALID"):
        evaluate(installed, "invalid", "b" * 40)
    with pytest.raises(UpdateBlocked, match="UPDATE_SHA_INVALID"):
        evaluate(installed, "v0.0.12", "bad")
