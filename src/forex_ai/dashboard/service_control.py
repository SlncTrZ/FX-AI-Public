"""Owner-only allowlisted systemd user service & timer controls (05 / SERVICE HEALTH).

Updated: 2026-12-05 00:25
Only explicitly allowlisted FX-AI units and actions are permitted. Never accepts
arbitrary unit names or shell commands, and never mutates trading controls
(ARM, KILL, maintenance, execution switch).
"""
from __future__ import annotations

import json
import subprocess
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from forex_ai.dashboard.setup_v2 import SetupDenied
from forex_ai.journal.db import log_audit_event

UTC = timezone.utc

DAEMON_ACTIONS = frozenset({"start", "stop", "restart"})
TIMER_ACTIONS = frozenset({"run_once", "pause_timer", "resume_timer"})


@dataclass(frozen=True)
class ManagedUnitSpec:
    unit: str
    name: str
    role: str
    kind: str  # "daemon" | "timer"
    timer_unit: str | None = None
    impact_note: str = ""
    executor_sensitive: bool = False
    self_disruptive: bool = False


MANAGED_UNITS: tuple[ManagedUnitSpec, ...] = (
    ManagedUnitSpec("forex-ai-observe.service", "Observer", "Read-only MT5 market & account observer", "daemon", impact_note="Tạm dừng quan sát thị trường và heartbeat."),
    ManagedUnitSpec("forex-ai-dashboard.service", "Dashboard", "Private owner dashboard API", "daemon", impact_note="Có thể tạm mất kết nối giao diện trong vài giây.", self_disruptive=True),
    ManagedUnitSpec("forex-ai-owner-gateway.service", "Owner Gateway", "Authenticated HTTPS gateway", "daemon", impact_note="Có thể tạm ngắt phiên trình duyệt hiện tại.", self_disruptive=True),
    ManagedUnitSpec("forex-ai-candidate-scan.service", "Candidate Scanner", "Read-only strategy candidate scanner", "timer", timer_unit="forex-ai-candidate-scan.timer", impact_note="Tạm dừng quét candidate mới."),
    ManagedUnitSpec("forex-ai-execute-pending.service", "Execution Runner", "Guarded order execution worker", "timer", timer_unit="forex-ai-execute-pending.timer", impact_note="Khi đang ARM, chạy một lượt hoặc tiếp tục lịch có thể xử lý lệnh đang chờ.", executor_sensitive=True),
    ManagedUnitSpec("forex-ai-macro-pass1.service", "Macro Pass 1", "Webhook news Pass 1 worker", "daemon", impact_note="Tạm dừng chấm tin tức mới."),
    ManagedUnitSpec("forex-ai-missed-quotes.service", "Missed Quotes", "Shadow missed setup replay worker", "daemon", impact_note="Tạm dừng replay tín hiệu shadow."),
    ManagedUnitSpec("forex-ai-manual-watchdog.service", "Manual Watchdog", "Attach missing SL/TP and trail protected manual positions", "daemon", impact_note="Pauses manual protection attachment and fallback closes."),
    ManagedUnitSpec("forex-ai-d3-observation.service", "D3 Observation", "Candidate/execution advisory queue worker", "daemon", impact_note="Tạm dừng chấm điểm advisory D3."),
    ManagedUnitSpec("forex-ai-research-watch.service", "Research Watch", "Continuous read-only D3 research", "daemon", impact_note="Tạm dừng theo dõi nghiên cứu D3."),
    ManagedUnitSpec("forex-ai-market-intelligence.service", "Market Intelligence", "Closed-H1 regime observer", "timer", timer_unit="forex-ai-market-intelligence.timer", impact_note="Chạy một lượt độc lập hoặc đổi trạng thái lịch."),
    ManagedUnitSpec("forex-ai-signal-wall.service", "Signal Wall", "Closed M1/M5/M15/H1 matrix observer", "timer", timer_unit="forex-ai-signal-wall.timer", impact_note="Chạy một lượt độc lập hoặc đổi trạng thái lịch."),
    ManagedUnitSpec("forex-ai-candle-export.service", "Candle Exporter", "Local closed-candle JSON exporter", "timer", timer_unit="forex-ai-candle-export.timer", impact_note="Xuất snapshot nến mới hoặc tạm dừng lịch."),
    ManagedUnitSpec("forex-ai-execution-reconcile.service", "Execution Reconcile", "Broker lifecycle reconciliation", "timer", timer_unit="forex-ai-execution-reconcile.timer", impact_note="Đối soát trạng thái lệnh/vị thế broker."),
    ManagedUnitSpec("forex-ai-db-backup.service", "SQLite Backup", "Daily SQLite journal backup", "timer", timer_unit="forex-ai-db-backup.timer", impact_note="Sao lưu journal SQLite."),
)

MANAGED_BY_UNIT: dict[str, ManagedUnitSpec] = {u.unit: u for u in MANAGED_UNITS}


def _default_runner(args: list[str], timeout: float) -> subprocess.CompletedProcess[str]:
    return subprocess.run(args, capture_output=True, text=True, timeout=timeout, check=False)


def _parse_kv(output: str) -> dict[str, str]:
    parsed: dict[str, str] = {}
    for line in output.splitlines():
        if "=" in line:
            k, _, v = line.partition("=")
            parsed[k.strip()] = v.strip()
    return parsed


def read_unit_state(spec: ManagedUnitSpec, *, runner: Callable[..., Any] = _default_runner, timeout: float = 5.0) -> dict[str, Any]:
    now_iso = datetime.now(UTC).isoformat()
    try:
        svc = runner(
            ["systemctl", "--user", "show", spec.unit, "-p", "ActiveState", "-p", "SubState", "-p", "Result", "-p", "ExecMainStatus", "-p", "StateChangeTimestamp", "--no-pager"],
            timeout,
        )
        svc_kv = _parse_kv(svc.stdout or "")
    except Exception:
        return {
            "unit": spec.unit, "name": spec.name, "role": spec.role, "kind": spec.kind,
            "status": "UNVERIFIED", "sub_state": "unknown", "result": "unknown",
            "timer_unit": spec.timer_unit, "timer_active": None, "next_elapse": None,
            "impact_note": spec.impact_note, "executor_sensitive": spec.executor_sensitive,
            "self_disruptive": spec.self_disruptive,
            "observed_at": now_iso,
        }
    active = svc_kv.get("ActiveState", "unknown")
    sub = svc_kv.get("SubState", "unknown")
    res = svc_kv.get("Result", "unknown")
    timer_active: str | None = None
    next_elapse: str | None = None
    if spec.timer_unit:
        try:
            tmr = runner(
                ["systemctl", "--user", "show", spec.timer_unit, "-p", "ActiveState", "-p", "NextElapseUSecRealtime", "--no-pager"],
                timeout,
            )
            tmr_kv = _parse_kv(tmr.stdout or "")
            timer_active = tmr_kv.get("ActiveState", "unknown")
            next_elapse = tmr_kv.get("NextElapseUSecRealtime") or None
        except Exception:
            timer_active = "UNVERIFIED"
    # Timer-backed oneshot services that succeeded and are waiting on an active timer
    # must display as WAITING rather than failed/inactive.
    if spec.kind == "timer" and active == "inactive" and res == "success" and timer_active == "active":
        display_status = "waiting"
    else:
        display_status = active
    return {
        "unit": spec.unit,
        "name": spec.name,
        "role": spec.role,
        "kind": spec.kind,
        "status": display_status,
        "raw_active_state": active,
        "sub_state": sub,
        "result": res,
        "last_change": svc_kv.get("StateChangeTimestamp") or None,
        "timer_unit": spec.timer_unit,
        "timer_active": timer_active,
        "next_elapse": next_elapse,
        "impact_note": spec.impact_note,
        "executor_sensitive": spec.executor_sensitive,
        "self_disruptive": spec.self_disruptive,
        "observed_at": now_iso,
    }


def list_managed_services(*, runner: Callable[..., Any] = _default_runner) -> dict[str, Any]:
    return {
        "observed_at": datetime.now(UTC).isoformat(),
        "services": [read_unit_state(spec, runner=runner) for spec in MANAGED_UNITS],
    }


def execute_service_action(
    payload: dict[str, Any],
    *,
    db_path: Path | None = None,
    runner: Callable[..., Any] = _default_runner,
    timeout: float = 12.0,
) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise SetupDenied("INVALID_SERVICE_CONTROL_PAYLOAD", 400)
    unit = str(payload.get("unit") or "").strip()
    action = str(payload.get("action") or "").strip().lower()
    if unit not in MANAGED_BY_UNIT:
        raise SetupDenied("SERVICE_UNIT_NOT_ALLOWED", 403)
    spec = MANAGED_BY_UNIT[unit]
    allowed = DAEMON_ACTIONS if spec.kind == "daemon" else TIMER_ACTIONS
    if action not in allowed:
        raise SetupDenied("SERVICE_ACTION_NOT_ALLOWED", 400)

    before = read_unit_state(spec, runner=runner)
    if action in ("start", "stop", "restart"):
        cmd = ["systemctl", "--user", action, spec.unit]
    elif action == "run_once":
        cmd = ["systemctl", "--user", "start", "--no-block", spec.unit]
    elif action == "pause_timer":
        assert spec.timer_unit is not None
        cmd = ["systemctl", "--user", "stop", spec.timer_unit]
    elif action == "resume_timer":
        assert spec.timer_unit is not None
        cmd = ["systemctl", "--user", "start", spec.timer_unit]
    else:
        raise SetupDenied("SERVICE_ACTION_NOT_ALLOWED", 400)

    outcome = "SUCCESS"
    error_code: str | None = None
    try:
        proc = runner(cmd, timeout)
        if getattr(proc, "returncode", 1) != 0:
            outcome = "FAILED"
            error_code = f"SYSTEMCTL_EXIT_{getattr(proc, 'returncode', 1)}"
    except subprocess.TimeoutExpired:
        outcome = "UNVERIFIED"
        error_code = "SERVICE_CONTROL_TIMEOUT"
    except Exception as exc:
        outcome = "FAILED"
        error_code = type(exc).__name__

    after = read_unit_state(spec, runner=runner) if outcome != "UNVERIFIED" else {**before, "status": "UNVERIFIED"}
    if outcome == "SUCCESS":
        if action == "run_once":
            outcome = "ACCEPTED"
        elif action in ("start", "restart") and after.get("raw_active_state") != "active":
            outcome = "UNVERIFIED"
            error_code = "STATE_MISMATCH_AFTER_ACTION"
        elif action == "stop" and after.get("raw_active_state") != "inactive":
            outcome = "UNVERIFIED"
            error_code = "STATE_MISMATCH_AFTER_ACTION"
        elif action == "pause_timer" and after.get("timer_active") != "inactive":
            outcome = "UNVERIFIED"
            error_code = "STATE_MISMATCH_AFTER_ACTION"
        elif action == "resume_timer" and after.get("timer_active") != "active":
            outcome = "UNVERIFIED"
            error_code = "STATE_MISMATCH_AFTER_ACTION"
    if db_path is not None and db_path.is_file():
        try:
            log_audit_event(
                db_path,
                event_type="OPERATOR_SERVICE_CONTROL",
                source="dashboard",
                symbol=None,
                payload={
                    "actor": "owner_dashboard",
                    "unit": spec.unit,
                    "action": action,
                    "outcome": outcome,
                    "error": error_code,
                    "before_status": before.get("status"),
                    "after_status": after.get("status"),
                    "before_timer": before.get("timer_active"),
                    "after_timer": after.get("timer_active"),
                },
            )
        except Exception:
            pass

    return {
        "unit": spec.unit,
        "action": action,
        "outcome": outcome,
        "error": error_code,
        "before": before,
        "after": after,
    }


def activate_all_managed_services(
    *,
    db_path: Path | None = None,
    runner: Callable[..., Any] = _default_runner,
    timeout: float = 15.0,
) -> dict[str, Any]:
    """Start/restart all managed daemons and active timers; restart self-disruptive units last."""
    results: list[dict[str, Any]] = []
    # 1. Start/restart background daemons first (excluding self-disruptive web endpoints).
    for spec in MANAGED_UNITS:
        if spec.kind != "daemon" or spec.self_disruptive:
            continue
        state = read_unit_state(spec, runner=runner)
        act = "restart" if state.get("raw_active_state") == "active" else "start"
        try:
            proc = runner(["systemctl", "--user", act, spec.unit], timeout)
            ok = getattr(proc, "returncode", 1) == 0
            results.append({"unit": spec.unit, "action": act, "ok": ok})
        except Exception as exc:
            results.append({"unit": spec.unit, "action": act, "ok": False, "error": type(exc).__name__})

    # 2. Start all managed timers (and any other forex-ai*.timer units).
    timer_units: list[str] = [spec.timer_unit for spec in MANAGED_UNITS if spec.timer_unit]
    try:
        extra = runner(
            ["systemctl", "--user", "list-unit-files", "forex-ai*.timer", "--no-legend", "--plain"],
            5.0,
        )
        for line in (getattr(extra, "stdout", "") or "").splitlines():
            u = line.split()[0].strip() if line.split() else ""
            if u.endswith(".timer") and u not in timer_units:
                timer_units.append(u)
    except Exception:
        pass
    if timer_units:
        try:
            proc = runner(["systemctl", "--user", "start", *timer_units], timeout)
            ok = getattr(proc, "returncode", 1) == 0
            results.append({"unit": "timers", "units": timer_units, "action": "start", "ok": ok})
        except Exception as exc:
            results.append({"unit": "timers", "units": timer_units, "action": "start", "ok": False, "error": type(exc).__name__})

    if db_path is not None and db_path.is_file():
        try:
            log_audit_event(
                db_path,
                event_type="OPERATOR_SERVICE_ACTIVE_ALL",
                source="dashboard",
                symbol=None,
                payload={"actor": "owner_dashboard", "results": results},
            )
        except Exception:
            pass

    # 3. Trigger self-disruptive services last with --no-block so the HTTP response returns first.
    for spec in MANAGED_UNITS:
        if spec.self_disruptive:
            try:
                proc = runner(["systemctl", "--user", "restart", "--no-block", spec.unit], 5.0)
                results.append({"unit": spec.unit, "action": "restart_async", "ok": getattr(proc, "returncode", 1) == 0})
            except Exception as exc:
                results.append({"unit": spec.unit, "action": "restart_async", "ok": False, "error": type(exc).__name__})

    return {
        "status": "ACTIVE_ALL_TRIGGERED",
        "results": results,
        "services": [read_unit_state(spec, runner=runner) for spec in MANAGED_UNITS],
    }
