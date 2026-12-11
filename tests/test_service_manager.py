"""PLAT-H02: ServiceManager interface, SystemdAdapter, WindowsServiceAdapter.

Linux adapter tests use real temp unit dirs with mocked systemctl.
Windows adapter tests use the injectable os_name plus mocked schtasks;
no Windows host is involved and no Windows acceptance is claimed here.
"""
import importlib.util
import json
import subprocess
from pathlib import Path
from unittest import mock

import pytest

_SPEC = importlib.util.spec_from_file_location(
    "product_installer_svc", Path(__file__).resolve().parent.parent / "scripts" / "first_install.py")
_fi = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(_fi)

LINUX_PYTHON = "%h/.venvs/forex-ai-runtime/bin/python"


def _service(name, exec_start=LINUX_PYTHON + " %h/apps/forex-ai/current/scripts/run_x.py"):
    return f"[Unit]\nDescription={name}\n\n[Service]\nExecStart={exec_start}\n"


def _timer(name, unit, schedule):
    return f"[Unit]\nDescription={name}\n\n[Timer]\n{schedule}\nUnit={unit}\n"


def _units_dir(tmp_path):
    units = tmp_path / "units"
    units.mkdir()
    for name in _fi.SAFE_ENABLE_SERVICES:
        (units / name).write_text(_service(name))
    (units / "forex-ai-observe.service").write_text(
        "[Service]\nExecStartPre=/bin/sh -lc 'docker inspect forex-mt5'\n"
        f"ExecStart={LINUX_PYTHON} %h/apps/forex-ai/current/scripts/run_observe.py\n")
    timers = {
        "forex-ai-candidate-scan.timer": ("forex-ai-candidate-scan.service", "OnBootSec=45s\nOnUnitActiveSec=30s"),
        "forex-ai-daily-audit.timer": ("forex-ai-daily-audit.service", "OnCalendar=*-*-* 00:05:00 UTC"),
        "forex-ai-db-backup.timer": ("forex-ai-db-backup.service", "OnCalendar=*-*-* 03:15:00"),
        "forex-ai-h1-vision-5min.timer": ("forex-ai-h1-vision-5min.service", "OnCalendar=*-*-* *:00/5:00"),
        "forex-ai-market-intelligence.timer": ("forex-ai-market-intelligence.service", "OnBootSec=2min\nOnUnitActiveSec=5min"),
        "forex-ai-ops-health.timer": ("forex-ai-ops-health.service", "OnBootSec=2min\nOnUnitActiveSec=1min"),
        "forex-ai-scan-archive.timer": ("forex-ai-scan-archive.service", "OnCalendar=daily"),
        "forex-ai-signal-wall.timer": ("forex-ai-signal-wall.service", "OnBootSec=1min\nOnUnitInactiveSec=1min"),
    }
    for name, (unit, schedule) in timers.items():
        (units / name).write_text(_timer(name, unit, schedule))
        if unit not in [s for s in _fi.SAFE_ENABLE_SERVICES]:
            (units / unit).write_text(_service(unit))
    for name in _fi.DISABLED_EXECUTION_UNITS:
        (units / name).write_text(_service(name))
    return units


def _ok_run(*args, **kwargs):
    return subprocess.CompletedProcess(args=args, returncode=0, stdout="", stderr="")


def test_systemd_unavailable_without_systemctl(tmp_path):
    units = _units_dir(tmp_path)
    target = tmp_path / "systemd"
    with mock.patch.object(_fi.shutil, "which", lambda cmd: None):
        res = _fi.provision_systemd(units_dir=units, systemd_user_dir=target)
    assert res["status"] == "SYSTEMD_UNAVAILABLE"
    # When systemctl is unavailable, no disabled units are claimed (INST-3)
    assert res["disabled_units"] == []
    assert "forex-ai-dashboard.service" in res["installed_units"]


def test_systemd_provisioned_and_partial(tmp_path):
    import os
    if os.name == "nt":
        pytest.skip("systemd provisioning with live systemctl is Linux POSIX only")
    units = _units_dir(tmp_path)
    target = tmp_path / "systemd"
    calls = []

    def fake_run(argv, **kwargs):
        calls.append(argv)
        if argv[:3] == ['systemctl', '--user', 'is-enabled']:
            return subprocess.CompletedProcess(args=argv, returncode=1, stdout='disabled', stderr='')
        if argv[:3] == ['systemctl', '--user', 'is-active']:
            return subprocess.CompletedProcess(args=argv, returncode=3, stdout='inactive', stderr='')
        if argv[:4] == ["systemctl", "--user", "enable", "--now"] and argv[4] == "forex-ai-dashboard.service":
            return subprocess.CompletedProcess(args=argv, returncode=1, stdout="", stderr="fail")
        return _ok_run(argv, **kwargs)

    with mock.patch.object(_fi.shutil, "which", lambda cmd: "/usr/bin/systemctl"):
        with mock.patch.object(_fi.subprocess, "run", side_effect=fake_run):
            res = _fi.provision_systemd(units_dir=units, systemd_user_dir=target)
    assert res["status"] == "SYSTEMD_PARTIAL"
    assert res["failed_units"] == ["forex-ai-dashboard.service"]
    assert "forex-ai-dashboard.service" not in res["enabled_units"]
    assert ["systemctl", "--user", "daemon-reload"] in calls
    assert any(c[:4] == ["systemctl", "--user", "disable", "--now"] for c in calls)


def test_windows_unavailable_without_schtasks(tmp_path):
    units = _units_dir(tmp_path)
    mgr = _fi.WindowsServiceManager(os_name="nt")
    with mock.patch.object(_fi.shutil, "which", lambda cmd: None):
        res = mgr.provision(units_dir=units, receipt_dir=tmp_path / "receipt")
    assert res["status"] == "SERVICE_UNAVAILABLE"
    assert res["manager"] == "windows-service"


def test_windows_provisions_safe_units_and_deletes_disabled(tmp_path):
    units = _units_dir(tmp_path)
    mgr = _fi.WindowsServiceManager(os_name="nt")
    calls = []

    def fake_run(argv, **kwargs):
        calls.append(argv)
        return _ok_run(argv, **kwargs)

    with mock.patch.object(_fi.shutil, "which", lambda cmd: "schtasks.exe"):
        with mock.patch.object(_fi.subprocess, "run", side_effect=fake_run):
            res = mgr.provision(units_dir=units, receipt_dir=tmp_path / "receipt")
    # The 30s scanner is the only failure: schtasks cannot express a
    # sub-minute cadence, so the honest status is PARTIAL, not PROVISIONED.
    assert res["status"] == "SERVICE_PARTIAL", res.get("failed_reasons")
    assert res["failed_units"] == ["forex-ai-candidate-scan.timer"]
    assert "forex-ai-dashboard.service" in res["enabled_units"]
    assert res["failed_reasons"]["forex-ai-candidate-scan.timer"] == "UNSUPPORTED_SCHEDULE"
    assert "forex-ai-execute-pending.service" not in res["enabled_units"]
    creates = [c for c in calls if c[:2] == ["schtasks", "/Create"]]
    deletes = [c for c in calls if c[:2] == ["schtasks", "/Delete"]]
    assert creates, "no tasks created"
    assert not any("execute-pending" in " ".join(c) for c in creates)
    assert any("execute-pending" in " ".join(c) for c in deletes)
    dashboard = next(c for c in creates if "forex-ai-dashboard" in c[3])
    tr_cmd = dashboard[dashboard.index("/TR") + 1]
    assert tr_cmd.startswith(r"%USERPROFILE%\.venvs\forex-ai-runtime\Scripts\python.exe") or "Scripts\\python.exe" in tr_cmd
    assert "/SC" in dashboard and dashboard[dashboard.index("/SC") + 1] == "ONSTART"
    assert dashboard[dashboard.index("/RL") + 1] == "LIMITED"
    daily = next(c for c in creates if "forex-ai-db-backup" in c[3])
    assert daily[daily.index("/SC") + 1] == "DAILY" and daily[daily.index("/ST") + 1] == "03:15"
    five = next(c for c in creates if "forex-ai-h1-vision-5min" in c[3])
    assert five[five.index("/SC") + 1] == "MINUTE" and five[five.index("/MO") + 1] == "5"
    receipt = json.loads((tmp_path / "receipt" / "windows-tasks.json").read_text())
    assert receipt["manager"] == "windows-service"
    assert receipt["disabled_execution_units"] == list(_fi.DISABLED_EXECUTION_UNITS)


def test_windows_untranslatable_command_fails_unit(tmp_path):
    units = _units_dir(tmp_path)
    (units / "forex-ai-dashboard.service").write_text(_service("x", exec_start="/usr/bin/python3 /opt/run.py"))
    mgr = _fi.WindowsServiceManager(os_name="nt")
    with mock.patch.object(_fi.shutil, "which", lambda cmd: "schtasks.exe"):
        with mock.patch.object(_fi.subprocess, "run", side_effect=_ok_run):
            res = mgr.provision(units_dir=units, receipt_dir=tmp_path / "receipt")
    assert res["status"] == "SERVICE_PARTIAL"
    assert "forex-ai-dashboard.service" in res["failed_units"]
    assert res["failed_reasons"]["forex-ai-dashboard.service"] == "UNTRANSLATABLE_COMMAND"


def test_windows_schtasks_failure_is_partial(tmp_path):
    units = _units_dir(tmp_path)
    mgr = _fi.WindowsServiceManager(os_name="nt")

    def fake_run(argv, **kwargs):
        if argv[:2] == ["schtasks", "/Create"] and "forex-ai-dashboard" in argv[3]:
            return subprocess.CompletedProcess(args=argv, returncode=1, stdout="", stderr="access denied")
        return _ok_run(argv, **kwargs)

    with mock.patch.object(_fi.shutil, "which", lambda cmd: "schtasks.exe"):
        with mock.patch.object(_fi.subprocess, "run", side_effect=fake_run):
            res = mgr.provision(units_dir=units, receipt_dir=tmp_path / "receipt")
    assert res["status"] == "SERVICE_PARTIAL"
    assert res["failed_units"] == ["forex-ai-dashboard.service", "forex-ai-candidate-scan.timer"]
    assert "SCHTASKS_FAILED" in res["failed_reasons"]["forex-ai-dashboard.service"]


def test_service_status_classification():
    classify = _fi._bootstrap_component_state
    assert classify("systemd", {"status": "SERVICE_PROVISIONED"}) == "ok"
    assert classify("systemd", {"status": "SERVICE_PARTIAL"}) == "failed"
    assert classify("systemd", {"status": "SERVICE_UNAVAILABLE"}) == "unavailable"
    assert classify("systemd", {"status": "SYSTEMD_PROVISIONED"}) == "ok"


def test_provision_services_dispatches_by_platform(tmp_path):
    units = _units_dir(tmp_path)
    # The POSIX dispatch must be pinned explicitly: without os_name the
    # dispatcher follows the real host, and on Windows it takes the Task
    # Scheduler branch (and its test-isolation guard) instead.
    with mock.patch.object(_fi, "provision_systemd", return_value={"status": "SYSTEMD_PROVISIONED"}) as ps:
        res = _fi.provision_services(units_dir=units, systemd_user_dir=tmp_path / "sd", os_name="posix")
    ps.assert_called_once()
    assert res["manager"] == "systemd"
    mgr = mock.Mock()
    mgr.provision.return_value = {"status": "SERVICE_PROVISIONED", "manager": "windows-service"}
    with mock.patch.object(_fi, "WindowsServiceManager", return_value=mgr):
        res = _fi.provision_services(units_dir=units, receipt_dir=tmp_path / "r", os_name="nt")
    assert res["status"] == "SERVICE_PROVISIONED"


def test_bootstrap_windows_service_ok_is_operational(tmp_path):
    app_root = tmp_path / "app"
    (app_root / "units").mkdir(parents=True)
    venv = tmp_path / "venv"
    venv.mkdir()
    fake_venv = {"runtime_python": str(venv / "bin" / "python")}
    fake_install = {"status": "ok"}

    def fake_component(status):
        return lambda *a, **k: {"status": status}

    with (
        mock.patch.object(_fi, "provision_venv", lambda *a, **k: fake_venv),
        mock.patch.object(_fi, "install", lambda *a, **k: fake_install),
        mock.patch.object(_fi, "provision_mt5", fake_component("MT5_READY")),
        mock.patch.object(_fi, "provision_telethon", fake_component("TELETHON_AUTHORIZED")),
        mock.patch.object(_fi, "provision_services", lambda *a, **k: {"status": "SERVICE_PROVISIONED", "manager": "windows-service"}),
    ):
        boot = _fi.bootstrap(source_root=tmp_path, app_root=app_root, runtime_venv=venv)
    assert boot["component_states"]["systemd"] == "ok"
    assert boot["status"] == "OPERATIONAL"
    assert boot["systemd"]["manager"] == "windows-service"
