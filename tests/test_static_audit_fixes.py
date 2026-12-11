"""Regression tests for Static Code Audit findings on main@5bc3de1."""
from __future__ import annotations

import logging
import sqlite3
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import get_type_hints

import pytest

from forex_ai.dashboard import strategy_controls
from forex_ai.execution.close_service import GuardedCloseService
from forex_ai.execution.lifecycle import DurableExecutionLifecycle
from forex_ai.market import h1_vision


def test_strategy_controls_imports_dataclasses_replace():
    from dataclasses import dataclass

    @dataclass(frozen=True)
    class _Cert:
        reason: str | None = None

    updated = strategy_controls.replace(_Cert(reason=None), reason="ROLLBACK_LOCK")
    assert updated.reason == "ROLLBACK_LOCK"


def test_close_service_spool_alert_uses_price_space_r_and_handles_none_entry(tmp_path, monkeypatch):
    import forex_ai.journal.integration_repository as repo

    monkeypatch.setattr(repo, "load_candidate", lambda db, cid: SimpleNamespace(strategy_id="strat_xau"))
    captured: list[dict] = []

    class _FakeSpooler:
        def spool_order_close(self, **kwargs):
            captured.append(kwargs)

    svc = GuardedCloseService.__new__(GuardedCloseService)
    svc.db_path = tmp_path / "journal.db"
    svc._spooler = _FakeSpooler()

    now = datetime(2026, 12, 4, 17, 0, tzinfo=timezone.utc)
    # XAUUSD BUY: entry 3000, SL 2990 (risk_dist=10), close 3020 -> +2.0R regardless of contract_size=100
    intent = SimpleNamespace(
        intent_id="i-1",
        candidate_id="c-1",
        symbol="XAUUSDm",
        side="BUY",
        volume=Decimal("0.10"),
        entry=Decimal("3000.0"),
        stop_loss=Decimal("2990.0"),
        effective_original_entry=Decimal("3000.0"),
        effective_original_stop_loss=Decimal("2990.0"),
        created_at_utc=datetime(2026, 12, 4, 16, 30, tzinfo=timezone.utc),
    )
    svc._spool_close_alert(intent, "TP_HIT", Decimal("200.0"), now, close_price=3020.0)
    assert len(captured) == 1
    assert captured[0]["net_pnl_r"] == 2.0
    assert captured[0]["entry_price"] == 3000.0

    # effective_original_entry=None should fall back to entry without raising TypeError
    intent_none = SimpleNamespace(
        intent_id="i-2",
        candidate_id="c-2",
        symbol="XAUUSDm",
        side="SELL",
        volume=Decimal("0.10"),
        entry=Decimal("3000.0"),
        stop_loss=Decimal("3010.0"),
        effective_original_entry=None,
        effective_original_stop_loss=None,
        created_at_utc=now,
    )
    svc._spool_close_alert(intent_none, "SL_HIT", Decimal("-100.0"), now, close_price=3010.0)
    assert len(captured) == 2
    assert captured[1]["net_pnl_r"] == -1.0
    assert captured[1]["entry_price"] == 3000.0


def test_lifecycle_audit_broker_event_logs_non_schema_errors(tmp_path, monkeypatch, caplog):
    import forex_ai.journal.integration_repository as repo

    lc = DurableExecutionLifecycle.__new__(DurableExecutionLifecycle)
    lc.db_path = tmp_path / "journal.db"
    now = datetime(2026, 12, 4, 17, 0, tzinfo=timezone.utc)

    # 1. Lightweight test DB missing table -> silently ignored
    def _no_table(*args, **kwargs):
        raise sqlite3.OperationalError("no such table: execution_broker_events")

    monkeypatch.setattr(repo, "persist_execution_broker_event", _no_table)
    with caplog.at_level(logging.WARNING):
        lc._safe_persist_broker_event(intent_id="i-1", now_utc=now, phase="SEND", request={}, response=None, outcome_class="OK")
    assert not caplog.records

    # 2. Real DB lock error -> logged as warning
    def _locked(*args, **kwargs):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(repo, "persist_execution_broker_event", _locked)
    with caplog.at_level(logging.WARNING):
        lc._safe_persist_broker_event(intent_id="i-2", now_utc=now, phase="SEND", request={}, response=None, outcome_class="OK")
    assert any("database is locked" in rec.message for rec in caplog.records)


def test_h1_vision_annotations_resolve_path():
    hints = get_type_hints(h1_vision.analyze_h1)
    assert hints["db_path"] is Path
