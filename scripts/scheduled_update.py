#!/usr/bin/env python3
"""Direct HTTPS GitHub Release updater for Public (token-free) and Private editions.
Wing: ops | Topic: scheduled_update | Updated: 2026-12-12 15:25
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

# Support invocation by absolute path from user-systemd units.
REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))
sys.path.insert(0, str(REPO_ROOT / "src"))

import httpx

from forex_ai.dashboard.error_messages import describe_error
from forex_ai.execution.locking import file_lock
from scripts import ci_release
from scripts.first_install import cleanup_unpublished_stages
from scripts.release_bundle import atomic_json, verify_artifacts
from scripts.update_policy import SHA, UpdateBlocked, decide, version

PUBLIC_REPO = "SlncTrZ/FX-AI-Public"
PRIVATE_REPO = "SlncTrZ/FX-AI"
REPO = PRIVATE_REPO
MAX_ARCHIVE_BYTES = 512 * 1024 * 1024
MAX_CHECKSUM_BYTES = 4096
_REPO_SLUG = re.compile(r"^[A-Za-z0-9_.-]{1,64}/[A-Za-z0-9_.-]{1,100}$")
_TRUSTED_ASSET_HOSTS = frozenset({
    "api.github.com",
    "github.com",
    "objects.githubusercontent.com",
    "release-assets.githubusercontent.com",
    "github-releases.githubusercontent.com",
    "codeload.github.com",
})
_SIZING_POLICY_ENV = "FOREX_AI_SIZING_POLICY_PATH"
_OBSERVATION_POLICY_ENV = "FOREX_AI_OBSERVATION_CONFIG"
_SCAN_ARCHIVE_POLICY_ENV = "FOREX_AI_SCAN_ARCHIVE_CONFIG"
# Only source-defined reasons may cross the CLI/audit boundary. An upper-case
# string from a dependency can also contain credentials or other private data.
_OPERATOR_REASON_CODES = frozenset({
    "PACKAGE_RELEASE_PIN_INDEX_MISMATCH",
    "POSIX_FCNTL_UNAVAILABLE",
    "RELEASE_ARTIFACT_INTEGRITY_FAILED",
    "RELEASE_BUNDLE_INCOMPLETE",
    "RELEASE_BUNDLE_MISSING",
    "RELEASE_FRONTEND_INTEGRITY_FAILED",
    "RELEASE_OWNER_MANIFEST_MISMATCH",
    "RELEASE_PYTHON_PACKAGE_UNAVAILABLE",
    "SCHEDULED_ACTIVE_BUNDLE_UNVERIFIED",
    "SCHEDULED_ACTIVE_LOCAL_HOTFIX_REVIEW_REQUIRED",
    "SCHEDULED_ASSET_DOWNLOAD_FAILED",
    "SCHEDULED_ASSET_SIZE_MISMATCH",
    "SCHEDULED_GITHUB_CREDENTIAL_MISSING_OR_INVALID",
    "SCHEDULED_GITHUB_CREDENTIAL_PERMISSIONS_UNSAFE",
    "SCHEDULED_RELEASE_ASSETS_INVALID",
    "SCHEDULED_RELEASE_LOOKUP_FAILED",
    "SCHEDULED_RELEASE_NOT_STABLE",
    "SCHEDULED_RELEASE_READBACK_MISMATCH",
    "SCHEDULED_REMOTE_TAG_LOOKUP_FAILED",
    "SCHEDULED_STAGING_COLLISION",
    "SCHEDULED_TAG_NOT_ANNOTATED",
    "SCHEDULED_UPDATE_BROKER_EXPOSURE",
    "SCHEDULED_UPDATE_BROKER_UNVERIFIED",
    "SCHEDULED_UPDATE_CHANNEL_INVALID",
    "SCHEDULED_UPDATE_DEMO_REQUIRED",
    "SCHEDULED_UPDATE_JOURNAL_UNAVAILABLE",
    "SCHEDULED_UPDATE_UNRESOLVED_EXECUTION",
    "UPDATE_ACTIVE_RELEASE_MISMATCH",
    "UPDATE_ACTIVE_RELEASE_UNVERIFIED",
    "UPDATE_ALIAS_BROKEN",
    "UPDATE_COMPONENTS_OUT_OF_SYNC",
    "UPDATE_DECISION_INVALID",
    "UPDATE_DOWNGRADE_REFUSED",
    "UPDATE_EXISTING_INSTALL_REQUIRED",
    "UPDATE_IMMUTABLE_TAG_CONFLICT",
    "UPDATE_RECOVERY_REQUIRED",
    "UPDATE_SHA_INVALID",
    "UPDATE_TAG_INVALID",
    "UPDATE_VENV_UNAVAILABLE",
    "WINDOWS_MSVCRT_UNAVAILABLE",
    f"SCHEDULED_POLICY_MISSING:{_SIZING_POLICY_ENV}",
    f"SCHEDULED_POLICY_MISSING:{_OBSERVATION_POLICY_ENV}",
    f"SCHEDULED_POLICY_MISSING:{_SCAN_ARCHIVE_POLICY_ENV}",
})
_ACTIVATION_WORKER_CODES = frozenset({
    "RELEASE_SCHEDULED_WORKERS_DRAIN_TIMEOUT",
    "RELEASE_WORKER_DID_NOT_STOP",
    "RELEASE_WORKER_IMPORT_PATH_MISMATCH",
    "RELEASE_WORKER_NOT_RESTARTED",
    "RELEASE_WORKER_PATH_MISMATCH",
    "RELEASE_WORKER_PID_MISSING",
    "RELEASE_WORKER_VENV_MISMATCH",
})
_ACTIVATION_RECOVERY_CODES = frozenset({"RELEASE_FENCED_ROLLBACK_FAILED", "RELEASE_ROLLED_BACK"})
_ACTIVATION_EXACT_CODES = frozenset({
    "RELEASE_JOURNAL_BACKUP_TIMEOUT",
    "RELEASE_FENCED_PRE_SWITCH_RECOVERY_FAILED",
    "SCHEDULED_UPDATE_BROKER_EXPOSURE",
    "SCHEDULED_UPDATE_BROKER_UNVERIFIED",
    "SCHEDULED_UPDATE_DEMO_REQUIRED",
    "SCHEDULED_UPDATE_JOURNAL_UNAVAILABLE",
    "SCHEDULED_UPDATE_UNRESOLVED_EXECUTION",
})


class _ReleaseActivationError(RuntimeError):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def load_channel_config(bundle_root: Path | None = None) -> dict[str, Any]:
    """Read update-channel.json from the active bundle (or repo fallback) plus env override."""
    roots = ([bundle_root] if bundle_root is not None else []) + [REPO_ROOT]
    channel: dict[str, Any] = {
        "schema_version": 1,
        "edition": "public",
        "repository": PUBLIC_REPO,
        "requires_token": False,
    }
    for root in roots:
        path = Path(root) / "config/update-channel.json"
        if path.is_file() and not path.is_symlink():
            try:
                raw = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(raw, dict) and _REPO_SLUG.fullmatch(str(raw.get("repository") or "")):
                    channel = {
                        "schema_version": 1,
                        "edition": str(raw.get("edition") or "public"),
                        "repository": str(raw["repository"]),
                        "requires_token": bool(raw.get("requires_token", False)),
                    }
                    break
            except (OSError, ValueError):
                raise UpdateBlocked("SCHEDULED_UPDATE_CHANNEL_INVALID") from None
    override = os.environ.get("FOREX_AI_UPDATE_REPO", "").strip()
    if override:
        if not _REPO_SLUG.fullmatch(override):
            raise UpdateBlocked("SCHEDULED_UPDATE_CHANNEL_INVALID")
        channel["repository"] = override
        if override.lower() == PUBLIC_REPO.lower():
            channel["requires_token"] = False
    return channel


def read_optional_token(home: Path, config_dir: Path | None = None) -> str | None:
    """Load an optional GitHub token from systemd credentials or ~/.config/forex-ai/github-release-token."""
    credential_dir = os.environ.get("CREDENTIALS_DIRECTORY")
    candidates: list[tuple[Path, bool]] = []
    if credential_dir:
        candidates.append((Path(credential_dir) / "github-token", False))
    cfg = (config_dir or Path(os.environ.get("FOREX_AI_CONFIG_DIR", home / ".config/forex-ai"))).expanduser()
    candidates.append((cfg / "github-release-token", True))

    for path, check_mode in candidates:
        try:
            if path.is_symlink() or not path.is_file():
                continue
            stat = path.stat()
            if check_mode and os.name != "nt" and (stat.st_mode & 0o077) != 0:
                raise UpdateBlocked("SCHEDULED_GITHUB_CREDENTIAL_PERMISSIONS_UNSAFE")
            if not 1 <= stat.st_size <= 4100:
                raise UpdateBlocked("SCHEDULED_GITHUB_CREDENTIAL_MISSING_OR_INVALID")
            value = path.read_text(encoding="utf-8").strip()
            if not value or len(value) > 4096 or any(ch.isspace() for ch in value):
                raise UpdateBlocked("SCHEDULED_GITHUB_CREDENTIAL_MISSING_OR_INVALID")
            return value
        except UpdateBlocked:
            raise
        except (OSError, UnicodeError):
            continue
    return None


def stable_tag(release: dict) -> str:
    tag = release.get("tag_name") if "tag_name" in release else release.get("tagName")
    draft = release.get("draft") if "draft" in release else release.get("isDraft")
    prerelease = release.get("prerelease") if "prerelease" in release else release.get("isPrerelease")
    if (
        not isinstance(tag, str)
        or not ci_release._TAG.fullmatch(tag)
        or draft is not False
        or prerelease is not False
    ):
        raise UpdateBlocked("SCHEDULED_RELEASE_NOT_STABLE")
    return tag


def peeled_sha(tag: str, output: str) -> str:
    ref = f"refs/tags/{tag}"
    rows = [line.split("\t") for line in output.splitlines()]
    if (
        len(rows) != 2
        or any(len(row) != 2 or not SHA.fullmatch(row[0]) for row in rows)
        or {row[1] for row in rows} != {ref, ref + "^{}"}
    ):
        raise UpdateBlocked("SCHEDULED_TAG_NOT_ANNOTATED")
    return next(row[0] for row in rows if row[1] == ref + "^{}")


def archive_name(tag: str, sha: str, assets: list) -> str:
    name = f"fx-ai-{tag}-{sha[:12]}.tar.gz"
    for filename, limit in ((name, MAX_ARCHIVE_BYTES), (name + ".sha256", MAX_CHECKSUM_BYTES)):
        matches = [a.get("size") for a in assets if isinstance(a, dict) and a.get("name") == filename]
        if len(matches) != 1 or type(matches[0]) is not int or not 0 < matches[0] <= limit:
            raise UpdateBlocked("SCHEDULED_RELEASE_ASSETS_INVALID")
    return name


def should_stage(active_tag: str, active_sha: str, tag: str, sha: str) -> bool:
    if active_tag == tag and active_sha != sha:
        raise UpdateBlocked("UPDATE_IMMUTABLE_TAG_CONFLICT")
    return version(tag) > version(active_tag)


def _api_headers(token: str | None, *, accept: str = "application/vnd.github+json") -> dict[str, str]:
    headers = {
        "Accept": accept,
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "fx-ai-updater/1.0",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def _get_json(client: httpx.Client, url: str, token: str | None, *, failure: str) -> dict[str, Any]:
    try:
        resp = client.get(url, headers=_api_headers(token))
        if resp.status_code != 200:
            raise UpdateBlocked(failure)
        data = resp.json()
        if not isinstance(data, dict):
            raise UpdateBlocked(failure)
        return data
    except UpdateBlocked:
        raise
    except (httpx.HTTPError, ValueError):
        raise UpdateBlocked(failure) from None


def resolve_annotated_tag_sha(client: httpx.Client, repo: str, tag: str, token: str | None) -> str:
    """Resolve and verify an annotated tag's commit SHA via GitHub REST API (no git CLI needed)."""
    ref_data = _get_json(
        client,
        f"https://api.github.com/repos/{repo}/git/ref/tags/{tag}",
        token,
        failure="SCHEDULED_REMOTE_TAG_LOOKUP_FAILED",
    )
    obj = ref_data.get("object")
    if not isinstance(obj, dict) or obj.get("type") != "tag" or not SHA.fullmatch(str(obj.get("sha") or "")):
        raise UpdateBlocked("SCHEDULED_TAG_NOT_ANNOTATED")
    tag_data = _get_json(
        client,
        f"https://api.github.com/repos/{repo}/git/tags/{obj['sha']}",
        token,
        failure="SCHEDULED_REMOTE_TAG_LOOKUP_FAILED",
    )
    target = tag_data.get("object")
    if not isinstance(target, dict) or target.get("type") != "commit" or not SHA.fullmatch(str(target.get("sha") or "")):
        raise UpdateBlocked("SCHEDULED_TAG_NOT_ANNOTATED")
    return str(target["sha"])


def check_remote_release(
    repo: str,
    token: str | None = None,
    *,
    client: httpx.Client | None = None,
    timeout: float = 20.0,
) -> dict[str, Any]:
    """Query the latest stable annotated release and verified asset metadata over HTTPS."""
    if not _REPO_SLUG.fullmatch(repo):
        raise UpdateBlocked("SCHEDULED_UPDATE_CHANNEL_INVALID")
    own_client = client is None
    http = client or httpx.Client(timeout=timeout, follow_redirects=False)
    try:
        release = _get_json(
            http,
            f"https://api.github.com/repos/{repo}/releases/latest",
            token,
            failure="SCHEDULED_RELEASE_LOOKUP_FAILED",
        )
        tag = stable_tag(release)
        sha = resolve_annotated_tag_sha(http, repo, tag, token)
        assets = release.get("assets")
        if not isinstance(assets, list) or any(not isinstance(a, dict) for a in assets):
            raise UpdateBlocked("SCHEDULED_RELEASE_ASSETS_INVALID")
        name = archive_name(tag, sha, assets)
        return {"repository": repo, "tag": tag, "sha": sha, "archive": name, "assets": assets}
    finally:
        if own_client:
            http.close()


def _download_asset(
    client: httpx.Client,
    asset: dict[str, Any],
    destination: Path,
    expected_size: int,
    token: str | None,
) -> None:
    url = str(asset.get("url") if token else (asset.get("browser_download_url") or asset.get("url") or ""))
    parsed = urlsplit(url)
    if parsed.scheme != "https" or parsed.hostname not in _TRUSTED_ASSET_HOSTS:
        raise UpdateBlocked("SCHEDULED_ASSET_DOWNLOAD_FAILED")
    headers = _api_headers(token, accept="application/octet-stream")
    try:
        resp = client.send(client.build_request("GET", url, headers=headers), stream=True)
        try:
            if resp.status_code in {301, 302, 303, 307, 308}:
                loc = resp.headers.get("Location", "")
                loc_parsed = urlsplit(loc)
                if loc_parsed.scheme != "https" or loc_parsed.hostname not in _TRUSTED_ASSET_HOSTS:
                    raise UpdateBlocked("SCHEDULED_ASSET_DOWNLOAD_FAILED")
                resp.close()
                # Never forward Authorization headers to redirected asset storage hosts.
                resp = client.send(
                    client.build_request("GET", loc, headers={"User-Agent": "fx-ai-updater/1.0"}),
                    stream=True,
                )
            if resp.status_code != 200:
                raise UpdateBlocked("SCHEDULED_ASSET_DOWNLOAD_FAILED")
            total = 0
            with destination.open("wb") as out:
                for chunk in resp.iter_bytes():
                    total += len(chunk)
                    if total > expected_size:
                        raise UpdateBlocked("SCHEDULED_ASSET_SIZE_MISMATCH")
                    out.write(chunk)
        finally:
            resp.close()
    except UpdateBlocked:
        raise
    except (httpx.HTTPError, OSError):
        raise UpdateBlocked("SCHEDULED_ASSET_DOWNLOAD_FAILED") from None
    if destination.is_symlink() or not destination.is_file() or destination.stat().st_size != expected_size:
        raise UpdateBlocked("SCHEDULED_ASSET_SIZE_MISMATCH")


def deploy(checkout: Path, receipt: dict, env: dict[str, str]) -> None:
    """Legacy shell delegation helper retained for contract compatibility."""
    deploy_env = {
        key: value for key, value in env.items() if key not in {"GH_TOKEN", "CREDENTIALS_DIRECTORY"}
    }
    deploy_env.update(
        FOREX_AI_DEV_ROOT=str(checkout),
        FOREX_AI_RELEASE_WHEEL_PATH=receipt["wheel"],
        FOREX_AI_RELEASE_WHEEL_SHA256=receipt["wheel_sha256"],
        FOREX_AI_RELEASE_REQUIRE_SYNC="1",
        FOREX_AI_ACCEPT_PACKAGE_UPGRADE="0",
        FOREX_AI_SCHEDULED_UPDATE="1",
        FOREX_AI_MANUAL_UPDATE="0",
    )
    subprocess.run(
        ["/bin/bash", str(checkout / "scripts/deploy_local.sh"), "update"],
        cwd=checkout,
        env=deploy_env,
        check=True,
    )


def _validate_effective_policies(verified_root: Path, home: Path) -> tuple[Path, Path, Path]:
    from forex_ai.config import load_observation_config
    from forex_ai.risk.sizing_policy import load_sizing_policy
    from forex_ai.runtime.scan_archive import load_archive_settings

    cfg_root = Path(os.environ.get("FOREX_AI_CONFIG_DIR", home / ".config/forex-ai")).expanduser()
    resolved: list[Path] = []
    for name, loader, env_var in (
        ("sizing-policy.json", load_sizing_policy, _SIZING_POLICY_ENV),
        ("observation-worker.json", load_observation_config, _OBSERVATION_POLICY_ENV),
        ("scan-archive.json", load_archive_settings, _SCAN_ARCHIVE_POLICY_ENV),
    ):
        selected = Path(os.environ.get(env_var, cfg_root / name)).expanduser()
        if os.environ.get(env_var) and not selected.is_file():
            raise UpdateBlocked(f"SCHEDULED_POLICY_MISSING:{env_var}")
        loader(selected if selected.exists() else verified_root / "config" / name)
        resolved.append(selected)
    return resolved[0], resolved[1], resolved[2]


def _run_release_activation(command: list[str], *, cwd: Path, env: dict[str, str]) -> dict[str, int]:
    try:
        # The coordinator owns the durable fence. A parent timeout kills it even
        # mid-rollback; enforce deadlines on individual operations instead.
        result = subprocess.run(command, cwd=cwd, env=env, check=True, capture_output=True, text=True)
    except subprocess.CalledProcessError as exc:
        # release_bundle.py ends stderr with its SystemExit reason. Keep only
        # allowlisted codes, never captured diagnostics or unit/detail suffixes.
        reason_line = (exc.stderr or "").rstrip().rpartition("\n")[2]
        code, _, detail = reason_line.partition(":")
        if code in _ACTIVATION_RECOVERY_CODES:
            cause = detail.partition(":")[0]
            reason = f"{code}:{cause}" if cause in _ACTIVATION_WORKER_CODES else code
            raise _ReleaseActivationError(reason) from None
        if code in _ACTIVATION_WORKER_CODES or reason_line in _ACTIVATION_EXACT_CODES:
            raise _ReleaseActivationError(code) from None
        raise
    # Older coordinators omit counts. Never forward arbitrary subprocess output.
    try:
        receipt = json.loads((result.stdout or "").rstrip().rpartition("\n")[2])
    except ValueError:
        return {}
    keys = ("observed_positions", "observed_pending")
    if isinstance(receipt, dict) and all(type(receipt.get(k)) is int and receipt[k] >= 0 for k in keys):
        return {k: receipt[k] for k in keys}
    return {}


def _active_paths(root: Path, venv: Path) -> tuple[Path, ...]:
    return (root / 'current', root.with_name(root.name + '-owner') / 'current',
            root.with_name(root.name + '-monitor') / 'current', venv)


def activate_verified_release(
    verified_root: Path,
    receipt: dict[str, Any],
    *,
    tag: str,
    sha: str,
    home: Path,
    runtime_root: Path,
    runtime_venv: Path,
    db_path: Path,
    manual: bool = False,
) -> dict[str, int]:
    """Stage and activate a ci_release-verified bundle directly in Python (no gh/git/pytest)."""
    from forex_ai.release_identity import cutover_marker
    from scripts.release_account_preflight import (
        verify_manual_update_preflight,
        verify_scheduled_preflight,
    )

    state_dir = home / ".local/state/forex-ai"
    state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    with file_lock(state_dir / "release-workflow.lock", exclusive=True, blocking=False):
        decision = decide(
            home=home, runtime_root=runtime_root, runtime_venv=runtime_venv,
            target_tag=tag, target_sha=sha,
        )
        if decision == "ALREADY_CURRENT":
            return {}
        if decision != "UPDATE_REQUIRED":
            raise UpdateBlocked("UPDATE_DECISION_INVALID")

        sizing_cfg, obs_cfg, arch_cfg = _validate_effective_policies(verified_root, home)
        observed = verify_manual_update_preflight(db_path) if manual else verify_scheduled_preflight(db_path)

        stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
        release_folder = f"{tag}-{stamp}-{sha[:12]}"
        releases_root = runtime_root / "releases"
        venvs_root = runtime_root / "venvs"
        releases_root.mkdir(parents=True, exist_ok=True)
        venvs_root.mkdir(parents=True, exist_ok=True)

        release_dir = releases_root / release_folder
        staging_dir = releases_root / f".staging-{release_folder}-{os.getpid()}"
        staged_venv = venvs_root / release_folder
        if release_dir.exists() or staging_dir.exists() or staged_venv.exists():
            raise UpdateBlocked("SCHEDULED_STAGING_COLLISION")

        staging_created = False
        venv_created = False
        published = False
        renamed = False
        try:
            shutil.copytree(
                verified_root,
                staging_dir,
                ignore=shutil.ignore_patterns("wheels", "ci-artifact.json", "__pycache__", ".pytest_cache"),
            )
            staging_created = True
            # first_install hosts still serve current/ui/dist through the Owner unit.
            dashboard_ui = staging_dir / "dashboard/ui/dist"
            owner_ui = staging_dir / "ui/dist"
            if dashboard_ui.is_dir() and not owner_ui.exists():
                shutil.copytree(dashboard_ui, owner_ui)

            active_py = runtime_venv / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
            base_py = subprocess.check_output(
                [str(active_py), "-I", "-c", "import sys; print(sys._base_executable)"],
                stderr=subprocess.PIPE, text=True, timeout=30,
            ).strip()
            venv_args = [base_py, "-m", "venv"] + ([] if os.name == "nt" else ["--copies"]) + [str(staged_venv)]
            subprocess.run(venv_args, check=True, timeout=120, capture_output=True, text=True)
            venv_created = True

            staged_py = staged_venv / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
            lock_file = staging_dir / ("requirements-windows-sandbox.lock" if os.name == "nt" else "requirements.lock")
            clean_env = {
                k: v for k, v in os.environ.items()
                if k not in {"PYTHONPATH", "GH_TOKEN", "CREDENTIALS_DIRECTORY"}
                and not k.startswith(("GIT_", "GH_", "GITHUB_"))
            }
            subprocess.run(
                [str(staged_py), "-m", "pip", "install", "--require-hashes", "--requirement", str(lock_file)],
                env=clean_env, check=True, timeout=600, capture_output=True, text=True,
            )
            subprocess.run(
                [str(staged_py), "-m", "pip", "install", "--no-deps", "--force-reinstall", str(receipt["wheel"])],
                env=clean_env, check=True, timeout=180, capture_output=True, text=True,
            )
            smoke_env = dict(
                clean_env,
                FOREX_AI_SIZING_POLICY_PATH=str(sizing_cfg),
                FOREX_AI_OBSERVATION_CONFIG=str(obs_cfg),
                FOREX_AI_SCAN_ARCHIVE_CONFIG=str(arch_cfg),
            )
            smoke_code = (
                "from decimal import Decimal; "
                "from forex_ai.risk.tiered_compound import TieredCompoundRiskEngine; "
                "from forex_ai.config import load_observation_config; "
                "from forex_ai.runtime.scan_archive import load_archive_settings; "
                "TieredCompoundRiskEngine(Decimal('1000')).evaluate_budget(Decimal('1000')); "
                "load_observation_config(); load_archive_settings()"
            )
            subprocess.run(
                [str(staged_py), "-c", smoke_code],
                cwd=home, env=smoke_env, check=True, timeout=30, capture_output=True, text=True,
            )

            os.replace(staging_dir, release_dir)
            renamed = True

            activate_env = dict(
                clean_env,
                PYTHONPATH=str(release_dir / "src"),
                FOREX_AI_ACCEPT_PACKAGE_UPGRADE="0",
                FOREX_AI_SCHEDULED_UPDATE="0" if manual else "1",
                FOREX_AI_MANUAL_UPDATE="1" if manual else "0",
            )
            if os.name != "nt":
                uid_dir = activate_env.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
                activate_env["XDG_RUNTIME_DIR"] = uid_dir
                if Path(f"{uid_dir}/bus").is_socket():
                    activate_env.setdefault("DBUS_SESSION_BUS_ADDRESS", f"unix:path={uid_dir}/bus")

            post_fence = _run_release_activation(
                [
                    str(active_py), "-B", str(release_dir / "scripts/release_bundle.py"), "activate",
                    "--home", str(home),
                    "--runtime-root", str(runtime_root),
                    "--runtime-venv", str(runtime_venv),
                    "--db", str(db_path),
                    "--release", str(release_dir),
                    "--venv", str(staged_venv),
                ],
                cwd=release_dir, env=activate_env,
            )
            published = True
            return post_fence or observed or {}
        finally:
            if renamed and not published:
                # A failed/ambiguous activation can still have live or recovery references.
                targets = {release_dir.resolve(), staged_venv.resolve()}
                referenced = cutover_marker(home).exists() or any(
                    alias.resolve() in targets for alias in _active_paths(runtime_root, runtime_venv)
                )
                if not referenced:
                    # Restore the private staging name required by the bounded cleanup helper.
                    os.replace(release_dir, staging_dir)
                else:
                    staging_created = venv_created = False
            if not published and (staging_created or venv_created):
                cleanup_unpublished_stages(
                    staging=staging_dir if staging_created else None,
                    releases_root=releases_root,
                    staged_venv=staged_venv if venv_created else None,
                    venvs_root=venvs_root,
                )


def _record_last_status(home: Path, payload: dict[str, Any]) -> None:
    try:
        state_dir = home / ".local/state/forex-ai"
        state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        atomic_json(
            state_dir / "last-auto-update.json",
            {**payload, "recorded_at_utc": datetime.now(UTC).isoformat()},
        )
    except OSError:
        pass


def run(home: Path, token: str | None = None, *, manual: bool = False) -> dict[str, Any]:
    root = Path(os.environ.get("FOREX_AI_RUNTIME_ROOT", home / "apps/forex-ai")).expanduser()
    venv = Path(os.environ.get("FOREX_AI_RUNTIME_VENV", home / ".venvs/forex-ai-runtime")).expanduser()
    db_path = Path(os.environ.get("FOREX_AI_DB_PATH", home / ".local/share/forex-ai/forex.db")).expanduser()
    active_paths = _active_paths(root, venv)
    if not all(p.is_symlink() or (hasattr(p, "is_junction") and p.is_junction()) for p in active_paths):
        raise UpdateBlocked("UPDATE_EXISTING_INSTALL_REQUIRED")
    try:
        active_root = active_paths[0].resolve(strict=True)
        active = verify_artifacts(active_root, venv.resolve(strict=True))
    except (OSError, RuntimeError, ValueError, KeyError):
        raise UpdateBlocked("SCHEDULED_ACTIVE_BUNDLE_UNVERIFIED") from None
    if active.get("local_hotfix") is not None:
        raise UpdateBlocked("SCHEDULED_ACTIVE_LOCAL_HOTFIX_REVIEW_REQUIRED")

    decide(
        home=home, runtime_root=root, runtime_venv=venv,
        target_tag=active["release_tag"], target_sha=active["git_sha"],
    )

    channel = load_channel_config(active_root)
    effective_token = token if token is not None else read_optional_token(home)
    if channel["requires_token"] and not effective_token:
        raise UpdateBlocked("SCHEDULED_GITHUB_CREDENTIAL_MISSING_OR_INVALID")

    with httpx.Client(timeout=60.0, follow_redirects=False) as client:
        remote = check_remote_release(channel["repository"], effective_token, client=client)
        tag, sha, name, assets = remote["tag"], remote["sha"], remote["archive"], remote["assets"]
        if not should_stage(active["release_tag"], active["git_sha"], tag, sha):
            result = {"status": "NO_NEW_RELEASE", "tag": tag, "repository": channel["repository"]}
            _record_last_status(home, result)
            return result

        with tempfile.TemporaryDirectory(prefix="fx-ai-scheduled-update-") as directory:
            temp = Path(directory)
            for filename in (name, name + ".sha256"):
                asset = next(a for a in assets if a.get("name") == filename)
                _download_asset(client, asset, temp / filename, int(asset["size"]), effective_token)
            receipt = ci_release.verify(temp / name, temp / (name + ".sha256"), tag, sha, temp / "verified")
            observed = activate_verified_release(
                temp / "verified",
                receipt,
                tag=tag,
                sha=sha,
                home=home,
                runtime_root=root,
                runtime_venv=venv,
                db_path=db_path,
                manual=manual,
            )

    if decide(home=home, runtime_root=root, runtime_venv=venv, target_tag=tag, target_sha=sha) != "ALREADY_CURRENT":
        raise UpdateBlocked("SCHEDULED_RELEASE_READBACK_MISMATCH")
    installed = verify_artifacts(active_paths[0].resolve(strict=True), venv.resolve(strict=True))
    if installed["release_id"] != f"{tag}:{sha}" or installed.get("local_hotfix") is not None:
        raise UpdateBlocked("SCHEDULED_RELEASE_READBACK_MISMATCH")
    result = {"status": "UPDATED", "release_id": installed["release_id"], "repository": channel["repository"],
              **observed}
    _record_last_status(home, result)
    return result


class _OperatorArgumentParser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        # argparse's default error echoes unrecognized arguments verbatim.
        code = "SCHEDULED_UPDATE_ARGUMENTS_INVALID"
        self.print_usage(sys.stderr)
        self.exit(2, f"{describe_error(code)}\n{code}\n")


def main() -> None:
    parser = _OperatorArgumentParser(description=__doc__)
    parser.add_argument("--manual", action="store_true", help="Owner-triggered immediate update from UI")
    args = parser.parse_args()
    home: Path | None = None
    code = "SCHEDULED_UPDATE_FAILED"
    try:
        configured_home = os.environ.get("FOREX_AI_HOME")
        home = Path(configured_home).expanduser() if configured_home is not None else Path.home()
        output = run(home, manual=args.manual)
        print(json.dumps(output, sort_keys=True))
        return
    except _ReleaseActivationError as exc:
        status = "FAILED"
        code = exc.reason
    except RuntimeError as exc:
        status = "BLOCKED"
        if len(exc.args) == 1 and isinstance(exc.args[0], str) and exc.args[0] in _OPERATOR_REASON_CODES:
            code = exc.args[0]
    except Exception:  # noqa: BLE001 - operator boundary must not display exception details
        status = "FAILED"

    if home is not None:
        _record_last_status(home, {"status": status, "reason": code})
    recovery, _, cause = code.partition(":")
    if recovery in _ACTIVATION_RECOVERY_CODES:
        print(describe_error(recovery), file=sys.stderr)
        if cause:
            print(describe_error(cause), file=sys.stderr)
    else:
        print(describe_error(code), file=sys.stderr)
    raise SystemExit(code)


if __name__ == "__main__":
    main()
