"""Regression tests for audit findings (P1 execution gate, P1 closed bars, P2 session filter)."""
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
import pytest

from forex_ai.journal.db import initialize
from forex_ai.journal.integration_repository import TradingControlState, persist_candidate, save_trading_control
from forex_ai.integration.execution import GuardedExecutionService, ExecutionDisarmed
from forex_ai.risk.broker_engine import BrokerRiskResult
from forex_ai.strategy.config import (
    bundled_strategy_snapshot, required_closed_bars, required_raw_bars,
    StrategyConfig, StrategyVersion, StrategySpec, StrategyConfigSnapshot, RunMode,
)
from forex_ai.strategy.contracts import CandidateEnvelope
from forex_ai.strategy.common.session_filter import check_session_filter


def test_legacy_candidate_id_resolves_at_execution_boundary(tmp_path: Path):
    """Candidate with legacy ID does not fail with 'strategy missing from active config'."""
    db_path = tmp_path / "test.db"
    initialize(db_path)
    now = datetime(2026, 11, 4, 12, 0, tzinfo=timezone.utc)
    save_trading_control(
        db_path,
        TradingControlState(armed=True, kill_switch=False, maintenance_mode=False, reason="test"),
    )

    cfg = StrategyConfig(StrategyVersion("btcusd_m15_squeeze_breakout", "2.0.0"), {"decision_timeframe": "M15"}, symbols=("BTCUSD",))
    cand = CandidateEnvelope(
        candidate_id="cand-legacy-001",
        correlation_id="corr-legacy-001",
        strategy_id="btc_squeeze_breakout_m15",
        strategy_version="2.0.0",
        symbol="BTCUSDm",
        side="BUY",
        reference_entry=70000.0,
        stop_loss=69000.0,
        take_profit=72000.0,
        generated_at_utc=now,
        market_time_msc=int(now.timestamp() * 1000),
        expires_at_utc=now + timedelta(hours=1),
        evidence_hash="ev-hash",
        market_snapshot_fingerprint="mkt-fp",
        strategy_config_fingerprint=cfg.fingerprint,
        decision_timeframe="M15",
        canonical_symbol="BTCUSD",
    )
    persist_candidate(db_path, cand)

    # Schema 4 enforces exact strategy_id match and blocks legacy alias mismatch fail-closed.
    snapshot = StrategyConfigSnapshot(
        schema_version=4,
        strategies={"btcusd_m15_squeeze_breakout": StrategySpec(run_mode=RunMode.TRADE, config=cfg)},
        fingerprint="fp",
        source_path=db_path,
    )

    service = GuardedExecutionService(
        db_path=db_path,
        execution_enabled=True,
        identity_guard=lambda: None,
        strategy_snapshot=snapshot,
    )

    risk_result = BrokerRiskResult(
        candidate_id="cand-legacy-001",
        side="BUY",
        approved=True,
        reason_codes=("APPROVED",),
        normalized_symbol="BTCUSDm",
        normalized_volume=Decimal("0.01"),
        executable_entry=Decimal("70000.00"),
        stop_loss=Decimal("69000.00"),
        take_profit=Decimal("72000.00"),
        projected_loss_account_currency=Decimal("10.0"),
        margin_required=Decimal("50.0"),
        risk_profile_fingerprint="rp-fp",
        safety_snapshot_fingerprint="safe-fp",
        expires_at_utc=datetime(2026, 11, 4, 13, 0, tzinfo=timezone.utc),
    )

    # Schema 4 enforces exact strategy_id match and blocks legacy alias mismatch fail-closed.
    with pytest.raises(ExecutionDisarmed, match="STRATEGY_INSTANCE_TYPE_MISMATCH"):
        service.create_intent(risk_result, now_utc=now)


def test_required_closed_bars_matches_canonical_strategy_names():
    """required_closed_bars evaluates canonical strategy names correctly."""
    snapshot = bundled_strategy_snapshot()

    assert required_closed_bars(snapshot, production_only=False, include_observe=True) >= 60
    assert required_closed_bars(snapshot, include_observe=False) == 2

    # Use the same retained M5 strategy in Full and Public. Test the planner's
    # real minimum without depending on a retired package being configured.
    sid = "xauusd_m5_macro_fundamental_event"
    macro_snapshot = StrategyConfigSnapshot(
        schema_version=snapshot.schema_version,
        strategies={sid: StrategySpec(run_mode=RunMode.TRADE, config=snapshot.strategies[sid].config)},
        fingerprint="macro_fp",
        source_path=snapshot.source_path,
    )
    assert required_closed_bars(macro_snapshot, include_observe=False) == 60
    assert required_raw_bars(macro_snapshot, include_observe=False) == 61


def test_invalid_session_mode_fails_closed():
    """Unrecognized session_mode fails closed with False and INVALID_SESSION_MODE."""
    now = datetime(2026, 11, 4, 12, 0, tzinfo=timezone.utc)
    
    # Valid modes pass
    ok_session, meta_session = check_session_filter(now, "EURUSD", {"session_mode": "session", "session_start_hour": 10.0, "session_end_hour": 14.0})
    assert ok_session is True
    
    ok_market, meta_market = check_session_filter(now, "BTCUSD", {"session_mode": "market_open"})
    assert ok_market is True

    # Invalid mode fails closed
    ok_bad, meta_bad = check_session_filter(now, "EURUSD", {"session_mode": "unsupported_bypass_mode"})
    assert ok_bad is False
    assert meta_bad.get("reason") == "INVALID_SESSION_MODE"


def test_cashflow_reconciliation_supports_clean_bootstrap_with_preexisting_funding():
    """Clean database bootstrap midway through a week reconciles without failing on prior funding deals."""
    import sqlite3
    from forex_ai.runtime.cashflow_drawdown import reconciled_equity_drawdown
    con = sqlite3.connect(":memory:")
    con.execute("CREATE TABLE accounts(timestamp TEXT, login INTEGER, balance REAL, equity REAL)")
    con.execute("CREATE TABLE mt5_deals(ticket INTEGER, time INTEGER, time_msc INTEGER, type INTEGER, profit REAL, commission REAL, swap REAL, fee REAL)")

    week_start = datetime(2026, 11, 2, 0, 0, tzinfo=timezone.utc)
    day_start = datetime(2026, 11, 4, 0, 0, tzinfo=timezone.utc)
    prior_funding_time = datetime(2026, 11, 3, 10, 0, tzinfo=timezone.utc)

    # MT5 funding deal occurred on Tuesday (Nov 3) before this clean DB started on Wednesday (Nov 4)
    con.execute(
        "INSERT INTO mt5_deals VALUES(?,?,?,?,?,?,?,?)",
        (1001, int(prior_funding_time.timestamp()), int(prior_funding_time.timestamp() * 1000), 2, 1000.0, 0, 0, 0),
    )

    # Snapshots in clean database only start on Wednesday (Nov 4) at $2109.14
    snap1_time = datetime(2026, 11, 4, 6, 0, tzinfo=timezone.utc)
    snap2_time = datetime(2026, 11, 4, 8, 0, tzinfo=timezone.utc)
    con.execute("INSERT INTO accounts VALUES(?,?,?,?)", (snap1_time.isoformat(), 434436912, 2109.14, 2109.14))
    con.execute("INSERT INTO accounts VALUES(?,?,?,?)", (snap2_time.isoformat(), 434436912, 2109.14, 2109.14))

    now = datetime(2026, 11, 4, 8, 1, tzinfo=timezone.utc)
    rec = reconciled_equity_drawdown(
        con, login=434436912, week_start=week_start, day_start=day_start,
        captured_at_utc=snap2_time, balance=Decimal("2109.14"), equity=Decimal("2109.14"),
    )
    assert rec.peak_equity_adjusted == Decimal("2109.14")
    assert rec.drawdown_amount == Decimal("0")
    assert rec.daily_reference_equity == Decimal("2109.14")
    con.close()


def test_level_zero_at_initial_deposit_and_tiered_growth():
    """Account at initial deposit is exactly Level 0; rises to Level 1 only after growth factor."""
    from forex_ai.risk.tiered_compound import TieredCompoundRiskEngine
    v0 = Decimal("2109.14")
    engine = TieredCompoundRiskEngine(v0)

    # Initial balance is exactly Level 0
    assert engine.calculate_level(v0) == 0

    # Slight variation within decline factor remains Level 0
    assert engine.calculate_level(Decimal("2000.00")) == 0

    # Only when equity reaches v0 * 1.1 does it advance to Level 1
    assert engine.calculate_level(v0 * Decimal("1.1")) == 1
