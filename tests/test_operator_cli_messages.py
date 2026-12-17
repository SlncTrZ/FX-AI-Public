from __future__ import annotations

import json
import subprocess
import sys
from dataclasses import asdict
from types import SimpleNamespace

import pytest

from forex_ai.dashboard.error_messages import describe_error
from forex_ai.runtime.ops import OpsHealth
from scripts import ops_health
from scripts import scheduled_update as update


@pytest.mark.parametrize(("failure", "status", "code"), [
    (
        update.UpdateBlocked("SCHEDULED_GITHUB_CREDENTIAL_MISSING_OR_INVALID"),
        "BLOCKED", "SCHEDULED_GITHUB_CREDENTIAL_MISSING_OR_INVALID",
    ),
    (
        update.UpdateBlocked("SCHEDULED_POLICY_MISSING:FOREX_AI_OBSERVATION_CONFIG"),
        "BLOCKED", "SCHEDULED_POLICY_MISSING:FOREX_AI_OBSERVATION_CONFIG",
    ),
    (RuntimeError("SCHEDULED_UPDATE_BROKER_EXPOSURE"), "BLOCKED", "SCHEDULED_UPDATE_BROKER_EXPOSURE"),
    (RuntimeError("TOKEN:FIXTURE_SECRET"), "BLOCKED", "SCHEDULED_UPDATE_FAILED"),
    (update.UpdateBlocked("SCHEDULED_POLICY_MISSING:FIXTURE_SECRET"), "BLOCKED", "SCHEDULED_UPDATE_FAILED"),
    (subprocess.CalledProcessError(1, ["FIXTURE_SECRET"], stderr="FIXTURE_SECRET"), "FAILED", "SCHEDULED_UPDATE_FAILED"),
    (TypeError("unexpected fixture error: FIXTURE_SECRET"), "FAILED", "SCHEDULED_UPDATE_FAILED"),
])
def test_update_main_preserves_reason_and_audit_without_emitting_exception_details(
    failure, status, code, tmp_path, monkeypatch, capsys,
):
    def fail(home, *, manual):
        assert home == tmp_path
        assert manual is True
        raise failure

    monkeypatch.setenv("FOREX_AI_HOME", str(tmp_path))
    monkeypatch.setattr(sys, "argv", ["scheduled_update.py", "--manual"])
    monkeypatch.setattr(update, "run", fail)

    with pytest.raises(SystemExit) as caught:
        update.main()

    assert caught.value.code == code  # Python prints the stable reason and exits 1.
    streams = capsys.readouterr()
    assert streams.out == ""
    assert streams.err == f"{describe_error(code)}\n"
    assert "FIXTURE_SECRET" not in streams.err
    audit_file = tmp_path / ".local/state/forex-ai/last-auto-update.json"
    payload = json.loads(audit_file.read_text(encoding="utf-8"))
    assert payload.pop("recorded_at_utc")
    assert payload == {"status": status, "reason": code}


def test_update_main_success_preserves_json_stdout(tmp_path, monkeypatch, capsys):
    result = {"status": "NO_NEW_RELEASE", "tag": "v0.3.15"}
    monkeypatch.setenv("FOREX_AI_HOME", str(tmp_path))
    monkeypatch.setattr(sys, "argv", ["scheduled_update.py"])
    monkeypatch.setattr(update, "run", lambda home, *, manual: result)

    assert update.main() is None
    streams = capsys.readouterr()
    assert streams.out == f"{json.dumps(result, sort_keys=True)}\n"
    assert streams.err == ""


def test_update_main_invalid_argument_keeps_exit_two_without_echoing_input(monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["scheduled_update.py", "--token=FIXTURE_SECRET"])

    with pytest.raises(SystemExit) as caught:
        update.main()

    assert caught.value.code == 2
    streams = capsys.readouterr()
    assert streams.out == ""
    assert "FIXTURE_SECRET" not in streams.err
    code = "SCHEDULED_UPDATE_ARGUMENTS_INVALID"
    assert streams.err.splitlines()[-2:] == [describe_error(code), code]


@pytest.mark.parametrize(("stderr", "reason", "message_codes"), [
    (
        "diagnostic: FIXTURE_SECRET\nRELEASE_SCHEDULED_WORKERS_DRAIN_TIMEOUT\r\n",
        "RELEASE_SCHEDULED_WORKERS_DRAIN_TIMEOUT", ["RELEASE_SCHEDULED_WORKERS_DRAIN_TIMEOUT"],
    ),
    (
        "RELEASE_WORKER_DID_NOT_STOP:FIXTURE_SECRET.service\n",
        "RELEASE_WORKER_DID_NOT_STOP", ["RELEASE_WORKER_DID_NOT_STOP"],
    ),
    (
        "RELEASE_ROLLED_BACK:RELEASE_WORKER_DID_NOT_STOP:FIXTURE_SECRET.service\n",
        "RELEASE_ROLLED_BACK:RELEASE_WORKER_DID_NOT_STOP",
        ["RELEASE_ROLLED_BACK", "RELEASE_WORKER_DID_NOT_STOP"],
    ),
    (
        "diagnostic: FIXTURE_SECRET\nRELEASE_JOURNAL_BACKUP_TIMEOUT\n",
        "RELEASE_JOURNAL_BACKUP_TIMEOUT", ["RELEASE_JOURNAL_BACKUP_TIMEOUT"],
    ),
    (
        "RELEASE_FENCED_PRE_SWITCH_RECOVERY_FAILED\n",
        "RELEASE_FENCED_PRE_SWITCH_RECOVERY_FAILED", ["RELEASE_FENCED_PRE_SWITCH_RECOVERY_FAILED"],
    ),
    (
        "RELEASE_FENCED_ROLLBACK_FAILED:FIXTURE_SECRET\n",
        "RELEASE_FENCED_ROLLBACK_FAILED", ["RELEASE_FENCED_ROLLBACK_FAILED"],
    ),
    (
        "RELEASE_FENCED_ROLLBACK_FAILED:RELEASE_WORKER_DID_NOT_STOP:FIXTURE_SECRET.service\n",
        "RELEASE_FENCED_ROLLBACK_FAILED:RELEASE_WORKER_DID_NOT_STOP",
        ["RELEASE_FENCED_ROLLBACK_FAILED", "RELEASE_WORKER_DID_NOT_STOP"],
    ),
    (
        "RELEASE_SCHEDULED_WORKERS_DRAIN_TIMEOUT\nFIXTURE_SECRET\n",
        "SCHEDULED_UPDATE_FAILED", ["SCHEDULED_UPDATE_FAILED"],
    ),
])
def test_update_main_keeps_allowlisted_activation_codes_without_replaying_subprocess_stderr(
    stderr, reason, message_codes, tmp_path, monkeypatch, capsys,
):
    def fail(command, **kwargs):
        assert kwargs["check"] and kwargs["capture_output"] and kwargs["text"]
        # Backup has its own deadline. Do not kill a coordinator mid-recovery.
        assert kwargs.get("timeout") is None
        raise subprocess.CalledProcessError(1, command, output="FIXTURE_SECRET", stderr=stderr)

    monkeypatch.setattr(update.subprocess, "run", fail)
    monkeypatch.setattr(update, "run", lambda home, *, manual: update._run_release_activation(
        ["release_bundle.py", "activate"], cwd=home, env={},
    ))
    monkeypatch.setenv("FOREX_AI_HOME", str(tmp_path))
    monkeypatch.setattr(sys, "argv", ["scheduled_update.py"])

    with pytest.raises(SystemExit) as caught:
        update.main()

    assert caught.value.code == reason
    streams = capsys.readouterr()
    assert streams.out == ""
    messages = [describe_error(code) for code in message_codes]
    assert describe_error(None) not in messages
    assert streams.err.splitlines() == messages
    assert "FIXTURE_SECRET" not in streams.err
    audit_file = tmp_path / ".local/state/forex-ai/last-auto-update.json"
    payload = json.loads(audit_file.read_text(encoding="utf-8"))
    assert payload.pop("recorded_at_utc")
    assert payload == {"status": "FAILED", "reason": reason}


@pytest.mark.parametrize("healthy", [True, False])
def test_health_report_and_alert_preserve_machine_fields(healthy, tmp_path, monkeypatch, capsys):
    report = OpsHealth(
        healthy=healthy, reasons=() if healthy else ("HEARTBEAT_STALE", "UNPROTECTED_POSITION:12345"),
        latest_heartbeat_state="HEALTHY", latest_heartbeat_age_seconds=10.0 if healthy else 240.0,
        db_integrity="not_checked", free_bytes=1024**3, unresolved_execution_intents=0,
        trading_ready=healthy,
    )
    spool_dir = tmp_path / "alerts"
    calls = []

    def deliver(alert, *, executable):
        calls.append((alert, executable))
        return True

    monkeypatch.setenv("FOREX_AI_ALERT_SPOOL_DIR", str(spool_dir))
    monkeypatch.setenv("FOREX_AI_ALERT_EXECUTABLE", "fixture-only")
    monkeypatch.setenv("FOREX_AI_HEARTBEAT_MAX_AGE_SECONDS", "180")
    monkeypatch.setenv("FOREX_AI_MIN_FREE_BYTES", str(512 * 1024**2))
    monkeypatch.setattr(ops_health, "load_runtime_config", lambda: SimpleNamespace(db_path=tmp_path / "forex.db"))
    monkeypatch.setattr(ops_health, "assess_runtime_health", lambda *args, **kwargs: report)
    monkeypatch.setattr(ops_health, "deliver_alert", deliver)

    assert ops_health.main() == (0 if healthy else 2)

    streams = capsys.readouterr()
    lines = streams.out.splitlines()
    machine_report = {**asdict(report), "reasons": list(report.reasons)}
    assert json.loads(lines[0]) == machine_report
    assert streams.err == ""
    if healthy:
        assert len(lines) == 1
        assert not spool_dir.exists()
        assert calls == []
        return

    assert len(lines) == 2
    [spooled] = spool_dir.glob("*.json")
    assert json.loads(lines[1]) == {"alert_spooled": str(spooled), "alert_delivered": True}
    payload = json.loads(spooled.read_text(encoding="utf-8"))
    [(alert, executable)] = calls
    assert executable == "fixture-only"
    assert (payload["code"], payload["severity"], payload["summary"]) == (
        "OPS_HEALTH_FAILED", "CRITICAL", ",".join(report.reasons),
    )
    message = describe_error("OPS_HEALTH_FAILED")
    assert message != describe_error(None)
    assert "12345" not in message
    assert payload["context"] == {**machine_report, "human_message": message}
    assert alert.context == {**asdict(report), "human_message": message}
