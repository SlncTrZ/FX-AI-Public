"""AI-OPS-01 / BUG-014 isolated real-systemd fault-injection gate.

Executed explicitly by .github/workflows/isolated-systemd.yml on a disposable
GitHub-hosted ubuntu-24.04 runner. There is no skip or fake systemd branch:
missing user systemd, foreign forex-ai units, unexpected systemctl arguments,
or missing worker processes fail hard. Every fixture unit is unique and
guarded against the repository's real service/timer names. No host unit files,
linger, privileges, secrets, broker, or external network are used.

Updated: 2026-12-16 23:08
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import secrets
import shutil
import socket
import sqlite3
import subprocess
import sys
import time
from collections.abc import Callable
from contextlib import closing
from http.client import HTTPException
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from forex_ai.journal.db import SCHEMA_VERSION, initialize
from forex_ai.risk.account_guard import account_fingerprint
from scripts import release_bundle as rb
from scripts.release_bundle import Runtime, atomic_json, seal, verify_artifacts

# conftest.py overrides XDG_RUNTIME_DIR per test; keep the runner's real user
# bus settings captured before fixtures run so isolated tests talk to it.
_ORIGINAL_SYSTEMD_ENV = {
    key: os.environ.get(key)
    for key in ("XDG_RUNTIME_DIR", "DBUS_SESSION_BUS_ADDRESS")
}

_GATE_PREFIX_RE = re.compile(r"^forex-ai-it-[a-z0-9][a-z0-9-]{2,80}$")
_UNIT_SUFFIXES = ("dashboard.service", "owner-gateway.service", "entry.service")
_ENTRY_CONDITION = "ConditionPathExists"


def _repo_real_unit_names() -> frozenset[str]:
    names = {
        "forex-ai-dashboard.service",
        "forex-ai-owner-gateway.service",
        "forex-ai-execute-pending.service",
        "forex-ai-kronos.service",
    }
    deploy = ROOT / "deploy"
    if deploy.is_dir():
        names.update(
            path.name for path in deploy.iterdir()
            if path.is_file() and path.name.endswith((".service", ".timer"))
        )
    return frozenset(names)


REAL_UNIT_NAMES = _repo_real_unit_names()


class GateError(RuntimeError):
    """Fail-closed condition for the isolated real-systemd gate."""


class IsolatedRuntime(Runtime):
    """Production release Runtime with a strict systemctl argument guard.

    All cutover/recovery logic (change, recover, drain, switch, verify,
    sync_systemd_units, finish_fenced_entry) is inherited from production.
    Only systemctl calls are guarded so this test can never mutate or even
    query a real service name outside its unique fixture unit set.
    """

    def __init__(self, home: Path, root: Path, venv: Path, db: Path, *,
                 prefix: str, allowed_units: set[str] | frozenset[str]):
        super().__init__(home, root, venv, db)
        validate_gate_prefix(prefix)
        allowed = frozenset(allowed_units)
        if len(allowed) != 3:
            raise GateError("ISOLATED_UNIT_SET_INVALID")
        for unit in allowed:
            validate_isolated_unit(unit, prefix=prefix, allowed=allowed)
        self._gate_prefix = prefix
        self._allowed_units = allowed
        self._finish_observer: Callable[[dict, dict], None] | None = None

    def _guard_unit(self, unit: str) -> None:
        validate_isolated_unit(unit, prefix=self._gate_prefix, allowed=self._allowed_units)

    def ctl(self, *args: str, timeout: float = 90.0) -> str:
        if not args:
            raise GateError("SYSTEMCTL_ARGUMENTS_MISSING")
        action = args[0]
        if action == "daemon-reload":
            if len(args) != 1:
                raise GateError("UNEXPECTED_DAEMON_RELOAD_ARGUMENTS")
        elif action == "show":
            if len(args) != 5 or args[1] != "-p" or args[3] != "--value":
                raise GateError("UNEXPECTED_SYSTEMCTL_SHOW_ARGUMENTS")
            self._guard_unit(args[-1])
        elif action in {"stop", "restart", "start"}:
            units = list(args[1:])
            if not units:
                raise GateError("SYSTEMCTL_UNIT_LIST_EMPTY:" + action)
            for unit in units:
                self._guard_unit(unit)
        elif action == "list-units":
            for arg in args[1:]:
                if any(ch in arg for ch in "*?[]") and arg not in {
                    "forex-ai-*.service", "forex-ai-*.timer",
                }:
                    raise GateError("UNEXPECTED_SYSTEMCTL_GLOB:" + arg)
        else:
            raise GateError("UNEXPECTED_SYSTEMCTL_ACTION:" + action)
        output = super().ctl(*args, timeout=timeout)
        if action == "list-units":
            for line in output.splitlines():
                parts = line.split()
                if parts and parts[0].endswith((".service", ".timer")):
                    self._guard_unit(parts[0])
        return output

    def finish_fenced_entry(self, record: dict, paths: dict) -> None:
        observer = self._finish_observer
        if observer is not None:
            observer(record, paths)
        super().finish_fenced_entry(record, paths)


def validate_gate_prefix(prefix: str) -> None:
    if not isinstance(prefix, str) or not _GATE_PREFIX_RE.fullmatch(prefix) or prefix.endswith("-"):
        raise GateError("ISOLATED_UNIT_PREFIX_REJECTED:" + repr(prefix))


def build_test_units(prefix: str) -> dict[str, str]:
    validate_gate_prefix(prefix)
    return {
        "dashboard": prefix + "-dashboard.service",
        "owner": prefix + "-owner-gateway.service",
        "entry": prefix + "-entry.service",
    }


def validate_isolated_unit(unit: str, *, prefix: str, allowed: set[str] | frozenset[str] | None = None) -> None:
    validate_gate_prefix(prefix)
    if not isinstance(unit, str) or unit in REAL_UNIT_NAMES:
        raise GateError("REAL_OR_FORBIDDEN_UNIT_REJECTED:" + repr(unit))
    if any(ch in unit for ch in "*?[]/\\ \t\r\n"):
        raise GateError("UNSAFE_UNIT_NAME_REJECTED:" + repr(unit))
    head = prefix + "-"
    if not unit.startswith(head):
        raise GateError("FOREIGN_UNIT_REJECTED:" + repr(unit))
    suffix = unit[len(head):]
    if suffix not in _UNIT_SUFFIXES:
        raise GateError("UNEXPECTED_UNIT_SUFFIX_REJECTED:" + repr(unit))
    if allowed is not None and unit not in allowed:
        raise GateError("UNIT_OUTSIDE_ALLOWED_SET_REJECTED:" + repr(unit))


def validate_cleanup_listed_unit(unit: str, *, base_prefix: str) -> None:
    validate_gate_prefix(base_prefix)
    if not isinstance(unit, str) or unit in REAL_UNIT_NAMES:
        raise GateError("REAL_OR_FORBIDDEN_CLEANUP_UNIT_REJECTED:" + repr(unit))
    pattern = re.escape(base_prefix) + r"-[0-9a-f]{8}-(?:dashboard|owner-gateway|entry)\.service"
    if not re.fullmatch(pattern, unit):
        raise GateError("CLEANUP_UNIT_OUTSIDE_PREFIX_REJECTED:" + repr(unit))


def _require_posix_host() -> None:
    if os.name != "posix":
        raise GateError("ISOLATED_SYSTEMD_GATE_REQUIRES_LINUX")


def _systemd_user_env() -> dict[str, str]:
    if os.name != "posix" or not callable(getattr(os, "getuid", None)):
        raise GateError("ISOLATED_SYSTEMD_REQUIRES_POSIX_HOST")
    env = dict(os.environ)
    xdg = _ORIGINAL_SYSTEMD_ENV.get("XDG_RUNTIME_DIR")
    if not xdg:
        candidate = Path(f"/run/user/{os.getuid()}")
        if not candidate.is_dir():
            raise GateError("SYSTEMD_USER_RUNTIME_DIR_UNAVAILABLE:no real user systemd manager")
        xdg = str(candidate)
    env["XDG_RUNTIME_DIR"] = xdg
    dbus = _ORIGINAL_SYSTEMD_ENV.get("DBUS_SESSION_BUS_ADDRESS")
    if not dbus and (Path(xdg) / "bus").exists():
        dbus = f"unix:path={Path(xdg) / 'bus'}"
    if dbus:
        env["DBUS_SESSION_BUS_ADDRESS"] = dbus
    else:
        env.pop("DBUS_SESSION_BUS_ADDRESS", None)
    return env


def _systemctl(env: dict[str, str], *args: str, check: bool = True,
               timeout: int = 30) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["systemctl", "--user", *args], env=env, text=True,
        capture_output=True, timeout=timeout, check=check,
    )


def _proc_alive(pid: int) -> bool:
    if pid <= 0 or not Path("/proc").is_dir():
        return False
    try:
        raw = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
    except OSError:
        return False
    try:
        state = raw.rsplit(")", 1)[1].split()[0]
    except IndexError:
        return False
    return state != "Z"


def _wait_pids_gone(pids: list[int], timeout: float = 10.0) -> None:
    deadline = time.monotonic() + timeout
    while any(_proc_alive(pid) for pid in pids):
        if time.monotonic() >= deadline:
            alive = [pid for pid in pids if _proc_alive(pid)]
            raise GateError("WORKER_PID_STILL_ALIVE:" + ",".join(map(str, alive)))
        time.sleep(0.1)


def _free_loopback_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _db_state(db: Path) -> dict[str, Any]:
    with closing(sqlite3.connect(db)) as con:
        control = con.execute(
            "SELECT singleton, armed, kill_switch, maintenance_mode, reason "
            "FROM trading_control_state ORDER BY singleton"
        ).fetchall()
        counts = {
            table: int(con.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])
            for table in (
                "order_intents_v1", "execution_claims_v1", "risk_reservations_v1",
                "execution_risk_reservations_v1", "account_candidate_claims_v1",
            )
        }
    return {"control": control, "counts": counts}


def _release_audit(db: Path) -> list[dict[str, Any]]:
    with closing(sqlite3.connect(db)) as con:
        rows = con.execute(
            "SELECT event_type, entity_id, payload_json FROM audit_events "
            "WHERE source='release_bundle' ORDER BY id"
        ).fetchall()
    return [
        {"event_type": row[0], "entity_id": row[1], "payload": json.loads(row[2])}
        for row in rows
    ]


def _config_hashes(home: Path) -> dict[str, str | None]:
    config = home / ".config" / "forex-ai"
    result: dict[str, str | None] = {}
    for name in ("strategy.yaml", "strategy.last-good.yaml",
                 "account_fingerprint", "execution.env"):
        path = config / name
        result[name] = (
            hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else None
        )
    return result


_WORKER_SOURCE = r'''#!/usr/bin/env python3
"""Isolated worker for the AI-OPS-01/BUG-014 real-systemd gate."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import socketserver
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path


def _load_snapshot(root: Path) -> dict:
    bundle = json.loads((root / "release_bundle.json").read_text(encoding="utf-8"))
    ui = root / "dashboard" / "ui" / "dist"
    index = (ui / "index.html").read_bytes()
    assets = {}
    assets_dir = ui / "assets"
    if assets_dir.is_dir():
        for path in sorted(assets_dir.rglob("*")):
            if path.is_file() and not path.is_symlink():
                assets[path.relative_to(ui).as_posix()] = path.read_bytes()
    return {"bundle": bundle, "index": index, "assets": assets}


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--mode", choices=("dashboard", "owner", "entry"), required=True)
    parser.add_argument("--db", required=True)
    parser.add_argument("--socket", required=True)
    parser.add_argument("--port", type=int, required=True)
    args = parser.parse_args()
    if args.mode == "entry":
        while True:
            time.sleep(60)
    root = Path(__file__).resolve().parents[1]
    snapshot = _load_snapshot(root)
    bundle = snapshot["bundle"]
    report = {
        "pid": os.getpid(),
        "release_id": bundle["release_id"],
        "bundle_fingerprint": bundle["bundle_fingerprint"],
        "journal_fingerprint": hashlib.sha256(str(Path(args.db).resolve()).encode()).hexdigest(),
    }
    index = snapshot["index"]
    assets = snapshot["assets"]

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt, *values):
            return

        def do_GET(self):
            route = self.path.split("?", 1)[0]
            if route in ("/api/release", "/_release_probe"):
                body = json.dumps(report, sort_keys=True).encode("utf-8")
                content_type = "application/json"
            elif route == "/" and args.mode == "dashboard":
                body = index
                content_type = "text/html; charset=utf-8"
            elif args.mode == "dashboard" and route.startswith("/assets/"):
                body = assets.get(route.lstrip("/"))
                if body is None:
                    self.send_error(404)
                    return
                content_type = "application/javascript"
            else:
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    if args.mode == "dashboard":
        socket_path = Path(args.socket)
        socket_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            socket_path.unlink()
        except FileNotFoundError:
            pass

        class UnixHTTPServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
            daemon_threads = True

        server = UnixHTTPServer(str(socket_path), Handler)
        os.chmod(socket_path, 0o600)
        try:
            server.serve_forever()
        finally:
            server.server_close()
            try:
                socket_path.unlink()
            except FileNotFoundError:
                pass
    else:
        server = ThreadingHTTPServer(("127.0.0.1", args.port), Handler)
        try:
            server.serve_forever()
        finally:
            server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
'''


def _stage_release(base: Path, tag: str, *, entry_executable: bool = True) -> dict[str, str]:
    root, venv = base / "release", base / "venv"
    for path in ("scripts", "src/forex_ai", "config", "deploy",
                 "dashboard/ui/dist/assets"):
        (root / path).mkdir(parents=True, exist_ok=True)
    python_dir = f"python{sys.version_info.major}.{sys.version_info.minor}"
    package = venv / "lib" / python_dir / "site-packages" / "forex_ai"
    (venv / "bin").mkdir(parents=True, exist_ok=True)
    package.mkdir(parents=True, exist_ok=True)
    (venv / "bin" / "python").symlink_to(Path(sys.executable).resolve())
    if entry_executable:
        (venv / "bin" / "entry-python").symlink_to(Path(sys.executable).resolve())
    (root / "src/forex_ai/example.py").write_text(tag, encoding="utf-8")
    (package / "example.py").write_text(tag, encoding="utf-8")
    (root / "scripts/isolated_gate_worker.py").write_text(_WORKER_SOURCE, encoding="utf-8")
    (root / "config/README.txt").write_text("isolated fixture config\n", encoding="utf-8")
    (root / "deploy/README.txt").write_text("runtime fixture units only; no production unit files\n", encoding="utf-8")
    sha = hashlib.sha1(tag.encode("utf-8")).hexdigest()
    release_id = f"{tag}:{sha}"
    (root / "release_manifest.json").write_text(json.dumps({
        "release_tag": tag,
        "version": tag.removeprefix("v"),
        "git_sha": sha,
        "database_schema_version": SCHEMA_VERSION,
        "release_fingerprint": "release-" + sha,
        "release_timestamp_utc": "2026-12-16T00:00:00Z",
    }), encoding="utf-8")
    ui = root / "dashboard/ui/dist"
    (ui / "index.html").write_text('<script src="/assets/index.js"></script>', encoding="utf-8")
    (ui / "build-integrity.json").write_text(json.dumps({"release_id": release_id}), encoding="utf-8")
    (ui / "assets/index.js").write_text(f"const RELEASE = '{release_id}';", encoding="utf-8")
    seal(root, venv)
    return {
        "core": str(root), "owner": str(root), "monitor": str(root),
        "venv": str(venv),
    }


class GateEnvironment:
    """Per-case disposable HOME, journal, releases and real runtime-scoped units."""

    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *,
                 with_predecessor: bool, break_new_entry_exec: bool = False):
        _require_posix_host()
        self.tmp_path = tmp_path
        self.monkeypatch = monkeypatch
        self.systemd_env = _systemd_user_env()
        monkeypatch.setenv("XDG_RUNTIME_DIR", self.systemd_env["XDG_RUNTIME_DIR"])
        if "DBUS_SESSION_BUS_ADDRESS" in self.systemd_env:
            monkeypatch.setenv("DBUS_SESSION_BUS_ADDRESS", self.systemd_env["DBUS_SESSION_BUS_ADDRESS"])
        else:
            monkeypatch.delenv("DBUS_SESSION_BUS_ADDRESS", raising=False)
        for name in ("FOREX_AI_SCHEDULED_UPDATE", "FOREX_AI_MANUAL_UPDATE",
                     "FOREX_AI_STRATEGY_CONFIG", "FOREX_AI_CONFIG_DIR",
                     "FOREX_AI_PROJECT_ROOT", "FOREX_AI_DB_PATH"):
            monkeypatch.delenv(name, raising=False)
        base_prefix = os.environ.get("FX_AI_SYSTEMD_GATE_PREFIX", "forex-ai-it-local")
        validate_gate_prefix(base_prefix)
        self.prefix = f"{base_prefix}-{secrets.token_hex(4)}"
        validate_gate_prefix(self.prefix)
        self.units = build_test_units(self.prefix)
        self.allowed = frozenset(self.units.values())
        monkeypatch.setattr(rb, "DASHBOARD", self.units["dashboard"])
        monkeypatch.setattr(rb, "OWNER", self.units["owner"])
        monkeypatch.setattr(rb, "ENTRY", self.units["entry"])

        self.work = tmp_path / f"systemd-gate-{secrets.token_hex(3)}"
        self.home = self.work / "home"
        self.home.mkdir(parents=True)
        self.db = self.home / "journal.db"
        initialize(self.db)
        with closing(sqlite3.connect(self.db)) as con:
            con.execute(
                "INSERT INTO trading_control_state "
                "(singleton, armed, kill_switch, maintenance_mode, updated_at_utc, reason) "
                "VALUES (1, 0, 1, 0, '2026-12-16T00:00:00+00:00', 'ISOLATED_FIXTURE')"
            )
            con.commit()
        config = self.home / ".config" / "forex-ai"
        config.mkdir(parents=True, mode=0o700)
        (config / "strategy.yaml").write_text("schema_version: 1\nstrategies: {}\n", encoding="utf-8")
        (config / "strategy.last-good.yaml").write_text(
            "schema_version: 1\nstrategies: {}\n", encoding="utf-8"
        )
        binding = account_fingerprint({
            "login": 900001, "server": "Isolated-Server", "currency": "USD",
        })
        (config / "account_fingerprint").write_text(binding + "\n", encoding="utf-8")
        (config / "account_fingerprint").chmod(0o600)
        (config / "execution.env").write_text("MT5_ENGINE=fixture\n", encoding="utf-8")
        (config / "execution.env").chmod(0o600)

        self.predecessor = _stage_release(self.work / "releases/v9.0.0", "v9.0.0")
        self.old = _stage_release(self.work / "releases/v9.0.1", "v9.0.1")
        self.new = _stage_release(
            self.work / "releases/v9.0.2", "v9.0.2",
            entry_executable=not break_new_entry_exec,
        )
        self.runtime = IsolatedRuntime(
            self.home, self.home / "apps/forex-ai", self.home / "runtime-venv",
            self.db, prefix=self.prefix, allowed_units=self.allowed,
        )
        for name, link in self.runtime.links.items():
            link.parent.mkdir(parents=True, exist_ok=True)
            link.symlink_to(self.old[name], target_is_directory=True)
        if with_predecessor:
            self.runtime.state.mkdir(parents=True, exist_ok=True, mode=0o700)
            atomic_json(self.runtime.previous, self.predecessor)
        self.socket_path = self.home / "dashboard.sock"
        self.port = _free_loopback_port()
        self.initial_pids: dict[str, int] = {}
        self._started_units: list[str] = []
        self._fixture_unit_files: list[Path] = []
        self._closed = False

    def _child_env(self) -> dict[str, str]:
        env = dict(os.environ)
        parts = [str(ROOT / "src"), str(ROOT)]
        if env.get("PYTHONPATH"):
            parts.append(env["PYTHONPATH"])
        env["PYTHONPATH"] = os.pathsep.join(parts)
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        return env

    def _preflight(self) -> None:
        if not shutil.which("systemctl"):
            raise GateError("SYSTEMCTL_UNAVAILABLE")
        avail = _systemctl(self.systemd_env, "show-environment", check=False)
        if avail.returncode != 0:
            raise GateError("SYSTEMD_USER_BUS_UNAVAILABLE:" + avail.stderr.strip())
        listed = _systemctl(
            self.systemd_env, "list-units", "--all", "--plain", "--no-legend",
            "--no-pager", "forex-ai-*.service", "forex-ai-*.timer", check=False,
        )
        if listed.returncode != 0:
            raise GateError("SYSTEMD_LIST_UNITS_FAILED:" + listed.stderr.strip())
        names = [
            line.split()[0] for line in listed.stdout.splitlines()
            if line.split()
        ]
        if names:
            raise GateError(
                "PREEXISTING_FOREX_AI_UNITS_REFUSING_TO_TOUCH:" + ",".join(names)
            )

    def _start_unit(self, role: str) -> None:
        unit = self.units[role]
        validate_isolated_unit(unit, prefix=self.prefix, allowed=self.allowed)
        executable = self.runtime.links["venv"] / "bin" / (
            "entry-python" if role == "entry" else "python"
        )
        script = self.runtime.links["core"] / "scripts/isolated_gate_worker.py"
        # A stopped transient unit can be garbage-collected. Keep genuine
        # Type/ExecStart definitions reloadable across drain, crash and restart.
        def quote(value: str) -> str:
            return json.dumps(value.replace("%", "%%"), ensure_ascii=False)

        unit_dir = Path(self.systemd_env["XDG_RUNTIME_DIR"]) / "systemd" / "user"
        unit_dir.mkdir(parents=True, exist_ok=True)
        definition = unit_dir / unit
        unit_lines = ["# FX_AI_SYSTEMD_GATE_FIXTURE", "[Unit]", "Description=FX-AI isolated systemd gate worker"]
        if role == "entry":
            unit_lines.append(f"{_ENTRY_CONDITION}=!{str(self.runtime.marker).replace(chr(37), chr(37) * 2)}")
        # systemd's single-path directive does not unquote a JSON string.
        working_directory = str(self.runtime.links["core"]).replace("%", "%%")
        unit_lines.extend([
            "[Service]", "Type=simple", "TimeoutStopSec=5s", "Restart=no",
            f"WorkingDirectory={working_directory}",
        ])
        unit_env = {
            "HOME": str(self.home),
            "FOREX_AI_DASHBOARD_SOCKET": str(self.socket_path),
            "FOREX_AI_OWNER_PORT": str(self.port),
            "PYTHONPATH": "",
            "PYTHONDONTWRITEBYTECODE": "1",
        }
        unit_lines.extend(f"Environment={quote(f'{key}={value}')}" for key, value in unit_env.items())
        argv = [
            str(executable), str(script), "--mode", role, "--db", str(self.db),
            "--socket", str(self.socket_path), "--port", str(self.port),
        ]
        unit_lines.append("ExecStart=:" + " ".join(quote(arg) for arg in argv))
        with definition.open("x", encoding="utf-8") as stream:
            self._fixture_unit_files.append(definition)
            stream.write("\n".join(unit_lines) + "\n")
        _systemctl(self.systemd_env, "daemon-reload")
        self._started_units.append(unit)
        _systemctl(self.systemd_env, "start", unit)

    def wait_active(self, role: str, timeout: float = 20.0) -> int:
        unit = self.units[role]
        deadline = time.monotonic() + timeout
        last = ""
        while time.monotonic() < deadline:
            try:
                state = self.runtime.ctl("show", "-p", "ActiveState", "--value", unit)
                pid = int(self.runtime.ctl("show", "-p", "MainPID", "--value", unit) or 0)
            except subprocess.CalledProcessError as exc:
                last = f"systemctl error {exc.returncode}"
            else:
                last = f"state={state!r} pid={pid}"
                if state == "active" and pid > 0 and _proc_alive(pid):
                    return pid
            time.sleep(0.1)
        raise GateError(f"TRANSIENT_UNIT_NOT_ACTIVE:{unit}:{last}")

    def start(self) -> None:
        self._preflight()
        for role in ("dashboard", "owner", "entry"):
            self._start_unit(role)
            self.wait_active(role)
        self.initial_pids = self.assert_workers_live(self.old)

    def unit_state(self, role: str) -> dict[str, Any]:
        unit = self.units[role]
        return {
            "active": self.runtime.ctl("show", "-p", "ActiveState", "--value", unit),
            "pid": int(self.runtime.ctl("show", "-p", "MainPID", "--value", unit) or 0),
            "sub": self.runtime.ctl("show", "-p", "SubState", "--value", unit),
        }

    def assert_workers_stopped(self, old_pids: dict[str, int] | None = None) -> None:
        for role in ("dashboard", "owner", "entry"):
            state = self.unit_state(role)
            if state["active"] not in {"inactive", "failed"} or state["pid"] != 0:
                raise GateError(f"WORKER_NOT_DRAINED:{self.units[role]}:{state}")
        if old_pids:
            _wait_pids_gone(list(old_pids.values()))

    def _probe_with_retry(self, service: str, bundle: dict, timeout: float = 8.0) -> None:
        deadline = time.monotonic() + timeout
        last: Exception | None = None
        while time.monotonic() < deadline:
            try:
                self.runtime.probe(service, bundle)
                return
            except (OSError, ValueError, RuntimeError) as exc:
                last = exc
                time.sleep(0.1)
        raise GateError(f"WORKER_PROBE_FAILED:{service}:{last}") from last

    def assert_workers_live(self, paths: dict[str, str]) -> dict[str, int]:
        expected_root = Path(paths["core"]).resolve()
        bundle = verify_artifacts(Path(paths["core"]), Path(paths["venv"]))
        pids: dict[str, int] = {}
        for role in ("dashboard", "owner", "entry"):
            state = self.unit_state(role)
            if state["active"] != "active" or state["pid"] <= 0 or not _proc_alive(state["pid"]):
                raise GateError(f"WORKER_NOT_LIVE:{self.units[role]}:{state}")
            pids[role] = state["pid"]
            argv = self.runtime.process_command_line(state["pid"])
            if not argv or not argv[0].startswith(str(self.runtime.links["venv"]) + "/bin/"):
                raise GateError(f"WORKER_VENV_ARGV_MISMATCH:{self.units[role]}:{argv}")
            alias = str(self.runtime.links["core"])
            if not any(
                arg.startswith(alias + "/") and Path(arg).resolve().is_relative_to(expected_root)
                for arg in argv[1:]
            ):
                raise GateError(f"WORKER_ALIAS_ARGV_MISMATCH:{self.units[role]}:{argv}")
        self._probe_with_retry(rb.DASHBOARD, bundle)
        self._probe_with_retry(rb.OWNER, bundle)
        return pids

    def run_crash_child(self, fault: str, *, cut_after: int = 1) -> subprocess.CompletedProcess[str]:
        spec = {
            "prefix": self.prefix,
            "allowed": sorted(self.allowed),
            "home": str(self.home),
            "root": str(self.runtime.links["core"].parent),
            "venv": str(self.runtime.links["venv"]),
            "db": str(self.db),
            "new": self.new,
            "fault": fault,
            "cut_after": cut_after,
            "dashboard": self.units["dashboard"],
            "owner": self.units["owner"],
            "entry": self.units["entry"],
        }
        return subprocess.run(
            [sys.executable, "-B", "-c", _CRASH_CHILD, json.dumps(spec)],
            cwd=ROOT, env=self._child_env(), text=True, capture_output=True,
            timeout=120, check=False,
        )

    def config_hashes(self) -> dict[str, str | None]:
        return _config_hashes(self.home)

    def db_state(self) -> dict[str, Any]:
        return _db_state(self.db)

    def audit(self) -> list[dict[str, Any]]:
        return _release_audit(self.db)

    def previous_paths(self) -> dict[str, str] | None:
        if not self.runtime.previous.is_file():
            return None
        return json.loads(self.runtime.previous.read_text(encoding="utf-8"))

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        errors: list[str] = []
        try:
            avail = _systemctl(self.systemd_env, "show-environment", check=False)
            if avail.returncode != 0:
                if self._started_units:
                    errors.append("CLEANUP_BUS_UNAVAILABLE:" + avail.stderr.strip())
            else:
                listed = _systemctl(
                    self.systemd_env, "list-units", "--all", "--plain",
                    "--no-legend", "--no-pager", f"{self.prefix}-*.service",
                    check=False,
                )
                if listed.returncode != 0:
                    errors.append("CLEANUP_LIST_FAILED:" + listed.stderr.strip())
                else:
                    found: list[str] = []
                    for line in listed.stdout.splitlines():
                        parts = line.split()
                        if not parts:
                            continue
                        unit = parts[0]
                        try:
                            validate_isolated_unit(
                                unit, prefix=self.prefix, allowed=self.allowed
                            )
                        except GateError as exc:
                            errors.append(str(exc))
                            continue
                        found.append(unit)
                    targets = sorted(set(found) | set(self._started_units))
                    for unit in targets:
                        try:
                            validate_isolated_unit(
                                unit, prefix=self.prefix, allowed=self.allowed
                            )
                        except GateError as exc:
                            errors.append(str(exc))
                            continue
                        _systemctl(self.systemd_env, "stop", unit, check=False, timeout=15)
                    if targets:
                        _systemctl(
                            self.systemd_env, "reset-failed", *targets,
                            check=False, timeout=15,
                        )
                        for unit in targets:
                            show = _systemctl(
                                self.systemd_env, "show", "-p", "ActiveState",
                                "--value", unit, check=False, timeout=15,
                            )
                            if show.returncode == 0 and show.stdout.strip() in {
                                "active", "activating", "reloading", "deactivating"
                            }:
                                errors.append(
                                    f"CLEANUP_UNIT_STILL_ACTIVE:{unit}:{show.stdout.strip()}"
                                )
        finally:
            for fixture in self._fixture_unit_files:
                fixture.unlink(missing_ok=True)
            if self._fixture_unit_files:
                reload = _systemctl(self.systemd_env, "daemon-reload", check=False, timeout=15)
                if reload.returncode != 0:
                    errors.append("CLEANUP_DAEMON_RELOAD_FAILED:" + reload.stderr.strip())
            self._fixture_unit_files.clear()
            self._started_units.clear()
        if errors:
            raise GateError("; ".join(errors))


def assert_audit_event(events: list[dict[str, Any]], index: int, event_type: str,
                       bundle: dict[str, Any]) -> None:
    if len(events) <= index:
        raise GateError(f"MISSING_RELEASE_RECEIPT:{event_type}:{index}:{events}")
    event = events[index]
    if (event["event_type"] != event_type
            or event["entity_id"] != bundle["bundle_fingerprint"]
            or event["payload"].get("release_id") != bundle["release_id"]
            or event["payload"].get("bundle_fingerprint") != bundle["bundle_fingerprint"]):
        raise GateError(f"INVALID_RELEASE_RECEIPT:{event_type}:{event}")


def cleanup_stale_prefix(base_prefix: str) -> list[str]:
    validate_gate_prefix(base_prefix)
    env = _systemd_user_env()
    avail = _systemctl(env, "show-environment", check=False)
    if avail.returncode != 0:
        print(f"isolated-systemd cleanup skipped: user systemd unavailable: {avail.stderr.strip()}")
        return []
    listed = _systemctl(
        env, "list-units", "--all", "--plain", "--no-legend", "--no-pager",
        f"{base_prefix}-*.service", check=False,
    )
    if listed.returncode != 0:
        raise GateError("CLEANUP_LIST_FAILED:" + listed.stderr.strip())
    units: list[str] = []
    for line in listed.stdout.splitlines():
        parts = line.split()
        if parts and parts[0].endswith(".service"):
            unit = parts[0]
            validate_cleanup_listed_unit(unit, base_prefix=base_prefix)
            units.append(unit)
    fixture_paths: dict[str, Path] = {}
    unit_dir = Path(env["XDG_RUNTIME_DIR"]) / "systemd" / "user"
    for path in unit_dir.glob(f"{base_prefix}-*.service"):
        validate_cleanup_listed_unit(path.name, base_prefix=base_prefix)
        if path.is_symlink() or not path.is_file():
            raise GateError(f"CLEANUP_UNEXPECTED_FIXTURE_PATH:{path.name}")
        with path.open(encoding="utf-8") as stream:
            if stream.readline().strip() != "# FX_AI_SYSTEMD_GATE_FIXTURE":
                raise GateError(f"CLEANUP_UNKNOWN_FIXTURE_OWNER:{path.name}")
        fixture_paths[path.name] = path
    units = sorted(set(units) | fixture_paths.keys())
    if not units:
        return []
    _systemctl(env, "stop", *units, check=False, timeout=30)
    _systemctl(env, "reset-failed", *units, check=False, timeout=30)
    for unit in units:
        show = _systemctl(
            env, "show", "-p", "ActiveState", "--value", unit, check=False, timeout=15,
        )
        if show.returncode == 0 and show.stdout.strip() in {
            "active", "activating", "reloading", "deactivating"
        }:
            raise GateError(f"CLEANUP_UNIT_STILL_ACTIVE:{unit}:{show.stdout.strip()}")
    for path in fixture_paths.values():
        path.unlink()
    if fixture_paths:
        _systemctl(env, "daemon-reload", timeout=30)
    return units


_CRASH_CHILD = r'''
import json, os, sys
from pathlib import Path
from scripts import release_bundle as rb
from tests.isolated_systemd_gate import IsolatedRuntime
spec = json.loads(sys.argv[1])
rb.DASHBOARD = spec["dashboard"]
rb.OWNER = spec["owner"]
rb.ENTRY = spec["entry"]
rt = IsolatedRuntime(
    Path(spec["home"]), Path(spec["root"]), Path(spec["venv"]), Path(spec["db"]),
    prefix=spec["prefix"], allowed_units=set(spec["allowed"]),
)
if spec["fault"] == "pre_switch":
    original = rt.verify_oneshots_quiet
    def injected():
        original()
        os._exit(92)
    rt.verify_oneshots_quiet = injected
elif spec["fault"] == "partial_alias":
    real_replace = rb.os.replace
    links = {str(link) for link in rt.links.values()}
    count = [0]
    def injected_replace(src, dst):
        real_replace(src, dst)
        if str(dst) in links:
            count[0] += 1
            if count[0] == spec["cut_after"]:
                os._exit(93)
    rb.os.replace = injected_replace
else:
    raise SystemExit("UNKNOWN_FAULT")
rt.change(spec["new"], rollback=False)
raise SystemExit(94)
'''


def test_ai_ops_01_fence_drain_fault_restores_old_with_receipt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    env = GateEnvironment(tmp_path, monkeypatch, with_predecessor=False)
    try:
        env.start()
        old_bundle = verify_artifacts(Path(env.old["core"]), Path(env.old["venv"]))
        config_before = env.config_hashes()
        db_before = env.db_state()
        assert env.audit() == []
        proc = env.run_crash_child("pre_switch")
        assert proc.returncode == 92, proc.stderr
        assert env.runtime.marker.is_file()
        record = json.loads(env.runtime.marker.read_text(encoding="utf-8"))
        assert record["old"] == env.old and record["new"] == env.new
        assert env.runtime.paths() == env.old
        env.assert_workers_stopped(env.initial_pids)
        assert env.config_hashes() == config_before
        assert env.db_state() == db_before
        assert env.audit() == []
        assert env.previous_paths() is None
        assert env.runtime.change(None, rollback=True) is None
        assert env.runtime.paths() == env.old
        assert not env.runtime.marker.exists()
        assert env.previous_paths() is None
        new_pids = env.assert_workers_live(env.old)
        assert all(new_pids[role] != env.initial_pids[role] for role in new_pids)
        events = env.audit()
        assert len(events) == 1
        assert_audit_event(events, 0, "RELEASE_ROLLBACK", old_bundle)
        assert env.config_hashes() == config_before
        assert env.db_state() == db_before
        assert list((env.runtime.state / "release-backups").glob("journal-*.db"))
    finally:
        env.close()


def test_bug_014_partial_alias_crash_recovers_and_rolls_back_to_previous(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    env = GateEnvironment(tmp_path, monkeypatch, with_predecessor=True)
    try:
        env.start()
        old_bundle = verify_artifacts(Path(env.old["core"]), Path(env.old["venv"]))
        base_bundle = verify_artifacts(
            Path(env.predecessor["core"]), Path(env.predecessor["venv"])
        )
        config_before = env.config_hashes()
        db_before = env.db_state()
        proc = env.run_crash_child("partial_alias", cut_after=1)
        assert proc.returncode == 93, proc.stderr
        assert env.runtime.marker.is_file()
        record = json.loads(env.runtime.marker.read_text(encoding="utf-8"))
        assert record["old"] == env.old and record["new"] == env.new
        assert record["prior_previous"] == env.predecessor
        partial = env.runtime.paths()
        assert partial["core"] == env.new["core"]
        assert partial["owner"] == env.old["owner"]
        assert partial["monitor"] == env.old["monitor"]
        assert partial["venv"] == env.old["venv"]
        env.assert_workers_stopped(env.initial_pids)
        assert env.config_hashes() == config_before
        assert env.db_state() == db_before
        assert env.audit() == []
        assert env.previous_paths() == env.predecessor
        assert env.runtime.change(None, rollback=True) is None
        assert env.runtime.paths() == env.old
        assert not env.runtime.marker.exists()
        assert env.previous_paths() == env.predecessor
        recovered_pids = env.assert_workers_live(env.old)
        assert all(recovered_pids[role] != env.initial_pids[role] for role in recovered_pids)
        events = env.audit()
        assert len(events) == 1
        assert_audit_event(events, 0, "RELEASE_ROLLBACK", old_bundle)
        rolled = env.runtime.change(None, rollback=True)
        assert rolled is not None
        assert rolled["release_id"] == base_bundle["release_id"]
        assert env.runtime.paths() == env.predecessor
        assert not env.runtime.marker.exists()
        assert env.previous_paths() == env.old
        base_pids = env.assert_workers_live(env.predecessor)
        assert all(base_pids[role] != recovered_pids[role] for role in base_pids)
        events = env.audit()
        assert len(events) == 2
        assert_audit_event(events, 0, "RELEASE_ROLLBACK", old_bundle)
        assert_audit_event(events, 1, "RELEASE_ROLLBACK", base_bundle)
        assert env.config_hashes() == config_before
        assert env.db_state() == db_before
    finally:
        env.close()


def test_bug_014_final_entry_failure_restores_previous_and_allows_rollback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    env = GateEnvironment(tmp_path, monkeypatch, with_predecessor=True, break_new_entry_exec=True)
    try:
        env.start()
        old_bundle = verify_artifacts(Path(env.old["core"]), Path(env.old["venv"]))
        new_bundle = verify_artifacts(Path(env.new["core"]), Path(env.new["venv"]))
        base_bundle = verify_artifacts(
            Path(env.predecessor["core"]), Path(env.predecessor["venv"])
        )
        config_before = env.config_hashes()
        db_before = env.db_state()
        observed: dict[str, Any] = {}

        def observe(record: dict, paths: dict) -> None:
            if paths != env.new or observed:
                return
            observed.update({
                "marker": env.runtime.marker.is_file(),
                "paths": env.runtime.paths(),
                "units": {role: env.unit_state(role) for role in ("dashboard", "owner", "entry")},
                "previous": env.previous_paths(),
                "audit": env.audit(),
            })
            try:
                env.runtime.probe(rb.DASHBOARD, new_bundle)
                env.runtime.probe(rb.OWNER, new_bundle)
                observed["probe_ok"] = True
                observed["probe_error"] = None
            except (OSError, ValueError, RuntimeError, KeyError, HTTPException) as exc:
                observed["probe_ok"] = False
                observed["probe_error"] = repr(exc)

        env.runtime._finish_observer = observe
        with pytest.raises(RuntimeError, match=r"^RELEASE_ROLLED_BACK:"):
            env.runtime.change(env.new, rollback=False)
        assert observed["marker"] is True
        assert observed["paths"] == env.new
        assert observed["units"]["dashboard"]["active"] == "active"
        assert observed["units"]["owner"]["active"] == "active"
        assert observed["units"]["entry"]["active"] in {"inactive", "failed"}
        assert observed["units"]["entry"]["pid"] == 0
        assert observed["units"]["dashboard"]["pid"] != env.initial_pids["dashboard"]
        assert observed["units"]["owner"]["pid"] != env.initial_pids["owner"]
        assert observed["probe_ok"] is True, observed["probe_error"]
        assert observed["previous"] == env.old
        assert len(observed["audit"]) == 1
        assert_audit_event(observed["audit"], 0, "RELEASE_START", new_bundle)

        assert env.runtime.paths() == env.old
        assert not env.runtime.marker.exists()
        assert env.previous_paths() == env.predecessor
        recovered_pids = env.assert_workers_live(env.old)
        assert all(recovered_pids[role] != env.initial_pids[role] for role in recovered_pids)
        events = env.audit()
        assert len(events) == 2
        assert_audit_event(events, 0, "RELEASE_START", new_bundle)
        assert_audit_event(events, 1, "RELEASE_ROLLBACK", old_bundle)
        assert env.config_hashes() == config_before
        assert env.db_state() == db_before
        rolled = env.runtime.change(None, rollback=True)
        assert rolled is not None
        assert rolled["release_id"] == base_bundle["release_id"]
        assert env.runtime.paths() == env.predecessor
        assert not env.runtime.marker.exists()
        assert env.previous_paths() == env.old
        base_pids = env.assert_workers_live(env.predecessor)
        assert all(base_pids[role] != recovered_pids[role] for role in base_pids)
        events = env.audit()
        assert len(events) == 3
        assert_audit_event(events, 0, "RELEASE_START", new_bundle)
        assert_audit_event(events, 1, "RELEASE_ROLLBACK", old_bundle)
        assert_audit_event(events, 2, "RELEASE_ROLLBACK", base_bundle)
        assert env.config_hashes() == config_before
        assert env.db_state() == db_before
    finally:
        env.close()


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--cleanup-prefix", required=True)
    args = parser.parse_args()
    units = cleanup_stale_prefix(args.cleanup_prefix)
    print(json.dumps({"cleanup_prefix": args.cleanup_prefix, "stopped_units": units}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
