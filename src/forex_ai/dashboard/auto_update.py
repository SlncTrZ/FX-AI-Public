"""Owner Auto-Update & Update-Now Control — Public (token-free) and Private editions.
Wing: dashboard | Topic: auto_update | Updated: 2026-12-10 15:45
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any

from forex_ai.config import PROJECT_ROOT
from forex_ai.dashboard.setup_v2 import SetupDenied
from forex_ai.journal.db import log_audit_event
from forex_ai.release_identity import cutover_marker

AUTO_UPDATE_SERVICE = "fx-ai-auto-update.service"
AUTO_UPDATE_TIMER = "fx-ai-auto-update.timer"
MANUAL_UPDATE_SERVICE = "fx-ai-update-now.service"
TOKEN_FILENAME = "github-release-token"
DEFAULT_SCHEDULE = "Sun 03:00 Asia/Ho_Chi_Minh"
PUBLIC_REPO = "SlncTrZ/FX-AI-Public"


def _default_runner(args: list[str], timeout: float) -> subprocess.CompletedProcess[str]:
    return subprocess.run(args, capture_output=True, text=True, timeout=timeout, check=False)


def _parse_kv(output: str) -> dict[str, str]:
    parsed: dict[str, str] = {}
    for line in output.splitlines():
        if "=" in line:
            key, _, value = line.partition("=")
            parsed[key.strip()] = value.strip()
    return parsed


def _atomic_write_unit(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary: Path | None = None
    try:
        with NamedTemporaryFile(mode="wb", dir=path.parent, prefix=f".{path.name}.", delete=False) as tmp:
            temporary = Path(tmp.name)
            os.chmod(temporary, 0o644)
            tmp.write(data)
            tmp.flush()
            os.fsync(tmp.fileno())
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _resolve_paths(
    home: Path | None,
    config_dir: Path | None,
    deploy_dir: Path | None,
) -> tuple[Path, Path, Path, Path, Path]:
    resolved_home = (home or Path(os.environ.get("FOREX_AI_HOME", Path.home()))).expanduser()
    resolved_cfg = (
        config_dir or Path(os.environ.get("FOREX_AI_CONFIG_DIR", resolved_home / ".config/forex-ai"))
    ).expanduser()
    runtime_root = Path(os.environ.get("FOREX_AI_RUNTIME_ROOT", resolved_home / "apps/forex-ai")).expanduser()
    active_root = runtime_root / "current"
    current_deploy = active_root / "deploy"
    if deploy_dir is not None:
        resolved_deploy = deploy_dir
    elif current_deploy.is_dir():
        resolved_deploy = current_deploy
    else:
        resolved_deploy = PROJECT_ROOT / "deploy"
    systemd_dir = resolved_home / ".config/systemd/user"
    return resolved_home, resolved_cfg, resolved_deploy, systemd_dir, active_root


def _read_channel(active_root: Path, deploy_dir: Path) -> dict[str, Any]:
    candidates = [active_root / "config/update-channel.json", deploy_dir.parent / "config/update-channel.json", PROJECT_ROOT / "config/update-channel.json"]
    channel: dict[str, Any] = {
        "edition": "public",
        "repository": PUBLIC_REPO,
        "requires_token": False,
    }
    for path in candidates:
        try:
            if path.is_file() and not path.is_symlink():
                raw = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(raw, dict) and isinstance(raw.get("repository"), str) and raw["repository"].strip():
                    channel = {
                        "edition": str(raw.get("edition") or "public"),
                        "repository": raw["repository"].strip(),
                        "requires_token": bool(raw.get("requires_token", False)),
                    }
                    break
        except (OSError, ValueError):
            continue
    override = os.environ.get("FOREX_AI_UPDATE_REPO", "").strip()
    if override:
        channel["repository"] = override
        if override.lower() == PUBLIC_REPO.lower():
            channel["requires_token"] = False
    return channel


def _read_token_value(config_dir: Path) -> str | None:
    """Read optional token internally for server-side HTTPS lookup; NEVER return to caller."""
    token_path = config_dir / TOKEN_FILENAME
    try:
        if token_path.is_symlink() or not token_path.is_file():
            return None
        stat = token_path.stat()
        if os.name != "nt" and (stat.st_mode & 0o077) != 0:
            return None
        if not 1 <= stat.st_size <= 4100:
            return None
        value = token_path.read_text(encoding="utf-8").strip()
        if value and len(value) <= 4096 and not any(ch.isspace() for ch in value):
            return value
    except (OSError, UnicodeError):
        return None
    return None


def _active_bundle_meta(active_root: Path) -> tuple[str | None, bool]:
    """Return (active_release_tag, has_local_hotfix)."""
    bundle_file = active_root / "release_bundle.json"
    try:
        if bundle_file.is_file():
            data = json.loads(bundle_file.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                tag = data.get("release_tag")
                return (str(tag) if isinstance(tag, str) else None), (data.get("local_hotfix") is not None)
    except (OSError, ValueError):
        return None, True
    return None, False


def _read_last_update_receipt(home: Path) -> dict[str, Any] | None:
    path = home / ".local/state/forex-ai/last-auto-update.json"
    try:
        if path.is_file() and not path.is_symlink() and path.stat().st_size <= 8192:
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return {
                    k: data.get(k)
                    for k in ("status", "tag", "release_id", "reason", "recorded_at_utc")
                    if k in data
                }
    except (OSError, ValueError):
        pass
    return None


def _provision_units(systemd_dir: Path, resolved_deploy: Path, unit_names: tuple[str, ...]) -> None:
    for name in unit_names:
        dest = systemd_dir / name
        if dest.is_symlink():
            raise SetupDenied("AUTO_UPDATE_UNIT_SYMLINK_FORBIDDEN", 409)
        src = resolved_deploy / name
        if src.is_file() and not src.is_symlink():
            new_bytes = src.read_bytes()
            if not dest.is_file() or dest.read_bytes() != new_bytes:
                _atomic_write_unit(dest, new_bytes)
        elif not dest.is_file():
            raise SetupDenied("AUTO_UPDATE_UNITS_MISSING", 503)


def read_auto_update_status(
    *,
    home: Path | None = None,
    config_dir: Path | None = None,
    deploy_dir: Path | None = None,
    runner: Callable[[list[str], float], subprocess.CompletedProcess[str]] | None = None,
    os_name: str | None = None,
    timeout: float = 5.0,
) -> dict[str, Any]:
    effective_os = os_name if os_name is not None else os.name
    resolved_home, resolved_cfg, resolved_deploy, systemd_dir, active_root = _resolve_paths(home, config_dir, deploy_dir)
    run_cmd = runner or _default_runner
    has_systemctl = effective_os != "nt" and (runner is not None or shutil.which("systemctl") is not None)

    channel = _read_channel(active_root, resolved_deploy)
    token_ok = _read_token_value(resolved_cfg) is not None
    required_units = (AUTO_UPDATE_SERVICE, AUTO_UPDATE_TIMER)
    shipped_ok = all(
        (resolved_deploy / name).is_file() and not (resolved_deploy / name).is_symlink()
        for name in required_units
    )
    provisioned = all(
        (systemd_dir / name).is_file() and not (systemd_dir / name).is_symlink()
        for name in required_units
    )
    fenced = cutover_marker(resolved_home).exists()
    active_tag, hotfix = _active_bundle_meta(active_root)

    timer_active = "unavailable"
    timer_enabled = "unavailable"
    next_elapse: str | None = None
    service_active = "unavailable"
    manual_active = "inactive"
    last_result: str | None = None
    last_change: str | None = None

    if has_systemctl:
        try:
            tmr = run_cmd(
                [
                    "systemctl", "--user", "show", AUTO_UPDATE_TIMER,
                    "-p", "LoadState", "-p", "ActiveState", "-p", "UnitFileState",
                    "-p", "NextElapseUSecRealtime", "--no-pager",
                ],
                timeout,
            )
            if getattr(tmr, "returncode", 1) == 0:
                tmr_kv = _parse_kv(tmr.stdout or "")
                if tmr_kv.get("LoadState", "not-found") == "not-found":
                    timer_active = "inactive"
                    timer_enabled = "not-found"
                else:
                    timer_active = tmr_kv.get("ActiveState", "unknown")
                    timer_enabled = tmr_kv.get("UnitFileState", "unknown") or "unknown"
                    next_elapse = tmr_kv.get("NextElapseUSecRealtime") or None
        except (OSError, subprocess.SubprocessError, ValueError):
            timer_active = "unverified"
            timer_enabled = "unverified"

        for svc_name, is_manual in ((AUTO_UPDATE_SERVICE, False), (MANUAL_UPDATE_SERVICE, True)):
            try:
                svc = run_cmd(
                    [
                        "systemctl", "--user", "show", svc_name,
                        "-p", "LoadState", "-p", "ActiveState", "-p", "Result",
                        "-p", "StateChangeTimestamp", "--no-pager",
                    ],
                    timeout,
                )
                if getattr(svc, "returncode", 1) == 0:
                    svc_kv = _parse_kv(svc.stdout or "")
                    if svc_kv.get("LoadState") == "not-found":
                        state_val = "inactive"
                    else:
                        state_val = svc_kv.get("ActiveState", "unknown")
                        if not is_manual:
                            last_result = svc_kv.get("Result") or None
                            last_change = svc_kv.get("StateChangeTimestamp") or None
                    if is_manual:
                        manual_active = state_val
                    else:
                        service_active = state_val
            except (OSError, subprocess.SubprocessError, ValueError):
                if not is_manual:
                    service_active = "unverified"

    blockers: list[str] = []
    if not has_systemctl:
        blockers.append("AUTO_UPDATE_UNSUPPORTED_PLATFORM")
    if fenced:
        blockers.append("RELEASE_CUTOVER_IN_PROGRESS")
    if hotfix:
        blockers.append("SCHEDULED_ACTIVE_LOCAL_HOTFIX_REVIEW_REQUIRED")
    if not shipped_ok and not provisioned:
        blockers.append("AUTO_UPDATE_UNITS_MISSING")
    if channel["requires_token"] and not token_ok:
        blockers.append("GITHUB_RELEASE_TOKEN_MISSING")

    enabled = bool(has_systemctl and timer_active == "active" and timer_enabled == "enabled")
    updating_now = service_active in {"active", "activating"} or manual_active in {"active", "activating"}
    return {
        "supported": has_systemctl,
        "edition": channel["edition"],
        "repository": channel["repository"],
        "requires_token": channel["requires_token"],
        "active_tag": active_tag,
        "enabled": enabled,
        "updating_now": updating_now,
        "can_enable": len(blockers) == 0,
        "blockers": blockers,
        "schedule": DEFAULT_SCHEDULE,
        "timer_unit": AUTO_UPDATE_TIMER,
        "service_unit": AUTO_UPDATE_SERVICE,
        "timer_active": timer_active,
        "timer_enabled": timer_enabled,
        "next_elapse": next_elapse,
        "service_active": service_active,
        "manual_service_active": manual_active,
        "last_result": last_result,
        "last_change": last_change,
        "last_receipt": _read_last_update_receipt(resolved_home),
        "unit_provisioned": provisioned,
        "token_configured": token_ok,
        "demo_only": True,
        "observed_at": datetime.now(UTC).isoformat(),
    }


def apply_auto_update(
    request: Mapping[str, Any],
    *,
    db_path: Path | None = None,
    home: Path | None = None,
    config_dir: Path | None = None,
    deploy_dir: Path | None = None,
    runner: Callable[[list[str], float], subprocess.CompletedProcess[str]] | None = None,
    remote_checker: Callable[[str, str | None], dict[str, Any]] | None = None,
    os_name: str | None = None,
    timeout: float = 15.0,
) -> dict[str, Any]:
    """Toggle weekly auto-update or trigger an immediate non-blocking UPDATE NOW run."""
    if not isinstance(request, Mapping):
        raise SetupDenied("AUTO_UPDATE_REQUEST_INVALID", 400)
    is_toggle = set(request) == {"enabled"} and type(request.get("enabled")) is bool
    is_action = set(request) == {"action"} and request.get("action") in {"run_now", "check"}
    if not (is_toggle or is_action):
        raise SetupDenied("AUTO_UPDATE_REQUEST_INVALID", 400)

    effective_os = os_name if os_name is not None else os.name
    resolved_home, resolved_cfg, resolved_deploy, systemd_dir, active_root = _resolve_paths(home, config_dir, deploy_dir)
    run_cmd = runner or _default_runner

    if effective_os == "nt" or (runner is None and shutil.which("systemctl") is None):
        raise SetupDenied("AUTO_UPDATE_UNSUPPORTED_PLATFORM", 409)

    before = read_auto_update_status(
        home=resolved_home, config_dir=resolved_cfg, deploy_dir=resolved_deploy,
        runner=run_cmd, os_name=effective_os,
    )

    if is_action:
        action = str(request["action"])
        if cutover_marker(resolved_home).exists():
            raise SetupDenied("RELEASE_CUTOVER_IN_PROGRESS", 503)
        if before["updating_now"]:
            raise SetupDenied("UPDATE_ALREADY_IN_PROGRESS", 409)
        active_tag, hotfix = _active_bundle_meta(active_root)
        if hotfix:
            raise SetupDenied("SCHEDULED_ACTIVE_LOCAL_HOTFIX_REVIEW_REQUIRED", 409)
        token_val = _read_token_value(resolved_cfg)
        if before["requires_token"] and not token_val:
            raise SetupDenied("GITHUB_RELEASE_TOKEN_MISSING", 409)

        from scripts.scheduled_update import UpdateBlocked, check_remote_release
        from scripts.scheduled_update import version as parse_ver

        check_fn = remote_checker or (lambda repo, tok: check_remote_release(repo, tok, timeout=10.0))
        try:
            remote = check_fn(before["repository"], token_val)
        except UpdateBlocked as exc:
            raise SetupDenied(str(exc), 503) from None

        latest_tag = str(remote["tag"])
        if active_tag is None and action == "run_now":
            raise SetupDenied("SCHEDULED_ACTIVE_BUNDLE_UNVERIFIED", 409)
        update_available = bool(active_tag is not None and parse_ver(latest_tag) > parse_ver(active_tag))

        if action == "check" or not update_available:
            return {
                "status": "UPDATE_AVAILABLE" if update_available else "UP_TO_DATE",
                "latest_tag": latest_tag,
                "update_available": update_available,
                **before,
            }

        _provision_units(systemd_dir, resolved_deploy, (AUTO_UPDATE_SERVICE, AUTO_UPDATE_TIMER, MANUAL_UPDATE_SERVICE))
        reload_proc = run_cmd(["systemctl", "--user", "daemon-reload"], timeout)
        if getattr(reload_proc, "returncode", 1) != 0:
            raise SetupDenied("AUTO_UPDATE_DAEMON_RELOAD_FAILED", 503)
        started_after = datetime.now(UTC).isoformat()
        start_proc = run_cmd(["systemctl", "--user", "start", "--no-block", MANUAL_UPDATE_SERVICE], timeout)
        if getattr(start_proc, "returncode", 1) != 0:
            raise SetupDenied("AUTO_UPDATE_START_FAILED", 503)

        if db_path is not None and Path(db_path).is_file():
            log_audit_event(
                Path(db_path),
                event_type="OWNER_MANUAL_UPDATE_TRIGGERED",
                source="owner_auto_update",
                payload={
                    "repository": before["repository"],
                    "from_tag": active_tag,
                    "target_tag": latest_tag,
                    "actor": "owner_dashboard",
                },
            )
        after_now = read_auto_update_status(
            home=resolved_home, config_dir=resolved_cfg, deploy_dir=resolved_deploy,
            runner=run_cmd, os_name=effective_os,
        )
        return {
            "status": "UPDATE_STARTED",
            "latest_tag": latest_tag,
            "target_tag": latest_tag,
            "started_after_utc": started_after,
            "update_available": True,
            **after_now,
            "updating_now": True,
        }

    desired = bool(request["enabled"])
    if desired:
        if cutover_marker(resolved_home).exists():
            raise SetupDenied("RELEASE_CUTOVER_IN_PROGRESS", 503)
        _, hotfix = _active_bundle_meta(active_root)
        if hotfix:
            raise SetupDenied("SCHEDULED_ACTIVE_LOCAL_HOTFIX_REVIEW_REQUIRED", 409)
        if before["requires_token"] and not before["token_configured"]:
            raise SetupDenied("GITHUB_RELEASE_TOKEN_MISSING", 409)
        _provision_units(systemd_dir, resolved_deploy, (AUTO_UPDATE_SERVICE, AUTO_UPDATE_TIMER))
        reload_proc = run_cmd(["systemctl", "--user", "daemon-reload"], timeout)
        if getattr(reload_proc, "returncode", 1) != 0:
            raise SetupDenied("AUTO_UPDATE_DAEMON_RELOAD_FAILED", 503)
        enable_proc = run_cmd(["systemctl", "--user", "enable", "--now", AUTO_UPDATE_TIMER], timeout)
        if getattr(enable_proc, "returncode", 1) != 0:
            raise SetupDenied("AUTO_UPDATE_ENABLE_FAILED", 503)
    else:
        if before["unit_provisioned"] or before["timer_active"] == "active" or before["timer_enabled"] == "enabled":
            disable_proc = run_cmd(["systemctl", "--user", "disable", "--now", AUTO_UPDATE_TIMER], timeout)
            if getattr(disable_proc, "returncode", 1) != 0:
                raise SetupDenied("AUTO_UPDATE_DISABLE_FAILED", 503)

    after = read_auto_update_status(
        home=resolved_home, config_dir=resolved_cfg, deploy_dir=resolved_deploy,
        runner=run_cmd, os_name=effective_os,
    )
    if desired and not after["enabled"]:
        raise SetupDenied("STATE_MISMATCH_AFTER_ACTION", 503)
    if not desired and (after["timer_active"] == "active" or after["timer_enabled"] == "enabled"):
        raise SetupDenied("STATE_MISMATCH_AFTER_ACTION", 503)

    if db_path is not None and Path(db_path).is_file():
        log_audit_event(
            Path(db_path),
            event_type="OWNER_AUTO_UPDATE_CONTROL",
            source="owner_auto_update",
            payload={
                "enabled": desired,
                "before_enabled": before["enabled"],
                "after_enabled": after["enabled"],
                "repository": after["repository"],
                "timer_unit": AUTO_UPDATE_TIMER,
                "actor": "owner_dashboard",
            },
        )

    return {
        "status": "APPLIED",
        **after,
    }
