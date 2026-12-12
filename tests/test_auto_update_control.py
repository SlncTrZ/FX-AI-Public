"""Tests for Owner Auto-Update toggle & UPDATE NOW (/api/owner/auto-update & 09 / OWNER CONTROLS).
Wing: tests | Topic: auto_update_control | Updated: 2026-12-10 15:52
"""
from __future__ import annotations

import json
import subprocess
import sys
from datetime import datetime
from pathlib import Path

import pytest

from forex_ai.dashboard.auto_update import (
    AUTO_UPDATE_SERVICE,
    AUTO_UPDATE_TIMER,
    MANUAL_UPDATE_SERVICE,
    TOKEN_FILENAME,
    apply_auto_update,
    read_auto_update_status,
)
from forex_ai.dashboard.setup_v2 import SetupDenied
from forex_ai.journal.db import initialize, session
from forex_ai.release_identity import VERSIONED_ACTIONS, cutover_marker
from scripts import lan_gateway, owner_gateway


class _FakeSystemctl:
    def __init__(self) -> None:
        self.calls: list[list[str]] = []
        self.timer_loaded = False
        self.timer_active = "inactive"
        self.timer_enabled = "disabled"
        self.service_active = "inactive"
        self.manual_active = "inactive"

    def __call__(self, args: list[str], timeout: float) -> subprocess.CompletedProcess[str]:
        self.calls.append(list(args))
        action = args[2]
        if action == "daemon-reload":
            self.timer_loaded = True
            return subprocess.CompletedProcess(args, 0, stdout="", stderr="")
        if action == "enable":
            self.timer_loaded = True
            self.timer_enabled = "enabled"
            if "--now" in args:
                self.timer_active = "active"
            return subprocess.CompletedProcess(args, 0, stdout="", stderr="")
        if action == "disable":
            self.timer_enabled = "disabled"
            if "--now" in args:
                self.timer_active = "inactive"
            return subprocess.CompletedProcess(args, 0, stdout="", stderr="")
        if action == "start":
            if MANUAL_UPDATE_SERVICE in args:
                self.manual_active = "activating"
            return subprocess.CompletedProcess(args, 0, stdout="", stderr="")
        if action == "show":
            unit = args[3]
            if unit == AUTO_UPDATE_TIMER:
                if not self.timer_loaded:
                    out = "LoadState=not-found\nActiveState=inactive\nUnitFileState=\nNextElapseUSecRealtime=\n"
                else:
                    out = (
                        f"LoadState=loaded\nActiveState={self.timer_active}\n"
                        f"UnitFileState={self.timer_enabled}\n"
                        "NextElapseUSecRealtime=Sun 2026-12-13 03:00:00 +07\n"
                    )
                return subprocess.CompletedProcess(args, 0, stdout=out, stderr="")
            if unit == AUTO_UPDATE_SERVICE:
                out = (
                    f"LoadState={'loaded' if self.timer_loaded else 'not-found'}\n"
                    f"ActiveState={self.service_active}\nResult=success\nStateChangeTimestamp=\n"
                )
                return subprocess.CompletedProcess(args, 0, stdout=out, stderr="")
            if unit == MANUAL_UPDATE_SERVICE:
                out = (
                    f"LoadState={'loaded' if self.timer_loaded else 'not-found'}\n"
                    f"ActiveState={self.manual_active}\nResult=success\nStateChangeTimestamp=\n"
                )
                return subprocess.CompletedProcess(args, 0, stdout=out, stderr="")
        raise AssertionError(f"Unexpected systemctl call: {args}")


def _seed_bundle(base: Path, *, edition: str, repository: str, requires_token: bool, tag: str = "v0.3.14") -> Path:
    deploy_dir = base / "deploy"
    config_dir = base / "config"
    deploy_dir.mkdir(parents=True, exist_ok=True)
    config_dir.mkdir(parents=True, exist_ok=True)
    (deploy_dir / AUTO_UPDATE_SERVICE).write_text("[Unit]\nDescription=auto update\n", encoding="utf-8")
    (deploy_dir / AUTO_UPDATE_TIMER).write_text("[Timer]\nOnCalendar=Sun *-*-* 03:00:00 Asia/Ho_Chi_Minh\n", encoding="utf-8")
    (deploy_dir / MANUAL_UPDATE_SERVICE).write_text("[Service]\nExecStart=scheduled_update.py --manual\n", encoding="utf-8")
    (config_dir / "update-channel.json").write_text(
        json.dumps({
            "schema_version": 1,
            "edition": edition,
            "repository": repository,
            "requires_token": requires_token,
        }),
        encoding="utf-8",
    )
    (base / "release_bundle.json").write_text(json.dumps({"release_tag": tag}), encoding="utf-8")
    return deploy_dir


def test_auto_update_route_security_boundaries():
    assert "/api/owner/auto-update" in VERSIONED_ACTIONS
    assert "/api/owner/auto-update" in owner_gateway.OWNER_SETUP_READ
    assert "/api/owner/auto-update" in owner_gateway.OWNER_SETUP_WRITE
    assert "/api/owner/auto-update" in owner_gateway.CONTROL_ROUTES
    assert "/api/owner/auto-update" not in lan_gateway.READ_API


def test_dashboard_entrypoint_can_check_release_from_outside_checkout(tmp_path):
    entrypoint = Path(__file__).resolve().parents[1] / "scripts" / "run_dashboard.py"
    result = subprocess.run(
        [sys.executable, "-I", "-B", "-c",
         "import runpy, sys; runpy.run_path(sys.argv[1]); from scripts.scheduled_update import check_remote_release",
         str(entrypoint)],
        cwd=tmp_path, capture_output=True, text=True, timeout=15, check=False,
    )
    assert result.returncode == 0, result.stderr


def test_public_edition_works_without_any_token_including_update_now(tmp_path):
    """Ordinary users on SlncTrZ/FX-AI-Public can toggle AUTO UPDATE and click UPDATE NOW with zero token."""
    home = tmp_path / "home"
    cfg_dir = home / ".config/forex-ai"
    current = home / "apps/forex-ai/current"
    db = tmp_path / "forex.db"
    initialize(db)
    cfg_dir.mkdir(parents=True)
    deploy_dir = _seed_bundle(current, edition="public", repository="SlncTrZ/FX-AI-Public", requires_token=False, tag="v0.3.14")
    ctl = _FakeSystemctl()

    status = read_auto_update_status(home=home, config_dir=cfg_dir, deploy_dir=deploy_dir, runner=ctl, os_name="posix")
    assert status["edition"] == "public"
    assert status["repository"] == "SlncTrZ/FX-AI-Public"
    assert status["requires_token"] is False
    assert status["token_configured"] is False
    assert status["can_enable"] is True
    assert status["blockers"] == []

    # Enable weekly schedule with ZERO token file
    enabled = apply_auto_update(
        {"enabled": True}, db_path=db, home=home, config_dir=cfg_dir,
        deploy_dir=deploy_dir, runner=ctl, os_name="posix",
    )
    assert enabled["enabled"] is True

    # UPDATE NOW when already on latest -> UP_TO_DATE without spawning systemd service
    up_to_date = apply_auto_update(
        {"action": "run_now"}, db_path=db, home=home, config_dir=cfg_dir,
        deploy_dir=deploy_dir, runner=ctl,
        remote_checker=lambda repo, tok: {"tag": "v0.3.14", "sha": "a" * 40},
        os_name="posix",
    )
    assert up_to_date["status"] == "UP_TO_DATE"
    assert up_to_date["update_available"] is False
    assert not any(c[2] == "start" and MANUAL_UPDATE_SERVICE in c for c in ctl.calls)

    # UPDATE NOW when v0.3.15 is published -> provisions fx-ai-update-now.service & starts non-blocking
    started = apply_auto_update(
        {"action": "run_now"}, db_path=db, home=home, config_dir=cfg_dir,
        deploy_dir=deploy_dir, runner=ctl,
        remote_checker=lambda repo, tok: {"tag": "v0.3.15", "sha": "b" * 40},
        os_name="posix",
    )
    assert started["status"] == "UPDATE_STARTED"
    assert started["target_tag"] == "v0.3.15"
    assert datetime.fromisoformat(started["started_after_utc"]) <= datetime.fromisoformat(started["observed_at"])
    assert started["updating_now"] is True
    assert (home / ".config/systemd/user" / MANUAL_UPDATE_SERVICE).is_file()
    assert ["systemctl", "--user", "start", "--no-block", MANUAL_UPDATE_SERVICE] in ctl.calls


def test_private_edition_requires_token_and_never_exposes_secret_bytes(tmp_path):
    home = tmp_path / "home"
    cfg_dir = home / ".config/forex-ai"
    current = home / "apps/forex-ai/current"
    db = tmp_path / "forex.db"
    initialize(db)
    cfg_dir.mkdir(parents=True)
    deploy_dir = _seed_bundle(current, edition="private-full", repository="SlncTrZ/FX-AI", requires_token=True)
    ctl = _FakeSystemctl()

    initial = read_auto_update_status(home=home, config_dir=cfg_dir, deploy_dir=deploy_dir, runner=ctl, os_name="posix")
    assert initial["can_enable"] is False
    assert "GITHUB_RELEASE_TOKEN_MISSING" in initial["blockers"]

    with pytest.raises(SetupDenied, match="GITHUB_RELEASE_TOKEN_MISSING"):
        apply_auto_update(
            {"enabled": True}, db_path=db, home=home, config_dir=cfg_dir,
            deploy_dir=deploy_dir, runner=ctl, os_name="posix",
        )

    secret_value = "ghp_SyntheticUnitFixtureTokenNeverLeak999"
    token_file = cfg_dir / TOKEN_FILENAME
    token_file.write_text(secret_value + "\n", encoding="utf-8")
    token_file.chmod(0o600)

    enabled = apply_auto_update(
        {"enabled": True}, db_path=db, home=home, config_dir=cfg_dir,
        deploy_dir=deploy_dir, runner=ctl, os_name="posix",
    )
    assert enabled["enabled"] is True
    assert secret_value not in json.dumps(enabled)

    # Turning off succeeds even if token is removed and never stops an active update service.
    ctl.service_active = "activating"
    token_file.unlink()
    disabled = apply_auto_update(
        {"enabled": False}, db_path=db, home=home, config_dir=cfg_dir,
        deploy_dir=deploy_dir, runner=ctl, os_name="posix",
    )
    assert disabled["enabled"] is False
    assert not any(c[2] == "stop" and AUTO_UPDATE_SERVICE in c for c in ctl.calls)

    with session(db) as con:
        events = [
            json.loads(r[0])
            for r in con.execute(
                "SELECT payload_json FROM audit_events WHERE event_type='OWNER_AUTO_UPDATE_CONTROL' ORDER BY id"
            )
        ]
    assert [e["enabled"] for e in events] == [True, False]


def test_enable_blocked_on_cutover_fence_hotfix_and_windows(tmp_path):
    home = tmp_path / "home"
    cfg_dir = home / ".config/forex-ai"
    current = home / "apps/forex-ai/current"
    cfg_dir.mkdir(parents=True)
    deploy_dir = _seed_bundle(current, edition="public", repository="SlncTrZ/FX-AI-Public", requires_token=False)
    ctl = _FakeSystemctl()

    with pytest.raises(SetupDenied, match="AUTO_UPDATE_UNSUPPORTED_PLATFORM"):
        apply_auto_update({"enabled": True}, home=home, config_dir=cfg_dir, deploy_dir=deploy_dir, runner=ctl, os_name="nt")

    marker = cutover_marker(home)
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text("{}", encoding="utf-8")
    with pytest.raises(SetupDenied, match="RELEASE_CUTOVER_IN_PROGRESS"):
        apply_auto_update({"enabled": True}, home=home, config_dir=cfg_dir, deploy_dir=deploy_dir, runner=ctl, os_name="posix")
    marker.unlink()

    (current / "release_bundle.json").write_text(
        json.dumps({"local_hotfix": {"parent_release_id": "v0.3.14:a", "source_sha256": "b"}}),
        encoding="utf-8",
    )
    with pytest.raises(SetupDenied, match="SCHEDULED_ACTIVE_LOCAL_HOTFIX_REVIEW_REQUIRED"):
        apply_auto_update({"enabled": True}, home=home, config_dir=cfg_dir, deploy_dir=deploy_dir, runner=ctl, os_name="posix")
