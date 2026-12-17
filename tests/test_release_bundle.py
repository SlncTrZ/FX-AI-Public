import json
import os
import sqlite3
import subprocess
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

import pytest

from forex_ai.journal.db import SCHEMA_VERSION, initialize
from scripts import release_account_preflight as account_preflight
from scripts.release_bundle import (
    DASHBOARD,
    ENTRY,
    OWNER,
    Runtime,
    _replace_alias_windows,
    seal,
    update_lane,
    verify_artifacts,
)

TIMER = "forex-ai-execute-pending.timer"
SCAN_TIMER = "forex-ai-candidate-scan.timer"
SCAN = "forex-ai-candidate-scan.service"
AUDIT = "forex-ai-daily-audit.service"


def staged(base: Path, tag: str) -> tuple[dict, dict]:
    root, venv = base / "release", base / "venv"
    for path in ("scripts", "src/forex_ai", "config", "deploy", "dashboard/ui/dist/assets"):
        (root / path).mkdir(parents=True, exist_ok=True)
    package = venv / "lib/python3.12/site-packages/forex_ai"
    package.mkdir(parents=True)
    (root / "src/forex_ai/example.py").write_text(tag)
    (package / "example.py").write_text(tag)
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


class FakeWindowsControl:
    """schtasks/PowerShell behaviour over an in-memory task table (Windows branch).

    Mirrors tests/test_release_platform.py::_FakeWindowsControl, plus a clock
    link (run_task bumps the service start epoch, so FakeSystemd.verify's
    restart check works) and a `stuck` set (end_task leaves a stuck task
    Running, so the stop-success test can simulate a live process).
    """

    def __init__(self, links, clock):
        self.links = {name: str(link) for name, link in links.items()}
        self.clock = clock
        self.events: list[tuple[str, str]] = []
        self.stuck: set[str] = set()
        self.on_run = None
        self._pid_by_unit = {DASHBOARD: 4242, OWNER: 4243, TIMER: 4244, ENTRY: 4245}
        self.tasks: dict[str, dict] = {}
        scripts = {DASHBOARD: "run_dashboard.py", OWNER: "owner_gateway.py"}
        for name, pid in ((DASHBOARD, 4242), (OWNER, 4243)):
            self.tasks[name] = {
                "status": "Running", "pid": pid, "start": self.clock[name],
                "command": f"{self.links['venv']}/Scripts/python.exe "
                           f"{self.links['core']}/scripts/{scripts[name]}",
            }
        self.tasks[TIMER] = {
            "status": "Ready", "pid": 0, "start": 0,
            "command": f"{self.links['venv']}/Scripts/python.exe "
                       f"{self.links['core']}/scripts/execute_pending.py",
        }
        self.tasks[ENTRY] = {
            "status": "Disabled", "pid": 0, "start": 0,
            "command": f"{self.links['venv']}/Scripts/python.exe "
                       f"{self.links['core']}/scripts/execute_pending.py",
        }

    def query_tasks(self):
        return {name: {"status": info["status"]} for name, info in self.tasks.items()}

    def task_command(self, unit):
        return self.tasks.get(unit, {}).get("command", "")

    def task_status(self, unit):
        return self.tasks.get(unit, {}).get("status", "")

    def end_task(self, unit):
        self.events.append(("end", unit))
        if unit in self.tasks and unit not in self.stuck:
            self.tasks[unit]["status"] = "Ready"
            self.tasks[unit]["pid"] = 0

    def run_task(self, unit):
        self.events.append(("run", unit))
        if self.on_run is not None:
            self.on_run(unit)
        if unit in self.tasks:
            self.tasks[unit]["status"] = "Running"
            self.tasks[unit]["pid"] = self._pid_by_unit.get(unit, 4242)
            if unit in self.clock:
                self.clock[unit] += 1
                self.tasks[unit]["start"] = self.clock[unit]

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


class FakeSystemd(Runtime):
    def __init__(self, home: Path, db: Path, *, os_name: str | None = None, control=None):
        super().__init__(home, home / "apps/forex-ai", home / "runtime-venv", db,
                         os_name=os_name, control=control)
        self.timers = [TIMER]
        self.triggers = {TIMER: ENTRY}
        self.services = [DASHBOARD, OWNER]
        self.clock = {name: 1 for name in self.services}
        self.fail_on: set[str] = set()
        self.events: list[str] = []
        self.stop_timeout = False
        if self._os_name == "nt" and control is None:
            # Real schtasks must never run in these tests: use the in-memory
            # control so the Windows branch is exercised deterministically
            # on every host.
            self._control = FakeWindowsControl(self.links, self.clock)
            self._control.on_run = self._maybe_fail_owner_start

    def _maybe_fail_owner_start(self, unit: str) -> None:
        # Mirrors the POSIX ctl("restart") failure injection: starting the
        # owner onto a failing bundle raises before the clock advances.
        if unit == OWNER and self.paths()["core"] in self.fail_on:
            raise RuntimeError("OWNER_START_FAILED")

    def ctl(self, *args: str, timeout: float = 90.0) -> str:
        action, *names = args
        if action == "list-units":
            return "\n".join(self.services)
        if action == "daemon-reload":
            return ""
        if action == "show":
            prop, name = args[2], args[-1]
            return {"Type": "simple", "Triggers": self.triggers.get(name, ""),
                    "ActiveState": "active" if name in self.services else "inactive",
                    "MainPID": "0",
                    "ExecMainStartTimestampMonotonic": str(self.clock.get(name, 0))}[prop]
        if action == "stop":
            for name in names:
                if name in self.services:
                    self.services.remove(name)
                if name in self.timers:
                    self.timers.remove(name)
            if self.stop_timeout and OWNER in names:
                raise subprocess.CalledProcessError(1, args)
            return ""
        if action == "restart":
            assert self.marker.exists() and not self.timers
            current = self.paths()["core"]
            if OWNER in names and current in self.fail_on:
                raise RuntimeError("OWNER_START_FAILED")
            self.services = names
            self.clock = {name: self.clock[name] + 1 for name in names}
            return ""
        if action == "start":
            for name in names:
                if name.endswith(".timer"):
                    self.timers.append(name)
                elif name not in self.services:
                    self.services.append(name)
                    self.clock[name] += 1
            return ""
        raise AssertionError(args)

    def active(self, kind: str) -> list[str]:
        return (self.services if kind == "service" else self.timers).copy()

    def assert_unit_paths(self, services, timers):
        assert {DASHBOARD, OWNER} <= set(services) and set(timers) == set(self.triggers)

    def verify(self, paths, services, timers, before):
        assert self.paths() == paths and self.marker.exists()
        assert set(services) == set(self.services) and set(timers) == set(self.triggers)
        assert all(self.clock[name] > before[name] for name in services)
        return verify_artifacts(Path(paths["core"]), Path(paths["venv"]))

    def record(self, event: str, bundle: dict) -> None:
        self.events.append(event + ":" + bundle["release_tag"])
        super().record(event, bundle)


@pytest.fixture(params=["posix", "nt"])
def runtime(request, tmp_path):
    try:
        probe_link = tmp_path / "probe_link"
        probe_link.symlink_to(tmp_path)
        probe_link.unlink()
    except OSError:
        pytest.skip("Symlinks require elevated privileges on Windows")
    old, _ = staged(tmp_path / "old", "v0.1.3")
    new, _ = staged(tmp_path / "new", "v0.1.4")
    db = tmp_path / "journal.db"
    initialize(db)
    # The Windows branch runs with the in-memory control, so the same
    # cutover scenarios are exercised on both platforms.
    runtime = FakeSystemd(tmp_path, db, os_name=request.param)
    for name, link in runtime.links.items():
        link.parent.mkdir(parents=True, exist_ok=True)
        link.symlink_to(old[name])
    return runtime, old, new


def test_cutover_and_explicit_rollback_keep_one_bundle(runtime):
    rt, old, new = runtime
    rt.stop_timeout = True  # systemd terminated the old process after its stop deadline.
    assert rt.change(new, rollback=False)["release_tag"] == "v0.1.4"
    assert rt.paths() == new and not rt.marker.exists() and rt.timers == [TIMER]
    assert rt.change(None, rollback=True)["release_tag"] == "v0.1.3"
    assert rt.paths() == old and not rt.marker.exists() and rt.timers == [TIMER]
    assert rt.events == ["RELEASE_START:v0.1.4", "RELEASE_ROLLBACK:v0.1.3"]
    assert len(list((rt.state / "release-backups").glob("*.db"))) == 2


@pytest.fixture
def persistent_scan(tmp_path, monkeypatch):
    old, _ = staged(tmp_path / "old", "v0.1.3")
    new, _ = staged(tmp_path / "new", "v0.1.4")
    db = tmp_path / "journal.db"
    initialize(db)
    rt = FakeSystemd(tmp_path, db, os_name="posix")
    # Exercise the POSIX service lifecycle even on hosts without symlink privileges.
    current = old.copy()
    monkeypatch.setattr(rt, "paths", current.copy)
    monkeypatch.setattr(rt, "switch", current.update)
    rt.timers.append(SCAN_TIMER)
    rt.triggers[SCAN_TIMER] = SCAN
    rt.services.append(SCAN)
    rt.clock[SCAN] = 1
    monkeypatch.delenv("FOREX_AI_SCHEDULED_UPDATE", raising=False)
    monkeypatch.setattr("scripts.release_bundle.time.sleep", lambda _: None)
    return rt, old, new


@pytest.fixture
def bare_runtime(tmp_path, monkeypatch):
    """POSIX service lifecycle without symlink aliases (runs on any Windows host)."""
    old, _ = staged(tmp_path / "old", "v0.1.3")
    new, _ = staged(tmp_path / "new", "v0.1.4")
    db = tmp_path / "journal.db"
    initialize(db)
    rt = FakeSystemd(tmp_path, db, os_name="posix")
    current = old.copy()
    monkeypatch.setattr(rt, "paths", current.copy)
    monkeypatch.setattr(rt, "switch", current.update)
    monkeypatch.setattr("scripts.release_bundle.time.sleep", lambda _: None)
    monkeypatch.delenv("FOREX_AI_SCHEDULED_UPDATE", raising=False)
    monkeypatch.delenv("FOREX_AI_MANUAL_UPDATE", raising=False)
    return rt, old, new


def test_cutover_drains_and_verifies_persistent_timer_service(persistent_scan, monkeypatch):
    rt, old, new = persistent_scan
    check_journal = rt.check_journal
    verify = rt.verify
    verified_services = set()

    def check_drained(paths, prior):
        assert rt.paths() == old
        assert SCAN_TIMER not in rt.timers and SCAN not in rt.services
        check_journal(paths, prior)

    def verify_cutover(paths, services, timers, before):
        result = verify(paths, services, timers, before)
        verified_services.update(services)
        return result

    monkeypatch.setattr(rt, "check_journal", check_drained)
    monkeypatch.setattr(rt, "verify", verify_cutover)
    assert rt.change(new, rollback=False)["release_tag"] == "v0.1.4"
    assert rt.paths() == new and not rt.marker.exists()
    assert SCAN_TIMER in rt.timers and SCAN in rt.services and rt.clock[SCAN] == 2
    assert SCAN in verified_services


def test_pre_switch_failure_immediately_restores_persistent_timer_service(persistent_scan, monkeypatch):
    rt, old, new = persistent_scan

    def fail_after_drain(*_):
        assert SCAN_TIMER not in rt.timers and SCAN not in rt.services
        raise RuntimeError("TEST_PRE_SWITCH_FAILURE")

    monkeypatch.setattr(rt, "check_journal", fail_after_drain)
    with pytest.raises(RuntimeError, match="^TEST_PRE_SWITCH_FAILURE$"):
        rt.change(new, rollback=False)
    assert rt.paths() == old and not rt.marker.exists()
    assert SCAN_TIMER in rt.timers and SCAN in rt.services and rt.clock[SCAN] == 2


@pytest.mark.parametrize("armed", [0, 1])
def test_scheduled_cutover_preserves_owner_control(runtime, monkeypatch, armed):
    rt, _, new = runtime
    with closing(sqlite3.connect(rt.db)) as con:
        con.execute("""INSERT OR REPLACE INTO trading_control_state
            (singleton, armed, kill_switch, maintenance_mode, updated_at_utc, reason)
            VALUES (1, ?, 0, 0, '2026-12-10T00:00:00+00:00', 'OWNER_CHOICE')""", (armed,))
        con.commit()
        original = con.execute("SELECT * FROM trading_control_state").fetchone()
    account = {"login": 1, "server": "fixture", "currency": "USD", "trade_mode": 0}
    broker = SimpleNamespace(connect=lambda: True, account_info=lambda: account, close=lambda: None,
                             positions=list, active_orders=list)
    monkeypatch.setattr(account_preflight, "load_runtime_config", lambda: SimpleNamespace(db_path=rt.db))
    monkeypatch.setattr(account_preflight, "MT5Client", lambda _: broker)
    monkeypatch.setattr(account_preflight, "account_matches", lambda _: True)
    checks = []

    def check():
        checks.append(rt.marker.exists())
        account_preflight.verify_scheduled_preflight(rt.db)

    monkeypatch.setenv("FOREX_AI_SCHEDULED_UPDATE", "1")
    monkeypatch.setattr(rt, "verify_scheduled_preflight", check)
    assert rt.change(new, rollback=False)["release_tag"] == "v0.1.4"
    assert checks == [False, True]
    assert rt.paths() == new and not rt.marker.exists() and rt.timers == [TIMER]
    with closing(sqlite3.connect(rt.db)) as con:
        assert con.execute("SELECT * FROM trading_control_state").fetchone() == original


@pytest.fixture
def managed_runtime(bare_runtime):
    rt, _, _ = bare_runtime
    with closing(sqlite3.connect(rt.db)) as con:
        con.executescript("""
            INSERT INTO order_intents_v1 (intent_id,candidate_id,idempotency_key,symbol,side,volume,
                entry,stop_loss,take_profit,state,created_at_utc,filled_volume,updated_at_utc)
            VALUES ('i','c','k','EURUSD','BUY','1','1','0.9','1.1','FILLED',CURRENT_TIMESTAMP,'1',CURRENT_TIMESTAMP);
            INSERT INTO execution_claims_v1 (claim_id,account_fingerprint,candidate_id,intent_id,
                idempotency_key,worker_id,fence_digest,state,lease_expires_at_utc,claimed_at_utc,updated_at_utc)
            VALUES ('cl','a','c','i','k','w','f','PROTECTION_VERIFIED',CURRENT_TIMESTAMP,CURRENT_TIMESTAMP,CURRENT_TIMESTAMP);
            INSERT INTO risk_reservations_v1 (reservation_id,account_fingerprint,account_currency,opportunity_id,
                candidate_id,idempotency_key,strategy_id,canonical_symbol,broker_symbol,side,correlation_group,
                volume,risk_amount,margin_required,state,created_at_utc,updated_at_utc,conversion_metadata_json,payload_json)
            VALUES ('r','a','USD','o','c','k','s','EURUSD','EURUSD','BUY','g','1','1','1','OPEN',CURRENT_TIMESTAMP,CURRENT_TIMESTAMP,'{}','{}');
            INSERT INTO execution_risk_reservations_v1 (reservation_id,account_fingerprint,candidate_id,intent_id,
                symbol,side,reserved_volume,reserved_risk_amount,reserved_margin,status,expires_at_utc,created_at_utc,updated_at_utc)
            VALUES ('er','a','c','i','EURUSD','BUY','1','1','1','ACTIVE',CURRENT_TIMESTAMP,CURRENT_TIMESTAMP,CURRENT_TIMESTAMP);
            INSERT INTO account_candidate_claims_v1 (claim_id,account_fingerprint,candidate_id,intent_id,
                idempotency_key,claim_state,claimer_token,claimed_at_utc,updated_at_utc)
            VALUES ('ac','a','c','i','k','SETTLED','w',CURRENT_TIMESTAMP,CURRENT_TIMESTAMP);
        """)
    return bare_runtime


@pytest.mark.parametrize('lane', ['scheduled', 'manual'])
def test_managed_cutover_records_post_fence_inventory(managed_runtime, monkeypatch, lane):
    rt, _, new = managed_runtime
    account = {'login': 1, 'server': 'fixture', 'currency': 'USD', 'trade_mode': 0 if lane == 'scheduled' else 2}
    protected = {'sl': 0.9, 'tp': 1.1}
    broker = SimpleNamespace(connect=lambda: True, account_info=lambda: account, close=lambda: None,
                             positions=lambda: [protected], active_orders=lambda: [protected] * (2 if rt.marker.exists() else 1))
    monkeypatch.setenv(f'FOREX_AI_{lane.upper()}_UPDATE', '1')
    monkeypatch.setattr(account_preflight, 'load_runtime_config', lambda: SimpleNamespace(db_path=rt.db))
    monkeypatch.setattr(account_preflight, 'MT5Client', lambda _: broker)
    monkeypatch.setattr(account_preflight, 'account_matches', lambda _: True)
    import sys
    monkeypatch.setitem(sys.modules, 'release_account_preflight', account_preflight)
    receipt = rt.change(new, rollback=False)
    assert rt.paths() == new and not rt.marker.exists()
    with closing(sqlite3.connect(rt.db)) as con:
        audit = json.loads(con.execute("SELECT payload_json FROM audit_events WHERE event_type='RELEASE_START'").fetchone()[0])
    for payload in (receipt, audit):
        assert (payload['observed_positions'], payload['observed_pending']) == (1, 2)


@pytest.mark.parametrize('statement', [
    "UPDATE order_intents_v1 SET state='SEND_STARTED'",
    "UPDATE execution_claims_v1 SET state='UNKNOWN'",
    "UPDATE risk_reservations_v1 SET state='INFLIGHT'",
    "UPDATE risk_reservations_v1 SET state='PENDING'",
    "UPDATE execution_risk_reservations_v1 SET status='RESERVED'",
    "UPDATE account_candidate_claims_v1 SET claim_state='CLAIMED'",
])
def test_unresolved_execution_blocks_both_lanes(managed_runtime, statement):
    rt, _, _ = managed_runtime
    with closing(sqlite3.connect(rt.db)) as con:
        con.execute(statement)
        con.commit()
    for verify in (account_preflight.verify_manual_update_preflight, account_preflight.verify_scheduled_preflight):
        with pytest.raises(RuntimeError, match='SCHEDULED_UPDATE_UNRESOLVED_EXECUTION'):
            verify(rt.db)


def test_scheduled_cutover_rechecks_inventory_after_fence_and_leaves_active_bundle(runtime, monkeypatch):
    rt, old, new = runtime
    fence_states = []

    def check():
        fence_states.append(rt.marker.exists())
        if fence_states[-1]:
            raise RuntimeError("SCHEDULED_UPDATE_BROKER_UNVERIFIED")

    monkeypatch.setenv("FOREX_AI_SCHEDULED_UPDATE", "1")
    monkeypatch.setattr(rt, "verify_scheduled_preflight", check)
    with pytest.raises(RuntimeError, match="SCHEDULED_UPDATE_BROKER_UNVERIFIED"):
        rt.change(new, rollback=False)
    assert fence_states == [False, True]
    assert rt.paths() == old and not rt.marker.exists() and rt.timers == [TIMER]
    assert not rt.events


@pytest.mark.parametrize("armed", [0, 1])
def test_manual_cutover_rechecks_binding_and_inventory_after_fence(bare_runtime, monkeypatch, armed):
    rt, _old, new = bare_runtime
    with closing(sqlite3.connect(rt.db)) as con:
        con.execute("""INSERT OR REPLACE INTO trading_control_state
            (singleton, armed, kill_switch, maintenance_mode, updated_at_utc, reason)
            VALUES (1, ?, 0, 0, '2026-12-10T00:00:00+00:00', 'OWNER_CHOICE')""", (armed,))
        con.commit()
    account = {"login": 1, "server": "fixture", "currency": "USD", "trade_mode": 2}
    broker = SimpleNamespace(connect=lambda: True, account_info=lambda: account, close=lambda: None,
                             positions=list, active_orders=list)
    monkeypatch.setattr(account_preflight, "load_runtime_config", lambda: SimpleNamespace(db_path=rt.db))
    monkeypatch.setattr(account_preflight, "MT5Client", lambda _: broker)
    monkeypatch.setattr(account_preflight, "account_matches", lambda _: True)
    monkeypatch.delenv("FOREX_AI_SCHEDULED_UPDATE", raising=False)
    monkeypatch.setenv("FOREX_AI_MANUAL_UPDATE", "1")
    checks = []

    def check():
        checks.append(rt.marker.exists())
        account_preflight.verify_manual_update_preflight(rt.db)

    monkeypatch.setattr(rt, "verify_manual_preflight", check)
    assert rt.change(new, rollback=False)["release_tag"] == "v0.1.4"
    assert checks == [False, True]
    assert rt.paths() == new and not rt.marker.exists() and rt.timers == [TIMER]


def test_backup_deadline_restores_original_runtime_without_partial_backup(bare_runtime, monkeypatch):
    rt, old, new = bare_runtime
    monkeypatch.setattr('scripts.release_bundle.JOURNAL_BACKUP_SECONDS', 0)
    with pytest.raises(RuntimeError, match='RELEASE_JOURNAL_BACKUP_TIMEOUT'):
        rt.change(new, rollback=False)
    assert rt.paths() == old and not rt.marker.exists() and rt.timers == [TIMER]
    assert not list((rt.state / 'release-backups').glob('journal-*'))


def test_flat_cutover_rechecks_after_backup_before_stopping_services(bare_runtime, monkeypatch):
    rt, old, new = bare_runtime
    steps = []

    def check():
        if 'backup' in steps:
            assert rt.marker.exists() and rt.paths() == old
            raise RuntimeError('SCHEDULED_UPDATE_BROKER_EXPOSURE')
        steps.append('check')

    monkeypatch.delenv('FOREX_AI_SCHEDULED_UPDATE', raising=False)
    monkeypatch.setenv('FOREX_AI_MANUAL_UPDATE', '1')
    monkeypatch.setenv('FOREX_AI_REQUIRE_FLAT_UPDATE', '1')
    monkeypatch.setattr(rt, 'verify_manual_preflight', check)
    monkeypatch.setattr(rt, 'preserve_ui_config', lambda *_: steps.append('backup'))
    monkeypatch.setattr(rt, 'stop_services', lambda *_: pytest.fail('stopped despite exposure'))
    with pytest.raises(RuntimeError, match='SCHEDULED_UPDATE_BROKER_EXPOSURE'):
        rt.change(new, rollback=False)
    assert steps == ['check', 'check', 'backup']
    assert rt.paths() == old and not rt.marker.exists() and rt.timers == [TIMER]


def test_manual_cutover_rechecks_inventory_after_fence_and_recovers_timer_without_alias_switch(
    bare_runtime, monkeypatch,
):
    rt, old, new = bare_runtime
    fence_states = []

    def check():
        fence_states.append(rt.marker.exists())
        if fence_states[-1]:
            raise RuntimeError("SCHEDULED_UPDATE_BROKER_UNVERIFIED")

    monkeypatch.delenv("FOREX_AI_SCHEDULED_UPDATE", raising=False)
    monkeypatch.setenv("FOREX_AI_MANUAL_UPDATE", "1")
    monkeypatch.setattr(rt, "verify_manual_preflight", check)
    with pytest.raises(RuntimeError, match="SCHEDULED_UPDATE_BROKER_UNVERIFIED"):
        rt.change(new, rollback=False)
    assert fence_states == [False, True]
    assert rt.paths() == old and not rt.marker.exists() and rt.timers == [TIMER]
    assert not rt.events


def test_scheduled_cutover_rechecks_after_fence_without_symlink_fixture(bare_runtime, monkeypatch):
    rt, old, new = bare_runtime
    fence_states = []

    def check():
        fence_states.append(rt.marker.exists())
        if fence_states[-1]:
            raise RuntimeError("SCHEDULED_UPDATE_BROKER_UNVERIFIED")

    monkeypatch.setenv("FOREX_AI_SCHEDULED_UPDATE", "1")
    monkeypatch.setattr(rt, "verify_scheduled_preflight", check)
    with pytest.raises(RuntimeError, match="SCHEDULED_UPDATE_BROKER_UNVERIFIED"):
        rt.change(new, rollback=False)
    assert fence_states == [False, True]
    assert rt.paths() == old and not rt.marker.exists() and rt.timers == [TIMER]


def test_ambiguous_updater_lane_signals_fail_closed_before_fence(bare_runtime, monkeypatch):
    rt, old, new = bare_runtime
    monkeypatch.setenv("FOREX_AI_SCHEDULED_UPDATE", "1")
    monkeypatch.setenv("FOREX_AI_MANUAL_UPDATE", "1")
    with pytest.raises(RuntimeError, match="RELEASE_UPDATE_MODE_AMBIGUOUS"):
        rt.change(new, rollback=False)
    assert rt.paths() == old and not rt.marker.exists() and rt.timers == [TIMER]


def test_update_lane_is_explicit_and_recovery_is_supervised(monkeypatch):
    monkeypatch.delenv("FOREX_AI_SCHEDULED_UPDATE", raising=False)
    monkeypatch.delenv("FOREX_AI_MANUAL_UPDATE", raising=False)
    assert update_lane(rollback=False, resume=False) == "supervised"
    monkeypatch.setenv("FOREX_AI_SCHEDULED_UPDATE", "1")
    assert update_lane(rollback=False, resume=False) == "scheduled"
    monkeypatch.setenv("FOREX_AI_MANUAL_UPDATE", "1")
    with pytest.raises(RuntimeError, match="RELEASE_UPDATE_MODE_AMBIGUOUS"):
        update_lane(rollback=False, resume=False)
    # Rollback and resume keep the supervised path even with stale lane signals.
    assert update_lane(rollback=True, resume=False) == "supervised"
    assert update_lane(rollback=False, resume=True) == "supervised"
    monkeypatch.delenv("FOREX_AI_SCHEDULED_UPDATE")
    assert update_lane(rollback=False, resume=False) == "manual"


def test_supervised_coordinator_keeps_historical_path_without_updater_preflight(bare_runtime, monkeypatch):
    rt, _, new = bare_runtime
    monkeypatch.delenv("FOREX_AI_SCHEDULED_UPDATE", raising=False)
    monkeypatch.delenv("FOREX_AI_MANUAL_UPDATE", raising=False)
    called = []
    monkeypatch.setattr(rt, "verify_scheduled_preflight", lambda: called.append("scheduled"))
    monkeypatch.setattr(rt, "verify_manual_preflight", lambda: called.append("manual"))
    assert rt.change(new, rollback=False)["release_tag"] == "v0.1.4"
    assert called == []


def test_rollback_ignores_updater_lane_signals(bare_runtime, monkeypatch):
    rt, old, new = bare_runtime
    assert rt.change(new, rollback=False)["release_tag"] == "v0.1.4"
    monkeypatch.setenv("FOREX_AI_SCHEDULED_UPDATE", "1")
    monkeypatch.setenv("FOREX_AI_MANUAL_UPDATE", "1")
    assert rt.change(None, rollback=True)["release_tag"] == "v0.1.3"
    assert rt.paths() == old and not rt.marker.exists() and rt.timers == [TIMER]


@pytest.mark.parametrize("incorrect_parent", [False, True])
def test_local_hotfix_requires_explicit_parent_bound_activation(runtime, incorrect_parent):
    from forex_ai.release_identity import artifact_hash
    rt, old, new = runtime
    active = verify_artifacts(Path(old["core"]), Path(old["venv"]))
    root = Path(new["core"])
    old_manifest = json.loads((root / "release_manifest.json").read_text())
    source_hash = artifact_hash(root / "src")
    label = active["release_tag"] + ":local-hotfix-" + source_hash[:16]
    old_manifest.update({
        "release_tag": active["release_tag"],
        "git_sha": active["git_sha"],
        "release_id": label,
        "local_hotfix": {
            "parent_release_id": "wrong-parent" if incorrect_parent else active["release_id"],
            "source_sha256": source_hash,
        },
    })
    (root / "release_manifest.json").write_text(json.dumps(old_manifest))
    ui = root / "dashboard/ui/dist"
    (ui / "build-integrity.json").write_text(json.dumps({"release_id": label}))
    (ui / "assets/index.js").write_text("const RELEASE = " + json.dumps(label) + ";")
    (root / "release_bundle.json").unlink()
    seal(root, Path(new["venv"]))
    with pytest.raises(RuntimeError, match="RELEASE_TAG_MUST_ADVANCE"):
        rt.change(new, rollback=False)
    assert rt.paths() == old and not rt.marker.exists()
    if incorrect_parent:
        with pytest.raises(RuntimeError, match="LOCAL_HOTFIX_LINEAGE_INVALID"):
            rt.change(new, rollback=False, local_hotfix=True)
        assert rt.paths() == old and not rt.marker.exists()
    else:
        result = rt.change(new, rollback=False, local_hotfix=True)
        assert result["release_id"] == label
        assert rt.paths() == new
        assert rt.change(None, rollback=True)["release_id"] == active["release_id"]
        assert rt.paths() == old


def test_owner_failure_rolls_back_all_pointers_and_resumes_timers(runtime):
    rt, old, new = runtime
    rt.fail_on.add(new["core"])
    with pytest.raises(RuntimeError, match="RELEASE_ROLLED_BACK:OWNER_START_FAILED"):
        rt.change(new, rollback=False)
    assert rt.paths() == old and not rt.marker.exists() and rt.timers == [TIMER]
    assert rt.events == ["RELEASE_ROLLBACK:v0.1.3"]


def test_failed_recovery_remains_fenced_and_can_resume_pending_release(runtime):
    rt, old, new = runtime
    rt.fail_on.update((old["core"], new["core"]))
    with pytest.raises(RuntimeError, match="RELEASE_FENCED_ROLLBACK_FAILED"):
        rt.change(new, rollback=False)
    assert rt.paths() == old and rt.marker.exists()
    if rt._os_name == "nt":
        # The Windows drain ends the timer task (Ready, not Running);
        # POSIX removes it from the fake's timer list instead.
        assert rt._control.task_status(TIMER) == "Ready"
    else:
        assert not rt.timers
    assert json.loads(rt.marker.read_text())["new"] == new
    rt.fail_on.clear()
    assert rt.change(None, rollback=False, resume=True)["release_tag"] == "v0.1.4"
    assert rt.paths() == new and not rt.marker.exists() and rt.timers == [TIMER]


def test_tampered_frontend_fails_before_cutover(runtime):
    rt, old, new = runtime
    (Path(new["core"]) / "dashboard/ui/dist/assets/index.js").write_text("tampered")
    with pytest.raises(RuntimeError, match="RELEASE_FRONTEND_INTEGRITY_FAILED"):
        rt.change(new, rollback=False)
    assert rt.paths() == old and not rt.marker.exists() and rt.timers == [TIMER]


def test_owner_manifest_mismatch_is_rejected_before_cutover(runtime):
    rt, old, new = runtime
    (Path(new["core"]) / "owner_manifest.json").write_text('{"release_tag":"v0.1.3"}')
    with pytest.raises(RuntimeError, match="RELEASE_OWNER_MANIFEST_MISMATCH"):
        rt.change(new, rollback=False)
    assert rt.paths() == old and not rt.marker.exists() and rt.timers == [TIMER]


def test_replace_alias_windows_moves_old_aside_and_cleans_up(tmp_path):
    # Direct unit test of the Windows aside dance: on Linux the helper runs
    # against real symlinks, so the rename sequence is exercised even though
    # Runtime.switch itself takes the single-replace branch on POSIX.
    old_target = tmp_path / "old"; old_target.mkdir()
    new_target = tmp_path / "new"; new_target.mkdir()
    link = tmp_path / "alias"
    tmp_link = tmp_path / "alias.tmp"
    if os.name == "nt":
        subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(old_target)], check=True, capture_output=True, text=True)
        subprocess.run(["cmd", "/c", "mklink", "/J", str(tmp_link), str(new_target)], check=True, capture_output=True, text=True)
    else:
        link.symlink_to(old_target, target_is_directory=True)
        tmp_link.symlink_to(new_target, target_is_directory=True)
    _replace_alias_windows(tmp_link, link)
    assert link.resolve() == new_target
    assert old_target.is_dir()  # old target untouched
    assert not list(tmp_path.glob(".alias.old.*"))  # aside cleaned up
    assert not tmp_link.exists() and not tmp_link.is_symlink()


def test_replace_alias_windows_restores_old_alias_when_final_rename_fails(tmp_path, monkeypatch):
    old_target = tmp_path / "old"; old_target.mkdir()
    new_target = tmp_path / "new"; new_target.mkdir()
    link = tmp_path / "alias"
    tmp_link = tmp_path / "alias.tmp"
    if os.name == "nt":
        subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(old_target)], check=True, capture_output=True, text=True)
        subprocess.run(["cmd", "/c", "mklink", "/J", str(tmp_link), str(new_target)], check=True, capture_output=True, text=True)
    else:
        link.symlink_to(old_target, target_is_directory=True)
        tmp_link.symlink_to(new_target, target_is_directory=True)
    calls = {"n": 0}
    real_replace = os.replace
    def failing_replace(src, dst):
        calls["n"] += 1
        if calls["n"] == 2:  # the final rename (tmp -> link) fails
            raise PermissionError("simulated lock")
        return real_replace(src, dst)
    monkeypatch.setattr("os.replace", failing_replace)
    with pytest.raises(PermissionError):
        _replace_alias_windows(tmp_link, link)
    assert link.resolve() == old_target  # old alias restored
    assert old_target.is_dir()

def test_package_upgrade_snapshot_restores_predecessor_config_standalone(tmp_path):
    from scripts.release_bundle import Runtime
    rt = Runtime(tmp_path / "home", tmp_path / "apps" / "forex-ai", tmp_path / "venv",
                 tmp_path / "journal.db")
    config_dir = rt.home / ".config" / "forex-ai"
    config_dir.mkdir(parents=True)
    active = config_dir / "strategy.yaml"
    backup = config_dir / "strategy.last-good.yaml"
    original = b"schema_version: 4\nstrategies: {}\n"
    active.write_bytes(original)
    backup.write_bytes(original)
    record = {"old": {"core": "old"}, "new": {"core": str(tmp_path / "release-v1")}}
    rt.marker.parent.mkdir(parents=True, exist_ok=True)
    rt.marker.write_text(json.dumps(record))
    rt._snapshot_strategy_config(record)
    saved_config = json.loads(rt.marker.read_text())["package_upgrade_backup"]
    assert set(saved_config) == {"strategy.yaml", "strategy.last-good.yaml"}
    active.write_bytes(b"schema_version: 4\nstrategies:\n  migrated: {}\n")
    backup.write_bytes(b"changed")
    rt._restore_strategy_config(json.loads(rt.marker.read_text()))
    assert active.read_bytes() == original and backup.read_bytes() == original
    Path(saved_config["strategy.yaml"]["path"]).write_bytes(b"tampered")
    with pytest.raises(RuntimeError, match="PACKAGE_UPGRADE_BACKUP_CORRUPT"):
        rt._restore_strategy_config(record)


def test_sync_systemd_units_installs_new_updates_unmodified_preserves_custom_and_restores(tmp_path):
    db = tmp_path / "journal.db"
    initialize(db)
    rt = FakeSystemd(tmp_path / "home", db, os_name="posix")
    old_root = tmp_path / "old"
    new_root = tmp_path / "new"
    (old_root / "deploy").mkdir(parents=True)
    (new_root / "deploy").mkdir(parents=True)
    user_dir = rt.home / ".config/systemd/user"
    user_dir.mkdir(parents=True)

    # 1) Unmodified unit: user_dir matches old/deploy -> updated to new/deploy
    (old_root / "deploy/forex-ai-economic-calendar.timer").write_bytes(b"OnCalendar=daily\n")
    (user_dir / "forex-ai-economic-calendar.timer").write_bytes(b"OnCalendar=daily\n")
    (new_root / "deploy/forex-ai-economic-calendar.timer").write_bytes(b"OnCalendar=*:00/15:00\n")

    # 2) Operator-customized unit: user_dir differs from old/deploy -> preserved untouched
    (old_root / "deploy/forex-ai-signal-wall-research.service").write_bytes(b"TimeoutStartSec=300\n")
    (user_dir / "forex-ai-signal-wall-research.service").write_bytes(b"TimeoutStartSec=60\n")
    (new_root / "deploy/forex-ai-signal-wall-research.service").write_bytes(b"TimeoutStartSec=450\n")

    # 3) Brand-new unit in new/deploy -> installed into user_dir
    (new_root / "deploy/fx-ai-auto-update.timer").write_bytes(b"OnCalendar=Sun 03:00\n")

    record = {"old": {"core": str(old_root)}, "new": {"core": str(new_root)}}
    rt.marker.parent.mkdir(parents=True, exist_ok=True)
    rt.marker.write_text(json.dumps(record))

    rt.sync_systemd_units(old_root, new_root, record)
    assert (user_dir / "forex-ai-economic-calendar.timer").read_bytes() == b"OnCalendar=*:00/15:00\n"
    assert (user_dir / "forex-ai-signal-wall-research.service").read_bytes() == b"TimeoutStartSec=60\n"
    assert (user_dir / "fx-ai-auto-update.timer").read_bytes() == b"OnCalendar=Sun 03:00\n"

    # Recovery restores unmodified unit to old bytes, removes newly-installed unit, and keeps custom unit
    rt._restore_systemd_units(json.loads(rt.marker.read_text()))
    assert (user_dir / "forex-ai-economic-calendar.timer").read_bytes() == b"OnCalendar=daily\n"
    assert (user_dir / "forex-ai-signal-wall-research.service").read_bytes() == b"TimeoutStartSec=60\n"
    assert not (user_dir / "fx-ai-auto-update.timer").exists()


def test_retire_only_predecessor_units_and_restore_on_rollback(tmp_path):
    rt = FakeSystemd(tmp_path / 'home', tmp_path / 'db', os_name='posix')
    old, new = tmp_path / 'old', tmp_path / 'new'
    user = rt.home / '.config/systemd/user'
    for directory in (old / 'deploy', new / 'deploy', user):
        directory.mkdir(parents=True)
    timer, service = 'forex-ai-old.timer', 'forex-ai-old.service'
    custom, local = 'forex-ai-custom.timer', 'forex-ai-local.timer'
    for name in (timer, service, custom):
        (old / 'deploy' / name).write_bytes(b'prior')
        (user / name).write_bytes(b'prior')
    for name in (custom, local):
        (user / name).write_bytes(b'operator')
    link = user / 'timers.target.wants' / timer
    if os.name != 'nt':
        link.parent.mkdir()
        link.symlink_to('../' + timer)
    record = {'timers': [timer, custom, local], 'services': [service]}
    rt.sync_systemd_units(old, new, record)
    assert not (user / timer).exists() and not (user / service).exists()
    assert not link.is_symlink()
    assert all((user / name).read_bytes() == b'operator' for name in (custom, local))
    durable = json.loads(rt.marker.read_text())
    assert rt._target_units(durable) == ([custom, local], [])
    assert durable['timers'] == [timer, custom, local] and durable['services'] == [service]
    rt._restore_systemd_units(durable)
    assert all((user / name).read_bytes() == b'prior' for name in (timer, service))
    if os.name != 'nt':
        assert link.is_symlink() and link.read_bytes() == b'prior'


@pytest.mark.parametrize("has_previous", [True, False])
def test_final_entry_failure_restores_exact_previous_pointer(runtime, monkeypatch, tmp_path, has_previous):
    rt, old, new = runtime
    predecessor, _ = staged(tmp_path / "predecessor", "v0.1.2")
    if has_previous:
        rt.previous.parent.mkdir(parents=True, exist_ok=True)
        rt.previous.write_text(json.dumps(predecessor))
    original = rt.finish_fenced_entry

    def fail_once(record, paths):
        if paths == new:
            assert json.loads(rt.previous.read_text()) == old
            raise RuntimeError("INJECTED_ENTRY_FAILURE")
        original(record, paths)

    monkeypatch.setattr(rt, "finish_fenced_entry", fail_once)
    with pytest.raises(RuntimeError, match="RELEASE_ROLLED_BACK:INJECTED_ENTRY_FAILURE"):
        rt.change(new, rollback=False)
    assert rt.paths() == old and not rt.marker.exists()
    assert rt.events[-1] == "RELEASE_ROLLBACK:v0.1.3"
    if has_previous:
        assert json.loads(rt.previous.read_text()) == predecessor
        assert rt.change(None, rollback=True)["release_tag"] == "v0.1.2"
    else:
        assert not rt.previous.exists()


def test_drain_stops_slow_readonly_research_oneshots_without_restarting_as_persistent(tmp_path):
    rt = FakeSystemd(tmp_path / "home", tmp_path / "db", os_name="posix")
    stopped: list[str] = []
    states = {
        "forex-ai-execute-pending.service": "inactive",
        "forex-ai-signal-wall-research.service": "activating",
        "forex-ai-execution-reconcile.service": "inactive",
    }

    def fake_ctl(*args: str, timeout: float = 90.0) -> str:
        if args[0] == "list-units":
            return "\n".join(k for k, v in states.items() if v == "activating")
        if args[:3] == ("show", "-p", "Triggers"):
            timer = args[-1]
            return timer.replace(".timer", ".service")
        if args[:3] == ("show", "-p", "Type"):
            return "oneshot"
        if args[:3] == ("show", "-p", "ActiveState"):
            return states.get(args[-1], "inactive")
        if args and args[0] == "stop":
            for unit in args[1:]:
                stopped.append(unit)
                if unit in states:
                    states[unit] = "inactive"
            return ""
        return ""

    rt.ctl = fake_ctl  # type: ignore[method-assign]
    rt.drain(["forex-ai-signal-wall-research.timer", "forex-ai-execution-reconcile.timer"])
    assert "forex-ai-signal-wall-research.service" in stopped
    assert "forex-ai-execution-reconcile.service" not in stopped
    assert rt._drained_persistent_services == []


def test_drain_waits_for_standalone_operational_oneshot(tmp_path, monkeypatch):
    rt = FakeSystemd(tmp_path / "home", tmp_path / "db", os_name="posix")
    manual = "forex-ai-execution-reconcile.service"
    entry = "forex-ai-execute-pending.service"
    clock = [100.0]
    stopped: set[str] = set()
    states_read: list[str] = []

    def fake_ctl(*args, timeout=90.0):
        assert 0 < timeout <= 50
        if args[0] == "list-units":
            assert "activating" in args[1]
            return manual if clock[0] < 101.0 else ""
        if args[0] == "stop":
            stopped.update(args[1:])
            return ""
        if args[:3] == ("show", "-p", "Type"):
            assert args[-1] == manual
            return "oneshot"
        if args[:3] == ("show", "-p", "ActiveState"):
            states_read.append(args[-1])
            return "activating" if args[-1] == manual and clock[0] < 101.0 else "inactive"
        raise AssertionError(args)

    monkeypatch.setattr(rt, "ctl", fake_ctl)
    monkeypatch.setattr("scripts.release_bundle.time.monotonic", lambda: clock[0])
    monkeypatch.setattr("scripts.release_bundle.time.sleep", lambda n: clock.__setitem__(0, clock[0] + n))
    rt.drain([])
    assert clock[0] == 101.0
    assert manual in states_read and manual not in stopped
    assert entry in stopped


@pytest.mark.parametrize("scheduled", [True, False])
@pytest.mark.parametrize("outcome", ["inactive", "failed", "activating", "unknown-type"])
def test_daily_audit_must_finish_without_cancellation(tmp_path, monkeypatch, outcome, scheduled):
    rt = FakeSystemd(tmp_path / "home", tmp_path / "db", os_name="posix")
    clock = [0.0]
    timers = ["forex-ai-daily-audit.timer"] if scheduled else []

    def ctl(*args, timeout=90.0):
        state = "activating" if not clock[0] else outcome
        if args[0] == "stop":
            assert AUDIT not in args
            return ""
        if args[0] == "list-units":
            return AUDIT if state == "activating" else ""
        assert args[0] == "show"
        return {"Triggers": AUDIT, "Type": "" if outcome == "unknown-type" else "oneshot",
                "ActiveState": state if args[-1] == AUDIT else "inactive"}[args[2]]

    monkeypatch.setattr(rt, "ctl", ctl)
    monkeypatch.setattr("scripts.release_bundle.time.monotonic", lambda: clock[0])
    monkeypatch.setattr("scripts.release_bundle.time.sleep", lambda n: clock.__setitem__(0, clock[0] + n))
    if outcome == "inactive":
        rt.drain(timers)
        assert clock[0] == 1
    else:
        reason = {"failed": "RELEASE_DAILY_AUDIT_FAILED", "activating": "WORKERS_DRAIN_TIMEOUT",
                  "unknown-type": "RELEASE_UNCLASSIFIED_BUSY_SERVICE"}[outcome]
        with pytest.raises(RuntimeError, match=reason):
            rt.drain(timers)
    assert AUDIT not in rt._drained_persistent_services


@pytest.mark.parametrize("operation", ["stop_services", "restart"])
def test_stale_persistent_inventory_cannot_interrupt_daily_audit(tmp_path, monkeypatch, operation):
    rt = FakeSystemd(tmp_path / "home", tmp_path / "db", os_name="posix")

    def ctl(*args, **kwargs):
        assert args[:3] == ("show", "-p", "Type")
        return "oneshot"

    monkeypatch.setattr(rt, "ctl", ctl)
    with pytest.raises(RuntimeError, match="RELEASE_ONESHOT_IN_PERSISTENT_SET"):
        getattr(rt, operation)([AUDIT])


def test_drain_rejects_systemctl_that_finishes_after_wall_budget(tmp_path, monkeypatch):
    rt = FakeSystemd(tmp_path / "home", tmp_path / "db", os_name="posix")
    clock = [0.0]
    budgets: list[float] = []

    def fake_ctl(*args, timeout=90.0):
        budgets.append(timeout)
        if args == ("stop", TIMER):
            clock[0] += 31
            return ""
        # Even a successful result is not accepted after the release deadline.
        clock[0] += 21
        return ""

    monkeypatch.setattr(rt, "ctl", fake_ctl)
    monkeypatch.setattr("scripts.release_bundle.time.monotonic", lambda: clock[0])
    with pytest.raises(RuntimeError, match="RELEASE_SCHEDULED_WORKERS_DRAIN_TIMEOUT"):
        rt.drain([TIMER])
    assert budgets == [50.0, 19.0]


def test_pre_switch_check_rejects_newly_started_oneshot(tmp_path, monkeypatch):
    rt = FakeSystemd(tmp_path / "home", tmp_path / "db", os_name="posix")
    manual = "forex-ai-execution-reconcile.service"

    def fake_ctl(*args, timeout=90.0):
        return manual if args[0] == "list-units" else "oneshot"

    monkeypatch.setattr(rt, "ctl", fake_ctl)
    with pytest.raises(RuntimeError, match="RELEASE_ONESHOT_STARTED_AFTER_DRAIN"):
        rt.verify_oneshots_quiet()
