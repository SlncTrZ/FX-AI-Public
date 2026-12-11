from __future__ import annotations

import json
import subprocess
from datetime import datetime, timezone
from pathlib import Path

import pytest

from forex_ai.journal.db import SCHEMA_VERSION
from forex_ai.release import assert_clean_source, build_release_manifest, sha256_file, write_release_manifest


UTC = timezone.utc


def test_release_manifest_is_complete_and_stable_for_fixed_inputs(tmp_path):
    repo = Path(__file__).resolve().parents[1]
    when = datetime(2026, 9, 3, 8, 0, tzinfo=UTC)
    first = build_release_manifest(repo, now_utc=when)
    second = build_release_manifest(repo, now_utc=when)
    assert first == second
    assert first.fingerprint == second.fingerprint
    assert len(first.git_sha) == 40
    assert first.release_tag == "" or first.release_tag.startswith(("v0.0.", "v0.1.", "v0.2.", "v0.3."))
    assert len(first.config_sha256) == 64
    assert len(first.dependency_lock_sha256) == 64
    assert first.database_schema_version == SCHEMA_VERSION
    assert "@sha256:" in first.mt5_image
    output = tmp_path / "release_manifest.json"
    write_release_manifest(repo, output, now_utc=when)
    payload = json.loads(output.read_text())
    assert payload["release_fingerprint"] == first.fingerprint
    assert payload["release_tag"] == first.release_tag
    assert payload["dependency_lock_sha256"] == sha256_file(repo / "requirements.lock")


def test_assert_clean_source_rejects_dirty_tree(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.invalid"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True)
    (repo / "x.txt").write_text("one\n")
    subprocess.run(["git", "add", "x.txt"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-qm", "init"], cwd=repo, check=True)
    assert_clean_source(repo)
    (repo / "x.txt").write_text("two\n")
    with pytest.raises(RuntimeError, match="clean Git working tree"):
        assert_clean_source(repo)


def test_lock_contains_hashes_and_mt5_image_is_not_latest():
    repo = Path(__file__).resolve().parents[1]
    lock_lines = [line for line in (repo / "requirements.lock").read_text().splitlines() if line.strip() and not line.strip().startswith("#")]
    assert lock_lines
    assert all("==" in line and "--hash=sha256:" in line for line in lock_lines)
    image = (repo / "config" / "mt5_image.txt").read_text().strip()
    assert image.startswith("lprett/mt5linux@sha256:")
    assert ":latest" not in image


def test_r8_release_identity_parity_across_packaging_manifests_and_endpoints(tmp_path):
    """FX-IA-005: Single release metadata contract across pyproject, __version__, manifests, UI stamp, and endpoints."""
    import forex_ai
    from forex_ai.dashboard.server import _release_info
    from forex_ai.release import sync_version_metadata, validate_release_identity_parity

    repo = Path(__file__).resolve().parents[1]
    parity = validate_release_identity_parity(repo)
    current_tag = json.loads((repo / "release_manifest.json").read_text())["release_tag"]
    current_version = current_tag.removeprefix("v")
    assert parity["release_tag"] == current_tag
    assert parity["package_version"] == current_version == forex_ai.__version__

    # Verify _release_info exposes both release_tag and package_version consistently
    rel_info = _release_info(repo / "release_manifest.json")
    assert rel_info["version"] == current_tag
    assert rel_info["release_tag"] == current_tag
    assert rel_info["package_version"] == current_version

    # Verify UI build-integrity.json validation & drift detection on a sandbox repo
    sandbox = tmp_path / "repo_r8"
    sandbox.mkdir()
    (sandbox / "src" / "forex_ai").mkdir(parents=True)
    (sandbox / "pyproject.toml").write_text('[project]\nname = "fx-ai"\nversion = "0.0.1"\n', encoding="utf-8")
    (sandbox / "src" / "forex_ai" / "__init__.py").write_text('__version__ = "0.0.1"\n', encoding="utf-8")
    (sandbox / "release_manifest.json").write_text(
        json.dumps({"release_tag": "v0.0.1", "version": "v0.0.1", "package_version": "0.0.1", "git_sha": "a" * 40}) + "\n",
        encoding="utf-8",
    )
    (sandbox / "owner_manifest.json").write_text(
        json.dumps({"release_tag": "v0.0.1", "backend_release": "v0.0.1", "monitor_release": "v0.0.1"}) + "\n",
        encoding="utf-8",
    )
    ui_dist = sandbox / "dist"
    ui_dist.mkdir()
    (ui_dist / "build-integrity.json").write_text(
        json.dumps({"release_id": f"v0.0.1:{'a' * 40}"}) + "\n",
        encoding="utf-8",
    )
    assert validate_release_identity_parity(sandbox, expected_tag="v0.0.1", ui_dist=ui_dist)["ui_release_id"] == f"v0.0.1:{'a' * 40}"

    # Tampered UI stamp must fail closed
    (ui_dist / "build-integrity.json").write_text(json.dumps({"release_id": f"v0.0.9:{'a' * 40}"}) + "\n", encoding="utf-8")
    with pytest.raises(ValueError, match="UI_RELEASE_ID_MISMATCH"):
        validate_release_identity_parity(sandbox, expected_tag="v0.0.1", ui_dist=ui_dist)

    # sync_version_metadata updates all metadata files atomically
    synced = sync_version_metadata(sandbox, "v0.0.2")
    assert synced == {"release_tag": "v0.0.2", "package_version": "0.0.2"}
    assert '"0.0.2"' in (sandbox / "pyproject.toml").read_text(encoding="utf-8")
    assert '__version__ = "0.0.2"' in (sandbox / "src" / "forex_ai" / "__init__.py").read_text(encoding="utf-8")
    assert json.loads((sandbox / "owner_manifest.json").read_text(encoding="utf-8"))["release_tag"] == "v0.0.2"
