"""Offline negative guard tests for the isolated real-systemd gate.

These tests never invoke systemd. They prove the strict unit-name guard rejects
every repository real service/timer and unexpected systemctl calls before the
dedicated workflow is allowed to run the real-systemd gate.

Updated: 2026-12-16 23:08
"""
from __future__ import annotations

import tempfile
from pathlib import Path

import pytest
from isolated_systemd_gate import (
    _WORKER_SOURCE,
    REAL_UNIT_NAMES,
    GateError,
    IsolatedRuntime,
    build_test_units,
    validate_cleanup_listed_unit,
    validate_gate_prefix,
    validate_isolated_unit,
)

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github" / "workflows" / "isolated-systemd.yml"


def test_guard_rejects_production_real_service_and_timer_names() -> None:
    prefix = "forex-ai-it-123-1-deadbeef"
    deploy = ROOT / "deploy"
    deployed = {
        path.name for path in deploy.iterdir()
        if path.is_file() and path.name.endswith((".service", ".timer"))
    }
    assert deployed <= REAL_UNIT_NAMES
    assert {
        "forex-ai-dashboard.service",
        "forex-ai-owner-gateway.service",
        "forex-ai-execute-pending.service",
        "forex-ai-execute-pending.timer",
        "forex-ai-daily-audit.timer",
        "forex-ai-kronos.service",
        "fx-ai-update-now.service",
    } <= REAL_UNIT_NAMES
    for unit in sorted(deployed | {"other.service"}):
        with pytest.raises(GateError):
            validate_isolated_unit(unit, prefix=prefix)


def test_guard_rejects_unsafe_prefix_glob_and_foreign_suffix() -> None:
    for prefix in ("", "forex-ai", "forex-ai-it-", "forex-ai-it-UP", "forex-ai-it-a b"):
        with pytest.raises(GateError):
            validate_gate_prefix(prefix)
    prefix = "forex-ai-it-123-1-deadbeef"
    validate_gate_prefix(prefix)
    for unit in (
        prefix + "-dashboard.service",
        prefix + "-owner-gateway.service",
        prefix + "-entry.service",
    ):
        validate_isolated_unit(unit, prefix=prefix)
    for bad in (
        prefix + "-dashboard.timer",
        prefix + "-dashboard.service/../x",
        "forex-ai-it-123-1-other-dashboard.service",
        "forex-ai-*.service",
    ):
        with pytest.raises(GateError):
            validate_isolated_unit(bad, prefix=prefix)


def test_guard_allows_only_exact_built_unit_set() -> None:
    prefix = "forex-ai-it-run-1-deadbeef"
    units = build_test_units(prefix)
    allowed = frozenset(units.values())
    assert len(allowed) == 3
    for unit in allowed:
        validate_isolated_unit(unit, prefix=prefix, allowed=allowed)
    with pytest.raises(GateError):
        validate_isolated_unit(
            "forex-ai-it-run-1-cafebabe-dashboard.service",
            prefix=prefix,
            allowed=allowed,
        )


def test_runtime_ctl_guard_rejects_real_and_unlisted_units_before_systemctl() -> None:
    prefix = "forex-ai-it-run-1-deadbeef"
    units = build_test_units(prefix)
    allowed = frozenset(units.values())
    with tempfile.TemporaryDirectory() as raw:
        root = Path(raw)
        runtime = IsolatedRuntime(
            root / "home", root / "apps/forex-ai", root / "runtime-venv",
            root / "journal.db", prefix=prefix, allowed_units=allowed,
        )
        for args in (
            ("stop", "forex-ai-dashboard.service"),
            ("show", "-p", "MainPID", "--value", "forex-ai-owner-gateway.service"),
            ("restart", "forex-ai-it-run-1-cafebabe-dashboard.service"),
            ("start", "--now", units["dashboard"]),
            ("list-units", "--all", "other-*.service"),
            ("daemon-reload", "extra"),
        ):
            with pytest.raises(GateError):
                runtime.ctl(*args)


def test_cleanup_listed_guard_rejects_real_or_outside_prefix() -> None:
    prefix = "forex-ai-it-123-1"
    validate_gate_prefix(prefix)
    validate_cleanup_listed_unit(prefix + "-deadbeef-dashboard.service", base_prefix=prefix)
    for bad in (
        "forex-ai-dashboard.service",
        "forex-ai-it-123-2-deadbeef-dashboard.service",
        prefix + "-deadbeef-other.service",
        prefix + "-XYZ-dashboard.service",
    ):
        with pytest.raises(GateError):
            validate_cleanup_listed_unit(bad, base_prefix=prefix)


def test_worker_fixture_source_compiles_and_workflow_is_hosted_only() -> None:
    compile(_WORKER_SOURCE, "isolated_gate_worker.py", "exec")
    text = WORKFLOW.read_text(encoding="utf-8")
    assert "runs-on: ubuntu-24.04" in text
    assert "self-hosted" not in text
    assert "secrets." not in text
    assert "branches: [main]" in text
    assert "workflow_dispatch" not in text
    assert "pull_request" not in text
    assert "tests/isolated_systemd_gate.py" in text
    assert "if: always()" in text
    for forbidden in ("enable-linger", "loginctl", "sudo ", "systemctl --user enable"):
        assert forbidden not in text
