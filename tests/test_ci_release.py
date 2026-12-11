"""Release CI regression tests: immutable tags, file hashes, and safe rejection."""
from __future__ import annotations

import json
from pathlib import Path
import subprocess
import zipfile

import pytest

from scripts import ci_release


def make_tagged_repo(tmp_path: Path, package_version: str = "0.0.1") -> tuple[Path, str, str]:
    root = tmp_path / "repo"
    root.mkdir()
    ui = root / "dashboard/ui"
    (ui / "src").mkdir(parents=True)
    for name in ci_release._FIXED_UI:
        (ui / name).write_text(f"fixture {name}\n")
    (ui / "src/App.tsx").write_text("export const App = 1;\n")
    (root / "src/forex_ai").mkdir(parents=True)
    (root / "src/forex_ai/__init__.py").write_text(
        f'__version__ = "{package_version}"\n'
    )
    (root / "pyproject.toml").write_text(
        f'[project]\nname = "fx-ai"\nversion = "{package_version}"\n'
    )
    tag = "v0.0.1"
    (root / "release_manifest.json").write_text(json.dumps({
        "release_tag": tag, "version": tag,
        "package_version": package_version,
    }))
    (root / "owner_manifest.json").write_text(json.dumps({
        "release_tag": tag, "backend_release": tag, "monitor_release": tag,
    }))
    for args in (
        ("init", "-q"), ("config", "user.email", "ci@example.invalid"),
        ("config", "user.name", "CI Fixture"), ("add", "."),
        ("commit", "-qm", "fixture"),
        ("tag", "-a", tag, "-m", "release fixture"),
    ):
        subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True)
    return root, tag, ci_release.git(root, "rev-parse", "HEAD")


def make_build(tmp_path: Path, root: Path, tag: str, sha: str) -> tuple[Path, Path, Path]:
    dist = tmp_path / "ui-dist"
    (dist / "assets").mkdir(parents=True)
    (dist / "index.html").write_text("<html>fixture</html>")
    (dist / "assets/index.js").write_text(f"const release = '{tag}:{sha}';")
    (dist / "build-integrity.json").write_text(json.dumps({
        "release_id": f"{tag}:{sha}",
        "source_sha256": ci_release.ui_hash(root),
    }))
    wheel = tmp_path / f"fx_ai-{tag[1:]}-py3-none-any.whl"
    with zipfile.ZipFile(wheel, "w") as z:
        z.writestr(f"fx_ai-{tag[1:]}.dist-info/METADATA",
                   f"Metadata-Version: 2.4\nName: fx-ai\nVersion: {tag[1:]}\n")
    manifest = tmp_path / "generated.json"
    manifest.write_text(json.dumps({
        "release_tag": tag, "git_sha": sha, "package_version": tag[1:],
    }))
    return dist, wheel, manifest


def test_tag_parity_accepts_matching_annotated_commit(tmp_path):
    root, tag, sha = make_tagged_repo(tmp_path)
    assert ci_release.check_tag(root, tag, sha) == sha


def test_cli_opens_next_series_and_ci_packages_exact_annotated_tag(tmp_path, monkeypatch):
    import fnmatch
    import sys

    import yaml

    from scripts import tag_release

    root, _, _ = make_tagged_repo(tmp_path)
    ci_release.git(root, "branch", "-M", "main")
    ci_release.git(root, "tag", "-a", "v0.2.0", "-m", "Change-Type: major\nSummary: Legacy opening")
    tag = "v0.3.0"
    (root / "src/forex_ai/__init__.py").write_text('__version__ = "0.3.0"\n')
    (root / "pyproject.toml").write_text('[project]\nname = "fx-ai"\nversion = "0.3.0"\n')
    (root / "release_manifest.json").write_text(json.dumps({
        "release_tag": tag, "version": tag, "package_version": "0.3.0",
    }))
    (root / "owner_manifest.json").write_text(json.dumps({
        "release_tag": tag, "backend_release": tag, "monitor_release": tag,
    }))
    ci_release.git(root, "commit", "-qam", "Prepare release fixture")
    sha = ci_release.git(root, "rev-parse", "HEAD")
    ci_release.git(root, "update-ref", "refs/remotes/origin/main", sha)
    monkeypatch.setattr(sys, "argv", ["tag_release.py", "--repo", str(root),
        "--kind", "major", "--open-series", tag, "--summary", "Approved fixture milestone"])
    assert tag_release.main() == 0
    assert "Series-Base: v0.2.0" in ci_release.git(root, "cat-file", "-p", tag)

    workflow = Path(__file__).resolve().parents[1] / ".github/workflows/release.yml"
    # PyYAML still treats the unquoted GitHub Actions `on` key as YAML 1.1 true.
    patterns = yaml.safe_load(workflow.read_text(encoding="utf-8"))[True]["push"]["tags"]
    assert any(fnmatch.fnmatchcase(tag, pattern) for pattern in patterns)
    assert ci_release.check_tag(root, tag, sha) == sha
    dist, wheel, manifest = make_build(tmp_path, root, tag, sha)
    archive = tmp_path / "release.tar.gz"
    ci_release.pack(root, tag, sha, dist, wheel, manifest, archive)
    receipt = ci_release.verify(archive, archive.with_suffix(".gz.sha256"), tag, sha, tmp_path / "verified")
    assert receipt["release_id"] == f"{tag}:{sha}"


def test_tag_parity_rejects_stale_package_version(tmp_path):
    root, tag, sha = make_tagged_repo(tmp_path, package_version="0.0.3")
    with pytest.raises(ValueError, match="CI_RELEASE_PACKAGE_VERSION_MISMATCH"):
        ci_release.check_tag(root, tag, sha)


def test_tag_parity_rejects_dirty_checkout_before_pack(tmp_path):
    root, tag, sha = make_tagged_repo(tmp_path)
    (root / "pyproject.toml").write_text("uncommitted\n")
    with pytest.raises(ValueError, match="CI_RELEASE_SOURCE_DIRTY"):
        ci_release.check_tag(root, tag, sha)


def test_artifact_round_trip_and_corrupted_bytes_rejected(tmp_path):
    root, tag, sha = make_tagged_repo(tmp_path)
    dist, wheel, manifest = make_build(tmp_path, root, tag, sha)
    archive = tmp_path / "release.tar.gz"
    ci_release.pack(root, tag, sha, dist, wheel, manifest, archive)
    checksum = archive.with_name(archive.name + ".sha256")
    installed = tmp_path / "verified"
    result = ci_release.verify(archive, checksum, tag, sha, installed)
    assert result["release_id"] == f"{tag}:{sha}"
    assert (installed / "wheels" / wheel.name).is_file()
    assert not (installed / ".git").exists()
    with archive.open("ab") as handle:
        handle.write(b"corrupted tail")
    rejected = tmp_path / "rejected"
    with pytest.raises(ValueError, match="CI_RELEASE_ARCHIVE_SHA256_MISMATCH"):
        ci_release.verify(archive, checksum, tag, sha, rejected)
    assert not rejected.exists()


def test_source_or_wheel_mismatch_fails_before_pack(tmp_path):
    root, tag, sha = make_tagged_repo(tmp_path)
    dist, wheel, manifest = make_build(tmp_path, root, tag, sha)
    (dist / "build-integrity.json").write_text(json.dumps({
        "release_id": f"{tag}:{sha}", "source_sha256": "0" * 64,
    }))
    with pytest.raises(ValueError, match="CI_RELEASE_UI_SOURCE_MISMATCH"):
        ci_release.pack(root, tag, sha, dist, wheel, manifest, tmp_path / "bad.tar.gz")
    assert not (tmp_path / "bad.tar.gz").exists()
    (dist / "build-integrity.json").write_text(json.dumps({
        "release_id": f"{tag}:{sha}", "source_sha256": ci_release.ui_hash(root),
    }))
    with zipfile.ZipFile(wheel, "w") as z:
        z.writestr("fx_ai-0.0.3.dist-info/METADATA",
                   "Name: fx-ai\nVersion: 0.0.3\n")
    with pytest.raises(ValueError, match="CI_RELEASE_WHEEL_VERSION_MISMATCH"):
        ci_release.pack(root, tag, sha, dist, wheel, manifest, tmp_path / "bad.tar.gz")
    assert not (tmp_path / "bad.tar.gz").exists()


def test_pipeline_never_uses_private_tree_and_production_is_opt_in():
    root = Path(__file__).resolve().parents[1]
    release = (root / ".github/workflows/release.yml").read_text()
    deploy = (root / "scripts/deploy_local.sh").read_text()
    for guard in ("FX_AI_AUTODEPLOY == 'true'", "environment: fx-ai-production",
                  "fx-ai-deploy", "ci_release.py verify", "deploy_local.sh\" check",
                  "deploy_local.sh\" update"):
        assert guard in release
    for guard in ("RELEASE_WHEEL_HASH_MISMATCH", "validate_release_identity_parity",
                  "release_account_preflight.py", "bundle activate"):
        assert guard in deploy



def test_tagged_release_waits_for_windows_full_regression_before_publish():
    """Linux/UI success must not publish if Windows is red or never ran."""
    import yaml

    root = Path(__file__).resolve().parents[1]
    jobs = yaml.safe_load((root / ".github/workflows/release.yml").read_text(encoding="utf-8"))["jobs"]
    windows = jobs["windows"]
    assert windows["runs-on"] == "windows-2025"
    assert windows.get("continue-on-error") is not True
    windows_steps = "\n".join(str(step.get("run", "")) for step in windows["steps"])
    assert "check-tag" in windows_steps
    assert "--require-hashes -r requirements-windows-sandbox.lock" in windows_steps
    assert "python -m pytest tests -q -p no:cacheprovider --tb=short" in windows_steps

    publish = jobs["publish"]
    assert set(publish["needs"]) == {"backend", "frontend", "windows"}
    assert "always()" not in str(publish.get("if", ""))
    assert jobs["deploy"]["needs"] == ["publish"]
    assert "FX_AI_AUTODEPLOY == 'true'" in str(jobs["deploy"]["if"])
