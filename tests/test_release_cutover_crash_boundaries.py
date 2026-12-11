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
