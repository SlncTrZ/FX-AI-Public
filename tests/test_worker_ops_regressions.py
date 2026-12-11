import os
import sys
from dataclasses import dataclass
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from scripts import backup_db, ops_health, run_macro_pass1


@pytest.mark.parametrize("outcome", ["write_error", "verify_error", "corrupt", "ok"])
def test_backup_prunes_only_after_verified_copy(tmp_path, monkeypatch, outcome):
    source = tmp_path / "live.db"
    target = tmp_path / "forex-test.db"
    monkeypatch.setattr(sys, "argv", ["backup_db", "--destination", str(target)])
    monkeypatch.setattr(backup_db, "load_runtime_config", lambda: SimpleNamespace(db_path=source))
    monkeypatch.setattr(backup_db, "ensure_disk_headroom", Mock())
    calls = []

    def backup(src, dst):
        calls.append(("backup", src, dst))
        if outcome == "write_error":
            raise OSError("write failed")
        return dst

    def verify(dst):
        calls.append(("verify", dst))
        if outcome == "verify_error":
            raise OSError("read failed")
        return outcome

    monkeypatch.setattr(backup_db, "backup_database", backup)
    monkeypatch.setattr(backup_db, "verify_database", verify)
    monkeypatch.setattr(backup_db, "prune_database_records", lambda src: calls.append(("prune", src)))
    expected = [("backup", source, target)]
    if outcome != "write_error":
        expected.append(("verify", target))
    if outcome == "ok":
        assert backup_db.main() == 0
        expected.append(("prune", source))
    else:
        with pytest.raises(RuntimeError if outcome == "corrupt" else OSError):
            backup_db.main()
    assert calls == expected


def test_macro_waits_then_retries_without_claiming(tmp_path, monkeypatch):
    worker = run_macro_pass1
    provider = object()
    factory = Mock(side_effect=[worker.GateUnavailable("offline"), provider])
    monkeypatch.setattr(worker.UniversalDecisionProvider, "from_environment", factory)
    monkeypatch.setattr(worker, "load_runtime_config", lambda: SimpleNamespace(db_path=tmp_path / "db"))
    monkeypatch.setattr(worker, "signal", SimpleNamespace(SIGINT=2, SIGTERM=15, signal=Mock()))
    monkeypatch.setattr(worker, "STOP", False)
    clock = Mock(side_effect=[0, 0, 3])
    sleep = Mock()
    monkeypatch.setattr(worker, "time", SimpleNamespace(monotonic=clock, sleep=sleep))
    cycle = Mock(side_effect=lambda *_: setattr(worker, "STOP", True))
    monkeypatch.setattr(worker, "run_cycle", cycle)
    assert worker.main([]) == 0
    sleep.assert_called_once()
    cycle.assert_called_once_with(tmp_path / "db", provider)


def test_health_cleans_spool_before_new_alert(tmp_path, monkeypatch):
    @dataclass
    class Report:
        healthy: bool = False
        reasons: tuple = ("offline",)

    monkeypatch.setenv("FOREX_AI_ALERT_SPOOL_DIR", str(tmp_path))
    monkeypatch.setattr(ops_health, "load_runtime_config", lambda: SimpleNamespace(db_path=tmp_path / "db"))
    monkeypatch.setattr(ops_health, "assess_runtime_health", lambda *a, **kw: Report())
    monkeypatch.setattr(ops_health, "deliver_alert", Mock(return_value=False))
    stale = tmp_path / "old.json.tmp"
    stale.touch()
    os.utime(stale, (1, 1))
    fresh = tmp_path / "active.json.tmp"
    fresh.touch()
    for index in range(201):
        (tmp_path / f"{index}.json").touch()

    def spool(alert, directory):
        assert len(list(directory.glob("*.json"))) == 200
        assert fresh.exists() and not stale.exists()
        return directory / "new.json"

    monkeypatch.setattr(ops_health, "spool_alert", spool)
    assert ops_health.main() == 2
