"""Release P0 controls: installer KILL offline reset and execution switch."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from forex_ai import config
from forex_ai.dashboard import control
from forex_ai.dashboard.execution_switch import apply_execution_switch
from forex_ai.journal.db import initialize, session

NOW = "2026-11-26T12:00:00+00:00"
ROOT = Path(__file__).resolve().parents[1]


def seed(db: Path, *, armed: int = 0, kill: int = 1, maintenance: int = 0,
         reason: str = "INSTALLER_SAFE_DEFAULT", expiry: str | None = None) -> None:
    with session(db) as con:
        con.execute(
            """INSERT OR REPLACE INTO trading_control_state(
                 singleton,armed,arm_expires_at_utc,kill_switch,maintenance_mode,updated_at_utc,reason)
               VALUES(1,?,?,?,?,?,?)""",
            (armed, expiry, kill, maintenance, NOW, reason),
        )


def row(db: Path):
    with session(db) as con:
        return con.execute(
            "SELECT armed,kill_switch,maintenance_mode,reason FROM trading_control_state WHERE singleton=1"
        ).fetchone()


def test_offline_reset_only_clears_installer_seed_and_never_arms(tmp_path):
    db = tmp_path / "ops01.db"
    initialize(db)

    seed(db)
    with pytest.raises(control.ControlDenied, match="OFFLINE_RESET_CONFIRMATION_REQUIRED"):
        control.reset_installer_safety_lock(confirmation="yes", db_path=db)

    seed(db, reason="OPERATOR_EMERGENCY_STOP")
    with pytest.raises(control.ControlDenied, match="OFFLINE_RESET_REASON_MISMATCH"):
        control.reset_installer_safety_lock(
            confirmation=control.OFFLINE_RESET_CONFIRMATION, db_path=db)

    seed(db, armed=1)
    with pytest.raises(control.ControlDenied, match="OFFLINE_RESET_REQUIRES_DISARMED"):
        control.reset_installer_safety_lock(
            confirmation=control.OFFLINE_RESET_CONFIRMATION, db_path=db)

    seed(db, maintenance=1)
    with pytest.raises(control.ControlDenied, match="OFFLINE_RESET_MAINTENANCE_ACTIVE"):
        control.reset_installer_safety_lock(
            confirmation=control.OFFLINE_RESET_CONFIRMATION, db_path=db)

    seed(db)
    result = control.reset_installer_safety_lock(
        confirmation=control.OFFLINE_RESET_CONFIRMATION, db_path=db)
    assert result["status"] == "RESET" and result["reset"] is True
    assert result["armed"] is False
    assert tuple(row(db)) == (0, 0, 0, control.OFFLINE_RESET_REASON)
    with session(db) as con:
        events = con.execute(
            "SELECT payload_json FROM audit_events WHERE source='offline_reset'").fetchall()
    assert len(events) == 1
    payload = json.loads(events[0][0])
    assert payload["action"] == "OFFLINE_RESET_INSTALLER_SAFETY_LOCK"
    assert payload["armed_this_request"] is False

    again = control.reset_installer_safety_lock(
        confirmation=control.OFFLINE_RESET_CONFIRMATION, db_path=db)
    assert again["status"] == "ALREADY_CLEARED" and again["reset"] is False


def test_arm_preflight_clears_only_after_owner_reset(tmp_path, monkeypatch):
    db = tmp_path / "ops01-arm.db"
    initialize(db)
    seed(db)
    monkeypatch.setattr(control, "load_runtime_config", lambda: SimpleNamespace(db_path=db))
    monkeypatch.setattr(control, "_fresh_account", lambda: ({}, "DEMO"))
    monkeypatch.setattr(control, "load_execution_enabled", lambda: True)
    monkeypatch.setattr(control, "assess_runtime_health", lambda *a, **k: SimpleNamespace(
        healthy=True, reasons=[]))
    monkeypatch.setattr(control, "load_risk_profile", lambda: SimpleNamespace(
        enabled=True, kill_switch=False))

    before = control.arm_preflight()
    assert not before.ready
    assert "SAFETY_KILL_REQUIRES_OFFLINE_RESET" in before.reasons

    control.reset_installer_safety_lock(
        confirmation=control.OFFLINE_RESET_CONFIRMATION, db_path=db)
    after = control.arm_preflight()
    assert after.ready, after.reasons

    armed = control._update_control("arm", mode="DEMO")
    assert armed["armed"] is True and armed["kill_switch"] is False


def test_execution_switch_override_beats_installer_env_and_is_audited(tmp_path, monkeypatch):
    db = tmp_path / "ops02.db"
    initialize(db)
    seed(db, kill=0, reason=control.OFFLINE_RESET_REASON)
    cfgdir = tmp_path / "cfg"
    cfgdir.mkdir()
    (cfgdir / "risk.yaml").write_text(
        "enabled: true\nexecution_enabled: true\n", encoding="utf-8")
    monkeypatch.setenv("FOREX_AI_CONFIG_DIR", str(cfgdir))
    monkeypatch.setenv("FOREX_AI_EXECUTION_ENABLED", "0")

    # Installer env wins over YAML alone (acceptance requires proving this).
    assert config.load_execution_enabled() is False
    status = config.execution_switch_status()
    assert status["source"] == "ENV" and "ENV_OVERRIDES_CONFIG" in status["warnings"]

    with pytest.raises(control.ControlDenied, match="EXECUTION_SWITCH_CONFIRMATION_REQUIRED"):
        apply_execution_switch({"enabled": True, "confirmation": "yes"}, db_path=db)
    with pytest.raises(control.ControlDenied, match="EXECUTION_SWITCH_REQUEST_INVALID"):
        apply_execution_switch({"enabled": "true"}, db_path=db)

    result = apply_execution_switch(
        {"enabled": True, "confirmation": "ENABLE-EXECUTION"}, db_path=db)
    assert result["enabled"] is True and result["source"] == "OVERRIDE"
    assert result["applies_at"] == "NEXT_WORKER_CHECK"
    assert result["armed_this_request"] is False
    assert config.load_execution_enabled() is True
    with session(db) as con:
        audit = con.execute(
            "SELECT payload_json FROM audit_events WHERE event_type='OWNER_EXECUTION_SWITCH'"
        ).fetchone()
    assert json.loads(audit[0])["enabled"] is True
    assert json.loads(audit[0])["armed_this_request"] is False

    # A separate process with the installer env still reads the Owner override.
    env = {**os.environ, "PYTHONPATH": str(ROOT / "src"),
           "FOREX_AI_CONFIG_DIR": str(cfgdir), "FOREX_AI_EXECUTION_ENABLED": "0"}
    out = subprocess.run(
        [sys.executable, "-c",
         "from forex_ai.config import load_execution_enabled; print(load_execution_enabled())"],
        env=env, capture_output=True, text=True, timeout=60, cwd=ROOT)
    assert out.returncode == 0, out.stderr
    assert out.stdout.strip() == "True"

    off = apply_execution_switch(
        {"enabled": False, "confirmation": "DISABLE-EXECUTION"}, db_path=db)
    assert off["enabled"] is False and config.load_execution_enabled() is False

    # Disabling the override must also beat an enabling installer env.
    monkeypatch.setenv("FOREX_AI_EXECUTION_ENABLED", "1")
    assert config.load_execution_enabled() is False


def test_present_but_unusable_override_fails_closed(tmp_path, monkeypatch):
    cfgdir = tmp_path / "cfg-invalid"
    cfgdir.mkdir()
    (cfgdir / "risk.yaml").write_text(
        "enabled: true\nexecution_enabled: true\n", encoding="utf-8")
    monkeypatch.setenv("FOREX_AI_CONFIG_DIR", str(cfgdir))
    monkeypatch.setenv("FOREX_AI_EXECUTION_ENABLED", "1")
    switch = cfgdir / config.EXECUTION_SWITCH_FILENAME

    # A directory at the override path is present-but-invalid, never "absent".
    switch.mkdir()
    status = config.execution_switch_status()
    assert status["override_present"] is True and status["override_valid"] is False
    assert status["source"] == "OVERRIDE_INVALID" and status["enabled"] is False
    assert "EXECUTION_OVERRIDE_INVALID" in status["warnings"]
    assert config.load_execution_enabled() is False
    db = tmp_path / "ops02-invalid.db"
    initialize(db)
    with pytest.raises(control.ControlDenied, match="EXECUTION_SWITCH_PATH_INVALID"):
        apply_execution_switch({"enabled": False, "confirmation": "DISABLE-EXECUTION"},
                               db_path=db)
    switch.rmdir()

    # A symlink is also unusable evidence even when it points at a valid file.
    target = tmp_path / "enabled.json"
    target.write_text(json.dumps({"schema_version": 1, "enabled": True,
                                  "updated_at_utc": NOW, "actor": "fixture"}),
                      encoding="utf-8")
    try:
        switch.symlink_to(target)
    except (OSError, NotImplementedError):
        pytest.skip("symlink creation unavailable")
    status = config.execution_switch_status()
    assert status["override_present"] is True and status["override_valid"] is False
    assert config.load_execution_enabled() is False


def test_execution_switch_removes_only_the_disabled_gate(tmp_path, monkeypatch):
    from datetime import datetime, timezone
    from forex_ai.execution.readiness import execution_blockers

    db = tmp_path / "ops02c.db"
    initialize(db)
    seed(db, kill=0, reason=control.OFFLINE_RESET_REASON)
    cfgdir = tmp_path / "cfg3"
    cfgdir.mkdir()
    (cfgdir / "risk.yaml").write_text("enabled: true\nexecution_enabled: false\n", encoding="utf-8")
    monkeypatch.setenv("FOREX_AI_CONFIG_DIR", str(cfgdir))
    monkeypatch.delenv("FOREX_AI_EXECUTION_ENABLED", raising=False)

    reasons = execution_blockers(
        db, execution_enabled=config.load_execution_enabled(),
        account_identity_bound=False, now_utc=datetime.now(timezone.utc))
    assert "EXECUTION_DISABLED" in reasons and "CONTROL_DISARMED" in reasons

    apply_execution_switch({"enabled": True, "confirmation": "ENABLE-EXECUTION"}, db_path=db)
    reasons = execution_blockers(
        db, execution_enabled=config.load_execution_enabled(),
        account_identity_bound=False, now_utc=datetime.now(timezone.utc))
    assert "EXECUTION_DISABLED" not in reasons
    assert "CONTROL_DISARMED" in reasons and "ACCOUNT_BINDING_MISSING" in reasons


def test_execution_switch_requires_disarm_and_fails_closed_on_invalid_override(tmp_path, monkeypatch):
    db = tmp_path / "ops02b.db"
    initialize(db)
    seed(db, armed=1, kill=0, reason="OPERATOR_ARM_DEMO")
    cfgdir = tmp_path / "cfg2"
    cfgdir.mkdir()
    (cfgdir / "risk.yaml").write_text("enabled: true\nexecution_enabled: false\n", encoding="utf-8")
    monkeypatch.setenv("FOREX_AI_CONFIG_DIR", str(cfgdir))
    monkeypatch.delenv("FOREX_AI_EXECUTION_ENABLED", raising=False)

    with pytest.raises(control.ControlDenied, match="EXECUTION_SWITCH_REQUIRES_DISARM"):
        apply_execution_switch({"enabled": True, "confirmation": "ENABLE-EXECUTION"}, db_path=db)

    (cfgdir / config.EXECUTION_SWITCH_FILENAME).write_text("{broken", encoding="utf-8")
    status = config.execution_switch_status()
    assert status["enabled"] is False and status["source"] == "OVERRIDE_INVALID"
    assert config.load_execution_enabled() is False
