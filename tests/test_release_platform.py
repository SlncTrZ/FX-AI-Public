"""PLAT-H04: release adapter platform hooks.

Windows branches are exercised with the injectable os_name plus a fake
schtasks/PowerShell runner; no Windows host is involved and no Windows
acceptance is claimed here (see PLAT-V09).
"""
import json
import os
import subprocess
import threading
from http.server import BaseHTTPRequestHandler
from pathlib import Path

import pytest

from tests._posix_bash import find_posix_bash, msys_path

from forex_ai.journal.db import SCHEMA_VERSION, initialize
from forex_ai.execution.locking import LockTimeoutError, file_lock
from scripts.release_bundle import (
    DASHBOARD, ENTRY, OWNER, Runtime, WindowsReleaseControl, seal, verify_artifacts,
    python_package,
)


# --- python_package -------------------------------------------------------

def test_python_package_accepts_both_venv_layouts(tmp_path):
    posix = tmp_path / "posix"
    (posix / "lib/python3.12/site-packages/forex_ai").mkdir(parents=True)
    assert python_package(posix).name == "forex_ai"
    windows = tmp_path / "windows"
    (windows / "Lib/site-packages/forex_ai").mkdir(parents=True)
    assert python_package(windows).name == "forex_ai"
    with pytest.raises(RuntimeError, match="RELEASE_PYTHON_PACKAGE_UNAVAILABLE"):
        python_package(tmp_path / "empty")


# --- WindowsReleaseControl with a canned runner ---------------------------

def _completed(stdout="", returncode=0):
    return subprocess.CompletedProcess(args=[], returncode=returncode, stdout=stdout, stderr="")


class _Runner:
    def __init__(self):
        self.calls = []
        self.csv = (
            '"\\ForexAI\\forex-ai-dashboard.service","N/A","Running"\n'
            '"\\ForexAI\\forex-ai-owner-gateway.service","N/A","Ready"\n'
            '"\\ForexAI\\forex-ai-execute-pending.service","N/A","Disabled"\n'
            '"\\ForexAI\\forex-ai-execute-pending.timer","N/A","Ready"\n')
        self.detail = (
            "TaskName: \\ForexAI\\forex-ai-dashboard.service\n"
            "Status: Running\n"
            "Task To Run: C:\\venv\\Scripts\\python.exe C:\\apps\\forex-ai\\current\\scripts\\run_dashboard.py\n"
            "Last Run Time: 11/12/2026 3:00:00 PM\n")
        self.argv = "C:\\venv\\Scripts\\python.exe C:\\apps\\forex-ai\\current\\scripts\\run_dashboard.py\n"
        self.epoch = "1762932000\n"
        self.pid = "4242\n"

    def __call__(self, argv):
        self.calls.append(argv)
        if argv[:2] == ["schtasks", "/Query"] and "/V" not in argv:
            return _completed(self.csv)
        if argv[:2] == ["schtasks", "/Query"]:
            return _completed(self.detail)
        if argv[0] == "powershell":
            script = argv[-1]
            if "CommandLine" in script and "Where-Object" in script:
                return _completed(self.pid)
            if "CommandLine" in script:
                return _completed(self.argv)
            if "CreationDate" in script:
                return _completed(self.epoch)
        return _completed()


def test_windows_control_parses_outputs():
    runner = _Runner()
    control = WindowsReleaseControl(runner=runner)
    tasks = control.query_tasks()
    assert tasks["forex-ai-dashboard.service"]["status"] == "Running"
    assert tasks["forex-ai-owner-gateway.service"]["status"] == "Ready"
    assert control.task_command("forex-ai-dashboard.service").startswith("C:\\venv\\Scripts\\python.exe")
    assert control.task_status("forex-ai-dashboard.service") == "Running"
    assert control.process_argv(4242)[0] == "C:\\venv\\Scripts\\python.exe"
    assert control.process_start_epoch(4242) == 1762932000
    assert control.task_pid("run_dashboard.py") == 4242
    assert control.process_environment(4242, {b"PYTHONPATH"}) == {}
    control.end_task("forex-ai-dashboard.service")
    control.run_task("forex-ai-dashboard.service")
    control.disable_task(ENTRY)
    control.enable_task(ENTRY)
    assert ["schtasks", "/End", "/TN", "ForexAI\\forex-ai-dashboard.service"] in runner.calls
    assert ["schtasks", "/Run", "/TN", "ForexAI\\forex-ai-dashboard.service"] in runner.calls
    assert ["schtasks", "/Change", "/TN", "ForexAI\\forex-ai-execute-pending.service", "/Disable"] in runner.calls


def test_windows_control_missing_task_is_already_disabled():
    # Disabling or ending a task that was never provisioned is already the
    # desired state: no schtasks /Change or /End call is issued. Starting
    # one stays strict: run_task still attempts the call (schtasks fails
    # loudly for a missing task on a real host).
    runner = _Runner()
    runner.csv = ""
    control = WindowsReleaseControl(runner=runner)
    assert control.task_status(ENTRY) == ""
    control.disable_task(ENTRY)
    control.end_task(ENTRY)
    assert not any(c[:2] == ["schtasks", "/Change"] for c in runner.calls)
    assert not any(c[:2] == ["schtasks", "/End"] for c in runner.calls)
    control.run_task(ENTRY)
    assert ["schtasks", "/Run", "/TN", "ForexAI\\forex-ai-execute-pending.service"] in runner.calls


# --- Windows Runtime end-to-end cutover (fake control, real aliases) ------

def _staged(base: Path, tag: str) -> tuple[dict, dict]:
    root, venv = base / "release", base / "venv"
    for path in ("scripts", "src/forex_ai", "config", "deploy", "dashboard/ui/dist/assets"):
        (root / path).mkdir(parents=True, exist_ok=True)
    (venv / "lib/python3.12/site-packages/forex_ai").mkdir(parents=True)
    (root / "src/forex_ai/example.py").write_text(tag)
    (venv / "lib/python3.12/site-packages/forex_ai/example.py").write_text(tag)
    sha = tag[-1] * 40
    (root / "release_manifest.json").write_text(json.dumps({
        "release_tag": tag, "git_sha": sha, "database_schema_version": SCHEMA_VERSION,
        "release_fingerprint": "release-" + sha, "release_timestamp_utc": "2026-11-05T09:00:00Z",
    }))
    ui = root / "dashboard/ui/dist"
    (ui / "index.html").write_text('<script src="/assets/index.js"></script>')
    (ui / "build-integrity.json").write_text(json.dumps({"release_id": f"{tag}:{sha}"}))
    (ui / "assets/index.js").write_text(f"const RELEASE = '{tag}:{sha}';")
    bundle = seal(root, venv)
    return {"core": str(root), "owner": str(root), "monitor": str(root), "venv": str(venv)}, bundle


class _FakeWindowsControl:
    """schtasks/PowerShell behaviour over an in-memory task table."""

    def __init__(self, links, root):
        self.links = links
        self.root = root
        self.events = []
        self.tasks = {}
        scripts = {DASHBOARD: "run_dashboard.py", OWNER: "owner_gateway.py"}
        for name in (DASHBOARD, OWNER):
            self.tasks[name] = {"status": "Running", "pid": 4242, "start": 5,
                                "command": f"{links['venv']}/Scripts/python.exe {links['core']}/scripts/{scripts[name]}"}
        self.tasks["forex-ai-execute-pending.timer"] = {"status": "Ready", "pid": 0, "start": 0,
                                                         "command": f"{links['venv']}/Scripts/python.exe {links['core']}/scripts/execute_pending.py"}
        self.tasks[ENTRY] = {"status": "Disabled", "pid": 0, "start": 0,
                             "command": f"{links['venv']}/Scripts/python.exe {links['core']}/scripts/execute_pending.py"}

    def query_tasks(self):
        return {name: {"status": info["status"]} for name, info in self.tasks.items()}

    def task_command(self, unit):
        return self.tasks.get(unit, {}).get("command", "")

    def task_status(self, unit):
        return self.tasks.get(unit, {}).get("status", "")

    def end_task(self, unit):
        self.events.append(("end", unit))
        if unit in self.tasks:
            self.tasks[unit]["status"] = "Ready"
            self.tasks[unit]["pid"] = 0

    def run_task(self, unit):
        self.events.append(("run", unit))
        if unit in self.tasks:
            self.tasks[unit]["status"] = "Running"
            self.tasks[unit]["pid"] = 4242
            self.tasks[unit]["start"] += 1

    def disable_task(self, unit):
        self.events.append(("disable", unit))
        if unit in self.tasks:
            self.tasks[unit]["status"] = "Disabled"

    def enable_task(self, unit):
        self.events.append(("enable", unit))
        if unit in self.tasks:
            self.tasks[unit]["status"] = "Ready"

    def process_argv(self, pid):
        for info in self.tasks.values():
            if info["pid"] == pid:
                return info["command"].split()
        return []

    def process_start_epoch(self, pid):
        for info in self.tasks.values():
            if info["pid"] == pid:
                return info["start"]
        return 0

    def task_pid(self, fragment):
        for info in self.tasks.values():
            if fragment and fragment in info["command"] and info["pid"]:
                return info["pid"]
        return 0

    def process_environment(self, pid, keys):
        return {}


class _WindowsRuntime(Runtime):
    def assert_unit_paths(self, services, timers):
        assert set(services) == {DASHBOARD, OWNER}

    def verify(self, paths, services, timers, before):
        assert self.paths() == paths and self.marker.exists()
        assert set(services) == {DASHBOARD, OWNER}
        return verify_artifacts(Path(paths["core"]), Path(paths["venv"]))

    def record(self, event, bundle):
        super().record(event, bundle)


@pytest.fixture
def win_runtime(tmp_path):
    old, _ = _staged(tmp_path / "old", "v0.1.3")
    new, _ = _staged(tmp_path / "new", "v0.1.4")
    db = tmp_path / "journal.db"
    initialize(db)
    runtime = _WindowsRuntime(tmp_path, tmp_path / "apps/forex-ai", tmp_path / "runtime-venv", db,
                              os_name="nt")
    for name, link in runtime.links.items():
        link.parent.mkdir(parents=True, exist_ok=True)
        if os.name == "nt":
            import subprocess
            subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(old[name])], check=True, capture_output=True, text=True)
        else:
            link.symlink_to(old[name])
    links = {name: str(link) for name, link in runtime.links.items()}
    runtime._control = _FakeWindowsControl(links, old["core"])
    return runtime, old, new


def test_windows_cutover_end_to_end(win_runtime):
    rt, old, new = win_runtime
    assert rt.change(new, rollback=False)["release_tag"] == "v0.1.4"
    assert rt.paths() == new and not rt.marker.exists()
    assert ("disable", ENTRY) in rt._control.events
    assert ("enable", ENTRY) not in rt._control.events  # prior state was Disabled
    assert rt._control.tasks[DASHBOARD]["status"] == "Running"


def test_windows_entry_fence_restores_enabled_state(win_runtime):
    rt, old, new = win_runtime
    rt._control.tasks[ENTRY]["status"] = "Ready"
    assert rt.change(new, rollback=False)["release_tag"] == "v0.1.4"
    assert ("enable", ENTRY) in rt._control.events


def test_windows_runtime_service_helpers(win_runtime):
    rt, old, new = win_runtime
    assert set(rt.active("service")) == {DASHBOARD, OWNER}
    assert rt.active("timer") == ["forex-ai-execute-pending.timer"]
    assert rt.scheduled(["forex-ai-execute-pending.timer"]) == {"forex-ai-execute-pending.service"}
    assert rt.start_times([DASHBOARD]) == {DASHBOARD: 5}
    rt.drain(["forex-ai-execute-pending.timer"])
    assert rt._control.tasks["forex-ai-execute-pending.timer"]["status"] == "Ready"
    rt.stop_services([DASHBOARD])
    assert rt._control.tasks[DASHBOARD]["status"] == "Ready"
    rt.restart([DASHBOARD])
    assert rt._control.tasks[DASHBOARD]["status"] == "Running"
    rt.resume(["forex-ai-execute-pending.timer"])
    with pytest.raises(RuntimeError, match="RELEASE_SYSTEMCTL_UNAVAILABLE_ON_WINDOWS"):
        rt.ctl("show")


# --- probe() over loopback -------------------------------------------------

class _ProbeHandler(BaseHTTPRequestHandler):
    payload = {}

    def log_message(self, *args):
        pass

    def do_GET(self):
        if self.path == "/api/release":
            body = json.dumps({k: self.payload[k] for k in (
                "pid", "release_id", "bundle_fingerprint", "journal_fingerprint")}).encode()
        elif self.path == "/":
            body = self.payload["index_html"]
        elif self.path == "/assets/index.js":
            body = self.payload["asset_js"]
        else:
            return self.send_response(404) or self.end_headers()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def test_windows_probe_uses_loopback_and_bearer(tmp_path, monkeypatch):
    from http.server import ThreadingHTTPServer
    import forex_ai.release_identity as release_identity
    old, bundle = _staged(tmp_path / "old", "v0.1.3")
    db = tmp_path / "journal.db"
    initialize(db)
    runtime = Runtime(tmp_path, tmp_path / "apps/forex-ai", tmp_path / "runtime-venv", db,
                      os_name="nt")
    for name, link in runtime.links.items():
        link.parent.mkdir(parents=True, exist_ok=True)
        if os.name == "nt":
            import subprocess
            subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(old[name])], check=True, capture_output=True, text=True)
        else:
            link.symlink_to(old[name])
    links = {name: str(link) for name, link in runtime.links.items()}
    runtime._control = _FakeWindowsControl(links, old["core"])
    server = ThreadingHTTPServer(("127.0.0.1", 0), _ProbeHandler)
    port = server.server_address[1]
    index = (Path(old["core"]) / "dashboard/ui/dist/index.html").read_bytes()
    _ProbeHandler.payload = {
        "pid": 4242, "release_id": bundle["release_id"],
        "bundle_fingerprint": bundle["bundle_fingerprint"],
        "journal_fingerprint": release_identity.journal_fingerprint(db),
        "index_html": index,
        "asset_js": (Path(old["core"]) / "dashboard/ui/dist/assets/index.js").read_bytes(),
    }
    monkeypatch.setenv("FOREX_AI_DASHBOARD_PORT", str(port))
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    try:
        runtime.probe(DASHBOARD, bundle)  # must not raise
    finally:
        server.shutdown()
        server.server_close()
        thread.join(2)


# --- change() lock is exclusive -------------------------------------------

def test_change_lock_is_exclusive(tmp_path):
    db = tmp_path / "journal.db"
    initialize(db)
    runtime = Runtime(tmp_path, tmp_path / "apps/forex-ai", tmp_path / "runtime-venv", db)
    runtime.state.mkdir(parents=True, exist_ok=True, mode=0o700)
    with file_lock(runtime.state / "release.lock", exclusive=True, blocking=False):
        with pytest.raises(LockTimeoutError):
            runtime.change(None, rollback=False)


# --- deploy_local.sh guard -------------------------------------------------

def test_deploy_local_refuses_non_linux(tmp_path, monkeypatch):
    # Bare `bash` on Windows resolves to the WSL launcher (System32 precedes
    # Git's bin in PATH); the guard script must run under Git Bash, and the
    # fake `uname` dir must be passed in MSYS form.
    bash = find_posix_bash()
    if bash is None:
        pytest.skip("no POSIX bash (Git Bash) available")
    script = Path(__file__).resolve().parents[1] / "scripts" / "deploy_local.sh"
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    (fake_bin / "uname").write_text("#!/bin/sh\necho Darwin\n")
    (fake_bin / "uname").chmod(0o755)
    env = dict(os.environ, PATH=msys_path(fake_bin) + ":" + os.environ["PATH"])
    res = subprocess.run([bash, str(script)], capture_output=True, text=True, env=env, timeout=30)
    assert res.returncode == 3
    assert "Linux-only" in res.stderr
