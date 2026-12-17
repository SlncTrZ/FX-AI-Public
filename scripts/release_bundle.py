#!/usr/bin/env python3
"""Activate or roll back a complete, already-staged Forex-AI release."""
from __future__ import annotations

import argparse
from contextlib import closing
import csv
import hashlib
import io
import json
import os
import re
import secrets
import shlex
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
import socket
import sqlite3
import subprocess
import time

from forex_ai.execution.locking import file_lock
from forex_ai.journal.db import log_audit_event
from forex_ai.release_identity import artifact_hash, bundle_fingerprint, cutover_marker, journal_fingerprint, read_running_bundle
from forex_ai.runtime.local_transport import LocalControlTransport

DASHBOARD = "forex-ai-dashboard.service"
OWNER = "forex-ai-owner-gateway.service"
EXTERNAL = "forex-ai-kronos.service"
GATEWAYS = {OWNER, "forex-ai-lan-gateway.service"}
ENTRY = "forex-ai-execute-pending.service"
DAILY_AUDIT = "forex-ai-daily-audit.service"
# These research oneshots can be interrupted without touching execution state.
# Some persist research via SQLite; that is not the same as being read-only.
# Let all other oneshots finish, including daily-audit's non-atomic output.
STOPPABLE_RESEARCH_ONESHOTS = frozenset({
    "forex-ai-signal-wall-research.service",
    "forex-ai-h1-vision-5min.service",
    "forex-ai-experience-research.service",
    "forex-ai-market-intelligence.service",
    "forex-ai-steward-agent.service",
})
DRAIN_TIMEOUT_SECONDS = 50.0
JOURNAL_BACKUP_SECONDS = 300.0
DRAIN_TIMEOUT = "RELEASE_SCHEDULED_WORKERS_DRAIN_TIMEOUT"
BUSY_SERVICE_STATES = "active,activating,reloading,deactivating"
DIRECTORIES = ("scripts", "src", "config", "deploy")
# Explicit updater-lane signals. Both lanes that can be triggered without an
# operator watching (scheduled timer and UI UPDATE NOW) must prove the same
# broker binding, readable inventory and drained journal after the fence. The
# historical direct supervised coordinator sets neither and keeps its path.
SCHEDULED_UPDATE_ENV = "FOREX_AI_SCHEDULED_UPDATE"
MANUAL_UPDATE_ENV = "FOREX_AI_MANUAL_UPDATE"


def update_lane(*, rollback: bool, resume: bool) -> str:
    """Return the explicit cutover lane: ``supervised``, ``scheduled`` or ``manual``.

    Rollback and resume always keep the historical supervised recovery path.
    The scheduled (demo-only) and manual lanes must never be enabled together:
    an ambiguous signal fails closed instead of silently choosing one.
    """
    if rollback or resume:
        return "supervised"
    scheduled = os.environ.get(SCHEDULED_UPDATE_ENV) == "1"
    manual = os.environ.get(MANUAL_UPDATE_ENV) == "1"
    if scheduled and manual:
        raise RuntimeError("RELEASE_UPDATE_MODE_AMBIGUOUS")
    if scheduled:
        return "scheduled"
    if manual:
        return "manual"
    return "supervised"


def atomic_json(path: Path, value: dict) -> None:
    temp = path.with_suffix(".next")
    with temp.open("w") as stream:
        json.dump(value, stream, sort_keys=True, indent=2)
        stream.write("\n")
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temp, path)
    if os.name != "nt":
        try:
            directory = os.open(path.parent, os.O_RDONLY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
        except OSError:
            pass


def python_package(venv: Path) -> Path:
    # A venv has exactly one layout: lib/python*/site-packages on POSIX,
    # Lib/site-packages on Windows (PLAT-H04).
    packages = list(venv.glob("lib/python*/site-packages/forex_ai"))
    packages += list(venv.glob("Lib/site-packages/forex_ai"))
    if len(packages) != 1:
        raise RuntimeError("RELEASE_PYTHON_PACKAGE_UNAVAILABLE")
    return packages[0]


def seal(root: Path, venv: Path) -> dict:
    if (root / "release_bundle.json").exists():
        existing = json.loads((root / "release_bundle.json").read_text())
        complete = {'release_fingerprint', 'artifacts', 'python_sha256'}
        if complete <= existing.keys():
            return verify_artifacts(root, venv)
        # Only the exact historical installer format may be upgraded. Never
        # reseal a damaged complete bundle or silently bless changed UI bytes.
        legacy_keys = {'schema_version', 'release_id', 'release_tag', 'git_sha',
                       'frontend_sha256', 'frontend_index_sha256', 'bundle_fingerprint'}
        if set(existing) != legacy_keys:
            raise RuntimeError('RELEASE_BUNDLE_INCOMPLETE')
        validated = read_running_bundle(root, root / 'dashboard/ui/dist')
        if validated != existing:
            raise RuntimeError('RELEASE_ARTIFACT_INTEGRITY_FAILED')
    release = json.loads((root / "release_manifest.json").read_text())
    from forex_ai.strategy.package_release import PIN_FIELD, validate_release_pin_index
    package_index = validate_release_pin_index(root, release)
    tag = release["release_tag"]
    ui = root / "dashboard/ui/dist"
    stamp = json.loads((ui / "build-integrity.json").read_text())
    stamp_id = (stamp.get("release_id") or "").strip()

    sha = release.get("git_sha", release.get("release_fingerprint"))
    if (not sha or sha == "0" * 40) and stamp_id and ":" in stamp_id:
        stamp_tag, stamp_sha = stamp_id.split(":", 1)
        if stamp_tag == tag and stamp_sha and stamp_sha != "0" * 40:
            sha = stamp_sha
    if not sha or sha == "0" * 40:
        try:
            proc = subprocess.run(["git", "rev-parse", "HEAD"], cwd=root, capture_output=True, text=True, check=False)
            if proc.returncode == 0 and proc.stdout.strip():
                sha = proc.stdout.strip()
        except Exception:
            pass
    if not sha:
        sha = "0" * 40

    release_id = release.get("release_id", f"{tag}:{sha}")

    dev_ui_build = False
    if not stamp_id:
        stamp["release_id"] = release_id
        atomic_json(ui / "build-integrity.json", stamp)
        stamp_id = release_id
        dev_ui_build = True
    elif stamp_id != release_id:
        raise RuntimeError("RELEASE_FRONTEND_BUILD_ID_MISMATCH")

    entry = (ui / "index.html").read_bytes()
    # Confirm the build actually embedded the ID, independently of its stamp.
    if stamp_id and not dev_ui_build and not any(release_id.encode() in p.read_bytes() for p in (ui / "assets").glob("*.js")):
        raise RuntimeError("RELEASE_FRONTEND_BUILD_ID_MISSING")
    atomic_json(root / "owner_manifest.json", {
        "release_tag": tag, "backend_release": tag, "monitor_release": tag,
    })
    package = python_package(venv)
    source = root / "src/forex_ai"
    for module in source.rglob("*.py"):
        src_bytes = module.read_bytes().replace(b"\r\n", b"\n")
        pkg_bytes = (package / module.relative_to(source)).read_bytes().replace(b"\r\n", b"\n")
        if src_bytes != pkg_bytes:
            raise RuntimeError("RELEASE_INSTALLED_SOURCE_MISMATCH:" + module.name)
    data = {
        "schema_version": 1, "release_id": release_id, "release_tag": tag, "git_sha": sha,
        "release_fingerprint": release.get("release_fingerprint", release_id),
        "release_timestamp_utc": release.get("release_timestamp_utc", datetime.now(timezone.utc).isoformat()),
        "frontend_sha256": artifact_hash(ui, mutable_ui_config=True),
        "frontend_index_sha256": hashlib.sha256(entry).hexdigest(),
        "python_sha256": artifact_hash(package),
        "artifacts": {name: artifact_hash(root / name) for name in DIRECTORIES},
    }
    if package_index is not None:
        data[PIN_FIELD] = package_index.fingerprint
    # Explicit local hotfix lineage is kept separate from published Git tags.
    # The CLI cutover gate validates its parent and exact source digest.
    if "local_hotfix" in release:
        info = release["local_hotfix"]
        if not isinstance(info, dict) or set(info) != {"parent_release_id", "source_sha256"}:
            raise RuntimeError("LOCAL_HOTFIX_MANIFEST_INVALID")
        data["local_hotfix"] = info
    data["bundle_fingerprint"] = bundle_fingerprint(data)
    atomic_json(root / "release_bundle.json", data)
    return data


def verify_artifacts(root: Path, venv: Path) -> dict:
    bundle = read_running_bundle(root, root / "dashboard/ui/dist")
    if bundle is None:
        raise RuntimeError("RELEASE_BUNDLE_MISSING")
    if not {'release_fingerprint', 'artifacts', 'python_sha256', 'release_tag', 'release_id'} <= bundle.keys():
        raise RuntimeError('RELEASE_BUNDLE_INCOMPLETE')
    release = json.loads((root / "release_manifest.json").read_text())
    from forex_ai.strategy.package_release import PIN_FIELD, validate_release_pin_index
    package_index = validate_release_pin_index(root, release)
    if bundle.get(PIN_FIELD) != (package_index.fingerprint if package_index else None):
        raise RuntimeError("PACKAGE_RELEASE_PIN_INDEX_MISMATCH")
    owner = json.loads((root / "owner_manifest.json").read_text())
    tag = bundle["release_tag"]
    if owner != {"release_tag": tag, "backend_release": tag, "monitor_release": tag}:
        raise RuntimeError("RELEASE_OWNER_MANIFEST_MISMATCH")
    expected_rel_id = release.get("release_id")
    if not expected_rel_id:
        expected_sha = release.get("git_sha")
        if not expected_sha or expected_sha == "0" * 40:
            expected_sha = bundle.get("git_sha", "0" * 40)
        expected_rel_id = f"{tag}:{expected_sha}"
    if (bundle["release_id"] != expected_rel_id
            or (release.get("release_fingerprint") and bundle["release_fingerprint"] != release["release_fingerprint"])
            or {name: artifact_hash(root / name) for name in DIRECTORIES} != bundle["artifacts"]
            or artifact_hash(python_package(venv)) != bundle["python_sha256"]):
        raise RuntimeError("RELEASE_ARTIFACT_INTEGRITY_FAILED")
    return bundle


def _is_alias_link(path: Path) -> bool:
    """True when path is a symlink or a Windows directory junction (PLAT-H05)."""
    return path.is_symlink() or (hasattr(path, 'is_junction') and path.is_junction())


def _replace_alias_windows(tmp_link: Path, link_abs: Path) -> None:
    """Windows-safe alias swap: move the old link aside, rename tmp in, remove aside.

    Twin of scripts/first_install.py::_replace_alias_windows; keep the two
    in sync (both scripts are standalone entrypoints). os.replace() cannot
    replace an existing directory junction/symlink on Windows (MoveFileEx
    REPLACE_EXISTING returns WinError 5 for a directory destination), so a
    single atomic replace is impossible there. The old link is moved aside
    (never deleted: unlinking a junction/symlink never touches its target)
    and restored if the final rename fails; the alias is briefly absent
    between the two renames. No old link means a single os.replace().
    """
    old_is_link = _is_alias_link(link_abs)
    aside = link_abs.parent / f'.{link_abs.name}.old.{os.getpid()}.{secrets.token_hex(4)}'
    if old_is_link:
        os.replace(str(link_abs), str(aside))
    try:
        os.replace(str(tmp_link), str(link_abs))
    except Exception:
        if old_is_link:
            try:
                os.replace(str(aside), str(link_abs))
            except OSError:
                pass
        raise
    if old_is_link:
        try:
            aside.unlink()
        except OSError:
            pass


class WindowsReleaseControl:
    """Windows service/process hooks for release cutover (PLAT-H04).

    Services are Task Scheduler tasks named ``ForexAI\\<unit>`` (see
    first_install.WindowsServiceManager). Process identity comes from
    Win32_Process via PowerShell CIM. Cross-process environment cannot
    be read without debug privilege, so process_environment returns {}
    and identity is verified through the HTTP probe (pid + release +
    bundle fingerprint) instead. No systemctl emulation anywhere.
    """

    def __init__(self, *, runner=None):
        self._run = runner or (lambda argv: subprocess.run(
            argv, check=False, capture_output=True, text=True))

    @staticmethod
    def task_name(unit: str) -> str:
        return "ForexAI\\" + unit

    def _schtasks(self, *args: str) -> subprocess.CompletedProcess:
        return self._run(["schtasks", *args])

    def query_tasks(self) -> dict[str, dict]:
        """All ForexAI tasks: {unit: {"status": "Running"|"Ready"|"Disabled"|...}}."""
        res = self._schtasks("/Query", "/FO", "CSV", "/NH")
        tasks: dict[str, dict] = {}
        if res.returncode != 0:
            return tasks
        for row in csv.reader(io.StringIO(res.stdout)):
            if len(row) < 3:
                continue
            name = row[0].strip().strip('"').removeprefix("\\").removeprefix("ForexAI\\")
            if row[0].strip().strip('"').startswith("\\ForexAI\\"):
                tasks[name] = {"status": row[2].strip().strip('"')}
        return tasks

    def task_detail(self, unit: str) -> dict:
        res = self._schtasks("/Query", "/TN", self.task_name(unit), "/V", "/FO", "LIST")
        detail: dict[str, str] = {}
        if res.returncode != 0:
            return detail
        for line in res.stdout.splitlines():
            if ": " in line:
                key, value = line.split(": ", 1)
                detail[key.strip()] = value.strip()
        return detail

    def task_command(self, unit: str) -> str:
        return self.task_detail(unit).get("Task To Run", "")

    def task_status(self, unit: str) -> str:
        return self.query_tasks().get(unit, {}).get("status", "")

    def end_task(self, unit: str) -> None:
        # A task that was never provisioned is already stopped: the ENTRY
        # task is a disabled execution unit and is deleted, never created,
        # by provisioning, so cutover must not fail the fence/drain on it.
        if self.task_status(unit) == "":
            return
        res = self._schtasks("/End", "/TN", self.task_name(unit))
        if res.returncode != 0:
            raise RuntimeError("RELEASE_SCHTASK_END_FAILED:" + unit)

    def run_task(self, unit: str) -> None:
        res = self._schtasks("/Run", "/TN", self.task_name(unit))
        if res.returncode != 0:
            raise RuntimeError("RELEASE_SCHTASK_RUN_FAILED:" + unit)

    def disable_task(self, unit: str) -> None:
        # Same as end_task: disabling a task that does not exist is already
        # the fenced state, not a failure.
        if self.task_status(unit) == "":
            return
        res = self._schtasks("/Change", "/TN", self.task_name(unit), "/Disable")
        if res.returncode != 0:
            raise RuntimeError("RELEASE_SCHTASK_DISABLE_FAILED:" + unit)

    def enable_task(self, unit: str) -> None:
        res = self._schtasks("/Change", "/TN", self.task_name(unit), "/Enable")
        if res.returncode != 0:
            raise RuntimeError("RELEASE_SCHTASK_ENABLE_FAILED:" + unit)

    def _powershell(self, script: str) -> subprocess.CompletedProcess:
        return self._run(["powershell", "-NoProfile", "-Command", script])

    def process_argv(self, pid: int) -> list[str]:
        res = self._powershell(
            f"$p = Get-CimInstance Win32_Process -Filter 'ProcessId={pid}';"
            " if ($p) { $p.CommandLine }")
        command = (res.stdout or "").strip()
        if res.returncode != 0 or not command:
            return []
        return shlex.split(command, posix=False)

    def process_start_epoch(self, pid: int) -> int:
        res = self._powershell(
            f"$p = Get-CimInstance Win32_Process -Filter 'ProcessId={pid}';"
            " if ($p) { [int64]($p.CreationDate - [datetime]'1970-01-01Z').TotalSeconds }")
        try:
            return int((res.stdout or "").strip())
        except ValueError:
            return 0

    def task_pid(self, command_fragment: str) -> int:
        res = self._powershell(
            "Get-CimInstance Win32_Process -Filter \"Name='python.exe'\""
            f" | Where-Object {{ $_.CommandLine -like '*{command_fragment}*' }}"
            " | Select-Object -ExpandProperty ProcessId")
        if res.returncode != 0:
            return 0
        for line in (res.stdout or "").splitlines():
            line = line.strip()
            if line.isdigit():
                return int(line)
        return 0

    def process_environment(self, pid: int, keys: set[bytes]) -> dict:
        # No cross-process environ on Windows without debug privilege.
        return {}


class ReleaseFenceConflict(RuntimeError):
    """Never roll back using stale ownership of the outer cutover marker."""


class Runtime:
    def __init__(self, home: Path, root: Path, venv: Path, db: Path, *,
                 os_name: str | None = None, control=None):
        # os_name/control exist only so tests can exercise the Windows
        # branch on Linux; production callers leave them unset.
        self._os_name = os_name if os_name is not None else os.name
        self._control: Any = control if control is not None else (
            WindowsReleaseControl() if self._os_name == 'nt' else None)
        self._entry_fence_prior: str | None = None
        self._drained_persistent_services: list[str] = []
        self.home, self.db = home, db.absolute()
        self.links = {
            "core": root / "current", "owner": root.with_name(root.name + "-owner") / "current",
            "monitor": root.with_name(root.name + "-monitor") / "current", "venv": venv,
        }
        self.marker = cutover_marker(home)
        self.state = self.marker.parent
        self.previous = self.state / "release-previous.json"

    def ctl(self, *args: str, timeout: float = 90.0) -> str:
        if self._os_name == 'nt':
            raise RuntimeError("RELEASE_SYSTEMCTL_UNAVAILABLE_ON_WINDOWS")
        return subprocess.check_output(["systemctl", "--user", *args], text=True,
                                       stderr=subprocess.PIPE, timeout=timeout).strip()

    def active(self, kind: str) -> list[str]:
        if self._os_name == 'nt':
            tasks = self._control.query_tasks()
            if kind == "service":
                return [name for name, info in tasks.items()
                        if name.endswith(".service") and info["status"] == "Running"
                        and name != EXTERNAL]
            return [name for name, info in tasks.items()
                    if name.endswith(".timer") and info["status"] in {"Running", "Ready"}]
        rows = self.ctl("list-units", "--state=active", "--plain", "--no-legend", f"forex-ai-*.{kind}")
        return [line.split()[0] for line in rows.splitlines() if line.strip()
                and line.split()[0] != EXTERNAL]

    def paths(self) -> dict[str, str]:
        if not all(_is_alias_link(link) for link in self.links.values()):
            raise RuntimeError("RELEASE_ALIASES_REQUIRE_PROVISIONING")
        return {name: str(link.resolve(strict=True)) for name, link in self.links.items()}

    def switch(self, paths: dict) -> None:
        # Four renames are not one transaction. Require the durable recovery
        # record and validate every target before changing the first pointer.
        if not self.marker.is_file():
            raise RuntimeError("RELEASE_CUTOVER_FENCE_REQUIRED")
        if set(paths) != set(self.links):
            raise RuntimeError("RELEASE_ALIAS_SET_MISMATCH")
        targets = {name: Path(paths[name]) for name in self.links}
        for name, target in targets.items():
            if not target.is_dir():
                raise RuntimeError("RELEASE_TARGET_UNAVAILABLE:" + name)
        for name, link in self.links.items():
            temp = link.with_name(link.name + ".release-next")
            temp.unlink(missing_ok=True)
            if os.name == 'nt':
                # Directory junction at a temp path. The swap below uses
                # _replace_alias_windows: a single os.replace() cannot
                # replace an existing junction on Windows (WinError 5,
                # proven by CI run 43353252943), so the old link is moved
                # aside instead of unlinked, and restored on failure.
                subprocess.run(['cmd', '/c', 'mklink', '/J', str(temp), str(targets[name])],
                               check=True, capture_output=True, text=True)
            else:
                temp.symlink_to(targets[name])
            if temp.resolve() != targets[name].resolve():
                raise RuntimeError("RELEASE_ALIAS_TEMP_MISMATCH:" + name)
            # The replace step follows the same real-platform gate as the
            # temp creation above (os.name, not the injected os_name):
            # on Windows the temp is a junction and only the aside dance
            # can replace it; on POSIX a single replace works.
            if os.name == 'nt':
                _replace_alias_windows(temp, link)
            else:
                os.replace(temp, link)
            if os.name != "nt":
                directory = os.open(link.parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
                try:
                    os.fsync(directory)
                finally:
                    os.close(directory)
        if self.paths() != {name: str(target.resolve()) for name, target in targets.items()}:
            raise RuntimeError("RELEASE_ALIAS_MISMATCH")

    @staticmethod
    def preserve_ui_config(old: Path, new: Path) -> None:
        relative = "dashboard/ui/dist/assets/configUI.json"
        source, target = old / relative, new / relative
        if old != new and source.is_file():
            config = json.loads(source.read_text())
            if not isinstance(config, dict):
                raise RuntimeError("RELEASE_UI_CONFIG_INVALID")
            atomic_json(target, config)
            mirror = new / "ui/dist"
            if (mirror / "build-integrity.json").is_file() and mirror.resolve() == mirror:
                atomic_json(mirror / "assets/configUI.json", config)

    def install_entry_fence(self) -> None:
        if self._os_name == 'nt':
            # No systemd drop-in on Windows: disable the ENTRY task for
            # the cutover and remember its prior state for the lift.
            self._entry_fence_prior = self._control.task_status(ENTRY)
            self._control.disable_task(ENTRY)
            return
        directory = self.home / ".config/systemd/user" / (ENTRY + ".d")
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / "90-forex-ai-release-fence.conf"
        contents = "[Unit]\nConditionPathExists=!" + str(self.marker) + "\n"
        if not path.exists() or path.read_text() != contents:
            temporary = path.with_suffix(".next")
            temporary.write_text(contents)
            os.replace(temporary, path)
        self.ctl("daemon-reload")

    def lift_entry_fence(self) -> None:
        """Restore the ENTRY task state recorded by install_entry_fence (Windows only)."""
        if self._os_name != 'nt' or self._entry_fence_prior is None:
            return
        if self._entry_fence_prior in {"Running", "Ready"}:
            self._control.enable_task(ENTRY)
        self._entry_fence_prior = None

    @staticmethod
    def accept_package_upgrade(prior_root: Path, target_root: Path) -> bool:
        """Installed package upgrade is an explicit operator opt-in, never implicit."""
        if os.environ.get("FOREX_AI_ACCEPT_PACKAGE_UPGRADE") != "1":
            return False
        from forex_ai.strategy.package_release import read_reviewed_pin_index
        if read_reviewed_pin_index(prior_root) is None or read_reviewed_pin_index(target_root) is None:
            return False
        from forex_ai.strategy.package_transition import _protocol_catalog
        old, new = _protocol_catalog(prior_root), _protocol_catalog(target_root)
        changed = [sid for sid, desc in old.items()
                   if sid not in new or new[sid].fingerprint != desc.fingerprint]
        if not changed:
            return False
        print("PACKAGE_UPGRADE_ACCEPTED " + json.dumps(sorted(changed)), flush=True)
        return True

    @staticmethod
    def installed_upgrade_map(prior_root: Path, target_root: Path) -> dict:
        """Explicit old -> new pin map for every changed installed package."""
        from forex_ai.strategy.package_transition import _protocol_catalog
        old, new = _protocol_catalog(prior_root), _protocol_catalog(target_root)
        return {sid: new[sid].fingerprint for sid, desc in old.items()
                if sid in new and new[sid].fingerprint != desc.fingerprint}

    def check_package_configs(self, paths: dict, prior: dict, *, migration_map: dict | None = None,
                              drain_receipts: dict | None = None, apply: bool = False,
                              rollback_receipt: dict | None = None,
                              rollback_record: dict | None = None) -> dict | None:
        """Preflight the standard persistent strategy config, never bundled defaults.

        Package cutover currently supports the standard service-user config
        path. A custom strategy path must be reviewed explicitly rather than
        guessing that the caller and workers see the same bytes.

        Ordinary cutover is preserve-and-add-only. An installed package upgrade
        runs only when the operator explicitly sets
        FOREX_AI_ACCEPT_PACKAGE_UPGRADE=1; it still needs positive drain and
        returns every upgraded instance to shadow.
        """
        from forex_ai.strategy.package_transition import (
            plan_installed_upgrade, plan_package_migration,
        )
        from forex_ai.strategy.package_release import read_reviewed_pin_index
        config_dir = self.home / ".config" / "forex-ai"
        active = config_dir / "strategy.yaml"
        prior_root, target_root = Path(prior["core"]), Path(paths["core"])
        # Only inspect the named setting; never emit execution.env contents.
        override = os.getenv("FOREX_AI_STRATEGY_CONFIG")
        env_file = config_dir / "execution.env"
        if env_file.is_file():
            with env_file.open("r", encoding="utf-8") as handle:
                if any(re.match(r"^\s*(?:export\s+)?FOREX_AI_STRATEGY_CONFIG\s*=", line)
                       for line in handle):
                    override = override or "configured"
        if override and (read_reviewed_pin_index(prior_root) is not None
                         or read_reviewed_pin_index(target_root) is not None):
            raise RuntimeError("PACKAGE_TRANSITION_CUSTOM_CONFIG_REVIEW_REQUIRED")
        if rollback_receipt is not None:
            return self._rollback_package_configs(active, paths, prior, rollback_receipt, apply=apply,
                                                  record=rollback_record)
        upgrade = self.accept_package_upgrade(prior_root, target_root)
        if upgrade:
            upgrade_map = migration_map or self.installed_upgrade_map(prior_root, target_root)

            def _plan(*, apply_now: bool) -> dict:
                return plan_installed_upgrade(
                    active=active, prior_root=prior_root, target_root=target_root,
                    migration_map=upgrade_map, db_path=self.db,
                    drain_receipts=drain_receipts, apply=apply_now,
                    before_write=lambda hashes: self._snapshot_strategy_config(rollback_record, hashes),
                )

            result = _plan(apply_now=False)
            print("PACKAGE_UPGRADE_PLAN " + json.dumps({
                "state": result["state"],
                "upgraded": [entry["strategy_id"] for entry in result.get("upgraded", [])],
                "force_shadow_instances": result.get("force_shadow_instances", []),
                "drain_status": result.get("drain_status"),
            }, sort_keys=True), flush=True)
            from forex_ai.dashboard.strategy_controls import strategy_mode_lock
            with strategy_mode_lock(active, exclusive=True):
                return _plan(apply_now=apply)
        result = plan_package_migration(active=active, prior_root=prior_root,
                                        target_root=target_root,
                                        migration_map=migration_map,
                                        drain_receipts=drain_receipts)
        if result is not None:
            from forex_ai.dashboard.strategy_controls import strategy_mode_lock
            with strategy_mode_lock(active, exclusive=True):
                return plan_package_migration(active=active, prior_root=prior_root,
                                              target_root=target_root,
                                              migration_map=migration_map,
                                              drain_receipts=drain_receipts)
        return None

    def check_journal(self, paths: dict, prior: dict) -> None:
        def schema(bundle_paths: dict) -> int:
            manifest = Path(bundle_paths["core"]) / "release_manifest.json"
            return int(json.loads(manifest.read_text())["database_schema_version"])

        with closing(sqlite3.connect(self.db.as_uri() + "?mode=ro", uri=True, timeout=8)) as source:
            source.execute("BEGIN")
            version = int(source.execute("SELECT value FROM schema_meta WHERE key='schema_version'").fetchone()[0])
            if version != schema(paths) or version != schema(prior):
                raise RuntimeError("RELEASE_SCHEMA_ROLLBACK_COMPATIBILITY_REQUIRED")
            if source.execute("""SELECT 1 FROM order_intents_v1
                               WHERE state IN ('SEND_STARTED','UNKNOWN') LIMIT 1""").fetchone():
                raise RuntimeError("RELEASE_REQUIRES_INTENT_RECONCILIATION")
            backup_dir = self.state / "release-backups"
            backup_dir.mkdir(mode=0o700, exist_ok=True)
            backup = backup_dir / f"journal-{time.time_ns()}.db"
            deadline = time.monotonic() + JOURNAL_BACKUP_SECONDS

            def check_budget(*_args):
                if time.monotonic() >= deadline:
                    raise RuntimeError('RELEASE_JOURNAL_BACKUP_TIMEOUT')

            # Never publish an incomplete copy as a usable rollback backup.
            partial = backup.with_suffix('.partial')
            try:
                with closing(sqlite3.connect(partial)) as target:
                    source.backup(target, pages=1024, progress=check_budget)
                    target.set_progress_handler(lambda: int(time.monotonic() >= deadline), 10000)
                    try:
                        if target.execute("PRAGMA quick_check(1)").fetchone()[0] != "ok":
                            raise RuntimeError("RELEASE_JOURNAL_BACKUP_INVALID")
                    except sqlite3.OperationalError:
                        check_budget()
                        raise
                check_budget()
                partial.chmod(0o600)
                partial.replace(backup)
            finally:
                partial.unlink(missing_ok=True)

    def scheduled(self, timers: list[str], *, control=None) -> set[str]:
        if self._os_name == 'nt':
            # A Windows timer task triggers the service task of the same stem.
            present = set(self._control.query_tasks())
            return {timer.removesuffix(".timer") + ".service" for timer in timers
                    if timer in present}
        ctl = self.ctl if control is None else control
        return {service for timer in timers for service in
                ctl("show", "-p", "Triggers", "--value", timer).split()
                if service.endswith(".service")}

    @staticmethod
    def _is_oneshot(name: str, control) -> bool:
        unit_type = control("show", "-p", "Type", "--value", name)
        if unit_type == "oneshot":
            return True
        if name == DAILY_AUDIT or unit_type not in {
            "simple", "exec", "forking", "dbus", "notify", "notify-reload", "idle"
        }:
            raise RuntimeError("RELEASE_UNCLASSIFIED_BUSY_SERVICE:" + name)
        return False

    def _require_persistent(self, services: list[str]) -> None:
        # A recovery record or newly synced unit can differ from the initial inventory.
        for name in services:
            if self._is_oneshot(name, self.ctl):
                raise RuntimeError("RELEASE_ONESHOT_IN_PERSISTENT_SET:" + name)

    def _busy_oneshots(self, control) -> set[str]:
        # An independently started oneshot is absent from timer Triggers and
        # is often "activating" for its entire execution. The fx-ai-* release
        # coordinators and external services are outside this managed set.
        rows = control("list-units", f"--state={BUSY_SERVICE_STATES}", "--plain",
                       "--no-legend", "forex-ai-*.service")
        names = {line.split()[0] for line in rows.splitlines() if line.strip()}
        return {name for name in sorted(names - {EXTERNAL}) if self._is_oneshot(name, control)}

    def _remaining_drain(self, deadline: float) -> float:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise RuntimeError(DRAIN_TIMEOUT)
        return remaining

    def _drain_ctl(self, deadline: float, *args: str) -> str:
        try:
            value = self.ctl(*args, timeout=self._remaining_drain(deadline))
        except subprocess.TimeoutExpired as exc:
            raise RuntimeError(DRAIN_TIMEOUT) from exc
        self._remaining_drain(deadline)
        return value

    def verify_oneshots_quiet(self) -> None:
        if self._os_name != "nt":
            deadline = time.monotonic() + DRAIN_TIMEOUT_SECONDS
            busy = self._busy_oneshots(lambda *args: self._drain_ctl(deadline, *args))
            if busy:
                raise RuntimeError("RELEASE_ONESHOT_STARTED_AFTER_DRAIN:" + ",".join(sorted(busy)))

    def drain(self, timers: list[str]) -> None:
        self._drained_persistent_services = []
        if self._os_name == 'nt':
            for timer in timers:
                self._control.end_task(timer)
            services = sorted(self.scheduled(timers) | {ENTRY})
            for _ in range(50):
                if all(self._control.task_status(name) != "Running" for name in services):
                    return
                time.sleep(1)
            raise RuntimeError("RELEASE_SCHEDULED_WORKERS_DRAIN_TIMEOUT")
        deadline = time.monotonic() + DRAIN_TIMEOUT_SECONDS

        def ctl(*args: str) -> str:
            return self._drain_ctl(deadline, *args)

        if timers:
            ctl("stop", *timers)
        scheduled = self.scheduled(timers, control=ctl) | {ENTRY}
        persistent = {name for name in scheduled if name == ENTRY or not self._is_oneshot(name, ctl)}
        # Save the running set before stop, which can fail after stopping some units.
        self._drained_persistent_services = [
            name for name in sorted(persistent - {ENTRY}) if
            ctl("show", "-p", "ActiveState", "--value", name)
            in ("active", "activating", "reloading")
        ]

        def stop(targets: set[str]) -> None:
            if targets:
                try:
                    ctl("stop", *sorted(targets))
                except subprocess.CalledProcessError:
                    # Verify quiescence below even when stop fails partway through.
                    pass

        stop(persistent)
        watched = scheduled.copy()
        while True:
            busy = self._busy_oneshots(ctl)
            stop(busy & STOPPABLE_RESEARCH_ONESHOTS)
            # A standalone audit disappears from busy inventory on failure too.
            watched.update(busy & {DAILY_AUDIT})
            for name in sorted(watched | busy):
                state = ctl("show", "-p", "ActiveState", "--value", name)
                if name == DAILY_AUDIT and state == "failed":
                    raise RuntimeError("RELEASE_DAILY_AUDIT_FAILED")
                if state not in ("inactive", "failed"):
                    break
            else:
                # Re-read inventory to catch manual starts during the preceding
                # per-unit state checks. Also recheck just before alias movement.
                late = self._busy_oneshots(ctl)
                if not late:
                    return
                watched.update(late & {DAILY_AUDIT})
            time.sleep(min(1.0, self._remaining_drain(deadline)))

    def stop_services(self, services: list[str]) -> None:
        if self._os_name == 'nt':
            for name in services:
                self._control.end_task(name)
            for name in services:
                if (self._control.task_status(name) == "Running"
                        or self._control.task_pid(self._control.task_command(name)) != 0):
                    raise RuntimeError("RELEASE_WORKER_DID_NOT_STOP:" + name)
            return
        self._require_persistent(services)
        try:
            self.ctl("stop", *services)
        except subprocess.CalledProcessError:
            # A stop timeout may still have terminated the process. Conversely,
            # command success is not a replacement for current process truth.
            pass
        for name in services:
            pid = self.ctl("show", "-p", "MainPID", "--value", name)
            state = self.ctl("show", "-p", "ActiveState", "--value", name)
            if pid != "0" or state not in {"inactive", "failed"}:
                raise RuntimeError("RELEASE_WORKER_DID_NOT_STOP:" + name)

    def restart(self, services: list[str]) -> None:
        if self._os_name == 'nt':
            for name in services:
                self._control.end_task(name)
                self._control.run_task(name)
            return
        if services:
            self._require_persistent(services)
            self.ctl("restart", *services)

    def process_environment(self, pid: int, keys: set[bytes]) -> dict[str, str]:
        if self._os_name == 'nt':
            return self._control.process_environment(pid, keys)
        result = {}
        for value in (Path("/proc") / str(pid) / "environ").read_bytes().split(b"\0"):
            name, sep, setting = value.partition(b"=")
            if sep and name in keys:
                result[name.decode()] = os.fsdecode(setting)
        return result

    def process_command_line(self, pid: int) -> list[str]:
        """argv of a worker process: /proc cmdline on POSIX, CIM CommandLine on Windows."""
        if self._os_name == 'nt':
            return self._control.process_argv(pid)
        return [os.fsdecode(arg) for arg in (Path("/proc") / str(pid) / "cmdline").read_bytes().split(b"\0") if arg]

    def _worker_pid(self, name: str) -> int:
        if self._os_name == 'nt':
            return self._control.task_pid(self._control.task_command(name))
        return int(self.ctl("show", "-p", "MainPID", "--value", name) or 0)

    def probe(self, service: str, bundle: dict) -> None:
        from http.client import HTTPConnection

        if self._os_name == 'nt':
            pid = self._control.task_pid(self._control.task_command(service))
            settings: dict[str, str] = {}
        else:
            pid = int(self.ctl("show", "-p", "MainPID", "--value", service))
            settings = self.process_environment(pid, {b"FOREX_AI_DASHBOARD_SOCKET", b"FOREX_AI_OWNER_PORT"})
        if service == DASHBOARD:
            if self._os_name == 'nt':
                transport = LocalControlTransport(os_name='nt')
                if transport.tcp_address is None:
                    raise RuntimeError("RELEASE_DASHBOARD_TCP_REQUIRED")
                conn = HTTPConnection("127.0.0.1", transport.tcp_address[1], timeout=2)
                route, host = "/api/release", transport.host_header
                headers = {"Host": host, **transport.auth_headers()}
            else:
                getuid = getattr(os, 'getuid', None)
                unix_family = getattr(socket, 'AF_UNIX', None)
                if not callable(getuid) or unix_family is None:
                    raise RuntimeError("RELEASE_DASHBOARD_UNIX_SOCKET_REQUIRED")
                path = settings.get("FOREX_AI_DASHBOARD_SOCKET", f"/run/user/{getuid()}/forex-ai-dashboard.sock")

                class UnixHTTP(HTTPConnection):
                    def connect(self):
                        self.sock = socket.socket(unix_family)
                        self.sock.settimeout(self.timeout)
                        self.sock.connect(path)

                conn = UnixHTTP("localhost", 8765, timeout=2)
                route, host = "/api/release", "localhost:8765"
                headers = {"Host": host}
        else:
            port = int(settings.get("FOREX_AI_OWNER_PORT", "8765"))
            conn = HTTPConnection("127.0.0.1", port, timeout=2)
            route, host = "/_release_probe", f"127.0.0.1:{port}"
            headers = {"Host": host}
        try:
            conn.request("GET", route, headers=headers)
            response = conn.getresponse()
            if response.status != 200:
                raise RuntimeError("RELEASE_PROBE_UNAVAILABLE:" + service)
            report = json.loads(response.read(65536))
            if (report.get("pid") != pid or report.get("release_id") != bundle["release_id"]
                    or report.get("bundle_fingerprint") != bundle["bundle_fingerprint"]):
                raise RuntimeError("RELEASE_PROCESS_MISMATCH:" + service)
            if service == DASHBOARD:
                if report.get("journal_fingerprint") != journal_fingerprint(self.db):
                    raise RuntimeError("RELEASE_RUNTIME_JOURNAL_MISMATCH")
                conn.close()
                conn.request("GET", "/", headers=headers)
                index = conn.getresponse()
                html = index.read(65536)
                if (index.status != 200 or hashlib.sha256(html).hexdigest()
                        != bundle["frontend_index_sha256"]):
                    raise RuntimeError("RELEASE_SERVED_FRONTEND_MISMATCH")
                entry = re.search(rb'<script[^>]+src="(/assets/[A-Za-z0-9._-]+\.js)"', html)
                if entry is None:
                    raise RuntimeError("RELEASE_SERVED_ENTRY_MISSING")
                route = entry[1].decode()
                expected = (self.links["core"] / "dashboard/ui/dist" / route.lstrip("/")).read_bytes()
                conn.close()
                conn.request("GET", route, headers=headers)
                asset = conn.getresponse()
                if asset.status != 200 or asset.read(len(expected) + 1) != expected:
                    raise RuntimeError("RELEASE_SERVED_ENTRY_MISMATCH")
        finally:
            conn.close()

    def assert_unit_paths(self, services: list[str], timers: list[str]) -> None:
        sep = "\\" if self._os_name == 'nt' else "/"
        aliases = tuple(str(self.links[part]) + sep for part in ("core", "owner", "monitor"))
        venv_bin = str(self.links["venv"]) + sep + ("Scripts" if self._os_name == 'nt' else "bin") + sep
        for name in sorted(set(services) | self.scheduled(timers)):
            if self._os_name == 'nt':
                command = os.path.expandvars(self._control.task_command(name))
            else:
                command = self.ctl("show", "-p", "ExecStart", "--value", name)
            if (not any(alias in command for alias in aliases)
                    or (name not in GATEWAYS and venv_bin not in command)):
                raise RuntimeError("RELEASE_UNIT_PINNED_OR_UNMANAGED:" + name)

    def verify(self, paths: dict, services: list[str], timers: list[str], before: dict) -> dict:
        if self.paths() != paths:
            raise RuntimeError("RELEASE_ALIAS_MISMATCH")
        root = Path(paths["core"])
        if any(Path(paths[name]) != root for name in ("owner", "monitor")):
            raise RuntimeError("RELEASE_COMPONENT_MISMATCH")
        bundle = verify_artifacts(root, Path(paths["venv"]))
        active_services = set(self.active("service"))
        aliases = tuple(str(self.links[part]) + os.sep for part in ("core", "owner", "monitor"))
        self.assert_unit_paths(services, timers)
        starts = self.start_times(services)
        for name in services:
            if name == ENTRY and self.marker.exists():
                # The release fence intentionally prevents this worker from
                # starting until all aliases/services/journal have been verified.
                if self._os_name != 'nt' and (
                    self._worker_pid(ENTRY) != 0
                    or self.ctl("show", "-p", "ActiveState", "--value", ENTRY)
                    not in ("inactive", "failed")
                ):
                    raise RuntimeError("RELEASE_ENTRY_FENCE_INEFFECTIVE")
                continue
            start = starts.get(name, 0)
            if start <= before.get(name, 0) or name not in active_services:
                raise RuntimeError("RELEASE_WORKER_NOT_RESTARTED:" + name)
            pid = self._worker_pid(name)
            if not pid:
                raise RuntimeError("RELEASE_WORKER_PID_MISSING:" + name)
            argv = self.process_command_line(pid)
            if not any(arg.startswith(aliases) and
                       Path(arg).resolve().is_relative_to(root) for arg in argv):
                raise RuntimeError("RELEASE_WORKER_PATH_MISMATCH:" + name)
            venv_bin = str(self.links["venv"]) + os.sep + ("Scripts" if self._os_name == 'nt' else "bin") + os.sep
            if name not in GATEWAYS and not (argv and argv[0].startswith(venv_bin)):
                raise RuntimeError("RELEASE_WORKER_VENV_MISMATCH:" + name)
            pythonpath = self.process_environment(pid, {b"PYTHONPATH"}).get("PYTHONPATH", "")
            for value in pythonpath.split(os.pathsep):
                path = Path(value)
                if path.is_absolute() and "forex-ai" in value and not path.resolve().is_relative_to(root):
                    raise RuntimeError("RELEASE_WORKER_IMPORT_PATH_MISMATCH:" + name)
        for service in (DASHBOARD, OWNER):
            if service not in services:
                continue
            for attempt in range(10):
                try:
                    self.probe(service, bundle)
                    break
                except (OSError, ValueError, RuntimeError):
                    if attempt == 9:
                        raise
                    time.sleep(0.5)
        return bundle

    def _entry_fence_bytes(self, record: dict) -> bytes:
        from forex_ai.strategy.package_release import _strict_json

        try:
            if self.marker.is_symlink() or not self.marker.is_file():
                raise ReleaseFenceConflict("RELEASE_CUTOVER_FENCE_CONFLICT")
            raw = self.marker.read_bytes()
            if json.dumps(_strict_json(raw), sort_keys=True) != json.dumps(record, sort_keys=True):
                raise ReleaseFenceConflict("RELEASE_CUTOVER_FENCE_CONFLICT")
            return raw
        except (OSError, ValueError, TypeError) as exc:
            raise ReleaseFenceConflict("RELEASE_CUTOVER_FENCE_CONFLICT") from exc

    def _rearm_entry_fence(self, record: dict, raw: bytes) -> None:
        # Under release.lock, never replace another recovery record. O_EXCL
        # establishes the presence fence even if persisting its body fails.
        from forex_ai.strategy.config_transaction import _sync_directory

        try:
            fd = os.open(self.marker, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            self._entry_fence_bytes(record)
            return
        except OSError as exc:
            raise ReleaseFenceConflict("RELEASE_CUTOVER_FENCE_REARM_FAILED") from exc
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(raw)
                stream.flush()
                os.fsync(stream.fileno())
            _sync_directory(self.marker.parent)
        except OSError as exc:
            raise ReleaseFenceConflict("RELEASE_CUTOVER_FENCE_REARM_FAILED") from exc

    def finish_fenced_entry(self, record: dict, paths: dict) -> None:
        """Keep the original marker through task lift; restore it on caught failure.

        The POSIX condition requires absence to restart persistent ENTRY. An
        uncatchable kill after unlink is not recovered by this exception guard.
        """
        raw = self._entry_fence_bytes(record)
        try:
            self.lift_entry_fence()
            self._entry_fence_bytes(record)
            self.marker.unlink()
            if ENTRY not in record["services"]:
                return
            self.restart([ENTRY])
            if self._os_name != 'nt':
                if self.ctl("show", "-p", "ActiveState", "--value", ENTRY) != "active":
                    raise RuntimeError("RELEASE_ENTRY_NOT_ACTIVE")
                pid = self._worker_pid(ENTRY)
                if pid == 0:
                    raise RuntimeError("RELEASE_ENTRY_PID_MISSING")
                argv = self.process_command_line(pid)
                root = Path(paths["core"])
                path_alias = tuple(str(self.links[k]) + os.sep for k in ("core","owner","monitor"))
                expected_python = str(self.links["venv"]) + os.sep + "bin" + os.sep
                if (not argv or not argv[0].startswith(expected_python)
                        or not any(arg.startswith(path_alias)
                                   and Path(arg).resolve().is_relative_to(root)
                                   for arg in argv)):
                    raise RuntimeError("RELEASE_ENTRY_RUNTIME_MISMATCH")
        except BaseException:
            self._rearm_entry_fence(record, raw)
            raise

    @staticmethod
    def _strategy_config_hashes(active: Path) -> dict:
        from forex_ai.strategy.config_transaction import assert_transaction_complete

        hashes = {}
        for path in (active, active.with_name("strategy.last-good.yaml")):
            assert_transaction_complete(path)
            if path.is_symlink() or (path.exists() and not path.is_file()):
                raise RuntimeError("PACKAGE_ROLLBACK_CONFIG_CHANGED")
            hashes[path.name] = hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else None
        return hashes

    def _rollback_package_configs(self, active: Path, paths: dict, prior: dict,
                                  receipt: dict, *, apply: bool, record: dict | None) -> dict:
        from forex_ai.dashboard.strategy_controls import strategy_mode_lock
        from forex_ai.strategy.package_transition import (
            _protocol_catalog,
            plan_installed_upgrade,
        )

        def verified(paths):
            return verify_artifacts(Path(paths["core"]), Path(paths["venv"]))["bundle_fingerprint"]

        if (receipt.get("source_bundle") != verified(prior)
                or receipt.get("target_bundle") != verified(paths)):
            raise RuntimeError("PACKAGE_ROLLBACK_LINEAGE_MISMATCH")
        with strategy_mode_lock(active, exclusive=True):
            if self._strategy_config_hashes(active) != receipt.get("config_hashes"):
                raise RuntimeError("PACKAGE_ROLLBACK_CONFIG_CHANGED")
            # Reverse only the verified pins through the normal migration/drain gate.
            # Rewriting the pin/preset keeps SHADOW, unlike restoring an old TRADE config.
            old_root, new_root = Path(prior["core"]), Path(paths["core"])
            if set(_protocol_catalog(old_root)) - set(_protocol_catalog(new_root)):
                raise RuntimeError("PACKAGE_ROLLBACK_REMOVAL_REVIEW_REQUIRED")
            return plan_installed_upgrade(
                active=active, prior_root=old_root, target_root=new_root,
                migration_map=self.installed_upgrade_map(old_root, new_root),
                db_path=self.db, apply=apply,
                before_write=lambda hashes: self._snapshot_strategy_config(record, hashes),
            )

    def _snapshot_strategy_config(self, record: dict | None, hashes: dict | None = None) -> str:
        """Caller owns strategy lock. Bind both exact writes to the durable cutover."""
        from forex_ai.strategy.config_transaction import _sync_directory

        if (record is None or self.marker.is_symlink() or not self.marker.is_file()
                or record.get("package_upgrade_backup")
                or json.loads(self.marker.read_text()) != record):
            raise RuntimeError("RELEASE_CUTOVER_FENCE_REQUIRED")
        config_dir = self.home / ".config" / "forex-ai"
        current = self._strategy_config_hashes(config_dir / "strategy.yaml")
        names = {name for name, digest in current.items() if digest is not None}
        if "strategy.yaml" not in names or (hashes is not None and set(hashes) != names):
            raise RuntimeError("PACKAGE_UPGRADE_CONFIG_CHANGED")
        target = (self.state / "package-upgrade-backup"
                  / f"{Path(record['new']['core']).name}-{time.time_ns()}")
        target.mkdir(parents=True, exist_ok=False, mode=0o700)
        saved: dict = {}
        for name in sorted(names):
            data = (config_dir / name).read_bytes()
            if hashlib.sha256(data).hexdigest() != current[name]:
                raise RuntimeError("PACKAGE_UPGRADE_CONFIG_CHANGED")
            destination = target / name
            with destination.open("xb") as stream:
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
            saved[name] = {"path": str(destination), "sha256": current[name]}
        _sync_directory(target)
        _sync_directory(target.parent)
        nonce = secrets.token_hex(32)
        pending = dict(record, package_upgrade_backup=saved)
        if hashes is not None:
            pending["package_upgrade_targets"] = {"revision": nonce, "sha256": hashes}
        atomic_json(self.marker, pending)
        record.update(pending)
        return nonce

    def _restore_strategy_config(self, record: dict) -> None:
        """Verify the entire pair before writing or lifting any release-owned barrier."""
        from forex_ai.dashboard.strategy_controls import _atomic_write, strategy_mode_lock
        from forex_ai.strategy.config_transaction import _clear, marker_path

        saved = record.get("package_upgrade_backup")
        targets = record.get("package_upgrade_targets")
        if saved is None and targets is None:
            return
        if self.marker.is_symlink() or not self.marker.is_file():
            raise RuntimeError("RELEASE_CUTOVER_FENCE_REQUIRED")
        disk = json.loads(self.marker.read_text())
        if any(disk.get(k) != record.get(k) for k in
               ("old", "new", "package_upgrade_backup", "package_upgrade_targets")):
            raise RuntimeError("PACKAGE_UPGRADE_RECEIPT_MISMATCH")
        names = {"strategy.yaml", "strategy.last-good.yaml"}
        if not saved or "strategy.yaml" not in saved or set(saved) - names:
            raise RuntimeError("PACKAGE_UPGRADE_BACKUP_CORRUPT")
        hashes = targets["sha256"] if targets is not None else {}
        if targets is not None and (set(hashes) != set(saved) or any(
                not isinstance(value, str) or not re.fullmatch("[0-9a-f]{64}", value)
                for value in (targets["revision"], *hashes.values()))):
            raise RuntimeError("PACKAGE_UPGRADE_RECEIPT_MISMATCH")

        config_dir = self.home / ".config" / "forex-ai"
        with strategy_mode_lock(config_dir / "strategy.yaml", exclusive=True):
            restore = {}
            barriers = {}
            for name in sorted(names):
                path = config_dir / name
                marker = marker_path(path)
                if path.is_symlink() or marker.is_symlink():
                    raise RuntimeError("PACKAGE_UPGRADE_CONFIG_CHANGED")
                if name not in saved:
                    if path.exists() or marker.exists():
                        raise RuntimeError("PACKAGE_UPGRADE_CONFIG_CHANGED")
                    continue
                entry = saved[name]
                source = Path(entry["path"])
                if (source.is_symlink() or source.parent.is_symlink() or source.name != name
                        or source.parent.parent != self.state / "package-upgrade-backup"):
                    raise RuntimeError("PACKAGE_UPGRADE_BACKUP_CORRUPT")
                data = source.read_bytes()
                if hashlib.sha256(data).hexdigest() != entry["sha256"]:
                    raise RuntimeError("PACKAGE_UPGRADE_BACKUP_CORRUPT")
                if targets is not None and hashlib.sha256(path.read_bytes()).hexdigest() not in (
                        entry["sha256"], hashes[name]):
                    raise RuntimeError("PACKAGE_UPGRADE_CONFIG_CHANGED")
                if marker.exists():
                    if targets is None or not marker.is_file():
                        raise RuntimeError("PACKAGE_UPGRADE_FOREIGN_BARRIER")
                    expected = {"schema_version": 1, "before_sha256": entry["sha256"],
                                "after_sha256": hashes[name], "revision": targets["revision"]}
                    payload = marker.read_bytes()
                    # The config writer emits one canonical representation.
                    # Reject ambiguous duplicate JSON keys and bool/int coercion.
                    if payload != (json.dumps(expected, sort_keys=True) + "\n").encode():
                        raise RuntimeError("PACKAGE_UPGRADE_FOREIGN_BARRIER")
                    barriers[marker] = payload
                restore[path] = data
            for path, data in restore.items():
                if path.read_bytes() != data:
                    _atomic_write(path, data)
            if any(path.read_bytes() != data for path, data in restore.items()):
                raise RuntimeError("PACKAGE_UPGRADE_RESTORE_MISMATCH")
            for marker, payload in barriers.items():
                if marker.is_symlink() or marker.read_bytes() != payload:
                    raise RuntimeError("PACKAGE_UPGRADE_FOREIGN_BARRIER")
                _clear(marker)

    @staticmethod
    def _target_units(record: dict) -> tuple[list[str], list[str]]:
        # Retain the full predecessor inventory for fenced recovery.
        retired = {name for name, entry in record.get('systemd_unit_backup', {}).items()
                   if entry.get('retired')}
        return ([name for name in record['timers'] if name not in retired],
                [name for name in record['services'] if name not in retired])

    def sync_systemd_units(self, prior_root: Path, target_root: Path, record: dict) -> None:
        """Install newly-shipped units and update unmodified shipped units on POSIX cutover.

        Operator-customized units (whose bytes differ from prior_root/deploy) and
        drop-in directories (*.d/*.conf) are never overwritten.
        """
        if self._os_name == 'nt':
            return
        target_deploy = target_root / "deploy"
        if not target_deploy.is_dir():
            return
        candidates = [
            p for p in sorted(target_deploy.iterdir())
            if p.is_file() and not p.is_symlink() and p.name.endswith((".service", ".timer"))
        ]
        prior_deploy = prior_root / "deploy"
        user_dir = self.home / ".config/systemd/user"
        user_dir.mkdir(parents=True, exist_ok=True)
        saved: dict[str, Any] = dict(record.get("systemd_unit_backup") or {})
        backup_dir: Path | None = None
        pending_writes: list[tuple[Path, bytes | None]] = []

        def backup(name: str, data: bytes) -> None:
            nonlocal backup_dir
            if backup_dir is None:
                backup_dir = self.state / "unit-backups" / f"{target_root.name}-{time.time_ns()}"
                backup_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
            path = backup_dir / name
            path.write_bytes(data)
            saved[name] = {"existed": True, "path": str(path), "sha256": hashlib.sha256(data).hexdigest()}

        # Only retire drained units whose installed bytes still belong to the predecessor.
        drained = set(record.get('timers', ())) | set(record.get('services', ()))
        for name in sorted(drained):
            if Path(name).name != name or not name.endswith(('.timer', '.service')):
                continue
            target, prior, dest = target_deploy / name, prior_deploy / name, user_dir / name
            if target.exists() or target.is_symlink() or prior.is_symlink() or not prior.is_file():
                continue
            if dest.is_symlink() or not dest.is_file():
                continue
            data = dest.read_bytes()
            if data != prior.read_bytes():
                continue
            if name in (DASHBOARD, OWNER):
                raise RuntimeError('RELEASE_DASHBOARD_AND_OWNER_REQUIRED')
            if name not in saved:
                backup(name, data)
                links = {}
                for pattern in ('*.wants', '*.requires'):
                    for directory in user_dir.glob(pattern):
                        link = directory / name
                        if not directory.is_symlink() and link.is_symlink() and link.resolve() == dest.resolve():
                            links[str(link.relative_to(user_dir))] = os.readlink(link)
                saved[name].update(retired=True, links=links)
            pending_writes.append((dest, None))

        for unit_file in candidates:
            dest = user_dir / unit_file.name
            new_bytes = unit_file.read_bytes()
            if not dest.exists() and not dest.is_symlink():
                if unit_file.name not in saved:
                    saved[unit_file.name] = {
                        "existed": False,
                        "written_sha256": hashlib.sha256(new_bytes).hexdigest(),
                    }
                pending_writes.append((dest, new_bytes))
            elif dest.is_file() and not dest.is_symlink():
                current_bytes = dest.read_bytes()
                if current_bytes == new_bytes:
                    continue
                prior_file = prior_deploy / unit_file.name
                if not prior_file.is_file() or prior_file.is_symlink():
                    continue
                if current_bytes != prior_file.read_bytes():
                    # Preserve intentional operator rollback/override in ~/.config/systemd/user.
                    continue
                if unit_file.name not in saved:
                    backup(unit_file.name, current_bytes)
                pending_writes.append((dest, new_bytes))

        if not pending_writes:
            return
        record["systemd_unit_backup"] = saved
        self.marker.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        atomic_json(self.marker, record)
        for dest, new_bytes in pending_writes:
            if new_bytes is None:
                for relative, target in saved[dest.name]['links'].items():
                    link = user_dir / relative
                    if link.is_symlink() and os.readlink(link) == target:
                        link.unlink()
                dest.unlink()
                continue
            tmp = dest.with_name(f".{dest.name}.next.{os.getpid()}")
            try:
                tmp.write_bytes(new_bytes)
                os.replace(tmp, dest)
            finally:
                tmp.unlink(missing_ok=True)
        self.ctl("daemon-reload")

    def _restore_systemd_units(self, record: dict) -> None:
        """Restore predecessor systemd user unit files during fenced recovery."""
        saved = record.get("systemd_unit_backup") or {}
        if not saved or self._os_name == 'nt':
            return
        user_dir = self.home / ".config/systemd/user"
        changed = False
        for name, entry in saved.items():
            dest = user_dir / name
            if dest.is_symlink():
                raise RuntimeError("RELEASE_UNIT_BACKUP_SYMLINK:" + name)
            if not entry.get("existed"):
                if dest.is_file():
                    expected = entry.get("written_sha256")
                    if expected and hashlib.sha256(dest.read_bytes()).hexdigest() == expected:
                        dest.unlink(missing_ok=True)
                        changed = True
                continue
            data = Path(entry["path"]).read_bytes()
            if hashlib.sha256(data).hexdigest() != entry["sha256"]:
                raise RuntimeError("RELEASE_UNIT_BACKUP_CORRUPT:" + name)
            tmp = dest.with_name(f".{dest.name}.restore.{os.getpid()}")
            try:
                tmp.write_bytes(data)
                os.replace(tmp, dest)
                for relative, target in entry.get('links', {}).items():
                    link = user_dir / relative
                    if not link.is_symlink() and not link.exists():
                        link.symlink_to(target)
                changed = True
            finally:
                tmp.unlink(missing_ok=True)
        if changed:
            self.ctl("daemon-reload")

    def recover(self, record: dict) -> None:
        # Recovery validates the predecessor against every saved/last-good
        # reference. The failed successor may itself be damaged. The durable
        # cutover marker prevents new package lifecycle commits; no artifact
        # is physically deleted by this rollback.
        self._restore_strategy_config(record)
        self._restore_systemd_units(record)
        self.check_package_configs(record["old"], record["old"])
        self.drain(record["timers"])
        self.check_package_configs(record["old"], record["old"])
        self.check_journal(record["old"], record["new"])
        before = self.start_times(record["services"])
        self.stop_services(record["services"])
        self.verify_oneshots_quiet()
        self.switch(record["old"])
        self.restart(record["services"])
        bundle = self.verify(record["old"], record["services"], record["timers"], before)
        self.resume(record["timers"])
        # New cutovers journal the pre-change pointer, including its absence.
        # Recovery must be idempotent even after a crash between publication
        # of release-previous.json and the final entry worker check.
        if "prior_previous" in record:
            if record["prior_previous"] is None:
                self.previous.unlink(missing_ok=True)
            else:
                atomic_json(self.previous, record["prior_previous"])
        self.record("RELEASE_ROLLBACK", bundle)
        self.finish_fenced_entry(record, record["old"])

    def start_times(self, services: list[str]) -> dict:
        if self._os_name == 'nt':
            return {name: self._control.process_start_epoch(
                self._control.task_pid(self._control.task_command(name))) for name in services}
        return {name: int(self.ctl("show", "-p", "ExecMainStartTimestampMonotonic", "--value", name) or 0)
                for name in services}

    def resume(self, timers: list[str]) -> None:
        if self._os_name == 'nt':
            for timer in timers:
                self._control.run_task(timer)
            if not set(timers) <= set(self.active("timer")):
                raise RuntimeError("RELEASE_TIMER_RESUME_FAILED")
            return
        if timers:
            self.ctl("start", *timers)
            if not set(timers) <= set(self.active("timer")):
                raise RuntimeError("RELEASE_TIMER_RESUME_FAILED")

    def record(self, event: str, bundle: dict) -> None:
        log_audit_event(self.db, event_type=event, source="release_bundle",
                        entity_id=bundle["bundle_fingerprint"], payload={
                            "release_id": bundle["release_id"],
                            "bundle_fingerprint": bundle["bundle_fingerprint"],
                            **{k: bundle[k] for k in ("observed_positions", "observed_pending") if k in bundle},
                        })

    def verify_scheduled_preflight(self) -> dict[str, int]:
        # Import only on the scheduled path, keeping the normal coordinator unchanged.
        from release_account_preflight import verify_scheduled_preflight
        return verify_scheduled_preflight(self.db)

    def verify_manual_preflight(self) -> dict[str, int]:
        # Import only on the manual updater path; the direct supervised
        # coordinator never imports the updater preflight.
        from release_account_preflight import verify_manual_update_preflight
        return verify_manual_update_preflight(self.db)

    def change(self, paths: dict | None, *, rollback: bool, resume: bool = False,
               local_hotfix: bool = False) -> dict | None:
        if local_hotfix and (rollback or resume):
            raise RuntimeError("LOCAL_HOTFIX_ACTIVATE_ONLY")
        self.state.mkdir(parents=True, exist_ok=True, mode=0o700)
        # Cross-OS exclusive lock: fcntl on POSIX, msvcrt on Windows.
        # Contention raises LockTimeoutError instead of silently running
        # two cutovers (PLAT-H04: the old code locked only when fcntl
        # existed, i.e. never on Windows).
        with file_lock(self.state / "release.lock", exclusive=True, blocking=False):
            rollback_receipt = None
            record: dict[str, Any] = {}
            if self.marker.exists():
                record = json.loads(self.marker.read_text())
                if rollback:
                    self.recover(record)
                    return None
                if not resume:
                    raise RuntimeError("RELEASE_RECOVERY_REQUIRED")
                paths, old = record["new"], record["old"]
                if record.get("package_rollback") is not None or record.get("package_upgrade_backup") is not None:
                    raise RuntimeError("RELEASE_PACKAGE_ROLLBACK_RECOVERY_REQUIRED")
            else:
                if resume:
                    raise RuntimeError("RELEASE_NO_PENDING_CUTOVER")
                old = self.paths()
                if rollback:
                    try:
                        previous = json.loads(self.previous.read_text())
                    except (OSError, ValueError) as exc:
                        raise RuntimeError("RELEASE_PREVIOUS_UNAVAILABLE") from exc
                    rollback_receipt = previous.pop("package_rollback", None)
                    paths = previous
            assert paths is not None
            bundle = verify_artifacts(Path(paths["core"]), Path(paths["venv"]))
            lane = update_lane(rollback=rollback, resume=resume)
            if lane == "scheduled":
                predecessor = verify_artifacts(Path(old["core"]), Path(old["venv"]))
                if local_hotfix or predecessor.get("local_hotfix") is not None:
                    raise RuntimeError("SCHEDULED_ACTIVE_LOCAL_HOTFIX_REVIEW_REQUIRED")
                self.verify_scheduled_preflight()
            elif lane == "manual":
                self.verify_manual_preflight()
            package_upgrade = self.check_package_configs(paths, old, rollback_receipt=rollback_receipt)
            persist_reverse = bool(package_upgrade and package_upgrade.get("upgraded"))
            old_bundle = (verify_artifacts(Path(old["core"]), Path(old["venv"]))["bundle_fingerprint"]
                          if persist_reverse or record.get("package_upgrade_backup") else None)
            if not rollback and not resume:
                try:
                    prior = json.loads((Path(old["core"]) / "release_manifest.json").read_text())
                except (OSError, ValueError) as exc:
                    raise RuntimeError("RELEASE_PRIOR_MANIFEST_UNAVAILABLE") from exc
                def version(tag: str) -> tuple[int, ...]:
                    return tuple(map(int, tag.removeprefix("v").split(".")))
                if local_hotfix:
                    parent = verify_artifacts(Path(old["core"]), Path(old["venv"]))
                    info = bundle.get("local_hotfix")
                    root = Path(paths["core"])
                    if (not isinstance(info, dict)
                            or set(info) != {"parent_release_id", "source_sha256"}
                            or info["parent_release_id"] != parent["release_id"]
                            or bundle["release_tag"] != parent["release_tag"]
                            or bundle["git_sha"] != parent["git_sha"]
                            or bundle["release_id"] == parent["release_id"]
                            or not bundle["release_id"].startswith(
                                f'{parent["release_tag"]}:local-hotfix-')
                            or info["source_sha256"] != artifact_hash(root / "src")):
                        raise RuntimeError("LOCAL_HOTFIX_LINEAGE_INVALID")
                elif version(bundle["release_tag"]) <= version(prior["release_tag"]):
                    raise RuntimeError("RELEASE_TAG_MUST_ADVANCE")
            if resume:
                timers, services = self._target_units(record)
            else:
                timers = self.active("timer")
                if self._os_name == 'nt':
                    services = self.active("service")
                else:
                    services = [name for name in self.active("service")
                                if not self._is_oneshot(name, self.ctl)]
            if not {DASHBOARD, OWNER} <= set(services):
                raise RuntimeError("RELEASE_DASHBOARD_AND_OWNER_REQUIRED")
            self.assert_unit_paths(services, timers)
            before = self.start_times(services)
            if not resume:
                try:
                    prior_previous = json.loads(self.previous.read_text())
                    if not isinstance(prior_previous, dict):
                        raise ValueError("invalid previous release record")
                except FileNotFoundError:
                    prior_previous = None
                except (OSError, ValueError) as exc:
                    raise RuntimeError("RELEASE_PREVIOUS_UNREADABLE") from exc
                record.update(old=old, new=paths, timers=timers, services=services,
                              prior_previous=prior_previous)
            if rollback_receipt is not None:
                record["package_rollback"] = rollback_receipt
            self.install_entry_fence()
            atomic_json(self.marker, record)
            switched = resume
            try:
                self.drain(timers)
                # Report the inventory observed after the fence, before any alias moves.
                inventory = None
                if lane == "scheduled":
                    inventory = self.verify_scheduled_preflight()
                elif lane == "manual":
                    inventory = self.verify_manual_preflight()
                # Owner writes are fenced by the durable cutover marker; wait
                # for any previously in-flight CAS and recheck actual refs.
                # Both directions snapshot only under the locked config CAS.
                applied = self.check_package_configs(
                    paths, old, apply=not rollback or rollback_receipt is not None,
                    rollback_receipt=rollback_receipt, rollback_record=record,
                )
                previous: dict[str, Any] = dict(old)
                if applied and (applied.get("upgraded") or record.get("package_upgrade_backup")):
                    active = self.home / ".config" / "forex-ai" / "strategy.yaml"
                    previous["package_rollback"] = {
                        "source_bundle": bundle["bundle_fingerprint"], "target_bundle": old_bundle,
                        "config_hashes": self._strategy_config_hashes(active),
                    }
                self.check_journal(paths, old)
                self.preserve_ui_config(Path(old["core"]), Path(paths["core"]))
                if lane == 'manual' and os.environ.get('FOREX_AI_REQUIRE_FLAT_UPDATE') == '1':
                    inventory = self.verify_manual_preflight()
                switched = True
                self.stop_services(services)
                self.verify_oneshots_quiet()
                self.switch(paths)
                self.sync_systemd_units(Path(old["core"]), Path(paths["core"]), record)
                timers, services = self._target_units(record)
                self.restart(services)
                self.verify(paths, services, timers, before)
                self.resume(timers)
                receipt = {**bundle, **(inventory or {})}
                self.record("RELEASE_ROLLBACK" if rollback else "RELEASE_START", receipt)
                atomic_json(self.previous, previous)
                self.finish_fenced_entry(record, paths)
                return receipt
            except ReleaseFenceConflict:
                # The durable record is missing, malformed or owned by another
                # attempt. Do not move aliases or overwrite it using stale state.
                raise
            except Exception as error:
                if not switched:
                    # Config can have changed even when no aliases switched. For a
                    # failed CAS/drain the original bytes are already still in place.
                    try:
                        self._restore_strategy_config(record)
                        if self._os_name != 'nt' and self._drained_persistent_services:
                            self.ctl("start", *self._drained_persistent_services)
                        self.resume(timers)
                        self.finish_fenced_entry(record, old)
                    except Exception as restoration_error:
                        raise RuntimeError(
                            "RELEASE_FENCED_PRE_SWITCH_RECOVERY_FAILED"
                        ) from restoration_error
                    raise
                try:
                    self.recover(record)
                except Exception as rollback_error:
                    detail = str(rollback_error) if isinstance(rollback_error, RuntimeError) else type(rollback_error).__name__
                    raise RuntimeError(f"RELEASE_FENCED_ROLLBACK_FAILED:{detail}") from error
                raise RuntimeError(f"RELEASE_ROLLED_BACK:{error}") from error


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=("activate", "rollback", "resume", "status"))
    parser.add_argument("--home", type=Path, required=True)
    parser.add_argument("--runtime-root", type=Path, required=True)
    parser.add_argument("--runtime-venv", type=Path, required=True)
    parser.add_argument("--db", type=Path, required=True)
    parser.add_argument("--release", type=Path)
    parser.add_argument("--venv", type=Path)
    parser.add_argument("--local-hotfix", action="store_true",
                        help="Allow only an explicitly sealed, parent-bound local cutover")
    args = parser.parse_args()
    if args.home.resolve() != Path.home().resolve() and args.action != "status":
        parser.error("cutover must run as the Forex-AI service user")
    if args.local_hotfix and args.action != "activate":
        parser.error("--local-hotfix is only valid with activate")
    runtime = Runtime(args.home, args.runtime_root, args.runtime_venv, args.db)
    if args.action == "status":
        print(json.dumps({"paths": runtime.paths(), "fenced": runtime.marker.exists()}))
        return
    paths = None
    if args.action == "activate":
        if args.release is None or args.venv is None:
            parser.error("activate requires --release and --venv")
        root, venv = args.release.resolve(strict=True), args.venv.resolve(strict=True)
        seal(root, venv)
        paths = {"core": str(root), "owner": str(root), "monitor": str(root), "venv": str(venv)}
    try:
        bundle = runtime.change(paths, rollback=args.action == "rollback",
                                resume=args.action == "resume", local_hotfix=args.local_hotfix)
    except subprocess.CalledProcessError as exc:
        raise SystemExit(f"RELEASE_SYSTEMD_COMMAND_FAILED:{exc.returncode}") from None
    except (OSError, RuntimeError, ValueError, KeyError) as exc:
        raise SystemExit(str(exc)) from None
    print(json.dumps({"action": args.action, "paths": runtime.paths(),
                      "release_id": bundle["release_id"] if bundle else None,
                      **{k: bundle[k] for k in ("observed_positions", "observed_pending") if bundle and k in bundle}}))


if __name__ == "__main__":
    main()
