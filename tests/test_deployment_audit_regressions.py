"""Regressions for the v0.0.22 auditor's concrete packaging/evidence failures."""
from __future__ import annotations
from datetime import datetime, timedelta, timezone
from decimal import Decimal as D
import json
from pathlib import Path
import shutil
import subprocess
import sys

import pytest
from forex_ai import config
from forex_ai.release import PRIVATE_CONTROL_FILES, private_control_manifest, assert_synced_with_upstream
from forex_ai.risk.sizing_policy import load_sizing_policy
from forex_ai.risk.tiered_compound import TieredCompoundRiskEngine
from forex_ai.runtime import scan_archive as archive
from forex_ai.journal.db import initialize, connect
from forex_ai.journal.missed_tracker import persist_scan_record

ROOT = Path(__file__).resolve().parents[1]
NOW = datetime(2026, 11, 3, tzinfo=timezone.utc)


@pytest.fixture
def isolated_config(monkeypatch, tmp_path):
    for key in ("FOREX_AI_CONFIG_DIR", "FOREX_AI_PROJECT_ROOT", "FOREX_AI_SIZING_POLICY_PATH",
                "FOREX_AI_OBSERVATION_CONFIG", "FOREX_AI_SCAN_ARCHIVE_CONFIG"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(config, "PROJECT_ROOT", tmp_path / "no-source")
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path / "home"))
    monkeypatch.chdir(tmp_path)
    return tmp_path


def test_installed_prefix_policy_and_worker_settings(isolated_config, monkeypatch):
    prefix = isolated_config / "venv"
    target = prefix / "share/forex-ai/config"
    target.mkdir(parents=True)
    for name in ("sizing-policy.json", "observation-worker.json", "scan-archive.json"):
        shutil.copyfile(ROOT / "config" / name, target / name)
    monkeypatch.setattr(sys, "prefix", str(prefix))
    assert load_sizing_policy().bands[3].risk_fraction == D(".03")
    assert config.load_observation_config()["periodic_seconds"] == 300
    assert archive.load_archive_settings().batch_size == 1000


def test_explicit_missing_policy_never_silently_falls_back(monkeypatch, tmp_path):
    monkeypatch.setenv("FOREX_AI_SIZING_POLICY_PATH", str(tmp_path / "missing.json"))
    with pytest.raises(FileNotFoundError):
        load_sizing_policy()
    # Explicit argument wins even over a bad environment path.
    assert load_sizing_policy(ROOT / "config/sizing-policy.json").schema_version == 1


def test_persistent_policy_wins_and_is_not_overwritten(isolated_config, monkeypatch):
    target = Path.home() / ".config/forex-ai/sizing-policy.json"
    target.parent.mkdir(parents=True)
    raw = json.loads((ROOT / "config/sizing-policy.json").read_text())
    raw["bands"][3]["risk_fraction"] = ".04"
    target.write_text(json.dumps(raw))
    before = target.read_bytes()
    assert load_sizing_policy().bands[3].risk_fraction == D(".04")
    assert target.read_bytes() == before


def test_explicit_config_directory_missing_file_is_an_error(monkeypatch, tmp_path):
    monkeypatch.setenv("FOREX_AI_CONFIG_DIR", str(tmp_path))
    with pytest.raises(FileNotFoundError):
        load_sizing_policy()


@pytest.mark.parametrize("field,value", [("lease_seconds", True), ("schema_version", True),
                                        ("max_attempts", 0), ("periodic_seconds", -1)])
def test_invalid_observation_settings_fail_loudly(tmp_path, field, value):
    raw = json.loads((ROOT / "config/observation-worker.json").read_text())
    raw[field] = value
    selected = tmp_path / "observation.json"
    selected.write_text(json.dumps(raw))
    with pytest.raises(ValueError):
        config.load_observation_config(selected)


@pytest.mark.parametrize("sl,fee,rejection", [
    ("10", "0", None), ("0", "0", "INVALID_INPUT_PARAMETERS"),
    ("10", "-1000", "ZERO_LOSS_PER_LOT"),
])
def test_nominal_and_effective_evidence_share_percentage_units(sl, fee, rejection):
    result = TieredCompoundRiskEngine(D("1000")).calculate_sizing(
        equity=D("1000"), stop_loss_distance=D(sl), contract_size=D("100"),
        symbol="XAUUSD", price_ref=D("2600"), fee_per_lot=D(fee))
    assert result.risk_pct_unit == "percent"
    assert result.nominal_risk_pct == D("3")
    assert result.effective_risk_pct == D("3")
    assert result.risk_budget == D("30")
    assert result.rejection_reason == rejection


def make_controls(directory):
    directory.mkdir()
    for name in PRIVATE_CONTROL_FILES:
        (directory / name).write_text("# Control\nPRIVATE CONTROL DOCUMENT\nRevision: 2026-11-03\n")
    return directory


def test_current_controls_fingerprint_and_revision_validation(tmp_path):
    controls = make_controls(tmp_path / "controls")
    before = private_control_manifest(controls)
    assert len(before["sha256"]) == 5
    first = controls / PRIVATE_CONTROL_FILES[0]
    first.write_text(first.read_text() + "changed\n")
    assert private_control_manifest(controls)["sha256"] != before["sha256"]
    first.write_text(first.read_text().replace("2026-11-03", "2000-01-01"))
    with pytest.raises(ValueError, match="stale"):
        private_control_manifest(controls)
    first.write_text("missing metadata")
    with pytest.raises(ValueError, match="revision missing"):
        private_control_manifest(controls)


def test_extra_or_missing_root_control_cannot_enter_release(tmp_path):
    controls = make_controls(tmp_path / "controls")
    (controls / "AUDIT.md").write_text("historical report must be in a subdirectory")
    with pytest.raises(ValueError, match="Five current"):
        private_control_manifest(controls)


def scans(db):
    initialize(db)
    for name, days, has_setup in [("old-a", 9, False), ("old-b", 8, False),
                                   ("setup", 9, True), ("recent", 1, False)]:
        stamp = NOW - timedelta(days=days)
        persist_scan_record(db, scan_id=name, strategy_id="strategy", strategy_params_hash="params",
                            symbol="XAUUSD", decision_timeframe="M15", closed_bar_time_utc=stamp,
                            observed_at_utc=stamp, run_mode="observe", has_setup=has_setup)


def scan_ids(db):
    with connect(db) as con:
        return {r[0] for r in con.execute("SELECT scan_id FROM scan_records_v1")}


def settings(**kwargs):
    return archive.ArchiveSettings(older_than_days=7, batch_size=1, max_batches=1,
                                   min_free_bytes=0, **kwargs)


def test_archive_preserves_every_row_and_respects_batch_setup_and_age(tmp_path):
    db = tmp_path / "journal.db"
    scans(db)
    target = tmp_path / "archive"
    result = archive.archive_scan_records(db, target, settings=settings(), now=NOW)
    assert result["archived_rows"] == 1
    record = archive.read_scan_archive(Path(result["artifacts"][0]["path"]))["rows"][0]
    assert record["scan_id"] == "old-a"
    assert record["run_mode"] == "observe" and record["strategy_params_hash"] == "params"
    assert scan_ids(db) == {"old-b", "setup", "recent"}
    archive.archive_scan_records(db, target, settings=settings(), now=NOW)
    assert scan_ids(db) == {"setup", "recent"}
    assert archive.archive_scan_records(db, target, settings=settings(), now=NOW)["archived_rows"] == 0


def test_archive_failure_retains_rows_and_retry_reuses_verified_artifact(tmp_path, monkeypatch):
    db = tmp_path / "journal.db"
    scans(db)
    target = tmp_path / "archive"
    reader = archive.read_scan_archive
    def fail(_):
        raise OSError("verification unavailable")
    monkeypatch.setattr(archive, "read_scan_archive", fail)
    with pytest.raises(OSError):
        archive.archive_scan_records(db, target, settings=settings(), now=NOW)
    assert scan_ids(db) == {"old-a", "old-b", "setup", "recent"}
    assert len(list(target.glob("*.gz"))) == 1
    monkeypatch.setattr(archive, "read_scan_archive", reader)
    result = archive.archive_scan_records(db, target, settings=settings(), now=NOW)
    assert result["archived_rows"] == 1 and len(list(target.glob("*.gz"))) == 1


def test_archive_low_disk_does_not_delete_anything(tmp_path, monkeypatch):
    from collections import namedtuple
    db = tmp_path / "journal.db"
    scans(db)
    monkeypatch.setattr(archive.shutil, "disk_usage", lambda _: namedtuple("Usage", "free")(0))
    with pytest.raises(OSError, match="HEADROOM"):
        archive.archive_scan_records(db, tmp_path / "archive", settings=settings(), now=NOW)
    assert len(scan_ids(db)) == 4


def test_missing_journal_cannot_be_reported_as_archived(tmp_path):
    with pytest.raises(FileNotFoundError):
        archive.archive_scan_records(tmp_path / "missing.db", tmp_path / "archive",
                                     settings=settings(), now=NOW)


def test_tag_checkout_requires_exact_remote_tag_even_without_upstream(tmp_path):
    def git(cwd, *args):
        return subprocess.check_output(["git", "-C", str(cwd), *args], text=True).strip()
    bare = tmp_path / "remote.git"
    subprocess.run(["git", "init", "--bare", "-q", str(bare)], check=True)
    repo = tmp_path / "repo"
    subprocess.run(["git", "clone", "-q", str(bare), str(repo)], check=True)
    git(repo, "config", "user.name", "Test")
    git(repo, "config", "user.email", "test@example.invalid")
    (repo / "x").write_text("one")
    (repo / ".gitignore").write_text("_private/\n")
    git(repo, "add", "x", ".gitignore")
    git(repo, "commit", "-qm", "initial")
    git(repo, "tag", "-a", "v0.0.1", "-m", "test")
    git(repo, "push", "-q", "origin", "HEAD", "refs/tags/v0.0.1")
    git(repo, "checkout", "-q", "--detach", "v0.0.1")
    assert_synced_with_upstream(repo)
    from scripts.prepare_release_checkout import prepare_checkout
    (repo / "colleague.txt").write_text("do not stash or commit me")
    checkout = tmp_path / "clean"
    prepare_checkout(repo, checkout, "v0.0.1")
    assert not (checkout / "colleague.txt").exists()
    assert (repo / "colleague.txt").read_text() == "do not stash or commit me"
    assert git(checkout, "status", "--porcelain") == ""
    assert not (checkout / "_private").exists()
    git(repo, "tag", "-a", "v0.0.2", "-m", "not published")
    with pytest.raises(RuntimeError, match="remote"):
        assert_synced_with_upstream(repo)


def test_release_preflight_accepts_bound_real_without_strategy_approval(tmp_path, monkeypatch, capsys):
    from scripts import release_account_preflight as command

    approval = tmp_path / "approval.json"
    approval.write_text("legacy file")
    class Client:
        def __init__(self, _): pass
        def connect(self): return True
        def account_info(self): return {"trade_mode": 2}
        def close(self): pass
    monkeypatch.setattr(command, "MT5Client", Client)
    monkeypatch.setattr(command, "load_runtime_config", lambda: None)
    monkeypatch.setattr(command, "account_matches", lambda _: True)
    monkeypatch.setattr(sys, "argv", ["preflight", "--approval", str(approval)])
    assert command.main() == 0
    assert json.loads(capsys.readouterr().out)["reason_code"] == "RELEASE_BROKER_VERIFIED"
    assert approval.read_text() == "legacy file"
