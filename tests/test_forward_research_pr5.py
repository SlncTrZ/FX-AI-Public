"""PR5 Tests — Stream Reconciliation, Non-Aggregation Invariant, and Rollback Verification.
Wing: test | Topic: forward_research_pr5 | Updated: 2026-11-02 16:15
"""
from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

import pytest

from forex_ai.journal.db import initialize, session
from forex_ai.journal.integration_repository import (
    TradingControlState,
    save_trading_control,
)
from forex_ai.journal.missed_tracker import (
    MissedSetup,
    MissedSetupStatus,
    persist_missed_setup,
)
from forex_ai.research.reconciliation import (
    AccountingAggregationError,
    reconcile_streams,
)
from forex_ai.runtime.rollback import verify_rollback_compatibility

UTC = timezone.utc
NOW = datetime(2026, 11, 2, 12, 0, tzinfo=UTC)


def test_reconciliation_matching_and_missingness_explanation(tmp_path: Path):
    """Reconciliation matches candidate IDs, categorizes missingness, without inferring broker sends."""
    db_path = tmp_path / "journal.db"
    initialize(db_path)

    # 1. Research candidate stream
    research_candidates = [
        {"candidate_id": "cand-001", "symbol": "XAUUSDm", "strategy_id": "supertrend_volume_m5"},
        {"candidate_id": "cand-002", "symbol": "XAUUSDm", "strategy_id": "smc_pro_fvg_v2"},
        {"candidate_id": "cand-003", "symbol": "BTCUSDm", "strategy_id": "btc_squeeze_breakout_m15"},
    ]

    # 2. Database contains cand-001 in observe mode (missed_setups_v1)
    with session(db_path) as con:
        con.execute(
            """INSERT INTO candidate_decisions(
                candidate_id, correlation_id, strategy_id, strategy_version,
                strategy_config_fingerprint, symbol, side, generated_at_utc,
                expires_at_utc, evidence_hash, market_snapshot_fingerprint, payload_json
            ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
            ("cand-001", "corr-1", "supertrend_volume_m5", "2.0.0", "cfg", "XAUUSDm", "BUY",
             NOW.isoformat(), NOW.isoformat(), "ev", "mkt", "{}"),
        )
    persist_missed_setup(db_path, MissedSetup(
        candidate_id="cand-001", simulation_policy_hash="pol1", strategy_id="supertrend_volume_m5",
        symbol="XAUUSDm", side="BUY", status=MissedSetupStatus.TP_HIT,
        reason="NOT_EXECUTED_RUN_MODE", reference_entry=2750.0, stop_loss=2740.0, take_profit=2765.0,
        generated_at_utc=NOW, expires_at_utc=NOW,
    ))

    # cand-003 in broker execution (order_intents_v1)
    with session(db_path) as con:
        con.execute(
            """INSERT INTO candidate_decisions(
                candidate_id, correlation_id, strategy_id, strategy_version,
                strategy_config_fingerprint, symbol, side, generated_at_utc,
                expires_at_utc, evidence_hash, market_snapshot_fingerprint, payload_json
            ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
            ("cand-003", "corr-3", "btc_squeeze_breakout_m15", "2.0.0", "cfg", "BTCUSDm", "BUY",
             NOW.isoformat(), NOW.isoformat(), "ev", "mkt", "{}"),
        )
        con.execute(
            """INSERT INTO order_intents_v1(
                intent_id, candidate_id, idempotency_key, symbol, side, volume,
                entry, stop_loss, take_profit, state, created_at_utc, filled_volume, updated_at_utc
            ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            ("intent-003", "cand-003", "key-3", "BTCUSDm", "BUY", "0.01", "68000", "67000", "70000",
             "FILLED", NOW.isoformat(), "0.01", NOW.isoformat()),
        )
        con.execute(
            """INSERT INTO order_intents_v1(
                intent_id, candidate_id, idempotency_key, symbol, side, volume,
                entry, stop_loss, take_profit, state, created_at_utc, filled_volume, updated_at_utc
            ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            ("intent-003-retry", "cand-003", "key-3-retry", "BTCUSDm", "BUY", "0.01", "68000", "67000", "70000",
             "CANCELLED", NOW.isoformat(), "0", NOW.isoformat()),
        )


    report = reconcile_streams(db_path=db_path, research_candidates=research_candidates)

    assert report.total_research_candidates == 3
    assert report.total_observe_candidates == 1
    assert report.total_broker_intents == 2
    assert report.matched_candidate_count == 2
    assert report.broker_calls_in_observe is None
    assert report.audit_pass is None

    # Missingness explanation
    assert report.missingness_breakdown.get("NOT_EXECUTED_RUN_MODE") == 1
    assert report.missingness_breakdown.get("NOT_EXECUTED_IN_BROKER") == 1


def test_reconciliation_refuses_to_sum_independent_returns(tmp_path: Path):
    """Attempting to sum independent strategy returns raises AccountingAggregationError."""
    db_path = tmp_path / "journal.db"
    with pytest.raises(AccountingAggregationError, match="CẤM CỘNG DỒN PnL"):
        reconcile_streams(db_path=db_path, allow_sum_independent_returns=True)


def test_rollback_compatibility_additive_schema(tmp_path: Path):
    """Schema V15 database remains 100% readable by legacy readers (additive compatibility)."""
    db_path = tmp_path / "rollback_test.db"
    initialize(db_path)

    # Save a disarmed control state
    save_trading_control(
        db_path,
        TradingControlState(armed=False, kill_switch=True, maintenance_mode=False, reason="DISARMED_FOR_ROLLBACK"),
    )

    status = verify_rollback_compatibility(db_path)
    assert status["rollback_safe"] is True
    assert status["core_tables_accessible"] is True
    assert status["unresolved_intents_count"] == 0
    assert status["trading_control_disarmed"] is True
    assert "CORE_TABLES_COMPATIBLE_ADDITIVE" in status["checks"]


def test_rollback_detects_unresolved_intents_safely(tmp_path: Path):
    """When an unresolved intent (SEND_STARTED) exists, rollback is blocked until reconciled."""
    db_path = tmp_path / "rollback_unresolved.db"
    initialize(db_path)

    save_trading_control(
        db_path,
        TradingControlState(armed=False, kill_switch=True, maintenance_mode=False, reason="DISARMED"),
    )

    # Insert intent in SEND_STARTED state
    with session(db_path) as con:
        con.execute(
            """INSERT INTO order_intents_v1(
                intent_id, candidate_id, idempotency_key, symbol, side, volume,
                entry, stop_loss, take_profit, state, created_at_utc, filled_volume, updated_at_utc
            ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            ("intent-uncertain-1", "cand-x", "key-x", "XAUUSDm", "BUY", "0.01", "2750", "2740", "2765",
             "SEND_STARTED", NOW.isoformat(), "0.0", NOW.isoformat()),
        )

    status = verify_rollback_compatibility(db_path)
    assert status["rollback_safe"] is False
    assert status["unresolved_intents_count"] == 1
    assert "intent-uncertain-1" in status["unresolved_intent_ids"]


def test_rollback_warns_if_trading_control_armed(tmp_path: Path):
    """If trading control is armed, rollback warns and flags safe=False."""
    db_path = tmp_path / "rollback_armed.db"
    initialize(db_path)

    save_trading_control(
        db_path,
        TradingControlState(armed=True, kill_switch=False, maintenance_mode=False, reason="OPERATOR_ARMED"),
    )

    status = verify_rollback_compatibility(db_path)
    assert status["rollback_safe"] is False
    assert status["trading_control_disarmed"] is False
    assert "WARNING_TRADING_CONTROL_ARMED" in status["checks"]
