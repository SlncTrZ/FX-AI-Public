"""Account admission failures must not be advertised as ready infrastructure."""
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from forex_ai.dashboard import strategy_controls as controls
from forex_ai.journal.db import initialize, log_audit_event


@pytest.mark.parametrize("stage", ["PERMISSION", "SETUP"])
def test_account_fence_overrides_healthy_permissions(tmp_path, monkeypatch, stage):
    db = tmp_path / "journal.db"
    initialize(db)
    monkeypatch.setattr(controls, "load_trading_control", lambda _: SimpleNamespace(
        armed=True, allows_new_entries=lambda **_: True))
    monkeypatch.setattr(controls, "load_execution_enabled", lambda: True)
    monkeypatch.setattr(controls, "load_risk_profile", lambda: SimpleNamespace(enabled=True, kill_switch=False))
    monkeypatch.setattr(controls, "read_strategy_controls", lambda **_: {"applied": True})
    controls.record_terminal_readiness(db, {
        "connected": True, "trade_allowed": True, "tradeapi_disabled": False,
    }, {"trade_allowed": True, "trade_expert": True}, account_bound=True)
    reason = "ACTUAL_FILL_RISK_RECONCILIATION_REQUIRED:ACTUAL_FILL_RISK_UNAVAILABLE"
    log_audit_event(db, event_type="EXECUTION_ADMISSION_STATUS", source="execution_worker",
                    payload={"stage": stage, "reasons": [reason]})
    result = controls.read_execution_readiness(db)
    assert result["permission_ready"] is False
    assert result["state"] == "BLOCKED"
    assert reason in result["reasons"]
