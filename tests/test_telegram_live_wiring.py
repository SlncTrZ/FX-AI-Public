"""Tests for live Telegram notification spooling wired into execution and close flows.
Wing: ops | Topic: notifications-wiring | Updated: 2026-11-24 21:30
"""
from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from forex_ai.execution.close_service import GuardedCloseService
from forex_ai.execution.mt5 import MT5RetcodeClassifier, order_check_passed
from forex_ai.execution.state import ExecutionState, OrderIntent
from forex_ai.journal.db import initialize
from forex_ai.notifications.spooler import TelegramSpooler
from tests.test_gate3_execution import NOW, constants
from tests.test_guarded_entry_durable_receipts import prepared


def make_intent(intent_id="intent-1", candidate_id="cand-1", state=ExecutionState.PREFLIGHT_PASSED):
    return OrderIntent(
        intent_id=intent_id,
        candidate_id=candidate_id,
        idempotency_key=f"idem-{intent_id}",
        symbol="EURUSD",
        side="BUY",
        volume=Decimal("0.10"),
        entry=Decimal("1.08500"),
        stop_loss=Decimal("1.08200"),
        take_profit=Decimal("1.09100"),
        state=state,
        created_at_utc=NOW,
        broker_order_ticket=123456,
        broker_position_ticket=789012,
        filled_volume=Decimal("0.10"),
        original_entry=Decimal("1.08500"),
        original_stop_loss=Decimal("1.08200"),
        original_risk_distance=Decimal("0.00300"),
    )


def test_execution_service_spools_order_entry_on_accepted(tmp_path):
    spool_dir = tmp_path / "spool"
    spooler = TelegramSpooler(spool_dir=spool_dir)

    service, db, item, risk, request = prepared(tmp_path)
    service.spooler = spooler

    sent = service.send_once(
        item.intent_id,
        now_utc=NOW,
        request=request,
        send=lambda _: {"retcode": 10009, "order": 701},
        classify=MT5RetcodeClassifier(constants()).classify,
        fresh_revalidate=lambda _: risk,
        final_check=lambda _: {"retcode": 0},
        is_final_check_passed=order_check_passed,
    )
    assert sent.state in {ExecutionState.ACCEPTED, ExecutionState.FILLED}

    # Verify spool file was created
    spool_files = list(spool_dir.glob("*.json"))
    assert len(spool_files) == 1
    data = json.loads(spool_files[0].read_text(encoding="utf-8"))
    assert data["event_type"] == "order_entry"
    assert data["data"]["symbol"] == item.symbol
    assert data["data"]["side"] == item.side
    assert float(data["data"]["entry_price"]) == float(item.entry)
    assert float(data["data"]["stop_loss"]) == float(item.stop_loss)
    assert float(data["data"]["take_profit"]) == float(item.take_profit)
    assert float(data["data"]["lots"]) == float(item.volume)


def test_close_service_spools_order_close(tmp_path):
    db_path = tmp_path / "journal.db"
    initialize(db_path)
    spool_dir = tmp_path / "spool"
    spooler = TelegramSpooler(spool_dir=spool_dir)

    service = GuardedCloseService(
        db_path=db_path,
        execution_enabled=True,
        identity_guard=lambda: None,
        spooler=spooler,
    )

    intent = make_intent(state=ExecutionState.PROTECTION_VERIFIED)
    service.repository.save(intent)

    # Call _spool_close_alert directly with realistic closure data
    close_time = NOW + timedelta(minutes=45)
    service._spool_close_alert(
        current=intent,
        exit_reason="TAKE_PROFIT",
        final_pnl=Decimal("60.00"),
        now_utc=close_time,
    )

    spool_files = list(spool_dir.glob("*.json"))
    assert len(spool_files) == 1
    data = json.loads(spool_files[0].read_text(encoding="utf-8"))
    assert data["event_type"] == "order_close"
    assert data["data"]["symbol"] == "EURUSD"
    assert data["data"]["side"] == "BUY"
    assert data["data"]["net_pnl_usd"] == 60.00
    assert data["data"]["close_reason"] == "TAKE_PROFIT"
    assert data["data"]["holding_duration"] == "45m 0s"


def test_spooler_failure_does_not_break_execution(tmp_path):
    faulty_spooler = MagicMock()
    faulty_spooler.spool_order_entry.side_effect = RuntimeError("Disk full synthetic error")

    service, db, item, risk, request = prepared(tmp_path)
    service.spooler = faulty_spooler

    # Should not raise exception even when spooler fails
    sent = service.send_once(
        item.intent_id,
        now_utc=NOW,
        request=request,
        send=lambda _: {"retcode": 10009, "order": 701},
        classify=MT5RetcodeClassifier(constants()).classify,
        fresh_revalidate=lambda _: risk,
        final_check=lambda _: {"retcode": 0},
        is_final_check_passed=order_check_passed,
    )
    assert sent.state in {ExecutionState.ACCEPTED, ExecutionState.FILLED}
