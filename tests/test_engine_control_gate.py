"""Pre-reservation control gate: disarmed entries must not consume slots.
Wing: code | Topic: execution_control_gate | Updated: 2026-11-27 13:15
"""
from __future__ import annotations

from datetime import UTC, datetime

from forex_ai.integration.engine import DecisionOrchestrator
from forex_ai.journal.db import initialize
from forex_ai.journal.integration_repository import TradingControlState, save_trading_control

NOW = datetime(2026, 11, 27, 6, 0, tzinfo=UTC)


def _orchestrator(tmp_path):
    db = tmp_path / "forex.db"
    initialize(db)
    obj = object.__new__(DecisionOrchestrator)
    obj.db_path = db
    return obj, db


def test_disarmed_control_blocks_before_reservation(tmp_path):
    orch, db = _orchestrator(tmp_path)
    save_trading_control(db, TradingControlState(armed=False, kill_switch=False, reason="OPERATOR_DISARM"))
    assert orch._entries_allowed_by_control(NOW) is False


def test_kill_switch_blocks_before_reservation(tmp_path):
    orch, db = _orchestrator(tmp_path)
    save_trading_control(db, TradingControlState(armed=True, kill_switch=True, reason="KILL"))
    assert orch._entries_allowed_by_control(NOW) is False


def test_armed_control_allows_reservation(tmp_path):
    orch, db = _orchestrator(tmp_path)
    save_trading_control(db, TradingControlState(armed=True, kill_switch=False, reason="OPERATOR_ARM_REAL"))
    assert orch._entries_allowed_by_control(NOW) is True


def test_missing_control_row_keeps_legacy_behaviour(tmp_path):
    orch, _db = _orchestrator(tmp_path)
    assert orch._entries_allowed_by_control(NOW) is True


def test_control_read_failure_fails_closed(monkeypatch, tmp_path):
    orch, _db = _orchestrator(tmp_path)

    def boom(*_args, **_kwargs):
        raise RuntimeError("db unavailable")

    monkeypatch.setattr("forex_ai.journal.db.session", boom)
    assert orch._entries_allowed_by_control(NOW) is False
