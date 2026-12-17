"""L-16: real alias renames and hard child exits; systemd is a test double only."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

from scripts import release_bundle
from scripts.release_bundle import OWNER, atomic_json
from tests.test_release_bundle import runtime, TIMER

ROOT = Path(__file__).resolve().parents[1]


def _child_env():
    """Child processes must import forex_ai/tests/scripts without ambient PYTHONPATH (CI sets none)."""
    env = dict(os.environ)
    parts = [str(ROOT / "src"), str(ROOT)]
    existing = env.get("PYTHONPATH", "")
    if existing:
        parts.append(existing)
    env["PYTHONPATH"] = os.pathsep.join(parts)
    return env


def marker_for(rt,old,new):
    rt.state.mkdir(parents=True,exist_ok=True)
    atomic_json(rt.marker,{"old":old,"new":new,"timers":rt.timers,"services":rt.services})


def test_all_alias_targets_are_validated_before_first_replace(runtime):
    rt,old,new=runtime
    broken={**new,"venv":str(rt.home/"missing-venv")}
    marker_for(rt,old,broken)
    with pytest.raises(RuntimeError,match="RELEASE_TARGET_UNAVAILABLE"):
        rt.switch(broken)
    assert rt.paths()==old
    assert rt.marker.exists()


def test_switch_cannot_run_without_persisted_cutover_fence(runtime):
    rt,old,new=runtime
    with pytest.raises(RuntimeError,match="CUTOVER_FENCE_REQUIRED"):
        rt.switch(new)
    assert rt.paths()==old


@pytest.mark.parametrize("property,value",[("MainPID","123"),("ActiveState","active"),("ActiveState","deactivating")])
def test_stop_success_does_not_override_live_process_evidence(runtime,monkeypatch,property,value):
    rt,old,new=runtime
    if rt._os_name == "nt":
        # On Windows the live-process evidence comes from the task table,
        # not systemctl: mark OWNER stuck so end_task leaves it Running.
        rt._control.stuck.add(OWNER)
    else:
        original=rt.ctl
        def contradictory(*args):
            if args[0]=="show" and args[2]==property and args[-1]==OWNER:return value
            return original(*args)
        monkeypatch.setattr(rt,"ctl",contradictory)
    with pytest.raises(RuntimeError,match="WORKER_DID_NOT_STOP"):
        rt.stop_services([OWNER])
    assert rt.paths()==old


@pytest.mark.skipif(os.name=="nt" or not Path('/proc/self/fd').is_dir(),reason="POSIX directory durability inspection")
def test_each_alias_parent_is_fsynced_before_switch_returns(runtime,monkeypatch):
    rt,old,new=runtime;marker_for(rt,old,new)
    calls=[];original=os.fsync
    def synced(fd):
        calls.append(os.readlink('/proc/self/fd/'+str(fd)))
        return original(fd)
    monkeypatch.setattr(release_bundle.os,"fsync",synced)
    rt.switch(new)
    assert rt.paths()==new
    assert {str(link.parent) for link in rt.links.values()}.issubset(set(calls))


@pytest.mark.parametrize("cut_after",[1,2,3,4])
def test_hard_exit_at_every_alias_boundary_retains_fence_and_recovers_whole_bundle(runtime,cut_after):
    rt,old,new=runtime
    child='''import json,os,sys
from pathlib import Path
from tests.test_release_bundle import FakeSystemd
from scripts import release_bundle
rt=FakeSystemd(Path(sys.argv[1]),Path(sys.argv[2]),os_name=sys.argv[5])
new=json.loads(sys.argv[3]);cut_after=int(sys.argv[4]);count=0
replace=release_bundle.os.replace
links={str(p) for p in rt.links.values()}
def crash_after_replace(src,dst):
    global count
    replace(src,dst)
    if str(dst) in links:
        count+=1
        if count==cut_after:os._exit(91)
release_bundle.os.replace=crash_after_replace
rt.change(new,rollback=False)
raise RuntimeError("fault boundary not reached")
'''
    proc=subprocess.run([sys.executable,"-B","-c",child,str(rt.home),str(rt.db),json.dumps(new),str(cut_after),rt._os_name],
                        capture_output=True,text=True,timeout=30,env=_child_env())
    assert proc.returncode==91,proc.stderr
    record=json.loads(rt.marker.read_text())
    assert record["old"]==old and record["new"]==new
    assert sum(rt.paths()[name]==new[name] for name in rt.links)==cut_after
    with pytest.raises(RuntimeError,match="RELEASE_RECOVERY_REQUIRED"):
        rt.change(new,rollback=False)
    rt.change(None,rollback=True)
    assert rt.paths()==old and not rt.marker.exists() and rt.timers==[TIMER]
    assert rt.events[-1]=="RELEASE_ROLLBACK:v0.1.3"


def test_lift_failure_never_exposes_entry_and_real_change_recovers(runtime, monkeypatch):
    rt, old, new = runtime
    calls = []
    original = rt.lift_entry_fence

    def lift():
        calls.append(rt.marker.is_file())
        if len(calls) == 1:
            raise RuntimeError("INJECTED_LIFT_FAILURE")
        original()

    monkeypatch.setattr(rt, "lift_entry_fence", lift)
    with pytest.raises(RuntimeError, match="RELEASE_ROLLED_BACK:INJECTED_LIFT_FAILURE"):
        rt.change(new, rollback=False)
    assert calls == [True, True]
    assert rt.paths() == old and not rt.marker.exists()


def test_hard_exit_during_actual_lift_preserves_record(runtime):
    rt, old, new = runtime
    child = """
import json, os, sys
from pathlib import Path
from tests.test_release_bundle import FakeSystemd
rt = FakeSystemd(Path(sys.argv[1]), Path(sys.argv[2]), os_name=sys.argv[4])
rt.lift_entry_fence = lambda: os._exit(92)
rt.change(json.loads(sys.argv[3]), rollback=False)
"""
    result = subprocess.run(
        [sys.executable, "-B", "-c", child, str(rt.home), str(rt.db), json.dumps(new), rt._os_name],
        timeout=30, env=_child_env(), creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    assert result.returncode == 92
    record = json.loads(rt.marker.read_text())
    assert record["old"] == old and record["new"] == new
    assert rt.paths() == new
    rt.change(None, rollback=True)
    assert rt.paths() == old and not rt.marker.exists()


@pytest.mark.parametrize("when", ["before", "after"])
@pytest.mark.parametrize("error", [OSError, KeyboardInterrupt])
def test_caught_unlink_fault_retains_recovery_without_restart(tmp_path, monkeypatch, when, error):
    rt = release_bundle.Runtime(tmp_path, tmp_path / "root", tmp_path / "venv", tmp_path / "db")
    rt.state.mkdir(parents=True)
    record = {"old": {}, "new": {}, "services": [release_bundle.ENTRY]}
    atomic_json(rt.marker, record)
    before = rt.marker.read_bytes()
    unlink = Path.unlink

    def fault(path, *args, **kwargs):
        if path == rt.marker:
            if when == "after":
                unlink(path, *args, **kwargs)
            raise error("unlink boundary")
        return unlink(path, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", fault)
    monkeypatch.setattr(rt, "restart", lambda _: pytest.fail("entry exposed"))
    with release_bundle.file_lock(rt.state / "release.lock", exclusive=True, blocking=False):
        with pytest.raises(error, match="unlink boundary"):
            rt.finish_fenced_entry(record, {})
    assert rt.marker.read_bytes() == before


@pytest.mark.parametrize("boundary", ["before_lift", "during_lift", "after_unlink"])
def test_stale_record_is_never_lifted_or_overwritten(tmp_path, monkeypatch, boundary):
    rt = release_bundle.Runtime(tmp_path, tmp_path / "root", tmp_path / "venv", tmp_path / "db")
    rt.state.mkdir(parents=True)
    record = {"old": {}, "new": {}, "services": [release_bundle.ENTRY]}
    other = {**record, "prior_previous": {"core": "other"}}
    atomic_json(rt.marker, other if boundary == "before_lift" else record)
    lifted = []

    def lift():
        lifted.append(True)
        if boundary == "during_lift":
            atomic_json(rt.marker, other)

    def restart(_):
        assert boundary == "after_unlink"
        atomic_json(rt.marker, other)
        raise RuntimeError("foreign record")

    monkeypatch.setattr(rt, "restart", restart)
    monkeypatch.setattr(rt, "lift_entry_fence", lift)
    with release_bundle.file_lock(rt.state / "release.lock", exclusive=True, blocking=False):
        with pytest.raises(RuntimeError, match="RELEASE_CUTOVER_FENCE_CONFLICT"):
            rt.finish_fenced_entry(record, {})
    assert json.loads(rt.marker.read_text()) == other
    assert bool(lifted) == (boundary != "before_lift")


def test_change_does_not_recover_from_a_foreign_final_record(runtime, monkeypatch):
    rt, old, new = runtime
    other = {"old": new, "new": old, "services": [], "timers": [], "owner": "different"}

    def substitute():
        atomic_json(rt.marker, other)

    monkeypatch.setattr(rt, "lift_entry_fence", substitute)
    monkeypatch.setattr(rt, "recover", lambda _: pytest.fail("stale recovery attempted"))
    with pytest.raises(RuntimeError, match="RELEASE_CUTOVER_FENCE_CONFLICT"):
        rt.change(new, rollback=False)
    assert json.loads(rt.marker.read_text()) == other
    assert rt.paths() == new


def test_windows_enable_failure_stays_behind_original_marker(tmp_path):
    class TaskControl:
        def enable_task(self, unit):
            assert unit == release_bundle.ENTRY
            assert rt.marker.is_file()
            raise OSError("enable refused")

    rt = release_bundle.Runtime(tmp_path, tmp_path / "root", tmp_path / "venv", tmp_path / "db",
                                os_name="nt", control=TaskControl())
    rt.state.mkdir(parents=True)
    record = {"old": {}, "new": {}, "services": []}
    atomic_json(rt.marker, record)
    rt._entry_fence_prior = "Ready"
    with release_bundle.file_lock(rt.state / "release.lock", exclusive=True, blocking=False):
        with pytest.raises(OSError, match="enable refused"):
            rt.finish_fenced_entry(record, {})
    assert rt._entry_fence_prior == "Ready"
    assert json.loads(rt.marker.read_text()) == record
