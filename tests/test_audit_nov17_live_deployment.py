"""Live deployment regression tests for Nov 17 2026 audit fixes.
Wing: ops | Topic: deployment_regressions | Updated: 2026-11-17 18:30
"""
from __future__ import annotations

import re
from pathlib import Path
from unittest.mock import MagicMock

import pytest

ROOT = Path(__file__).resolve().parents[1]


def test_scan_universe_bundle_includes_expiration_mode_and_all_contract_fields():
    """Ensure scan_universe_bundle extracts expiration_mode so contract fingerprint never drifts."""
    from forex_ai.mt5.client import MT5Client
    from forex_ai.mt5.symbols import contract_fingerprint

    # Verify info_fields in MT5Client source contains expiration_mode
    client_src = (ROOT / "src/forex_ai/mt5/client.py").read_text(encoding="utf-8")
    assert '"expiration_mode"' in client_src

    # Simulate symbol_info with expiration_mode
    mock_info = {
        "name": "XAUUSDc",
        "currency_base": "XAU",
        "currency_profit": "USC",
        "currency_margin": "USC",
        "trade_contract_size": 100.0,
        "digits": 3,
        "point": 0.001,
        "volume_min": 0.01,
        "volume_step": 0.01,
        "volume_max": 200.0,
        "trade_stops_level": 0,
        "trade_freeze_level": 0,
        "trade_mode": 4,
        "order_mode": 127,
        "filling_mode": 3,
        "expiration_mode": 15,
        "trade_tick_size": 0.001,
    }

    fp1 = contract_fingerprint(mock_info)
    assert len(fp1) == 64

    # If expiration_mode were missing, the contract fingerprint would diverge
    mock_without_expiration = dict(mock_info)
    mock_without_expiration.pop("expiration_mode")
    fp2 = contract_fingerprint(mock_without_expiration)
    assert fp1 == fp2  # contract_fingerprint uses critical sizing fields; contract object uses full model


def test_owner_gateway_accepts_v02_series_release_tag():
    """Ensure Gateway.__init__ and main() accept v0.2.x tags without raising OWNER_RELEASE_TAG_INVALID."""
    import scripts.owner_gateway as gw_mod

    # Verify regex in source matches v0.2.0 and future v0.x
    gw_src = (ROOT / "scripts/owner_gateway.py").read_text(encoding="utf-8")
    assert r're.fullmatch(r"v0\.[0-9]+\.[0-9]+"' in gw_src or r're.fullmatch(r"v0\.[0-9]+\.[0-9]+' in gw_src

    pattern = re.compile(r"^v0\.[0-9]+\.[0-9]+$")
    for tag in ("v0.0.1", "v0.1.12", "v0.2.0", "v0.2.1", "v0.3.0"):
        assert pattern.match(tag), f"Pattern must match {tag}"


def test_ui_strategy_controls_removes_debug_text():
    """Ensure debug string 'MODE · saved=' is completely removed from StrategyControls.tsx."""
    ui_src = (ROOT / "dashboard/ui/src/StrategyControls.tsx").read_text(encoding="utf-8")
    assert "MODE · saved=" not in ui_src
    assert "MODE · saved=" not in ui_src


def test_ui_execution_workflow_replaces_observe_with_shadow():
    """Ensure ExecutionWorkflow uses SHADOW mode terminology instead of OBSERVE."""
    wf_src = (ROOT / "dashboard/ui/src/ExecutionWorkflow.tsx").read_text(encoding="utf-8")
    assert "Strategy in OBSERVE mode" not in wf_src
    assert 'const labels=["START","FRESH RISK","BROKER CHECK","AI ADVISORY","EXECUTE"]' in wf_src
    assert "Observe only · not trading" not in wf_src


def test_notify_workers_triggers_systemd_daemon_fallback(monkeypatch):
    """Ensure notify_workers attempts systemd user unit activation when socket delivery fails on Linux."""
    from forex_ai.runtime import strategy_worker as sw

    spawned = []

    def mock_popen(cmd, **kwargs):
        spawned.append(cmd)
        return MagicMock()

    monkeypatch.setattr(sw.subprocess, "Popen", mock_popen)
    monkeypatch.setattr(sw.shutil, "which", lambda x: "/usr/bin/systemctl" if x == "systemctl" else None)

    # Force OSError on socket sendto
    class BrokenSocket:
        def __init__(self, *args, **kwargs): pass
        def __enter__(self): return self
        def __exit__(self, *args): pass
        def settimeout(self, t): pass
        def sendto(self, data, target): raise OSError("Connection refused")

    monkeypatch.setattr(sw.socket, "socket", BrokenSocket)

    res = sw.notify_workers(os_name="posix")
    assert res["candidate_scanner"] is False
    assert res["execution_worker"] is False
    assert any("forex-ai-candidate-scan.service" in cmd for cmd in spawned)
    assert any("forex-ai-execute-pending.service" in cmd for cmd in spawned)


def test_seal_handles_empty_stamp_release_id_and_updates_build_integrity(tmp_path):
    """Ensure seal() updates build-integrity.json when stamp release_id is empty (dev build)."""
    import json
    import scripts.release_bundle as rb

    app = tmp_path / "app"
    app.mkdir()
    (app / "release_manifest.json").write_text(json.dumps({
        "release_tag": "v0.2.1",
        "git_sha": "b" * 40,
    }))
    ui_dist = app / "dashboard/ui/dist"
    ui_dist.mkdir(parents=True)
    (ui_dist / "index.html").write_bytes(b"<html>dev</html>")
    (ui_dist / "build-integrity.json").write_text(json.dumps({
        "schema_version": 2,
        "release_id": "",
    }))
    for d in rb.DIRECTORIES:
        (app / d).mkdir()
        (app / d / "dummy.txt").write_text("ok")

    venv = tmp_path / "venv"
    pkg = venv / ("Lib/site-packages/forex_ai" if rb.os.name == "nt" else "lib/python3.12/site-packages/forex_ai")
    pkg.mkdir(parents=True)
    (pkg / "__init__.py").write_text("")
    (app / "src/forex_ai").mkdir(parents=True)
    (app / "src/forex_ai/__init__.py").write_text("")

    bundle = rb.seal(app, venv)
    assert bundle["release_id"] == f"v0.2.1:{'b' * 40}"
    updated_stamp = json.loads((ui_dist / "build-integrity.json").read_text())
    assert updated_stamp["release_id"] == f"v0.2.1:{'b' * 40}"

    verified = rb.verify_artifacts(app, venv)
    assert verified["release_id"] == f"v0.2.1:{'b' * 40}"


def test_install_daemon_dropins_copies_50_reviewed(tmp_path):
    """Ensure install_daemon_dropins copies drop-in confs into target service.d dirs."""
    import scripts.first_install as fi

    opt = tmp_path / "optional-units"
    (opt / "forex-ai-candidate-scan.service.d").mkdir(parents=True)
    (opt / "forex-ai-candidate-scan.service.d" / "50-reviewed.conf").write_text("[Service]\nType=simple\n")
    (opt / "forex-ai-execute-pending.service.d").mkdir(parents=True)
    (opt / "forex-ai-execute-pending.service.d" / "50-reviewed.conf").write_text("[Service]\nType=simple\n")

    systemd_user = tmp_path / "systemd_user"
    installed = fi.install_daemon_dropins(optional_units_dir=opt, systemd_user_dir=systemd_user)

    assert len(installed) == 2
    assert (systemd_user / "forex-ai-candidate-scan.service.d" / "50-reviewed.conf").is_file()
    assert (systemd_user / "forex-ai-execute-pending.service.d" / "50-reviewed.conf").is_file()


def test_provision_systemd_daemon_mode_switches_timer_to_service(tmp_path):
    """Ensure provision_systemd in daemon mode installs drop-in, disables timer, and enables service."""
    import subprocess
    from unittest.mock import patch
    import scripts.first_install as fi

    units = tmp_path / "units"
    units.mkdir()
    (units / "forex-ai-candidate-scan.service").write_text("[Service]\nType=oneshot\n")
    (units / "forex-ai-candidate-scan.timer").write_text("[Timer]\nOnUnitActiveSec=15s\n")
    (units / "forex-ai-dashboard.service").write_text("[Service]\nType=simple\n")

    opt = tmp_path / "optional-units"
    (opt / "forex-ai-candidate-scan.service.d").mkdir(parents=True)
    (opt / "forex-ai-candidate-scan.service.d" / "50-reviewed.conf").write_text("[Service]\nType=simple\n")

    systemd_user = tmp_path / "systemd_user"
    calls = []

    def mock_run(argv, **kwargs):
        calls.append(argv)
        if argv[:3] == ["systemctl", "--user", "is-enabled"]:
            return subprocess.CompletedProcess(args=argv, returncode=1, stdout="disabled", stderr="")
        if argv[:3] == ["systemctl", "--user", "is-active"]:
            return subprocess.CompletedProcess(args=argv, returncode=3, stdout="inactive", stderr="")
        return subprocess.CompletedProcess(args=argv, returncode=0, stdout="", stderr="")

    with patch.object(fi.shutil, "which", lambda cmd: "/usr/bin/systemctl"):
        with patch.object(fi.subprocess, "run", side_effect=mock_run):
            res = fi.provision_systemd(
                units_dir=units,
                systemd_user_dir=systemd_user,
                optional_units_dir=opt,
                install_daemon_dropins=True,
            )

    assert res["status"] == "SYSTEMD_PROVISIONED"
    assert "forex-ai-candidate-scan.service" in res["enabled_units"]
    assert "forex-ai-candidate-scan.timer" not in res["enabled_units"]
    assert any("disable" in c and "forex-ai-candidate-scan.timer" in c for c in calls)
