"""Installer, shell, CI and legacy sizing contracts; no real services are started."""
from __future__ import annotations

import importlib.util
import os
from pathlib import Path
import re
import shutil
import subprocess

import pytest
import yaml

ROOT=Path(__file__).resolve().parents[1]


def load_installer():
    spec=importlib.util.spec_from_file_location("audit_installer",ROOT/"scripts/first_install.py")
    module=importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_unit_replacement_preserves_predecessor_and_is_idempotent(tmp_path):
    installer=load_installer();unit=tmp_path/"fixture.service"
    previous=b"[Service]\nExecStart=/usr/bin/true\n# operator customization\n"
    unit.write_bytes(previous)
    replacement=b"[Service]\nExecStart=/usr/bin/false\n"
    backup=installer._write_unit_with_backup(unit,replacement)
    assert Path(backup).read_bytes()==previous
    assert unit.read_bytes()==replacement
    assert installer._write_unit_with_backup(unit,replacement) is None


def test_existing_ui_is_never_deleted_for_in_place_upgrade(tmp_path):
    installer=load_installer();source=tmp_path/"source";target=tmp_path/"installed"
    source.mkdir();target.mkdir()
    (source/"index.html").write_text("new release")
    (target/"index.html").write_text("operator release")
    with pytest.raises(ValueError,match="NEW_RELEASE"):
        installer._stage_new_tree(source,target,mutable_ui=True)
    assert (target/"index.html").read_text()=="operator release"
    fresh=tmp_path/"new-release"
    installer._stage_new_tree(source,fresh,mutable_ui=True)
    installer._stage_new_tree(source,fresh,mutable_ui=True)
    assert (fresh/"index.html").read_text()=="new release"


def test_standalone_install_seeds_same_database_used_by_runtime(tmp_path,monkeypatch):
    from forex_ai.config import load_runtime_config
    installer=load_installer();venv=tmp_path/"venv";venv.mkdir()
    (venv/"pyvenv.cfg").write_text("home = fixture\n")
    python=venv/("Scripts/python.exe" if os.name=="nt" else "bin/python")
    python.parent.mkdir(parents=True)
    import shutil, sys
    shutil.copy2(sys.executable, python)
    (venv/'pyvenv.cfg').write_text(f'home = {Path(getattr(sys, "_base_executable", sys.executable)).parent}\n')
    site_packages = venv / ("Lib/site-packages" if os.name == "nt" else "lib/python3.12/site-packages")
    shutil.copytree(ROOT / "src/forex_ai", site_packages / "forex_ai")
    app=tmp_path/"app"
    import hashlib
    from forex_ai.strategy import package_release as pr_mod
    _orig_validate = pr_mod.validate_release_pin_index
    _pin_sha = hashlib.sha256((ROOT / pr_mod.PIN_INDEX).read_bytes()).hexdigest()
    def _patched_validate(r, rel, **kw):
        if pr_mod.PIN_FIELD not in rel:
            rel = {**rel, pr_mod.PIN_FIELD: _pin_sha}
        return _orig_validate(r, rel, **kw)
    monkeypatch.setattr(pr_mod, "validate_release_pin_index", _patched_validate)
    receipt=installer.install(source_root=ROOT,app_root=app,runtime_venv=venv)
    monkeypatch.delenv("FOREX_AI_DB_PATH",raising=False)
    cfg=load_runtime_config(app/"config/app.yaml")
    assert cfg.db_path==Path(receipt["db_path"])
    assert (app/"config/execution.env").is_file()
    assert (app/"config/telegram.env").is_file()
    unit=(app/"units/forex-ai-execute-pending.service").read_text()
    assert str(app/"config") in unit
    assert "FOREX_AI_REDUCE_ONLY_ENABLED=0" in (app/"config/execution.env").read_text()


@pytest.mark.skipif(os.name=="nt" or shutil.which("bash") is None,reason="POSIX shell smoke test")
def test_optional_mt5_credentials_do_not_abort_container_stub(tmp_path):
    # Only a synthetic UI marker is written. Docker is a local no-op stub.
    bindir=tmp_path/"bin";bindir.mkdir();calls=tmp_path/"calls"
    docker=bindir/"docker"
    docker.write_text('#!/bin/sh\nprintf "%s\\n" "$1" >> "$AUDIT_CALLS"\nexit 0\n')
    docker.chmod(0o700)
    marker=tmp_path/"fixture-ui-marker";marker.write_text("non-production-fixture")
    (tmp_path/"absent.env").write_text("FOREX_AI_EXECUTION_ENABLED=0\n")
    env={"PATH":str(bindir)+os.pathsep+os.defpath,"HOME":str(tmp_path),"TMPDIR":str(tmp_path),
         "AUDIT_CALLS":str(calls),"FOREX_AI_UI_PASSWORD_FILE":str(marker),
         "FOREX_AI_EXECUTION_ENV":str(tmp_path/"absent.env"),"FOREX_AI_MT5_IMAGE":"audit-fixture"}
    result=subprocess.run([shutil.which("bash"),str(ROOT/"scripts/mt5_container.sh"),"start"],
                          env=env,text=True,capture_output=True,timeout=15)
    assert result.returncode==0,result.stderr
    assert "create" in calls.read_text().splitlines()
    assert "start" in calls.read_text().splitlines()


def test_ci_uses_immutable_actions_and_windows_lock():
    for path in (ROOT/".github/workflows").glob("*.yml"):
        workflow=yaml.safe_load(path.read_text())
        for job in workflow["jobs"].values():
            for step in job.get("steps",[]):
                if "uses" in step:
                    assert re.fullmatch(r"actions/[a-z-]+@[0-9a-f]{40}",step["uses"])
                assert step.get("with",{}).get("persist-credentials",False) is False
                if "npm ci" in step.get("run",""):
                    assert "npm ci --ignore-scripts" in step["run"]
    ci=yaml.safe_load((ROOT/".github/workflows/ci.yml").read_text())
    windows=ci["jobs"]["windows"]
    assert "windows" in windows["runs-on"]
    assert any("--require-hashes -r requirements-windows-sandbox.lock" in step.get("run","")
               for step in windows["steps"])


def test_fixed_lot_never_bypasses_missed_sizing_risk_budget():
    from decimal import Decimal as D
    from forex_ai.risk.missed_sizing import MissedSizingInput,calculate_missed_sizing
    result=calculate_missed_sizing(MissedSizingInput(symbol="EURUSD",side="BUY",entry_price=D("1.104"),
        stop_loss=D("1.1"),equity=D("100"),initial_deposit=D("1000"),contract_size=D("100000"),
        volume_min=D("0.01"),volume_step=D("0.01"),fixed_lot=D("1"),allow_forced_min_lot=True))
    assert not result.feasible and result.final_volume==0
    assert result.reason=="FIXED_LOT_EXCEEDS_RISK_BUDGET"


def test_optional_dropins_are_rendered_but_not_activated(tmp_path):
    installer=load_installer()
    output=tmp_path/"optional-units"
    paths=installer.render_optional_dropins(source_root=ROOT,output_root=output,
        runtime_python=tmp_path/"venv/bin/python",app_current=tmp_path/"apps/forex-ai/current",
        config_dir=tmp_path/"config")
    assert len(paths)==2
    for name in paths:
        path=Path(name)
        assert path.name=="50-reviewed.conf" and path.parent.name.endswith(".service.d")
        data=path.read_text()
        assert "@RUNTIME_PYTHON@" not in data and "@WORKER@" not in data
        assert "%h/apps/forex-ai" not in data
    assert not (tmp_path/".config/systemd/user").exists()


def test_unpublished_cleanup_is_bounded_and_preserves_other_release(tmp_path):
    installer=load_installer();releases=tmp_path/"releases";venvs=tmp_path/"venvs"
    releases.mkdir();venvs.mkdir()
    stage=releases/".staging-v0.0.16-fixture";stage.mkdir();(stage/"partial").write_text("fixture")
    venv=venvs/"v0.0.16-fixture";venv.mkdir()
    existing=releases/"v0.0.15";existing.mkdir();(existing/"receipt").write_text("preserve")
    outside=tmp_path/".staging-outside";outside.mkdir()
    with pytest.raises(ValueError,match="PATH_UNSAFE"):
        installer.cleanup_unpublished_stages(staging=outside,releases_root=releases,
                                               staged_venv=venv,venvs_root=venvs)
    assert venv.is_dir() and outside.is_dir()
    installer.cleanup_unpublished_stages(staging=stage,releases_root=releases,staged_venv=venv,venvs_root=venvs)
    assert not stage.exists() and not venv.exists()
    assert (existing/"receipt").read_text()=="preserve"


def test_deploy_does_not_clone_venv_shebangs_and_preserves_published_artifacts():
    text=(ROOT/"scripts/deploy_local.sh").read_text()
    assert 'cp -a "$RUNTIME_VENV/."' not in text
    assert '-m venv --copies "$STAGED_VENV"' in text
    assert 'PUBLISHED=1' in text and text.index('PUBLISHED=1') < text.index('bundle activate')
    assert 'deploy|update|check|status|rollback|resume' in text
