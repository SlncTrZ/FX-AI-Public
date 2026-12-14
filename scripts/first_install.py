#!/usr/bin/env python3
"""Forex-AI product installer, inert P1C stager, and all-in-one bootstrapper.
Wing: ops | Topic: installer | Updated: 2026-12-12 15:30

Stdlib-only at the entrypoint so it runs on bare hosts before any venv exists.
Supports:
- stage: inert artifact staging into a disposable directory (no pip, DB, or systemd).
- install: idempotent layout, seed configs (never overwriting operator files), UI dist,
  symlink current aliases, OFFICIAL_V17 DB initialization, and safe DISARM/KILL/OBSERVE controls.
- bootstrap: full fresh install provisioning isolated venv + hash-locked dependencies
  (telethon, mt5linux, cryptography), fx-ai wheel, UI dist, MT5 container (forex-mt5),
  Telethon session check, and all safe systemd user workers/timers (keeping execution disabled).
- quick-install: verify a published archive and bootstrap the standard Linux layout.
- verify: post-install health, MT5 port, Telethon status, systemd units, and UI-API Unix socket probe.
- status / recover: audit and non-destructive asset recovery.
"""
from __future__ import annotations

import argparse
from contextlib import contextmanager
import hashlib
import http.client
import json
import os
from pathlib import Path
import platform
import re
import secrets
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time

SEED_CONFIG_FILES = (
    'app.yaml', 'llm.yaml', 'market-context.yaml', 'mt5_image.txt',
    'observation-worker.json', 'risk.yaml', 'runtime.env.template',
    'scalping-strategies.yaml', 'scan-archive.json', 'sizing-policy.json',
    'strategy-ranking.json', 'strategy.yaml', 'symbols.yaml',
    'market-closures.yaml',
)

# Artifact-copy permission only for inert P1C staging.
STAGED_UNIT_ALLOWLIST = ('forex-ai-lan-gateway.service', 'forex-ai-owner-gateway.service')

# Safe read-only / telemetry / observation / research / news / UI / backup units.
SAFE_ENABLE_SERVICES = (
    'forex-ai-observe.service',
    'forex-ai-d3-observation.service',
    'forex-ai-missed-quotes.service',
    'forex-ai-research-watch.service',
    'forex-ai-macro-pass1.service',
    'forex-ai-dashboard.service',
    'forex-ai-owner-gateway.service',
)

SAFE_ENABLE_TIMERS = (
    'forex-ai-candle-export.timer',
    'forex-ai-candidate-scan.timer',
    'forex-ai-economic-calendar.timer',
    'forex-ai-steward-agent.timer',
    'forex-ai-market-intelligence.timer',
    'forex-ai-h1-vision-5min.timer',
    'forex-ai-signal-wall.timer',
    'forex-ai-signal-wall-research.timer',
    'forex-ai-experience-research.timer',
    'forex-ai-scan-archive.timer',
    'forex-ai-ops-health.timer',
    'forex-ai-daily-audit.timer',
    'forex-ai-db-backup.timer',
    'forex-ai-execution-reconcile.timer',
)

# Broker-mutating / auto-arming units MUST remain disabled & stopped on fresh install.
DISABLED_EXECUTION_UNITS = (
    'forex-ai-execute-pending.timer',
    'forex-ai-execute-pending.service',
    'forex-ai-manual-watchdog.service',
    'forex-ai-weekend-close.timer',
    'forex-ai-weekend-close.service',
    'forex-ai-auto-live-week.timer',
    'forex-ai-auto-live-week.service',
)

# Services that can run as continuous socket-listening daemons via reviewed drop-ins
DAEMON_DROPIN_SERVICES = (
    'forex-ai-candidate-scan.service',
    'forex-ai-execute-pending.service',
)

REQUIRED_RUNTIME_IMPORTS = ('forex_ai', 'telethon', 'mt5linux') + (('cryptography',) if os.name != 'nt' else ())


# Bootstrap provisioning receipt taxonomy (PLAT-M06).
# INSTALLED: required venv + layout succeeded; at least one optional
#   component was skipped or is unavailable on this platform.
# PARTIAL: required venv + layout succeeded; at least one requested
#   component was attempted and failed (MT5 start/boot failure,
#   systemd partial, Telethon probe failure).
# OPERATIONAL: every requested component provisioned successfully.
# READY_FOR_TRADING is never returned by bootstrap(): trading readiness
#   needs verify() plus explicit ARM; bootstrap only provisions.
BOOTSTRAP_STATUS_OPERATIONAL = 'OPERATIONAL'
BOOTSTRAP_STATUS_INSTALLED = 'INSTALLED'
BOOTSTRAP_STATUS_PARTIAL = 'PARTIAL'

# Per-component failure vs unavailable classification. Unknown statuses
# are 'failed': an unrecognized component state is never treated as ready.
_MT5_FAILED_STATUSES = frozenset({'MT5_START_FAILED', 'MT5_BOOTING', 'MT5_IPC_UNAVAILABLE'})
# Windows native provisioning reports the missing dependency as
# unavailable (same as DOCKER_UNAVAILABLE on Linux): the terminal, the
# credentials or the MetaTrader5 package is not installed/configured yet.
_MT5_UNAVAILABLE_STATUSES = frozenset({
    'DOCKER_UNAVAILABLE',
    'MT5_ACCOUNT_LOGIN_PENDING',
    'MT5_NATIVE_TERMINAL_MISSING', 'MT5_NATIVE_CREDENTIALS_MISSING',
    'MT5_NATIVE_PACKAGE_UNAVAILABLE',
})
_SYSTEMD_FAILED_STATUSES = frozenset({'SYSTEMD_PARTIAL'})
_SYSTEMD_UNAVAILABLE_STATUSES = frozenset({'SYSTEMD_UNAVAILABLE'})
_SERVICE_FAILED_STATUSES = frozenset({'SERVICE_PARTIAL'})
_SERVICE_UNAVAILABLE_STATUSES = frozenset({'SERVICE_UNAVAILABLE'})
_TELETHON_FAILED_STATUSES = frozenset({
    'TELETHON_CHECK_FAILED', 'TELETHON_RUNTIME_NOT_EXECUTABLE',
    'TELETHON_INVALID_API_ID', 'TELETHON_SESSION_MISSING',
    'TELETHON_SESSION_UNAUTHORIZED',
})
_TELETHON_UNAVAILABLE_STATUSES = frozenset({'TELETHON_CREDENTIALS_MISSING'})


def _bootstrap_component_state(name: str, result: dict | None) -> str:
    """Classify one provisioned component as ok, failed, unavailable or skipped."""
    status = str((result or {}).get('status') or '')
    if status == 'SKIPPED':
        return 'skipped'
    if name == 'mt5':
        if status in {'MT5_READY', 'MT5_NATIVE_READY'}:
            return 'ok'
        if status in _MT5_FAILED_STATUSES:
            return 'failed'
        if status in _MT5_UNAVAILABLE_STATUSES:
            return 'unavailable'
        return 'failed'
    if name == 'systemd':
        # The component is the service supervisor: systemd on Linux, the
        # Windows Task Scheduler adapter on Windows (manager field in the
        # result tells which one ran). Both status families classify here.
        if status in {'SYSTEMD_PROVISIONED', 'SERVICE_PROVISIONED'}:
            return 'ok'
        if status in _SYSTEMD_FAILED_STATUSES | _SERVICE_FAILED_STATUSES:
            return 'failed'
        if status in _SYSTEMD_UNAVAILABLE_STATUSES | _SERVICE_UNAVAILABLE_STATUSES:
            return 'unavailable'
        return 'failed'
    if name == 'telethon':
        if status == 'TELETHON_AUTHORIZED':
            return 'ok'
        if status in _TELETHON_FAILED_STATUSES:
            return 'failed'
        if status in _TELETHON_UNAVAILABLE_STATUSES:
            return 'unavailable'
        return 'failed'
    return 'failed'


def _bootstrap_status(states: dict[str, str]) -> str:
    """Resolve the top-level bootstrap receipt from per-component states.

    A failed component dominates: PARTIAL. Otherwise any skipped or
    unavailable component means INSTALLED. All ok means OPERATIONAL.
    """
    values = list(states.values())
    if 'failed' in values:
        return BOOTSTRAP_STATUS_PARTIAL
    if 'unavailable' in values or 'skipped' in values:
        return BOOTSTRAP_STATUS_INSTALLED
    return BOOTSTRAP_STATUS_OPERATIONAL


def _venv_python_path(runtime_venv: Path) -> Path:
    runtime_venv = Path(os.path.abspath(os.path.expanduser(str(runtime_venv))))
    return runtime_venv / ('Scripts/python.exe' if os.name == 'nt' else 'bin/python')


def _validate_managed_venv(runtime_venv: Path) -> Path:
    runtime_venv = Path(os.path.abspath(os.path.expanduser(str(runtime_venv))))
    python = _venv_python_path(runtime_venv)
    if not (runtime_venv / 'pyvenv.cfg').is_file() or not python.is_file():
        raise ValueError('MANAGED_VENV_REQUIRED')
    return python


def _isolated_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    env = dict(os.environ)
    env.pop('PYTHONPATH', None)
    env.pop('PYTHONHOME', None)
    env['PYTHONDONTWRITEBYTECODE'] = '1'
    if extra:
        env.update(extra)
    return env


def _systemd_user_env(*, os_name: str | None = None) -> dict[str, str]:
    """Ensure systemd --user bus env vars are populated on Ubuntu/Linux SSH/su sessions."""
    env = dict(os.environ)
    if (os_name or os.name) != 'nt':
        getuid = getattr(os, 'getuid', None)
        uid_dir = env.get('XDG_RUNTIME_DIR') or (f'/run/user/{getuid()}' if callable(getuid) else '/tmp')
        env['XDG_RUNTIME_DIR'] = uid_dir
        if (Path(uid_dir) / 'bus').exists():
            env.setdefault('DBUS_SESSION_BUS_ADDRESS', f'unix:path={uid_dir}/bus')
    return env


def _configured_mt5_port() -> int:
    raw = os.environ.get('FOREX_AI_MT5_PORT') or os.environ.get('MT5_PORT') or '18812'
    try:
        port = int(raw)
        if 1 <= port <= 65535:
            return port
    except (TypeError, ValueError):
        pass
    return 18812


def _is_alias_link(path: Path) -> bool:
    """True when path is a symlink or a Windows directory junction."""
    return path.is_symlink() or (hasattr(path, 'is_junction') and path.is_junction())


def _replace_alias_windows(tmp_link: Path, link_abs: Path) -> None:
    """Windows-safe alias swap: move the old link aside, rename tmp in, remove aside.

    os.replace() cannot replace an existing directory junction/symlink on
    Windows (MoveFileEx REPLACE_EXISTING returns WinError 5 for a directory
    destination), so a single atomic replace is impossible there. The old
    link is moved aside (never deleted: unlinking a junction/symlink never
    touches its target) and restored if the final rename fails; the alias
    is briefly absent between the two renames. A first install (no old
    link) is still a single os.replace().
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


class PlatformAliasStore:
    """Prepare/validate/commit/rollback for one release alias pointer (PLAT-H05).

    POSIX commit is a single os.replace() of a prepared symlink, which is
    atomic. On Windows the prepared pointer is a directory junction and
    os.replace() cannot replace an existing junction/symlink (MoveFileEx
    REPLACE_EXISTING returns WinError 5 for a directory destination, proven
    by CI run 43353252943 on a real Windows host), so commit moves the old
    link aside, renames the prepared pointer in, and removes the aside link
    (see _replace_alias_windows). The old link is never deleted and is
    restored if the final rename fails, but the swap is not atomic: the
    alias is briefly absent between the two renames. A consistency marker
    records the intended state so an interrupted commit is detectable:
    'prepared' means the commit did not finish, 'aborted' means rollback
    kept the old alias.
    """

    def __init__(self, *, os_name: str | None = None):
        # os_name exists only so tests can exercise the Windows branch on
        # Linux; production callers leave it unset.
        self._os_name = os_name if os_name is not None else os.name

    def _marker_path(self, link_abs: Path) -> Path:
        return link_abs.parent / f'.{link_abs.name}.alias-commit.json'

    def _write_marker(self, link_abs: Path, record: dict) -> None:
        marker = self._marker_path(link_abs)
        marker.write_text(json.dumps(record, indent=2) + '\n', encoding='utf-8')
        if self._os_name != 'nt':
            fd = os.open(marker, os.O_RDONLY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)

    def _remove_marker(self, link_abs: Path) -> None:
        try:
            self._marker_path(link_abs).unlink(missing_ok=True)
        except OSError:
            pass

    def _make_temp_link(self, target_abs: Path, tmp_link: Path) -> None:
        if self._os_name == 'nt':
            subprocess.run(
                ['cmd', '/c', 'mklink', '/J', str(tmp_link), str(target_abs)],
                check=True,
                capture_output=True,
                text=True,
            )
        else:
            os.symlink(str(target_abs), str(tmp_link), target_is_directory=target_abs.is_dir())

    def prepare(self, target: Path, link_path: Path) -> dict:
        """Create the new pointer at a temp path and record the intent."""
        link_abs = Path(os.path.abspath(os.path.expanduser(str(link_path))))
        target_abs = Path(os.path.abspath(os.path.expanduser(str(target))))
        if link_abs.exists() and not _is_alias_link(link_abs) and link_abs.is_dir():
            raise ValueError(f'SYMLINK_ALIAS_IS_DIRECTORY: {link_abs}')
        if not target_abs.is_dir():
            raise ValueError(f'ALIAS_TARGET_NOT_A_DIRECTORY: {target_abs}')
        link_abs.parent.mkdir(parents=True, exist_ok=True)
        tmp_link = link_abs.parent / f'.{link_abs.name}.tmp.{os.getpid()}.{secrets.token_hex(4)}'
        old_target = str(link_abs.resolve()) if _is_alias_link(link_abs) else None
        self._make_temp_link(target_abs, tmp_link)
        self._write_marker(link_abs, {
            'alias': str(link_abs), 'old_target': old_target,
            'new_target': str(target_abs), 'tmp': str(tmp_link), 'state': 'prepared',
        })
        return {'target': target_abs, 'link': link_abs, 'tmp': tmp_link}

    def validate(self, prepared: dict) -> None:
        """Check the prepared pointer before commit; raise on any mismatch."""
        tmp_link = prepared['tmp']
        target_abs = prepared['target']
        if not _is_alias_link(tmp_link):
            raise ValueError(f'ALIAS_VALIDATION_FAILED: temp pointer is not a link: {tmp_link}')
        # Resolve both sides: on Windows the temp path may use an 8.3 short
        # name (RUNNER~1) while resolve() returns the long form, so comparing
        # a resolved tmp link against an unresolved target always mismatches.
        if tmp_link.resolve() != target_abs.resolve():
            raise ValueError(f'ALIAS_VALIDATION_FAILED: temp pointer does not resolve to {target_abs}')
        if not target_abs.is_dir():
            raise ValueError(f'ALIAS_TARGET_NOT_A_DIRECTORY: {target_abs}')

    def commit(self, prepared: dict) -> Path:
        """Replace the alias with the prepared pointer in a single rename."""
        link_abs = prepared['link']
        tmp_link = prepared['tmp']
        try:
            self.validate(prepared)
            if self._os_name == 'nt':
                _replace_alias_windows(tmp_link, link_abs)
            else:
                os.replace(str(tmp_link), str(link_abs))
            if self._os_name != 'nt':
                directory = os.open(link_abs.parent, os.O_RDONLY | getattr(os, 'O_DIRECTORY', 0))
                try:
                    os.fsync(directory)
                finally:
                    os.close(directory)
        except Exception:
            self.rollback(prepared)
            raise
        self._remove_marker(link_abs)
        return prepared['target']

    def rollback(self, prepared: dict) -> None:
        """Remove the temp pointer and mark the commit aborted. The old alias is never touched."""
        tmp_link = prepared['tmp']
        link_abs = prepared['link']
        try:
            if tmp_link.is_symlink() or tmp_link.exists():
                try:
                    tmp_link.unlink()
                except OSError:
                    os.rmdir(tmp_link)
        except OSError:
            pass
        try:
            self._write_marker(link_abs, {
                'alias': str(link_abs), 'old_target': None,
                'new_target': str(prepared['target']), 'tmp': str(tmp_link), 'state': 'aborted',
            })
        except OSError:
            pass


def _atomic_symlink(target: Path, link_path: Path) -> None:
    """Atomically point link_path -> target without resolving link_path first.

    Thin wrapper over PlatformAliasStore for existing callers.
    """
    store = PlatformAliasStore()
    store.commit(store.prepare(target, link_path))


# Fresh-install layout contract (AI-OPS-03). The updater, update policy and
# release cutover operate on the release layout: one versioned tree under
# <runtime_root>/releases, a managed venv under <runtime_root>/venvs exposed
# through a stable venv alias, and Core/Owner/Monitor `current` aliases.
# `install` keeps the direct/flat layout working unchanged (single app tree,
# venv supplied by the caller) for sandbox/development hosts.
_UPDATE_CHANNEL_FILE = 'update-channel.json'
_RELEASE_REPO_SLUG = re.compile(r'^[A-Za-z0-9_.-]{1,64}/[A-Za-z0-9_.-]{1,100}$')
_SHA40 = re.compile(r'^[0-9a-f]{40}$')
# Twin of forex_ai.versioning._TAG; this entrypoint must stay stdlib-only on a
# bare host, so the pattern is mirrored here and a test pins both together.
_RELEASE_TAG = re.compile(r'^v0\.(?:0\.[1-9][0-9]*|[1-9][0-9]*\.(?:0|[1-9][0-9]*))$')


def _install_layout(app_root: Path) -> str:
    """Layout name derived from the app root: 'release' or 'flat'."""
    return 'release' if Path(app_root).parent.name == 'releases' else 'flat'


def _read_update_channel(source_root: Path, *, required: bool = False,
                         config_dir: Path | None = None) -> dict | None:
    """Read and normalize the edition channel shipped in config/update-channel.json.

    The channel must be a validated object with an edition, an owner/repo
    slug and a boolean token requirement. A release-layout install requires
    it (the updater reads the edition from this file); the flat layout stays
    tolerant so legacy/direct trees without the file keep installing.
    """
    path = (config_dir if config_dir is not None else Path(source_root) / 'config') / _UPDATE_CHANNEL_FILE
    if not path.is_file():
        if required:
            raise ValueError('UPDATE_CHANNEL_MISSING')
        return None
    try:
        raw = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError) as exc:
        if required:
            raise ValueError('UPDATE_CHANNEL_INVALID') from exc
        return None
    if not isinstance(raw, dict):
        raw = {}
    repository = str(raw.get('repository') or '')
    if (not _RELEASE_REPO_SLUG.fullmatch(repository)
            or type(raw.get('requires_token')) is not bool):
        if required:
            raise ValueError('UPDATE_CHANNEL_INVALID')
        return None
    edition = str(raw.get('edition') or '').strip()
    if not edition:
        if required:
            raise ValueError('UPDATE_CHANNEL_INVALID')
        return None
    return {
        'schema_version': 1,
        'edition': edition,
        'repository': repository,
        'requires_token': raw['requires_token'],
    }


def _release_layout_id(source_root: Path) -> str:
    """Deterministic release/venv folder name for a fresh install.

    Published manifests carry release_tag + git_sha; the folder is then
    `<tag>-<sha12>` (the updater's own staging adds a timestamp for later
    releases). A manifest without a commit SHA falls back to a sanitized
    release id or tag, so re-running bootstrap stays idempotent.
    """
    manifest_path = Path(source_root) / 'release_manifest.json'
    if not manifest_path.is_file():
        raise ValueError('RELEASE_LAYOUT_MANIFEST_MISSING')
    try:
        manifest = json.loads(manifest_path.read_text(encoding='utf-8'))
    except (OSError, ValueError) as exc:
        raise ValueError('RELEASE_LAYOUT_MANIFEST_INVALID') from exc
    if not isinstance(manifest, dict):
        manifest = {}
    tag = str(manifest.get('release_tag') or manifest.get('version') or '').strip()
    sha = str(manifest.get('git_sha') or '').strip()
    if tag and _SHA40.fullmatch(sha):
        # Never join an unvalidated tag into a path: accept only the shared
        # release-version grammar (no separators, no traversal).
        if not _RELEASE_TAG.fullmatch(tag):
            raise ValueError('RELEASE_LAYOUT_MANIFEST_INVALID')
        return f'{tag}-{sha[:12]}'
    candidate = str(manifest.get('release_id') or '') or tag
    candidate = re.sub(r'[^A-Za-z0-9._-]+', '-', candidate).strip('-')
    if (not candidate or candidate in {'.', '..'} or '..' in candidate
            or candidate.startswith('.') or Path(candidate).name != candidate):
        raise ValueError('RELEASE_LAYOUT_MANIFEST_INVALID')
    return candidate


def resolve_release_layout(*, runtime_root: Path, source_root: Path,
                           venv_alias: Path) -> dict:
    """Resolve the updater-compatible release layout for a fresh install.

    runtime_root is the product root ($HOME/apps/forex-ai): releases and
    venvs live under it, and the Core/Owner/Monitor current aliases are
    created by `install(link_current=True)` beside it. venv_alias is the
    stable managed-venv pointer ($HOME/.venvs/forex-ai-runtime) the updater
    switches in place. Fails closed on overlapping roots or a runtime root
    that is itself already under releases/.
    """
    runtime_root = Path(os.path.abspath(os.path.expanduser(str(runtime_root))))
    source_root = Path(os.path.abspath(os.path.expanduser(str(source_root))))
    venv_alias = Path(os.path.abspath(os.path.expanduser(str(venv_alias))))
    if runtime_root.name == 'releases' or runtime_root.parent.name == 'releases':
        raise ValueError('RELEASE_LAYOUT_RUNTIME_ROOT_INVALID')
    if (runtime_root.resolve().is_relative_to(source_root.resolve())
            or source_root.resolve().is_relative_to(runtime_root.resolve())):
        raise ValueError('RELEASE_LAYOUT_OVERLAPS_SOURCE')
    release_id = _release_layout_id(source_root)
    release_dir = runtime_root / 'releases' / release_id
    venv_dir = runtime_root / 'venvs' / release_id
    if venv_dir.name != release_id or release_dir.name != release_id:
        raise ValueError('RELEASE_LAYOUT_PATHS_INVALID')
    if not venv_alias.is_absolute():
        raise ValueError('RELEASE_LAYOUT_VENV_ALIAS_INVALID')
    # Refuse any self-link: the stable venv alias must live outside the
    # product root, source tree and the Core/Owner/Monitor alias paths.
    # Neither direction is allowed — an alias inside a managed tree, or a
    # managed tree/alias inside the alias, would let a later switch resolve
    # onto itself or replace a real directory.
    product_aliases = (
        runtime_root / 'current',
        runtime_root.with_name(runtime_root.name + '-owner') / 'current',
        runtime_root.with_name(runtime_root.name + '-monitor') / 'current',
    )
    for managed in (runtime_root, source_root, *product_aliases):
        if (venv_alias == managed or venv_alias.is_relative_to(managed)
                or managed.is_relative_to(venv_alias)):
            raise ValueError('RELEASE_LAYOUT_VENV_ALIAS_INVALID')
    return {
        'runtime_root': runtime_root,
        'release_id': release_id,
        'release_dir': release_dir,
        'venv_dir': venv_dir,
        'venv_alias': venv_alias,
    }


def _restore_venv_alias(venv_alias: Path, previous_target: Path | None) -> None:
    """Best-effort restore of the stable venv alias after a failed fresh install."""
    venv_alias = Path(os.path.abspath(os.path.expanduser(str(venv_alias))))
    if previous_target is not None:
        _atomic_symlink(previous_target, venv_alias)
    elif _is_alias_link(venv_alias):
        venv_alias.unlink()


def _link_release_venv(venv_dir: Path, venv_alias: Path) -> None:
    """Point the stable managed-venv alias at the versioned venv directory."""
    venv_dir = Path(os.path.abspath(os.path.expanduser(str(venv_dir))))
    venv_alias = Path(os.path.abspath(os.path.expanduser(str(venv_alias))))
    if not (venv_dir / 'pyvenv.cfg').is_file():
        raise ValueError(f'MANAGED_VENV_REQUIRED: {venv_dir}')
    if venv_alias == venv_dir or venv_alias.is_relative_to(venv_dir) or venv_dir.is_relative_to(venv_alias):
        raise ValueError(f'RELEASE_LAYOUT_VENV_ALIAS_INVALID: {venv_alias}')
    if venv_alias.exists() and not _is_alias_link(venv_alias):
        raise ValueError(f'RELEASE_LAYOUT_VENV_ALIAS_CONFLICT: {venv_alias}')
    venv_alias.parent.mkdir(parents=True, exist_ok=True)
    _atomic_symlink(venv_dir, venv_alias)


# Platform dependency-lock selection (PLAT-H01). Each lock file declares
# its platform in the header comment; the resolver requires the marker to
# match the running platform, so a bad-platform lock is rejected instead
# of installed. Windows production has no approved lock: the Windows
# sandbox lock is validation-only, never broker production support.
_PLATFORM_LOCKS = (
    # (os.name, sys.platform prefix, machines, lock file, header marker)
    ('posix', 'linux', ('x86_64', 'AMD64'), 'requirements.lock', 'Linux x86_64'),
    ('nt', 'win32', ('AMD64', 'x86_64'), 'requirements-windows-sandbox.lock', 'Windows AMD64'),
)


def _platform_lock_file(source_root: Path, *, _os_name: str | None = None,
                        _sys_platform: str | None = None,
                        _machine: str | None = None) -> tuple[Path, str]:
    """Resolve the hash-locked dependency file for this platform, fail-closed.

    Returns (lock_file, platform_label). Raises FileNotFoundError when the
    platform lock is absent and ValueError when the lock header does not
    declare this platform or no approved lock exists for this platform.
    No fallback to another lock or to --no-deps is ever taken here.
    The underscore parameters exist only so tests can exercise the
    Windows branch on Linux; production callers leave them unset.
    """
    os_name = _os_name if _os_name is not None else os.name
    sys_platform = _sys_platform if _sys_platform is not None else sys.platform
    machine = _machine if _machine is not None else platform.machine()
    for want_os, platform_prefix, machines, lock_name, marker in _PLATFORM_LOCKS:
        if os_name != want_os or not sys_platform.startswith(platform_prefix):
            continue
        if machine not in machines:
            raise ValueError(
                f'NO_APPROVED_LOCK_FOR_PLATFORM: {sys_platform}/{machine}')
        lock_file = Path(source_root) / lock_name
        if not lock_file.is_file():
            raise FileNotFoundError(f'MISSING_REQUIREMENTS_LOCK: {lock_file}')
        header = lock_file.read_text(encoding='utf-8', errors='replace').splitlines()[:3]
        if not any(marker in line for line in header):
            raise ValueError(
                f'LOCK_PLATFORM_MISMATCH: {lock_file} does not declare {marker}')
        return lock_file, f'{sys_platform}/{machine} ({marker})'
    raise ValueError(f'NO_APPROVED_LOCK_FOR_PLATFORM: {sys_platform}/{machine}')


def provision_venv(
    *,
    source_root: Path,
    runtime_venv: Path,
    wheel_path: Path | None = None,
    base_python: str | None = None,
) -> dict:
    """Create isolated Python venv and install hash-locked runtime dependencies + fx-ai."""
    source_root = Path(os.path.abspath(os.path.expanduser(str(source_root))))
    runtime_venv = Path(os.path.abspath(os.path.expanduser(str(runtime_venv))))
    python = _venv_python_path(runtime_venv)

    created = False
    if not (runtime_venv / 'pyvenv.cfg').is_file() or not python.is_file():
        runtime_venv.parent.mkdir(parents=True, exist_ok=True)
        host_py = base_python or sys.executable
        try:
            subprocess.run(
                [host_py, '-m', 'venv', str(runtime_venv)],
                check=True,
                stdout=sys.stderr,
                stderr=sys.stderr,
                env=_isolated_env(),
            )
        except subprocess.CalledProcessError as exc:
            raise RuntimeError(
                f'VENV_CREATION_FAILED: {host_py} -m venv failed '
                '(on Ubuntu/Debian install python3.12-venv)'
            ) from exc
        created = True

    python = _validate_managed_venv(runtime_venv)
    lock_file, lock_platform = _platform_lock_file(source_root)

    subprocess.run(
        [str(python), '-I', '-m', 'pip', 'install', '--disable-pip-version-check',
         '--require-hashes', '-r', str(lock_file)],
        check=True,
        stdout=sys.stderr,
        stderr=sys.stderr,
        env=_isolated_env(),
    )

    pkg_target = str(wheel_path) if wheel_path is not None else str(source_root)
    subprocess.run(
        [str(python), '-I', '-m', 'pip', 'install', '--disable-pip-version-check',
         '--no-build-isolation', '--no-deps', '--force-reinstall', pkg_target],
        check=True,
        stdout=sys.stderr,
        stderr=sys.stderr,
        env=_isolated_env(),
    )

    verify_code = (
        'import json; '
        f'mods = {REQUIRED_RUNTIME_IMPORTS!r}; '
        'loaded = {m: getattr(__import__(m), "__version__", "ok") for m in mods}; '
        'print(json.dumps(loaded))'
    )
    probe = subprocess.run(
        [str(python), '-I', '-c', verify_code],
        check=True,
        capture_output=True,
        text=True,
        env=_isolated_env(),
    )
    try:
        versions = json.loads(probe.stdout.strip())
    except (TypeError, ValueError) as exc:
        raise RuntimeError('VENV_PROBE_OUTPUT_INVALID') from exc
    return {
        'status': 'VENV_READY',
        'runtime_venv': str(runtime_venv),
        'runtime_python': str(python),
        'created': created,
        'lock_file': str(lock_file),
        'lock_platform': lock_platform,
        'verified_packages': versions,
    }


def cleanup_unpublished_stages(*, staging: Path | None, releases_root: Path,
                               staged_venv: Path | None, venvs_root: Path) -> None:
    """Remove only caller-created unpublished siblings, never active aliases.

    The caller must pass None for a path it did not create and must not invoke
    cleanup after publishing/activation begins. Symlinks and outside-root paths
    are refused, not followed.
    """
    checked=[]
    for path,parent,prefix in ((staging,releases_root,'.staging-'),(staged_venv,venvs_root,'v')):
        if path is None:
            continue
        path=Path(path);parent=Path(parent)
        if path.is_symlink() or path.parent.resolve()!=parent.resolve() or not path.name.startswith(prefix):
            raise ValueError('UNPUBLISHED_STAGE_PATH_UNSAFE')
        if path.exists() and not path.is_dir():
            raise ValueError('UNPUBLISHED_STAGE_NOT_DIRECTORY')
        checked.append(path)
    for path in checked:
        if path.exists():
            try:
                shutil.rmtree(path)
            except OSError as exc:
                raise RuntimeError(f'UNPUBLISHED_STAGE_CLEANUP_FAILED:{path}') from exc


def _product_root_for_install(app_root: Path) -> Path:
    """Location used for cross-service aliases in release and legacy layouts."""
    app_root = Path(app_root)
    return app_root.parent.parent if app_root.parent.name == "releases" else app_root.parent


def _current_alias_for_install(app_root: Path) -> Path:
    """Real alias root used by systemd, never the non-existent apps/current.

    Atomic releases: apps/forex-ai/current.
    Legacy flat install: the external sibling forex-ai/current alias, to
    avoid creating a recursive symlink inside the installed application.
    """
    app_root = Path(app_root)
    product = _product_root_for_install(app_root)
    if app_root.parent.name == "releases":
        return product / "current"
    return product.parent / "forex-ai" / "current"


def _render_unit_content(content: str, *, runtime_python: Path, app_current: Path | None = None) -> str:
    # Quote complete executable/script tokens, not just a directory prefix.
    rendered = content.replace('%h/.venvs/forex-ai-runtime/bin/python',
                               json.dumps(str(runtime_python).replace('\\', '/')))
    if app_current is not None:
        def script_path(match):
            token = match.group(0)
            base = app_current.parent.parent
            for alias in ('forex-ai', 'forex-ai-owner', 'forex-ai-monitor'):
                prefix = '%h/apps/' + alias + '/current'
                if token.startswith(prefix):
                    return json.dumps(str(base / alias / app_current.name).replace('\\', '/') + token[len(prefix):])
            return token
        rendered = re.sub(r'%h/apps/forex-ai(?:-owner|-monitor)?/current/[^\s"\']+', script_path, rendered)
    if app_current is not None:
        apps_base = app_current.parent.parent
        rendered = rendered.replace('%h/apps/forex-ai/current', str(app_current))
        rendered = rendered.replace('%h/apps/forex-ai-owner/current', str(apps_base / 'forex-ai-owner' / app_current.name))
        rendered = rendered.replace('%h/apps/forex-ai-monitor/current', str(apps_base / 'forex-ai-monitor' / app_current.name))
    return rendered


def _tree_content_fingerprint(path: Path, *, mutable_ui: bool = False) -> str:
    digest = hashlib.sha256()
    for file in sorted(path.rglob('*')):
        if file.is_symlink():
            raise ValueError('INSTALL_SOURCE_SYMLINK_UNSUPPORTED')
        if not file.is_file() or '__pycache__' in file.parts or file.suffix == '.pyc':
            continue
        relative = file.relative_to(path).as_posix()
        if mutable_ui and relative == 'assets/configUI.json':
            continue
        digest.update(relative.encode() + b'\0' + file.read_bytes() + b'\0')
    return digest.hexdigest()


def _seed_once(target: Path, content: bytes) -> bool:
    if target.is_file():
        return False
    fd, temporary = tempfile.mkstemp(prefix='.seed-', dir=target.parent)
    try:
        with os.fdopen(fd, 'wb') as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        try:
            os.link(temporary, target)
        except FileExistsError:
            if not target.is_file():
                raise
            return False
        return True
    finally:
        os.unlink(temporary)


def _seed_owner_gateway(config_dir: Path) -> None:
    target = config_dir / 'owner-gateway.env'
    if not target.exists():
        _seed_once(target, (
            '# For Cloudflare Tunnel set FOREX_AI_OWNER_ORIGIN=https://<domain>\n'
            '# and FOREX_AI_OWNER_BIND=127.0.0.1\n'
            '# Leaving FOREX_AI_OWNER_ORIGIN unset with 0.0.0.0 auto-detects LAN IP at runtime.\n'
            'FOREX_AI_OWNER_USERNAME=owner\n'
            f'FOREX_AI_OWNER_PASSWORD={secrets.token_urlsafe(18)}\n'
            'FOREX_AI_OWNER_BIND=0.0.0.0\n'
        ).encode())


def _stage_dependency_lock(source: Path, target: Path) -> None:
    """Keep the exact lock bytes available to sealed package dependency checks."""
    if source.is_symlink() or source.is_junction() or not source.is_file():
        raise ValueError("INSTALL_DEPENDENCY_LOCK_UNSAFE")
    content = source.read_bytes()
    if target.is_symlink() or target.is_junction():
        raise ValueError("INSTALL_DEPENDENCY_LOCK_UNSAFE")
    if target.exists():
        if not target.is_file() or target.read_bytes() != content:
            raise ValueError("CONTENT_CHANGE_REQUIRES_NEW_RELEASE")
        return
    with target.open("xb") as handle:
        handle.write(content)
        handle.flush()
        os.fsync(handle.fileno())


def _stage_new_tree(source: Path, target: Path, *, mutable_ui: bool = False) -> None:
    """Install once; a changed existing release must use the quiescent cutover path."""
    import tempfile
    if target.is_symlink():
        raise ValueError('INSTALL_TARGET_SYMLINK_UNSUPPORTED')
    if target.exists():
        if _tree_content_fingerprint(source, mutable_ui=mutable_ui) != _tree_content_fingerprint(target, mutable_ui=mutable_ui):
            raise ValueError('CONTENT_CHANGE_REQUIRES_NEW_RELEASE')
        return
    target.parent.mkdir(parents=True, exist_ok=True)
    stage = Path(tempfile.mkdtemp(prefix=target.name+'.staging-', dir=target.parent))
    try:
        shutil.copytree(source, stage, dirs_exist_ok=True)
        if _tree_content_fingerprint(source, mutable_ui=mutable_ui) != _tree_content_fingerprint(stage, mutable_ui=mutable_ui):
            raise ValueError('STAGED_TREE_INTEGRITY_MISMATCH')
        os.replace(stage, target)
    finally:
        if stage.exists():
            shutil.rmtree(stage)


def _write_unit_with_backup(target: Path, contents: bytes) -> str | None:
    """Preserve operator predecessor before one atomic unit replacement."""
    import tempfile
    if target.is_symlink():
        raise ValueError('SYSTEMD_UNIT_SYMLINK_UNSUPPORTED')
    previous = target.read_bytes() if target.is_file() else None
    if previous == contents:
        return None
    backup = None
    if previous is not None:
        backup = target.with_name(target.name+'.previous-'+hashlib.sha256(previous).hexdigest()[:16])
        if not backup.exists():
            fd = os.open(backup, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, 'wb') as handle:
                handle.write(previous); handle.flush(); os.fsync(handle.fileno())
    fd, name = tempfile.mkstemp(prefix=target.name+'.next-', dir=target.parent)
    try:
        with os.fdopen(fd, 'wb') as handle:
            handle.write(contents); handle.flush(); os.fsync(handle.fileno())
        os.replace(name, target)
    finally:
        Path(name).unlink(missing_ok=True)
    return str(backup) if backup is not None else None


def render_optional_dropins(*, source_root: Path, output_root: Path, runtime_python: Path,
                            app_current: Path, config_dir: Path) -> list[str]:
    """Stage reviewed drop-in artifacts only; do not install or enable them."""
    rendered_paths=[]
    specifications=[
        ('forex-ai-signal-wall-fast.override.conf','forex-ai-signal-wall.service',''),
        ('forex-ai-market-intelligence-monitor.override.conf','forex-ai-market-intelligence.service',''),
        ('forex-ai-strategy-worker.conf.in','forex-ai-candidate-scan.service','candidate_scanner'),
        ('forex-ai-strategy-worker.conf.in','forex-ai-execute-pending.service','execution_worker'),
    ]
    for template, unit, worker in specifications:
        source=source_root/'deploy'/template
        if not source.is_file():
            continue
        content=source.read_text(encoding='utf-8')
        content=content.replace('@RUNTIME_PYTHON@',str(runtime_python)).replace('@WORKER@',worker)
        content=_render_unit_content(content,runtime_python=runtime_python,app_current=app_current)
        content=content.replace('%h/.config/forex-ai',str(config_dir))
        if '@RUNTIME_PYTHON@' in content or '@WORKER@' in content:
            raise ValueError('OPTIONAL_UNIT_RENDER_INCOMPLETE')
        target=output_root/(unit+'.d')/'50-reviewed.conf'
        target.parent.mkdir(parents=True,exist_ok=True)
        _write_unit_with_backup(target,content.encode('utf-8'))
        rendered_paths.append(str(target))
    return rendered_paths


def install_daemon_dropins(
    *,
    optional_units_dir: Path,
    systemd_user_dir: Path | None = None,
) -> list[str]:
    """Install candidate-scan and execute-pending daemon drop-in overrides into systemd user dir."""
    if systemd_user_dir is None and os.environ.get('PYTEST_CURRENT_TEST'):
        raise RuntimeError('SYSTEMD_TEST_ISOLATION_REQUIRED')
    target_dir = Path(os.path.abspath(os.path.expanduser(
        str(systemd_user_dir or (Path.home() / '.config' / 'systemd' / 'user'))
    )))
    installed = []
    for unit_name in DAEMON_DROPIN_SERVICES:
        src = optional_units_dir / f"{unit_name}.d" / "50-reviewed.conf"
        if src.is_file():
            dst_dir = target_dir / f"{unit_name}.d"
            dst_dir.mkdir(parents=True, exist_ok=True)
            dst_file = dst_dir / "50-reviewed.conf"
            _write_unit_with_backup(dst_file, src.read_bytes())
            installed.append(str(dst_file))
    return installed


def _sync_ui_bundle(
    *,
    source_root: Path,
    app_root: Path,
    prebuilt_ui_dir: Path | None,
    config_dir: Path | None,
) -> dict:
    ui_src = prebuilt_ui_dir
    if ui_src is None:
        candidate = source_root / 'dashboard' / 'ui' / 'dist'
        if (candidate / 'index.html').is_file():
            ui_src = candidate

    ui_dst = app_root / 'ui' / 'dist'
    dashboard_ui_dst = app_root / 'dashboard' / 'ui' / 'dist'
    ui_copied = False
    if ui_src is not None and (Path(ui_src) / 'index.html').is_file():
        ui_src_path = Path(os.path.abspath(os.path.expanduser(str(ui_src))))
        for target_ui in (ui_dst, dashboard_ui_dst):
            _stage_new_tree(ui_src_path, target_ui, mutable_ui=True)
        (app_root / 'dashboard' / 'assets').mkdir(parents=True, exist_ok=True)
        ui_copied = True

    if config_dir is not None and ui_copied:
        gw_env = config_dir / 'lan-gateway.env'
        alias_ui = _current_alias_for_install(app_root) / 'ui' / 'dist'
        line = f'FOREX_AI_OWNER_UI_ROOT={alias_ui}\n'
        if gw_env.is_file():
            existing = gw_env.read_text(encoding='utf-8')
            if 'FOREX_AI_OWNER_UI_ROOT=' not in existing:
                sep = '' if existing.endswith('\n') or not existing else '\n'
                gw_env.write_text(existing + sep + line, encoding='utf-8')
        else:
            gw_env.write_text(line, encoding='utf-8')
            try:
                os.chmod(gw_env, 0o600)
            except OSError:
                pass

    return {
        'ui_installed': ui_copied or (ui_dst / 'index.html').is_file(),
        'ui_dist': str(ui_dst) if (ui_dst / 'index.html').is_file() else None,
    }


def _initialize_database_with_venv(
    *,
    db_path: Path,
    runtime_python: Path,
    source_root: Path,
) -> dict:
    """Initialize/migrate SQLite DB to OFFICIAL_V17 and enforce DISARM/KILL/OBSERVE defaults."""
    existed_before = db_path.is_file()
    code = (
        'import json, sqlite3, sys; from pathlib import Path; '
        'from forex_ai.journal.db import SCHEMA_VERSION, initialize; '
        'db = Path(sys.argv[1]); '
        'initialize(db); '
        'con = sqlite3.connect(db); '
        'from forex_ai.journal.migrations import assert_connection_compatible; '
        'assert_connection_compatible(con, expected_version=SCHEMA_VERSION, allow_uninitialized=False); '
        'ver = int(con.execute("SELECT value FROM schema_meta WHERE key=\'schema_version\'").fetchone()[0]); '
        'con.execute("INSERT OR IGNORE INTO trading_control_state " '
        '"(singleton,armed,kill_switch,maintenance_mode,updated_at_utc,reason) " '
        '"VALUES(1,0,1,0,strftime(\'%Y-%m-%dT%H:%M:%fZ\',\'now\'),\'INSTALLER_SAFE_DEFAULT\')"); '
        'con.commit(); con.close(); '
        'from forex_ai.runtime.candle_export import seed_candle_export; '
        'seed_candle_export(db.parent); '
        'print(json.dumps({"schema_version": ver, "expected_schema": SCHEMA_VERSION}))'
    )
    env = _isolated_env({'PYTHONPATH': str(source_root / 'src')})
    schema_version = None
    meta: dict = {}
    try:
        probe = subprocess.run(
            [str(runtime_python), '-c', code, str(db_path)],
            capture_output=True,
            text=True,
            env=env,
        )
        if probe.returncode != 0:
            raise RuntimeError('DATABASE_INITIALIZATION_FAILED:' + (probe.stderr or '')[-1000:])
        if probe.returncode == 0 and probe.stdout.strip():
            meta = json.loads(probe.stdout.strip().splitlines()[-1])
            schema_version = meta.get('schema_version')
    except (ValueError, AttributeError, TypeError) as exc:
        raise RuntimeError('DATABASE_INITIALIZATION_FAILED:invalid schema readback') from exc
    except OSError as exc:
        raise RuntimeError('DATABASE_INITIALIZATION_FAILED:runtime unavailable') from exc
    if not isinstance(schema_version, int) or schema_version != meta.get('expected_schema'):
        raise RuntimeError('DATABASE_INITIALIZATION_FAILED:invalid schema readback')

    return {
        'database_initialized': not existed_before,
        'schema_version': schema_version,
    }


def install(*, source_root: Path, app_root: Path, runtime_venv: Path,
            prebuilt_ui_dir: Path | None = None,
            config_dir: Path | None = None,
            data_dir: Path | None = None,
            link_current: bool = False, seal_in_venv: bool = False) -> dict:
    """Idempotent reusable product installer creating standard layout and safe controls."""
    source_root = Path(os.path.abspath(os.path.expanduser(str(source_root))))
    app_root = Path(os.path.abspath(os.path.expanduser(str(app_root))))
    python = _validate_managed_venv(runtime_venv)

    if app_root.resolve().is_relative_to(source_root.resolve()) or source_root.resolve().is_relative_to(app_root.resolve()):
        raise ValueError('APP_ROOT_OVERLAPS_SOURCE')

    layout = _install_layout(app_root)
    edition_channel = _read_update_channel(source_root, required=layout == 'release')

    app_config_dir = app_root / 'config'
    app_data_dir = Path(os.path.abspath(os.path.expanduser(str(data_dir)))) if data_dir else (app_root / 'data')
    logs_dir = app_root / 'logs'
    units_dir = app_root / 'units'

    for d in (app_config_dir, app_data_dir, logs_dir, units_dir):
        d.mkdir(parents=True, exist_ok=True)
    for secret_dir in (app_config_dir, app_data_dir):
        try:
            os.chmod(secret_dir, 0o700)
        except OSError:
            pass

    ext_config_dir: Path | None = None
    if config_dir is not None:
        ext_config_dir = Path(os.path.abspath(os.path.expanduser(str(config_dir))))
        ext_config_dir.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(ext_config_dir, 0o700)
        except OSError:
            pass

    if ext_config_dir is None:
        ext_config_dir = app_config_dir

    installed_configs: list[str] = []
    preserved_configs: list[str] = []

    for name in SEED_CONFIG_FILES:
        origin = source_root / 'config' / name
        raw = origin.read_bytes()
        if name == 'app.yaml':
            import re
            text = raw.decode('utf-8')
            text = re.sub(r'(?m)^(  db_path:) .+$', lambda m: m.group(1)+' '+json.dumps(str(app_data_dir / 'forex.db')), text, count=1)
            text = re.sub(r'(?m)^(  log_dir:) .+$', lambda m: m.group(1)+' '+json.dumps(str(logs_dir)), text, count=1)
            raw = text.encode('utf-8')
        target = app_config_dir / name
        if _seed_once(target, raw):
            installed_configs.append(name)
        else:
            preserved_configs.append(name)
        if ext_config_dir is not None:
            ext_target = ext_config_dir / name
            _seed_once(ext_target, raw)

    # The edition channel ships with the artifact (release bundle config) and
    # is seeded only when missing; the updater reads it from the active bundle.
    if edition_channel is not None:
        raw_channel = (source_root / 'config' / _UPDATE_CHANNEL_FILE).read_bytes()
        channel_dirs = [app_config_dir] + ([ext_config_dir] if ext_config_dir is not None else [])
        for channel_dir in channel_dirs:
            _seed_once(channel_dir / _UPDATE_CHANNEL_FILE, raw_channel)

    if ext_config_dir is not None:
        exec_env = ext_config_dir / 'execution.env'
        _seed_owner_gateway(ext_config_dir)
        if not exec_env.is_file():
            exec_env.write_text(
                'FOREX_AI_EXECUTION_ENABLED=0\n'
                'FOREX_AI_REDUCE_ONLY_ENABLED=0\n'
                f'FOREX_AI_DB_PATH={app_data_dir / "forex.db"}\n',
                encoding='utf-8',
            )
            try:
                os.chmod(exec_env, 0o600)
            except OSError:
                pass
        # Telegram ALERT notifier (Telethon user session). The news ingest path
        # no longer uses this file; alerts still authenticate with this session.
        # Populate TELEGRAM_API_ID and TELEGRAM_API_HASH, then run setup_telethon.py
        tg_env = ext_config_dir / 'telegram.env'
        if not tg_env.is_file():
            tg_env.write_text(
                '# Telegram alert notifier (Telethon user session)\n'
                '# Populate TELEGRAM_API_ID and TELEGRAM_API_HASH, then run setup_telethon.py\n'
                'TELEGRAM_API_ID=\n'
                'TELEGRAM_API_HASH=\n'
                '# Telegram User ID to receive alerts (e.g. 123456789)\n'
                'TELEGRAM_NOTIFY_USER_ID=\n'
                '# Optional secondary channel ID (e.g. -1001234567890)\n'
                '# TELEGRAM_NOTIFY_CHANNEL_ID=\n',
                encoding='utf-8',
            )
            try:
                os.chmod(tg_env, 0o600)
            except OSError:
                pass
        # News webhook key consumed by owner_gateway (/news -> /api/news/ingest).
        # Empty keeps the route closed (503 NEWS_INGEST_UNAVAILABLE).
        news_env = ext_config_dir / 'news.env'
        if not news_env.is_file():
            news_env.write_text(
                '# Bearer key for the server-to-server news webhook (owner_gateway /news).\n'
                '# Generate with: python -c "import secrets;print(secrets.token_hex(32))"\n'
                '# Left empty the ingest route stays disabled (503 NEWS_INGEST_UNAVAILABLE).\n'
                'NEWS_INGEST_API_KEY=\n',
                encoding='utf-8',
            )
            try:
                os.chmod(news_env, 0o600)
            except OSError:
                pass

    db_path = app_data_dir / 'forex.db'
    db_info = _initialize_database_with_venv(
        db_path=db_path,
        runtime_python=python,
        source_root=source_root,
    )
    if db_path.is_file():
        try:
            os.chmod(db_path, 0o600)
        except OSError:
            pass

    ui_info = _sync_ui_bundle(
        source_root=source_root,
        app_root=app_root,
        prebuilt_ui_dir=prebuilt_ui_dir,
        config_dir=ext_config_dir,
    )

    for manifest_name in ('release_manifest.json', 'owner_manifest.json'):
        src_manifest = source_root / manifest_name
        if src_manifest.is_file():
            (app_root / manifest_name).write_bytes(src_manifest.read_bytes())

    # Release sealing happens only after every hashed artifact is staged.
    stamp_path = app_root / 'dashboard' / 'ui' / 'dist' / 'build-integrity.json'
    for code_dir in ('src', 'scripts', 'deploy'):
        if (source_root / code_dir).is_dir():
            _stage_new_tree(source_root / code_dir, app_root / code_dir)

    deploy_dir = source_root / 'deploy'
    if (deploy_dir / "strategy-package-pins.json").is_file():
        for lock_name in ("requirements.lock", "requirements-windows-sandbox.lock"):
            origin = source_root / lock_name
            if origin.is_file():
                _stage_dependency_lock(origin, app_root / lock_name)
    all_unit_files = sorted(
        p.name for p in deploy_dir.iterdir()
        if p.is_file() and (p.name.endswith('.service') or p.name.endswith('.timer'))
    ) if deploy_dir.is_dir() else list(STAGED_UNIT_ALLOWLIST)

    app_product_root = _product_root_for_install(app_root)
    app_current_link = _current_alias_for_install(app_root) if link_current else None
    staged_units: list[str] = []
    for unit in all_unit_files:
        origin = deploy_dir / unit
        if not origin.is_file():
            continue
        target = units_dir / unit
        content = _render_unit_content(
            origin.read_text(encoding='utf-8'),
            runtime_python=python,
            app_current=app_current_link,
        )
        content = content.replace('%h/.config/forex-ai', str(ext_config_dir))
        content = content.replace('%h/.local/share/forex-ai/forex.db', str(db_path))
        target.write_text(content, encoding='utf-8')
        staged_units.append(unit)

    optional_dropins = render_optional_dropins(source_root=source_root,
        output_root=app_root/'optional-units',runtime_python=python,
        app_current=_current_alias_for_install(app_root),config_dir=ext_config_dir)

    if stamp_path.is_file() and seal_in_venv:
        subprocess.run(
            [str(python), '-I', '-B', '-c',
             'from pathlib import Path; import runpy,sys; '
             'seal=runpy.run_path(sys.argv[1])["seal"]; seal(Path(sys.argv[2]),Path(sys.argv[3]))',
             str(app_root / 'scripts' / 'release_bundle.py'), str(app_root), str(runtime_venv)],
            check=True, env=_isolated_env(), stdout=sys.stderr, stderr=sys.stderr,
        )
    elif stamp_path.is_file():
        # Standalone `python scripts/first_install.py` has no scripts namespace.
        import importlib.util
        spec = importlib.util.spec_from_file_location(
            '_installer_release_bundle', Path(__file__).with_name('release_bundle.py'))
        assert spec is not None and spec.loader is not None
        release_module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(release_module)
        release_module.seal(app_root, runtime_venv)

    # Alias switch is the last mutation: a failed seal above must never leave
    # existing Core/Owner/Monitor aliases pointing at an unsealed release.
    symlinks_updated: list[str] = []
    if link_current:
        for code_dir in ('src', 'scripts'):
            src_sub = source_root / code_dir
            dst_sub = app_root / code_dir
            if src_sub.is_dir():
                _stage_new_tree(src_sub, dst_sub)

        apps_base = app_product_root.parent
        for alias_name in ('forex-ai', 'forex-ai-owner', 'forex-ai-monitor'):
            alias_link = apps_base / alias_name / 'current'
            _atomic_symlink(app_root, alias_link)
            symlinks_updated.append(str(alias_link))

    receipt = {
        'status': 'INSTALLED',
        'layout': layout,
        'edition_channel': edition_channel,
        'app_root': str(app_root),
        'runtime_python': str(python),
        'db_path': str(db_path),
        'schema_version': db_info['schema_version'],
        'installed_configs': installed_configs,
        'preserved_configs': preserved_configs,
        'staged_units': staged_units,
        'optional_dropins': optional_dropins,
        'database_initialized': db_info['database_initialized'],
        'ui_installed': ui_info['ui_installed'],
        'ui_dist': ui_info['ui_dist'],
        'symlinks_updated': symlinks_updated,
    }
    (app_root / 'install-receipt.json').write_text(json.dumps(receipt, indent=2) + '\n', encoding='utf-8')
    return receipt


def _tcp_port_open(host: str, port: int, timeout: float = 1.0) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def _python_import_available(python: Path, module: str) -> bool:
    """True when `python -c "import <module>"` exits 0 (mockable probe)."""
    try:
        probe = subprocess.run(
            [str(python), "-c", f"import {module}"],
            capture_output=True, text=True, timeout=60,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return probe.returncode == 0


def _provision_mt5_windows(*, config_dir: Path, runtime_python: Path | None) -> dict:
    """Verify the Windows native MT5 terminal (PLAT-M08).

    Fail-closed, first missing dependency wins: terminal binary, account
    credentials (MT5_LOGIN/MT5_PASSWORD/MT5_SERVER), then the MetaTrader5
    package in the runtime venv. No Docker, no bash, no silent fallback to
    a Linux container. The terminal itself is a user-launched GUI app and
    is NOT started here; this only proves it can be driven.
    """
    config_dir = Path(os.path.abspath(os.path.expanduser(str(config_dir))))
    terminal_path = os.environ.get(
        "MT5_TERMINAL_PATH", r"C:\Program Files\MetaTrader 5\terminal64.exe"
    )
    if not Path(terminal_path).is_file():
        return {
            'status': 'MT5_NATIVE_TERMINAL_MISSING',
            'transport': 'windows-native',
            'terminal_path': terminal_path,
            'rpyc_ready': False,
        }
    missing = [name for name in ("MT5_LOGIN", "MT5_PASSWORD", "MT5_SERVER") if not os.environ.get(name)]
    if missing:
        return {
            'status': 'MT5_NATIVE_CREDENTIALS_MISSING',
            'transport': 'windows-native',
            'terminal_path': terminal_path,
            'missing_credentials': missing,
            'rpyc_ready': False,
        }
    python = Path(runtime_python) if runtime_python is not None else Path(sys.executable)
    if not _python_import_available(python, "MetaTrader5"):
        return {
            'status': 'MT5_NATIVE_PACKAGE_UNAVAILABLE',
            'transport': 'windows-native',
            'terminal_path': terminal_path,
            'note': 'Add the MetaTrader5 package to the Windows production lock (the sandbox lock pins mt5linux only).',
            'rpyc_ready': False,
        }
    return {
        'status': 'MT5_NATIVE_READY',
        'transport': 'windows-native',
        'terminal_path': terminal_path,
        'rpyc_ready': False,
    }


_MT5_IPC_PROBE = r'''
import os
import sys
import rpyc

host = os.environ.get('MT5_PROBE_HOST', '127.0.0.1')
port = int(os.environ.get('MT5_PROBE_PORT', '18812'))
init_timeout = int(os.environ.get('MT5_PROBE_INIT_TIMEOUT_MS', '5000'))
with rpyc.classic.connect(host, port) as conn:
    conn.execute(r'import sys; sys.path.append(r"C:\mt5libs"); import MetaTrader5 as mt5')
    if not conn.eval(f'mt5.initialize(timeout={init_timeout})'):
        # MT5 explicitly distinguishes authorization failure (-6) from IPC errors.
        if conn.eval('mt5.last_error()[0] == -6'):
            sys.exit(22)
        sys.exit(1)
    if not conn.eval('bool((v := mt5.version()) and v[0] > 0)'):
        sys.exit(1)
    conn.execute('terminal = mt5.terminal_info()')
    if not conn.eval('terminal is not None'):
        sys.exit(1)
    if not conn.eval('terminal.connected and bool(getattr(mt5.account_info(), "login", 0))'):
        sys.exit(21)
sys.exit(20)
'''


def _mt5_ipc_status(
    runtime_python: Path | None,
    *,
    host: str = '127.0.0.1',
    port: int = 18812,
    timeout: int = 10,
    init_timeout_ms: int = 5000,
) -> str:
    """Only fixed exit codes cross the probe boundary; never emit MT5 records or logs."""
    if runtime_python is not None:
        probe_env = {k: os.environ[k] for k in ('SystemRoot', 'WINDIR') if k in os.environ}
        if host != '127.0.0.1':
            probe_env['MT5_PROBE_HOST'] = host
        if port != 18812:
            probe_env['MT5_PROBE_PORT'] = str(port)
        if init_timeout_ms != 5000:
            probe_env['MT5_PROBE_INIT_TIMEOUT_MS'] = str(init_timeout_ms)
        try:
            probe = subprocess.run(
                [str(runtime_python), '-I', '-B', '-c', _MT5_IPC_PROBE], timeout=timeout,
                env=probe_env,
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
            if probe.returncode == 20:
                return 'MT5_READY'
            if probe.returncode == 21:
                return 'MT5_ACCOUNT_LOGIN_PENDING'
            if probe.returncode == 22:
                return 'MT5_ACCOUNT_AUTH_FAILED'
        except (OSError, subprocess.TimeoutExpired):
            pass
    return 'MT5_IPC_UNAVAILABLE'


def _probe_external_mt5(runtime_python: Path | None) -> dict:
    host = os.environ.get('MT5_HOST', '').strip() or '127.0.0.1'
    port = _configured_mt5_port()
    opened = _tcp_port_open(host, port, timeout=1.0)
    status = 'MT5_PORT_CLOSED'
    if opened:
        probe = _mt5_ipc_status(runtime_python, host=host, port=port)
        status = 'MT5_READY' if probe == 'MT5_READY' else 'MT5_EXTERNAL_UNVERIFIED'
    return {'status': status, 'tcp_port_open': opened, 'rpyc_ready': status == 'MT5_READY'}


def provision_mt5(
    *,
    source_root: Path,
    config_dir: Path,
    wait_seconds: int = 20,
    os_name: str | None = None,
    runtime_python: Path | None = None,
) -> dict:
    """Provision MT5: persistent loopback container (Linux) or native terminal (Windows).

    Linux probes an external engine or starts ``forex-mt5`` and waits for the RPyC
    port. Windows verifies the native terminal, credentials and MetaTrader5
    package (PLAT-M08) — the terminal itself is not started here.
    """
    if (os_name or os.name) == "nt":
        return _provision_mt5_windows(config_dir=config_dir, runtime_python=runtime_python)
    if os.environ.get('MT5_ENGINE', '').strip().lower() == 'external':
        return _probe_external_mt5(runtime_python)
    config_dir = Path(os.path.abspath(os.path.expanduser(str(config_dir))))
    config_dir.mkdir(parents=True, exist_ok=True)
    pw_file = config_dir / 'mt5_ui_password'
    pw_generated = False
    if not pw_file.is_file() or pw_file.stat().st_size == 0:
        pw_file.write_text(secrets.token_urlsafe(24) + '\n', encoding='utf-8')
        try:
            os.chmod(pw_file, 0o600)
        except OSError:
            pass
        pw_generated = True

    if shutil.which('docker') is None:
        return {
            'status': 'DOCKER_UNAVAILABLE',
            'password_file': str(pw_file),
            'password_generated': pw_generated,
            'rpyc_ready': False,
        }

    container_name = os.environ.get('FOREX_AI_MT5_CONTAINER_NAME', 'forex-mt5')
    wine_volume = os.environ.get('FOREX_AI_MT5_VOLUME', 'forex-mt5-wineprefix')
    mt5_port = _configured_mt5_port()
    ui_port = os.environ.get('FOREX_AI_MT5_UI_PORT', '8080')
    vnc_port = os.environ.get('FOREX_AI_MT5_VNC_PORT', '5901')
    script = source_root / 'scripts' / 'mt5_container.sh'
    env = _isolated_env({
        'FOREX_AI_UI_PASSWORD_FILE': str(pw_file),
        'FOREX_AI_BIND_IP': '127.0.0.1',
        'FOREX_AI_NOVNC_HOST': '127.0.0.1',
        'FOREX_AI_MT5_PORT': str(mt5_port),
    })
    run = subprocess.run(
        ['bash', str(script), 'start'],
        capture_output=True,
        text=True,
        env=env,
        timeout=120,
    )
    if run.returncode != 0:
        err_text = (run.stderr or '')
        detail = None
        for marker in ('DOCKER_DAEMON_UNREACHABLE', 'Invalid FOREX_AI_MT5_ENTRYPOINT_MODE', 'MT5_ENTRYPOINT_UNSUPPORTED_IMAGE'):
            if marker in err_text:
                detail = marker
                break
        res = {
            'status': 'MT5_START_FAILED',
            'returncode': run.returncode,
            'password_file': str(pw_file),
            'rpyc_ready': False,
        }
        if detail is not None:
            res['detail'] = detail
        return res

    deadline = time.monotonic() + max(0, wait_seconds)
    ready = _tcp_port_open('127.0.0.1', mt5_port, timeout=1.0)
    while not ready and time.monotonic() < deadline:
        time.sleep(1.0)
        ready = _tcp_port_open('127.0.0.1', mt5_port, timeout=1.0)

    if ready:
        mt5_status = _mt5_ipc_status(runtime_python) if mt5_port == 18812 else _mt5_ipc_status(runtime_python, port=mt5_port)
    else:
        mt5_status = 'MT5_BOOTING'
    return {
        'status': mt5_status,
        'container': container_name,
        'volume': wine_volume,
        'ports': [f'127.0.0.1:{mt5_port}', f'127.0.0.1:{ui_port}', f'127.0.0.1:{vnc_port}'],
        'password_file': str(pw_file),
        'password_generated': pw_generated,
        'tcp_port_open': ready,
        'rpyc_ready': mt5_status in {'MT5_READY', 'MT5_ACCOUNT_LOGIN_PENDING'},
    }


def provision_telethon(
    *,
    source_root: Path,
    runtime_python: Path,
    config_dir: Path,
) -> dict:
    """Verify Telethon package and non-interactive Telegram session readiness."""
    config_dir = Path(os.path.abspath(os.path.expanduser(str(config_dir))))
    script = source_root / 'scripts' / 'setup_telethon.py'
    env = _isolated_env({
        'FOREX_AI_CONFIG_DIR': str(config_dir),
        'PYTHONPATH': str(source_root / 'src'),
    })
    try:
        probe = subprocess.run(
            [str(runtime_python), str(script), '--check'],
            capture_output=True,
            text=True,
            env=env,
            timeout=25,
        )
    except OSError as exc:
        return {
            'status': 'TELETHON_RUNTIME_NOT_EXECUTABLE',
            'authorized': False,
            'error': type(exc).__name__,
            'next_step': f'{runtime_python} {script}',
            'returncode': 126,
        }
    payload: dict = {}
    if probe.stdout.strip():
        try:
            payload = json.loads(probe.stdout.strip().splitlines()[-1])
        except json.JSONDecodeError:
            payload = {'raw': probe.stdout.strip()}

    status_code = payload.get('status') or ('TELETHON_AUTHORIZED' if probe.returncode == 0 else 'TELETHON_CHECK_FAILED')
    if probe.returncode != 0:
        payload['next_step'] = f'{runtime_python} {script}'
    payload['status'] = status_code
    payload['returncode'] = probe.returncode
    return payload


def provision_systemd(
    *,
    units_dir: Path,
    systemd_user_dir: Path | None = None,
    optional_units_dir: Path | None = None,
    install_daemon_dropins: bool = True,
) -> dict:
    """Install user systemd units, enable/start safe workers, keep execution units disabled."""
    if systemd_user_dir is None and os.environ.get('PYTEST_CURRENT_TEST'):
        raise RuntimeError('SYSTEMD_TEST_ISOLATION_REQUIRED')
    target_dir = Path(os.path.abspath(os.path.expanduser(
        str(systemd_user_dir or (Path.home() / '.config' / 'systemd' / 'user'))
    )))
    target_dir.mkdir(parents=True, exist_ok=True)

    installed_units: list[str] = []
    for unit_file in sorted(units_dir.iterdir()):
        if unit_file.is_file() and (unit_file.name.endswith('.service') or unit_file.name.endswith('.timer')):
            _write_unit_with_backup(target_dir / unit_file.name, unit_file.read_bytes())
            installed_units.append(unit_file.name)

    installed_dropins: list[str] = []
    if install_daemon_dropins:
        opt_dir = optional_units_dir
        if opt_dir is None:
            candidate_opt = units_dir.parent / 'optional-units'
            if candidate_opt.is_dir():
                opt_dir = candidate_opt
        if opt_dir is not None and opt_dir.is_dir():
            for service_name in DAEMON_DROPIN_SERVICES:
                src_conf = opt_dir / f"{service_name}.d" / "50-reviewed.conf"
                if src_conf.is_file():
                    dest_d = target_dir / f"{service_name}.d"
                    dest_d.mkdir(parents=True, exist_ok=True)
                    _write_unit_with_backup(dest_d / "50-reviewed.conf", src_conf.read_bytes())
                    installed_dropins.append(f"{service_name}.d/50-reviewed.conf")

    if shutil.which('systemctl') is None:
        return {
            'status': 'SYSTEMD_UNAVAILABLE',
            'installed_units': installed_units,
            'installed_dropins': installed_dropins,
            'enabled_units': [],
            'disabled_units': [],
            'disabled_execution_units': [],
        }

    systemd_env = _systemd_user_env()
    reload_result = subprocess.run(['systemctl', '--user', 'daemon-reload'], check=False, capture_output=True, text=True, env=systemd_env)
    failed_units: list[str] = []
    disabled_units: list[str] = []
    readback: dict[str, dict] = {}
    if reload_result.returncode != 0:
        return {'status': 'SYSTEMD_PARTIAL', 'installed_units': installed_units,
                'installed_dropins': installed_dropins,
                'enabled_units': [], 'failed_units': ['daemon-reload'],
                'disabled_execution_units': [], 'execution_readback': {}}

    for unit in DISABLED_EXECUTION_UNITS:
        # Query even unstaged execution units: a previous installation may still run.
        result = subprocess.run(['systemctl', '--user', 'disable', '--now', unit], check=False, capture_output=True, text=True, env=systemd_env)
        enabled = subprocess.run(['systemctl', '--user', 'is-enabled', unit], check=False, capture_output=True, text=True, env=systemd_env)
        active = subprocess.run(['systemctl', '--user', 'is-active', unit], check=False, capture_output=True, text=True, env=systemd_env)
        enabled_state, active_state = enabled.stdout.strip(), active.stdout.strip()
        readback[unit] = {'enabled': enabled_state, 'active': active_state,
                          'disable_returncode': result.returncode,
                          'enabled_returncode': enabled.returncode, 'active_returncode': active.returncode}
        safe = (result.returncode == 0 and enabled.returncode == 1
                and enabled_state in {'disabled', 'masked'}
                and active.returncode == 3 and active_state == 'inactive')
        timer = unit.removesuffix('.service') + '.timer'
        if (unit.endswith('.service') and timer in disabled_units
                and readback[timer]['enabled'] == 'disabled'
                and enabled_state == 'static' and enabled.returncode == 0
                and result.returncode == 0 and active_state == 'inactive' and active.returncode == 3):
            safe = True
        if safe:
            disabled_units.append(unit)
        else:
            failed_units.append(unit)

    daemon_scan_installed = (target_dir / 'forex-ai-candidate-scan.service.d' / '50-reviewed.conf').is_file()
    if daemon_scan_installed:
        # Candidate scan runs as continuous daemon, stop and disable redundant 15s timer
        subprocess.run(['systemctl', '--user', 'disable', '--now', 'forex-ai-candidate-scan.timer'],
                       check=False, capture_output=True, text=True, env=systemd_env)

    enabled_units: list[str] = []
    services_to_enable: list[str] = list(SAFE_ENABLE_SERVICES)
    timers_to_enable: list[str] = list(SAFE_ENABLE_TIMERS)
    if daemon_scan_installed:
        if 'forex-ai-candidate-scan.timer' in timers_to_enable:
            timers_to_enable.remove('forex-ai-candidate-scan.timer')
        if 'forex-ai-candidate-scan.service' not in services_to_enable:
            services_to_enable.append('forex-ai-candidate-scan.service')

    for unit in (*services_to_enable, *timers_to_enable):
        if not (target_dir / unit).is_file():
            continue
        res = subprocess.run(['systemctl', '--user', 'enable', '--now', unit], check=False, capture_output=True, text=True, env=systemd_env)
        if res.returncode == 0:
            enabled_units.append(unit)
        else:
            failed_units.append(unit)

    return {
        'status': 'SYSTEMD_PROVISIONED' if not failed_units else 'SYSTEMD_PARTIAL',
        'systemd_user_dir': str(target_dir),
        'installed_units': installed_units,
        'installed_dropins': installed_dropins,
        'enabled_units': enabled_units,
        'failed_units': failed_units,
        'disabled_execution_units': disabled_units,
        'execution_readback': readback,
    }


class ServiceManager:
    """Supervisor interface (PLAT-H02): provision safe workers, keep execution units disabled.

    One adapter per platform, same result shape: status, manager,
    installed_units, enabled_units, failed_units, disabled_execution_units.
    A supervisor that does not exist on the host reports *_UNAVAILABLE;
    a supervisor that cannot provision a unit reports *_PARTIAL, never a
    silent skip. Nothing here emulates systemctl with a no-op.
    """

    manager_name = 'service'

    def available(self) -> bool:
        raise NotImplementedError

    def provision(self, *, units_dir: Path, **kwargs) -> dict:
        raise NotImplementedError


class SystemdServiceManager(ServiceManager):
    """Linux adapter: user systemd units via systemctl --user."""

    manager_name = 'systemd'

    def available(self) -> bool:
        return shutil.which('systemctl') is not None

    def provision(self, *, units_dir: Path, systemd_user_dir: Path | None = None,
                  optional_units_dir: Path | None = None, install_daemon_dropins: bool = True, **kwargs) -> dict:
        result = provision_systemd(
            units_dir=units_dir,
            systemd_user_dir=systemd_user_dir,
            optional_units_dir=optional_units_dir,
            install_daemon_dropins=install_daemon_dropins,
        )
        result['manager'] = self.manager_name
        return result


# Windows translation of the Linux unit layout. ExecStart commands are
# Linux paths; only the known project layout translates. Anything else is
# a failed unit (UNTRANSLATABLE_COMMAND), never a silent skip.
_WINDOWS_VENV_PYTHON = r'%USERPROFILE%\.venvs\forex-ai-runtime\Scripts\python.exe'
_LINUX_VENV_PYTHON = '%h/.venvs/forex-ai-runtime/bin/python'


def _windows_exec_parts(exec_start: str) -> tuple[list[str], dict[str, str]] | None:
    import shlex
    try:
        tokens = [token[1:-1] if token[:1] == token[-1:] and token[:1] in {'"', "'"}
                  else token for token in shlex.split(exec_start, posix=False)]
    except ValueError:
        return None
    environment = {}
    if tokens and tokens[0] == '/usr/bin/env':
        tokens.pop(0)
        while tokens and re.fullmatch(r'[A-Za-z_][A-Za-z_0-9]*=.*', tokens[0]):
            key, value = tokens.pop(0).split('=', 1)
            environment[key] = value
    if not tokens:
        return None
    executable = tokens[0].replace('\\', '/')
    if executable == _LINUX_VENV_PYTHON:
        tokens[0] = _WINDOWS_VENV_PYTHON
    elif not (re.match(r'^[A-Za-z]:/', executable)
              and executable.lower().endswith('/scripts/python.exe')):
        return None
    tokens = [token.replace('%h/', '%USERPROFILE%\\') for token in tokens]
    return tokens, environment


def _translate_exec_start(exec_start: str) -> str | None:
    """Translate known runtime commands; preserve quoting and inline env guards."""
    parts = _windows_exec_parts(exec_start)
    if parts is None:
        return None
    argv, environment = parts
    argv[0] = argv[0].replace('/', '\\')
    if environment:
        code = ('import os,runpy,sys; os.environ.update(' + repr(environment) + '); '
                'sys.argv=' + repr(argv[1:]) + '; runpy.run_path(sys.argv[0],run_name="__main__")')
        return subprocess.list2cmdline([argv[0], '-c', code])
    return subprocess.list2cmdline(argv)


def _parse_unit_file(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    section = ''
    for raw in path.read_text(encoding='utf-8', errors='replace').splitlines():
        line = raw.strip()
        if not line or line.startswith('#'):
            continue
        if line.startswith('[') and line.endswith(']'):
            section = line[1:-1]
            continue
        if '=' in line:
            key, value = line.split('=', 1)
            full_key = f'{section}.{key.strip()}'
            if full_key in values and key.strip() in {'Environment', 'EnvironmentFile'}:
                values[full_key] += '\n' + value.strip()
            else:
                values[full_key] = value.strip()
    return values


def _schtasks_trigger(values: dict[str, str]) -> list[str] | None:
    """Map a timer's schedule to schtasks trigger args, or None if unsupported.

    Supported: OnCalendar daily / *-*-* HH:MM(:SS) / *-*-* *:00/5:00, and
    OnUnitActiveSec / OnUnitInactiveSec of whole minutes. Sub-minute
    cadences cannot be expressed by schtasks (minimum 1 minute) and are
    unsupported by design: a 30s scanner must not silently become 60s.
    """
    calendar = values.get('Timer.OnCalendar')
    if calendar:
        calendar = calendar.removesuffix(' UTC').strip()
        if calendar == 'daily':
            return ['/SC', 'DAILY', '/ST', '00:00']
        match = re.fullmatch(r'\*-\*-\* (\d{2}):(\d{2})(?::\d{2})?', calendar)
        if match:
            return ['/SC', 'DAILY', '/ST', f'{match.group(1)}:{match.group(2)}']
        if calendar == '*-*-* *:00/5:00':
            return ['/SC', 'MINUTE', '/MO', '5']
        return None
    for key in ('Timer.OnUnitActiveSec', 'Timer.OnUnitInactiveSec'):
        raw = values.get(key)
        if raw:
            match = re.fullmatch(r'(\d+)min', raw.strip())
            if match:
                return ['/SC', 'MINUTE', '/MO', match.group(1)]
            return None
    return None


class WindowsServiceManager(ServiceManager):
    """Windows adapter: Task Scheduler via schtasks.exe (PLAT-H02).

    Services run at startup (/SC ONSTART) as the installing user with a
    LIMITED run level. Timers become scheduled tasks with the trigger
    mapping in _schtasks_trigger. Execution units are never created: any
    pre-existing task for them is deleted. A Windows service (SCM) entry
    is deliberately NOT used: a Python script is not a ServiceMain binary,
    and installing one would need a third-party wrapper.
    """

    manager_name = 'windows-service'

    def __init__(self, *, os_name: str | None = None):
        # os_name exists only so tests can exercise the Windows branch on
        # Linux; production callers leave it unset.
        self._os_name = os_name if os_name is not None else os.name

    def available(self) -> bool:
        return self._os_name == 'nt' and shutil.which('schtasks') is not None

    def _run(self, argv: list[str]) -> subprocess.CompletedProcess:
        return subprocess.run(argv, check=False, capture_output=True, text=True)

    def provision(self, *, units_dir: Path, receipt_dir: Path | None = None, **kwargs) -> dict:
        if receipt_dir is None and os.environ.get('PYTEST_CURRENT_TEST'):
            raise RuntimeError('WINDOWS_SERVICE_TEST_ISOLATION_REQUIRED')
        target_dir = Path(os.path.abspath(os.path.expanduser(
            str(receipt_dir or (Path.home() / '.config' / 'forex-ai' / 'windows-tasks'))
        )))
        target_dir.mkdir(parents=True, exist_ok=True)

        installed_units = sorted(
            unit_file.name for unit_file in units_dir.iterdir()
            if unit_file.is_file() and (unit_file.name.endswith('.service') or unit_file.name.endswith('.timer'))
        ) if units_dir.is_dir() else []
        units = {name: _parse_unit_file(units_dir / name) for name in installed_units}

        if not self.available():
            return {
                'status': 'SERVICE_UNAVAILABLE', 'manager': self.manager_name,
                'installed_units': installed_units, 'enabled_units': [],
                'failed_units': [], 'disabled_execution_units': list(DISABLED_EXECUTION_UNITS),
            }

        enabled_units: list[str] = []
        failed_units: list[str] = []
        failed_reasons: dict[str, str] = {}
        tasks: list[dict] = []

        def task_name(unit: str) -> str:
            # Keep the .service/.timer suffix: a service and its timer
            # share a stem and must be distinct tasks (PLAT-H04).
            return 'ForexAI\\' + unit

        for unit in (*SAFE_ENABLE_SERVICES, *SAFE_ENABLE_TIMERS):
            if unit not in units:
                continue
            values = units[unit]
            service_values = values
            if unit.endswith('.timer'):
                service_unit = values.get('Timer.Unit', unit.removesuffix('.timer') + '.service')
                service_values = units.get(service_unit)
                if service_values is None:
                    failed_units.append(unit)
                    failed_reasons[unit] = 'TIMER_SERVICE_MISSING:' + service_unit
                    continue
                trigger = _schtasks_trigger(values)
                if trigger is None:
                    failed_units.append(unit)
                    failed_reasons[unit] = 'UNSUPPORTED_SCHEDULE'
                    continue
                command = _translate_exec_start(service_values.get('Service.ExecStart', ''))
                if command is None:
                    failed_units.append(unit)
                    failed_reasons[unit] = 'UNTRANSLATABLE_COMMAND:' + service_unit
                    continue
                argv = ['schtasks', '/Create', '/TN', task_name(unit), '/TR', command, *trigger, '/F']
            else:
                command = _translate_exec_start(values.get('Service.ExecStart', ''))
                if command is None:
                    failed_units.append(unit)
                    failed_reasons[unit] = 'UNTRANSLATABLE_COMMAND'
                    continue
                argv = ['schtasks', '/Create', '/TN', task_name(unit), '/TR', command,
                        '/SC', 'ONSTART', '/RL', 'LIMITED', '/F']
            launch_values = service_values
            assert launch_values is not None
            parts = _windows_exec_parts(launch_values.get('Service.ExecStart', ''))
            assert parts is not None
            launch_argv, inline_env = parts
            wrapper = target_dir / (unit + '.py')
            wrapper.write_text(
                'import os, runpy, sys\nfrom pathlib import Path\n'
                'def expand(value):\n    return os.path.expandvars(value.replace("%h", str(Path.home())))\n'
                'environment = ' + repr(launch_values.get('Service.Environment', '').splitlines()) + '\n'
                'for line in environment:\n'
                '    key, value = line.strip().strip(chr(34)).split("=", 1)\n'
                '    os.environ[key] = expand(value)\n'
                'files = ' + repr(launch_values.get('Service.EnvironmentFile', '').splitlines()) + '\n'
                'for filename in files:\n'
                '    optional = filename.startswith("-")\n'
                '    path = Path(expand(filename.removeprefix("-").strip(chr(34))))\n'
                '    if optional and not path.exists(): continue\n'
                '    for line in path.read_text(encoding="utf-8").splitlines():\n'
                '        if not line.strip() or line.lstrip().startswith("#"): continue\n'
                '        key, value = line.split("=", 1)\n'
                '        os.environ[key.strip()] = value.strip().strip(chr(34)).strip(chr(39))\n'
                'os.environ.update(' + repr(inline_env) + ')\n'
                'working = ' + repr(launch_values.get('Service.WorkingDirectory', '')) + '\n'
                'if working: os.chdir(expand(working))\n'
                'sys.argv = [expand(arg) for arg in ' + repr(launch_argv[1:]) + ']\n'
                'sys.path.insert(0, str(Path(sys.argv[0]).parent))\n'
                'runpy.run_path(sys.argv[0], run_name="__main__")\n', encoding='utf-8')
            command = subprocess.list2cmdline([os.path.expandvars(launch_argv[0]), str(wrapper),
                                               *[os.path.expandvars(arg) for arg in launch_argv[1:]]])
            # Keep the canonical script in argv for release path/PID readback;
            # the wrapper applies the unit environment before runpy executes it.
            argv[argv.index('/TR') + 1] = command
            res = self._run(argv)
            if res.returncode == 0:
                enabled_units.append(unit)
                tasks.append({'unit': unit, 'task': task_name(unit), 'command': command,
                              'trigger': argv[argv.index('/SC'):], 'state': 'enabled'})
            else:
                failed_units.append(unit)
                failed_reasons[unit] = 'SCHTASKS_FAILED:' + (res.stderr or '').strip()[:200]

        removed_tasks: list[str] = []
        for unit in DISABLED_EXECUTION_UNITS:
            res = self._run(['schtasks', '/Delete', '/TN', task_name(unit), '/F'])
            if res.returncode == 0:
                removed_tasks.append(task_name(unit))

        receipt = {
            'manager': self.manager_name, 'installed_units': installed_units,
            'enabled_units': enabled_units, 'failed_units': failed_units,
            'failed_reasons': failed_reasons,
            'disabled_execution_units': list(DISABLED_EXECUTION_UNITS),
            'removed_tasks': removed_tasks, 'tasks': tasks,
        }
        (target_dir / 'windows-tasks.json').write_text(json.dumps(receipt, indent=2) + '\n', encoding='utf-8')
        return {
            'status': 'SERVICE_PROVISIONED' if not failed_units else 'SERVICE_PARTIAL',
            'manager': self.manager_name, 'receipt_dir': str(target_dir),
            'installed_units': installed_units, 'enabled_units': enabled_units,
            'failed_units': failed_units, 'failed_reasons': failed_reasons,
            'disabled_execution_units': list(DISABLED_EXECUTION_UNITS),
            'removed_tasks': removed_tasks,
        }


def provision_services(
    *,
    units_dir: Path,
    systemd_user_dir: Path | None = None,
    receipt_dir: Path | None = None,
    os_name: str | None = None,
    optional_units_dir: Path | None = None,
    install_daemon_dropins: bool = True,
) -> dict:
    """Dispatch service provisioning to the platform adapter (PLAT-H02).

    POSIX uses the systemd adapter (module-global provision_systemd, so
    existing mocks keep working); Windows uses the Task Scheduler adapter.
    """
    platform_name = os.name
    if os_name is not None:
        platform_name = os_name
    if platform_name == 'nt':
        return WindowsServiceManager(os_name=os_name).provision(units_dir=units_dir, receipt_dir=receipt_dir)
    result = provision_systemd(
        units_dir=units_dir,
        systemd_user_dir=systemd_user_dir,
        optional_units_dir=optional_units_dir,
        install_daemon_dropins=install_daemon_dropins,
    )
    result['manager'] = 'systemd'
    return result


def _probe_unix_http(socket_path: Path, route: str, host_header: str = 'localhost:8765') -> dict:
    af_unix = getattr(socket, 'AF_UNIX', None)
    if af_unix is None:
        return {'route': route, 'http_status': 0, 'ok': False, 'error': 'AF_UNIX_UNSUPPORTED'}

    class _UnixHTTPConnection(http.client.HTTPConnection):
        def connect(self) -> None:
            sock = socket.socket(af_unix, socket.SOCK_STREAM)
            sock.settimeout(4.0)
            sock.connect(str(socket_path))
            self.sock = sock

    conn = _UnixHTTPConnection('localhost')
    try:
        conn.request('GET', route, headers={'Host': host_header, 'Accept': 'application/json'})
        resp = conn.getresponse()
        raw = resp.read().decode('utf-8', errors='replace')
        parsed = json.loads(raw) if raw else {}
        return {'route': route, 'http_status': resp.status, 'ok': resp.status == 200 and isinstance(parsed, dict)}
    except Exception as exc:
        return {'route': route, 'http_status': 0, 'ok': False, 'error': type(exc).__name__}
    finally:
        conn.close()


def _probe_loopback_http(route: str, *, port: int, token: str | None = None) -> dict:
    """Probe the dashboard over loopback TCP (PLAT-H03, Windows).

    Mirrors _probe_unix_http; the bearer token comes from the owner-only
    token file the dashboard server issued at startup.
    """
    conn = http.client.HTTPConnection('127.0.0.1', port, timeout=4)
    headers = {'Host': f'127.0.0.1:{port}', 'Accept': 'application/json'}
    if token:
        headers['Authorization'] = f'Bearer {token}'
    try:
        conn.request('GET', route, headers=headers)
        resp = conn.getresponse()
        raw = resp.read().decode('utf-8', errors='replace')
        parsed = json.loads(raw) if raw else {}
        return {'route': route, 'http_status': resp.status, 'ok': resp.status == 200 and isinstance(parsed, dict)}
    except Exception as exc:
        return {'route': route, 'http_status': 0, 'ok': False, 'error': type(exc).__name__}
    finally:
        conn.close()


def _read_dashboard_token(*, os_name: str | None = None) -> str | None:
    """Read the dashboard bearer token (PLAT-H03).

    Defaults mirrored from forex_ai.runtime.local_transport; this file
    stays stdlib-only so it runs before the runtime venv exists.
    os_name exists only so tests can exercise the Windows branch on
    Linux; production callers leave it unset.
    """
    effective_os = os_name if os_name is not None else os.name
    override = os.environ.get('FOREX_AI_DASHBOARD_TOKEN_FILE')
    if override:
        path = Path(override)
    elif effective_os == 'nt':
        base = os.environ.get('LOCALAPPDATA') or os.environ.get('TEMP') or str(Path.home())
        path = Path(base) / 'forex-ai' / 'run' / 'forex-ai-dashboard.token'
    else:
        runtime_dir = os.environ.get('XDG_RUNTIME_DIR')
        if runtime_dir:
            path = Path(runtime_dir) / 'forex-ai-dashboard.token'
        else:
            getuid = getattr(os, 'getuid', None)
            path = (Path(f'/run/user/{getuid()}') if callable(getuid) else Path('/tmp')) / 'forex-ai-dashboard.token'
    try:
        token = path.read_text(encoding='ascii').strip()
    except (OSError, UnicodeDecodeError):
        return None
    return token or None


def verify(
    *,
    source_root: Path,
    app_root: Path,
    runtime_venv: Path,
    config_dir: Path | None = None,
    data_dir: Path | None = None,
    socket_path: Path | None = None,
    os_name: str | None = None,
) -> dict:
    """Comprehensive post-install health, safety, MT5, Telethon, systemd, and UI-API link audit.

    Layers are reported per service (PLAT-M07). VERIFIED requires every
    REQUIRED layer OK: base HEALTHY, safe controls, MT5 terminal IPC and account observed
    (or native terminal/package/credentials ready when MT5_ENGINE=native
    on Windows, PLAT-M08 — a native terminal has no RPyC port),
    dashboard socket present with all API probes OK, and Telethon not
    DEGRADED. Telethon without credentials is SKIPPED (optional, never
    configured) and does not block VERIFIED; a failed Telethon probe does.
    A missing dashboard socket or a closed MT5 port is DEGRADED, never
    silently passed by an empty probe list.
    """
    base_status = status(app_root=app_root, runtime_venv=runtime_venv, config_dir=config_dir, data_dir=data_dir)
    python = _validate_managed_venv(runtime_venv)
    cfg_dir = Path(os.path.abspath(os.path.expanduser(str(config_dir or (Path.home() / '.config' / 'forex-ai')))))

    telethon_info = provision_telethon(source_root=source_root, runtime_python=python, config_dir=cfg_dir)
    # os_name exists only so tests can exercise the Windows branch on
    # Linux; production callers leave it unset.
    effective_os = os_name if os_name is not None else os.name
    mt5_open = False
    mt5_native_ready = False
    if effective_os == 'nt' and os.environ.get('MT5_ENGINE', 'docker') == 'native':
        # A native terminal has no RPyC port (PLAT-M08); verify the
        # terminal, credentials and package instead of probing 18812.
        mt5_status = _provision_mt5_windows(config_dir=cfg_dir, runtime_python=python)['status']
        mt5_native_ready = mt5_status == 'MT5_NATIVE_READY'
    elif effective_os != 'nt' and os.environ.get('MT5_ENGINE', '').strip().lower() == 'external':
        external = _probe_external_mt5(python)
        mt5_open, mt5_status = external['tcp_port_open'], external['status']
    else:
        mt5_port = _configured_mt5_port()
        mt5_open = _tcp_port_open('127.0.0.1', mt5_port, timeout=1.0)
        if mt5_open:
            mt5_status = _mt5_ipc_status(python) if mt5_port == 18812 else _mt5_ipc_status(python, port=mt5_port)
        else:
            mt5_status = 'MT5_BOOTING'

    getuid = getattr(os, 'getuid', None)
    default_runtime_dir = f'/run/user/{getuid()}' if callable(getuid) else '/tmp'
    runtime_dir = Path(os.environ.get('XDG_RUNTIME_DIR', default_runtime_dir))
    env_sock = os.environ.get('FOREX_AI_DASHBOARD_SOCKET')
    api_probes: list[dict] = []
    # Bound both names up front: each branch assigns only the one it uses, and
    # the receipt below reads the other under a different OS.
    dash_sock: Path | None = None
    dash_port: int | None = None
    if effective_os == 'nt':
        # Windows dashboard listens on loopback TCP (PLAT-H03); there is
        # no Unix socket file to check for presence.
        dash_port = int(os.environ.get('FOREX_AI_DASHBOARD_PORT', '18765'))
        dashboard_present = _tcp_port_open('127.0.0.1', dash_port, timeout=1.0)
        if dashboard_present:
            token = _read_dashboard_token(os_name=effective_os)
            for route in ('/api/release', '/api/status', '/api/strategies', '/api/news'):
                api_probes.append(_probe_loopback_http(route, port=dash_port, token=token))
    else:
        dash_sock = socket_path or (Path(env_sock) if env_sock else (runtime_dir / 'forex-ai-dashboard.sock'))
        dashboard_present = dash_sock.exists()
        if dashboard_present:
            for route in ('/api/release', '/api/status', '/api/strategies', '/api/news'):
                api_probes.append(_probe_unix_http(dash_sock, route))

    safe_controls = (
        base_status['controls'].get('armed') == 0
        and base_status['controls'].get('kill_switch') == 1
    )
    telethon_status = str(telethon_info.get('status') or '')
    if telethon_status == 'TELETHON_AUTHORIZED':
        telethon_layer = 'OK'
    elif telethon_status in _TELETHON_UNAVAILABLE_STATUSES:
        telethon_layer = 'SKIPPED'
    else:
        telethon_layer = 'DEGRADED'
    if not dashboard_present:
        dashboard_layer = 'DEGRADED'
        api_layer = 'DEGRADED'
    elif all(p['ok'] for p in api_probes):
        dashboard_layer = 'OK'
        api_layer = 'OK'
    else:
        dashboard_layer = 'DEGRADED'
        api_layer = 'DEGRADED'
    layers = {
        'base': 'OK' if base_status['status'] == 'HEALTHY' else 'DEGRADED',
        'safe_controls': 'OK' if safe_controls else 'DEGRADED',
        'mt5': 'OK' if mt5_status in {'MT5_READY', 'MT5_NATIVE_READY'} else 'DEGRADED',
        'telethon': telethon_layer,
        'dashboard': dashboard_layer,
        'api': api_layer,
    }
    overall = (
        layers['base'] == 'OK'
        and layers['safe_controls'] == 'OK'
        and layers['mt5'] == 'OK'
        and layers['dashboard'] == 'OK'
        and layers['api'] == 'OK'
        and layers['telethon'] != 'DEGRADED'
    )

    return {
        'status': 'VERIFIED' if overall else 'DEGRADED',
        'installation': base_status,
        'safe_controls_enforced': False,  # Verification is read-only, never an operator-state mutation.
        'safe_controls_observed': safe_controls,
        'layers': layers,
        'mt5_rpyc_port_open': mt5_open,
        'mt5_status': mt5_status,
        'mt5_native_ready': mt5_native_ready,
        'telethon': telethon_info,
        'dashboard_socket': str(dash_sock) if effective_os != 'nt' else f'127.0.0.1:{dash_port}',
        'dashboard_socket_present': dashboard_present,
        'ui_api_probes': api_probes,
    }


def bootstrap(
    *,
    source_root: Path,
    app_root: Path,
    runtime_venv: Path,
    prebuilt_ui_dir: Path | None = None,
    config_dir: Path | None = None,
    data_dir: Path | None = None,
    systemd_user_dir: Path | None = None,
    service_receipt_dir: Path | None = None,
    wheel_path: Path | None = None,
    with_mt5: bool = True,
    with_telethon: bool = True,
    with_systemd: bool = True,
    mt5_wait_seconds: int = 20,
    daemon_workers: bool = True,
    release_layout: bool = False,
    seal_in_venv: bool = False,
) -> dict:
    """End-to-end fresh install provisioning venv, deps, UI, DB, MT5, Telethon, and systemd workers.

    With release_layout=True, app_root is the product runtime root
    ($HOME/apps/forex-ai): the tree is installed under releases/<id>, the
    managed venv under venvs/<id> and exposed through runtime_venv (the
    stable alias, $HOME/.venvs/forex-ai-runtime), so the updater and release
    cutover can operate without a second bootstrap. Default False keeps the
    direct/flat layout unchanged.
    """
    source_root = Path(os.path.abspath(os.path.expanduser(str(source_root))))
    app_root = Path(os.path.abspath(os.path.expanduser(str(app_root))))
    runtime_venv = Path(os.path.abspath(os.path.expanduser(str(runtime_venv))))
    cfg_dir = Path(os.path.abspath(os.path.expanduser(str(config_dir or (Path.home() / '.config' / 'forex-ai')))))
    dt_dir = Path(os.path.abspath(os.path.expanduser(str(data_dir or (Path.home() / '.local' / 'share' / 'forex-ai')))))

    layout_receipt: dict = {'layout': 'release' if release_layout else 'flat'}
    previous_venv_alias: Path | None = None
    if release_layout:
        resolved = resolve_release_layout(
            runtime_root=app_root, source_root=source_root, venv_alias=runtime_venv)
        venv_res = provision_venv(
            source_root=source_root, runtime_venv=resolved['venv_dir'], wheel_path=wheel_path)
        if _is_alias_link(resolved['venv_alias']):
            previous_venv_alias = resolved['venv_alias'].resolve()
        _link_release_venv(resolved['venv_dir'], resolved['venv_alias'])
        venv_res.update({
            'runtime_venv': str(resolved['venv_alias']),
            'runtime_python': str(_venv_python_path(resolved['venv_alias'])),
            'venv_target': str(resolved['venv_dir']),
            'venv_alias': str(resolved['venv_alias']),
        })
        install_app_root = resolved['release_dir']
        install_venv = Path(venv_res['runtime_venv'])
        layout_receipt.update({
            'runtime_root': str(resolved['runtime_root']),
            'release_id': resolved['release_id'],
            'release_dir': str(resolved['release_dir']),
            'venv_target': str(resolved['venv_dir']),
            'venv_alias': str(resolved['venv_alias']),
        })
    else:
        venv_res = provision_venv(source_root=source_root, runtime_venv=runtime_venv, wheel_path=wheel_path)
        install_app_root = app_root
        install_venv = runtime_venv
    try:
        install_res = install(
            source_root=source_root,
            app_root=install_app_root,
            runtime_venv=install_venv,
            prebuilt_ui_dir=prebuilt_ui_dir,
            config_dir=cfg_dir,
            data_dir=dt_dir,
            link_current=True,
            **({'seal_in_venv': True} if seal_in_venv else {}),
        )
    except (OSError, ValueError, RuntimeError, KeyError, subprocess.SubprocessError):
        if release_layout:
            # A failed fresh release must not leave the stable venv alias
            # redirected; Core/Owner/Monitor aliases are switched only after
            # a successful seal inside install().
            try:
                _restore_venv_alias(install_venv, previous_venv_alias)
            except OSError as restore_error:
                raise RuntimeError(
                    'RELEASE_LAYOUT_VENV_ALIAS_RESTORE_FAILED') from restore_error
        raise
    mt5_res = provision_mt5(source_root=source_root, config_dir=cfg_dir, wait_seconds=mt5_wait_seconds, runtime_python=Path(venv_res['runtime_python'])) if with_mt5 else {'status': 'SKIPPED'}
    telethon_res = (
        provision_telethon(source_root=source_root, runtime_python=Path(venv_res['runtime_python']), config_dir=cfg_dir)
        if with_telethon else {'status': 'SKIPPED'}
    )
    systemd_res = (
        provision_services(
            units_dir=install_app_root / 'units',
            systemd_user_dir=systemd_user_dir,
            receipt_dir=service_receipt_dir or cfg_dir / 'windows-tasks',
            optional_units_dir=install_app_root / 'optional-units',
            install_daemon_dropins=daemon_workers,
        )
        if with_systemd else {'status': 'SKIPPED'}
    )

    states = {
        'mt5': _bootstrap_component_state('mt5', mt5_res),
        'telethon': _bootstrap_component_state('telethon', telethon_res),
        'systemd': _bootstrap_component_state('systemd', systemd_res),
    }
    return {
        'status': _bootstrap_status(states),
        **layout_receipt,
        'component_states': states,
        'failed_components': sorted(name for name, state in states.items() if state == 'failed'),
        'unready_components': sorted(name for name, state in states.items() if state != 'ok'),
        'skipped_components': sorted(name for name, state in states.items() if state == 'skipped'),
        'venv': venv_res,
        'install': install_res,
        'mt5': mt5_res,
        'telethon': telethon_res,
        'systemd': systemd_res,
    }


@contextmanager
def _quick_install_lock(home: Path):
    if sys.platform == 'linux':
        import fcntl
        lock_path = home / '.forex-ai-first-install.lock'
        fd = os.open(lock_path, os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
        with os.fdopen(fd, 'a', encoding='utf-8') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            yield
        return
    raise RuntimeError('QUICK_INSTALL_LINUX_REQUIRED')


def quick_install(*, archive: Path, checksum: Path, tag: str, sha: str, home: Path,
                  with_mt5: bool = True, with_telethon: bool = True, with_systemd: bool = True) -> dict:
    """First install only; use the same edition, layout and bootstrap for both artifacts."""
    scripts = Path(__file__).resolve().parent
    for directory in (scripts, scripts.parent / 'src'):
        if directory.is_dir() and str(directory) not in sys.path:
            sys.path.insert(0, str(directory))
    if __package__:
        from .ci_release import verify as verify_archive
    else:
        from ci_release import verify as verify_archive
    app = home / 'apps' / 'forex-ai'
    venv = home / '.venvs' / 'forex-ai-runtime'
    config = home / '.config' / 'forex-ai'
    data = home / '.local' / 'share' / 'forex-ai'
    with _quick_install_lock(home):
        existing = [app, venv, data / 'forex.db',
                    app.with_name('forex-ai-owner') / 'current', app.with_name('forex-ai-monitor') / 'current',
                    *(home / name / 'current' for name in ('forex-ai', 'forex-ai-owner', 'forex-ai-monitor'))]
        if any(os.path.lexists(path) for path in existing):
            raise ValueError('QUICK_INSTALL_EXISTING_INSTALLATION_USE_UPDATE_RUNBOOK')
        with tempfile.TemporaryDirectory(prefix='fx-ai-first-install-') as temp:
            source = Path(temp) / 'verified'
            artifact = verify_archive(archive, checksum, tag, sha, source)
            channel = _read_update_channel(source, required=True)
            if channel not in (
                {'schema_version': 1, 'edition': 'public', 'repository': 'SlncTrZ/FX-AI-Public', 'requires_token': False},
                {'schema_version': 1, 'edition': 'private-full', 'repository': 'SlncTrZ/FX-AI', 'requires_token': True},
            ):
                raise ValueError('QUICK_INSTALL_ARTIFACT_EDITION_INVALID')
            existing_channel = config / _UPDATE_CHANNEL_FILE
            if os.path.lexists(existing_channel) and (existing_channel.is_symlink()
                    or _read_update_channel(source, required=True, config_dir=config) != channel):
                raise ValueError('QUICK_INSTALL_CONFIG_EDITION_MISMATCH')
            result = bootstrap(
                source_root=source, app_root=app, runtime_venv=venv, config_dir=config, data_dir=data,
                prebuilt_ui_dir=source / 'dashboard/ui/dist', wheel_path=Path(artifact['wheel']),
                release_layout=True, seal_in_venv=True,
                with_mt5=with_mt5, with_telethon=with_telethon, with_systemd=with_systemd,
            )
            if 'next_step' in result.get('telethon', {}):
                result['telethon']['next_step'] = f'{_venv_python_path(venv)} {app / "current/scripts/setup_telethon.py"}'
            return result


def status(*, app_root: Path, runtime_venv: Path,
           config_dir: Path | None = None,
           data_dir: Path | None = None) -> dict:
    """Audit installed state, configuration completeness, and safety controls."""
    app_root = Path(os.path.abspath(os.path.expanduser(str(app_root))))
    python = _validate_managed_venv(runtime_venv)

    cfg_root = Path(os.path.abspath(os.path.expanduser(str(config_dir)))) if config_dir else (app_root / 'config')
    dt_root = Path(os.path.abspath(os.path.expanduser(str(data_dir)))) if data_dir else (app_root / 'data')

    missing = [name for name in SEED_CONFIG_FILES if not (cfg_root / name).is_file()]
    db_path = dt_root / 'forex.db'

    controls = {'armed': None, 'kill_switch': None, 'maintenance_mode': None,
                'source': 'trading_control_state'}
    if db_path.is_file():
        con = sqlite3.connect(db_path.as_uri() + '?mode=ro', uri=True)
        try:
            row = con.execute('SELECT armed, kill_switch, maintenance_mode, arm_expires_at_utc, reason '
                              'FROM trading_control_state WHERE singleton=1').fetchone()
            if row:
                controls.update(armed=row[0], kill_switch=row[1], maintenance_mode=row[2],
                                arm_expires_at_utc=row[3], reason=row[4])
        except sqlite3.DatabaseError:
            pass  # Incomplete/corrupt schema is never evidence of safe controls.
        finally:
            con.close()
    safe_controls = controls['armed'] == 0 and controls['kill_switch'] == 1

    overall = 'HEALTHY'
    if missing or not db_path.is_file() or controls['armed'] is None:
        overall = 'INCOMPLETE'

    return {
        'status': overall,
        'app_root': str(app_root),
        'runtime_python': str(python),
        'missing_configs': missing,
        'database_exists': db_path.is_file(),
        'controls': controls,
        'safe_controls_observed': safe_controls,
        'operator_state_preserved': True,
    }


def recover(*, source_root: Path, app_root: Path, runtime_venv: Path) -> dict:
    """Recover an incomplete installation by restoring missing assets without overwriting user data."""
    source_root = Path(os.path.abspath(os.path.expanduser(str(source_root))))
    app_root = Path(os.path.abspath(os.path.expanduser(str(app_root))))
    _validate_managed_venv(runtime_venv)

    config_dir = app_root / 'config'
    config_dir.mkdir(parents=True, exist_ok=True)

    restored: list[str] = []
    for name in SEED_CONFIG_FILES:
        target = config_dir / name
        if not target.is_file():
            origin = source_root / 'config' / name
            target.write_bytes(origin.read_bytes())
            restored.append(name)

    receipt_path = app_root / 'install-receipt.json'
    current_receipt = {}
    if receipt_path.is_file():
        try:
            current_receipt = json.loads(receipt_path.read_text(encoding='utf-8'))
        except Exception:
            pass

    current_receipt['status'] = 'RECOVERED'
    current_receipt['restored_configs'] = restored
    receipt_path.write_text(json.dumps(current_receipt, indent=2) + '\n', encoding='utf-8')

    return {
        'status': 'RECOVERED',
        'app_root': str(app_root),
        'restored_configs': restored,
    }


def stage(*, source_root: Path, stage_root: Path, runtime_venv: Path,
          disposable: bool = False) -> dict:
    source_root = Path(source_root).absolute()
    stage_root = Path(stage_root).absolute()
    runtime_venv = Path(runtime_venv).absolute()
    if not disposable:
        raise ValueError('DISPOSABLE_STAGE_REQUIRED')
    if stage_root.resolve().is_relative_to(source_root.resolve()) or source_root.resolve().is_relative_to(stage_root.resolve()):
        raise ValueError('STAGE_OVERLAPS_SOURCE')
    for path in (stage_root, stage_root / 'config', stage_root / 'units', stage_root / 'staging-receipt.json'):
        if any(p.is_symlink() or (hasattr(p, 'is_junction') and p.is_junction()) for p in (path, *path.parents)):
            raise ValueError('SYMLINK_STAGE_PATH')
    python = runtime_venv / ('Scripts/python.exe' if os.name == 'nt' else 'bin/python')
    if not (runtime_venv / 'pyvenv.cfg').is_file() or not python.is_file():
        raise ValueError('MANAGED_VENV_REQUIRED')
    inputs = [(source_root / 'config' / name, stage_root / 'config' / name)
              for name in SEED_CONFIG_FILES]
    inputs += [(source_root / 'deploy' / name, stage_root / 'units' / name)
               for name in STAGED_UNIT_ALLOWLIST]
    # Read every required input before starting; no silent missing-asset success.
    contents = [(target, origin.read_bytes()) for origin, target in inputs]
    seeded, units = [], []
    (stage_root / 'staging-receipt.json').unlink(missing_ok=True)
    for target, content in contents:
        target.parent.mkdir(parents=True, exist_ok=True)
        if _seed_once(target, content) and target.parent.name == 'config':
            seeded.append(target.name)
        if target.parent.name == 'units':
            units.append(target.name)
    result = dict(status='STAGED_ONLY', runtime_python=str(python),
                  seeded_configs=seeded, staged_units=units,
                  enabled_units=[], started_units=[], database_touched=False)
    (stage_root / 'staging-receipt.json').write_text(json.dumps(result, indent=2) + '\n')
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=['stage', 'install', 'bootstrap', 'quick-install', 'verify', 'status', 'recover'])
    parser.add_argument('--source-root', type=Path)
    parser.add_argument('--stage-root', type=Path)
    parser.add_argument('--app-root', type=Path)
    parser.add_argument('--runtime-venv', type=Path)
    parser.add_argument('--prebuilt-ui-dir', type=Path)
    parser.add_argument('--config-dir', type=Path)
    parser.add_argument('--data-dir', type=Path)
    parser.add_argument('--wheel-path', type=Path)
    parser.add_argument('--archive', type=Path)
    parser.add_argument('--checksum', type=Path)
    parser.add_argument('--tag')
    parser.add_argument('--sha')
    parser.add_argument('--skip-mt5', action='store_true')
    parser.add_argument('--skip-telethon', action='store_true')
    parser.add_argument('--skip-systemd', action='store_true')
    parser.add_argument('--daemon-workers', dest='daemon_workers', action='store_true', default=True,
                        help='install daemon drop-ins for candidate-scan and execute-pending (default: True)')
    parser.add_argument('--no-daemon-workers', dest='daemon_workers', action='store_false',
                        help='do not install daemon drop-ins; keep timer-based workers')
    parser.add_argument('--mt5-wait-seconds', type=int, default=20)
    parser.add_argument('--release-layout', action='store_true',
                        help='bootstrap the updater-compatible release layout: install under '
                             '<app-root>/releases/<id> and expose <runtime-venv> as the stable '
                             'managed-venv alias (default: direct/flat app tree)')
    parser.add_argument('--disposable', action='store_true',
                        help='acknowledge that stage-root is a disposable artifact directory')
    args = parser.parse_args()

    if args.action == 'quick-install':
        if sys.platform != 'linux' or sys.version_info[:2] != (3, 12) or os.geteuid() == 0:
            parser.error('quick-install requires Linux, Python 3.12 and an unprivileged service user')
        if not all((args.archive, args.checksum, args.tag, args.sha)):
            parser.error('quick-install requires --archive, --checksum, --tag and --sha')
        if any((args.source_root, args.stage_root, args.app_root, args.runtime_venv, args.prebuilt_ui_dir,
                args.config_dir, args.data_dir, args.wheel_path, args.release_layout, args.disposable,
                not args.daemon_workers, args.mt5_wait_seconds != 20)):
            parser.error('quick-install uses the standard release layout; use bootstrap for custom paths or options')
        result = quick_install(archive=args.archive, checksum=args.checksum, tag=args.tag, sha=args.sha,
                               home=Path.home(), with_mt5=not args.skip_mt5,
                               with_telethon=not args.skip_telethon, with_systemd=not args.skip_systemd)
        print(json.dumps(result))
        sys.exit({'OPERATIONAL': 0, 'INSTALLED': 2, 'PARTIAL': 3}[result['status']])
    if not args.runtime_venv:
        parser.error('--runtime-venv is required')

    if args.action == 'stage':
        if not args.source_root or not args.stage_root:
            parser.error("--source-root and --stage-root are required for 'stage'")
        print(json.dumps(stage(source_root=args.source_root, stage_root=args.stage_root,
                               runtime_venv=args.runtime_venv, disposable=args.disposable)))
    elif args.action == 'install':
        if not args.source_root or not args.app_root:
            parser.error("--source-root and --app-root are required for 'install'")
        print(json.dumps(install(source_root=args.source_root, app_root=args.app_root,
                                 runtime_venv=args.runtime_venv,
                                 prebuilt_ui_dir=args.prebuilt_ui_dir,
                                 config_dir=args.config_dir,
                                 data_dir=args.data_dir)))
    elif args.action == 'bootstrap':
        if not args.source_root or not args.app_root:
            parser.error("--source-root and --app-root are required for 'bootstrap'")
        result = bootstrap(source_root=args.source_root, app_root=args.app_root,
                           runtime_venv=args.runtime_venv,
                           prebuilt_ui_dir=args.prebuilt_ui_dir,
                           config_dir=args.config_dir,
                           data_dir=args.data_dir,
                           wheel_path=args.wheel_path,
                           with_mt5=not args.skip_mt5,
                           with_telethon=not args.skip_telethon,
                           with_systemd=not args.skip_systemd,
                           mt5_wait_seconds=args.mt5_wait_seconds,
                           daemon_workers=args.daemon_workers,
                           release_layout=args.release_layout, seal_in_venv=args.release_layout)
        print(json.dumps(result))
        # Distinct exit codes (PLAT-M06): 0 OPERATIONAL, 2 INSTALLED, 3 PARTIAL.
        sys.exit({'OPERATIONAL': 0, 'INSTALLED': 2, 'PARTIAL': 3}[result['status']])
    elif args.action == 'verify':
        if not args.source_root or not args.app_root:
            parser.error("--source-root and --app-root are required for 'verify'")
        result = verify(source_root=args.source_root, app_root=args.app_root,
                        runtime_venv=args.runtime_venv,
                        config_dir=args.config_dir,
                        data_dir=args.data_dir)
        print(json.dumps(result))
        sys.exit(0 if result['status'] == 'VERIFIED' else 2)
    elif args.action == 'status':
        if not args.app_root:
            parser.error("--app-root is required for 'status'")
        print(json.dumps(status(app_root=args.app_root, runtime_venv=args.runtime_venv,
                                config_dir=args.config_dir, data_dir=args.data_dir)))
    elif args.action == 'recover':
        if not args.source_root or not args.app_root:
            parser.error("--source-root and --app-root are required for 'recover'")
        print(json.dumps(recover(source_root=args.source_root, app_root=args.app_root,
                                 runtime_venv=args.runtime_venv)))


if __name__ == '__main__':
    main()
