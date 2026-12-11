"""PR2 Tests — Journaling (scan, candidate, admissibility) and Missed Setup Tracker lifecycle.
Wing: test | Topic: missed_tracker_pr2 | Updated: 2026-11-02 14:45
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

import pytest

from forex_ai.config import load_risk_profile
from forex_ai.integration.engine import (
    DecisionOrchestrator,
    StrategyBinding,
)
from forex_ai.journal.db import initialize, session
from forex_ai.journal.integration_repository import SafetySnapshot
from forex_ai.journal.missed_tracker import (
    MissedSetupStatus,
    MissedSetupTracker,
    SimulationPolicy,
    load_active_missed_setups,
    load_missed_setup,
)
from forex_ai.mt5.contracts import SymbolContract
from forex_ai.risk.broker_engine import AccountSnapshot, RiskContext, TickSnapshot
from forex_ai.strategy.config import (
    RunMode,
    StrategySpec,
)
from forex_ai.strategy.contracts import (
    Candle,
    CandidateEnvelope,
    DecisionEvidence,
    MarketSnapshot,
    StrategyConfig,
    StrategyResult,
    StrategyVersion,
    TimeframeSnapshot,
)

UTC = timezone.utc
NOW = datetime(2026, 11, 2, 12, 0, tzinfo=UTC)


def _make_market(symbol: str = "XAUUSDm", now: datetime = NOW) -> MarketSnapshot:
    from forex_ai.strategy.contracts import Candle
    bar = Candle(now - timedelta(minutes=15), 2749.0, 2751.0, 2748.5, 2750.0, 100.0)
    return MarketSnapshot(
        symbol=symbol,
        captured_at_utc=now,
        market_time_msc=int(now.timestamp() * 1000),
        bid=2750.00,
        ask=2750.30,
        timeframes={"M5": TimeframeSnapshot("M5", (bar,)), "M15": TimeframeSnapshot("M15", (bar,))},
        metadata={"canonical_symbol": "XAUUSD", "broker_symbol": symbol},
    )


def _make_candidate(
    candidate_id: str = "cand-001",
    strategy_id: str = "supertrend_volume_m5",
    symbol: str = "XAUUSDm",
    side: str = "BUY",
    entry: float = 2750.0,
    sl: float = 2740.0,
    tp: float = 2765.0,
    now: datetime = NOW,
    expires_in_minutes: int = 60,
) -> CandidateEnvelope:
    return CandidateEnvelope(
        candidate_id=candidate_id,
        correlation_id=f"corr-{candidate_id}",
        strategy_id=strategy_id,
        strategy_version="2.0.0",
        symbol=symbol,
        side=side,
        reference_entry=entry,
        stop_loss=sl,
        take_profit=tp,
        generated_at_utc=now,
        market_time_msc=int(now.timestamp() * 1000),
        expires_at_utc=now + timedelta(minutes=expires_in_minutes),
        evidence_hash="ev-hash",
        market_snapshot_fingerprint=_make_market(symbol, now).decision_fingerprint,
        strategy_config_fingerprint="cfg-fp",
        decision_timeframe="M15",
        canonical_symbol="XAUUSD",
    )


def test_scan_and_admissibility_logged_in_database(tmp_path: Path):
    """Scan and admissibility decisions are written atomically to SQLite."""
    import json
    from dataclasses import replace
    db_path = tmp_path / "journal.db"
    initialize(db_path)

    _pin = next(iter(json.loads((Path(__file__).resolve().parents[1] / "deploy" / "strategy-package-pins.json").read_text(encoding="utf-8"))["packages"].values()))
    cfg = StrategyConfig(
        StrategyVersion("supertrend_volume_m5", "2.0.0"),
        {"decision_timeframe": "M15"},
        symbols=("XAUUSD",),
        package_fingerprint=_pin,
        preset_fingerprint=_pin,
    )
    cand = replace(_make_candidate("cand-obs-101", strategy_id="supertrend_volume_m5"), strategy_config_fingerprint=cfg.fingerprint)
    result = StrategyResult(cand, None, DecisionEvidence(("SETUP_FOUND",), {}), ())

    binding = StrategyBinding(
        evaluate=lambda m, c, n: result,
        config=cfg,
        run_mode=RunMode.OBSERVE,
    )

    orchestrator = DecisionOrchestrator(
        db_path=db_path,
        risk_profile=load_risk_profile(),
        strategies=(binding,),
    )

    market = _make_market("XAUUSDm")
    contract = SymbolContract(
        symbol="XAUUSDm", digits=2, point=0.01, trade_tick_size=0.01,
        trade_contract_size=100.0, volume_min=0.01, volume_max=100.0, volume_step=0.01,
    )
    account = AccountSnapshot(
        login=1, server="demo", currency="USD", balance=1000, equity=1000,
        margin=0, margin_free=1000, leverage=100, captured_at_utc=NOW,
    )
    tick = TickSnapshot(symbol="XAUUSDm", bid=2750.00, ask=2750.30, time_msc=int(NOW.timestamp() * 1000), captured_at_utc=NOW)
    safety = SafetySnapshot(account_fingerprint="a" * 64, contracts_fingerprint="b" * 64, reconciled=True, captured_at_utc=NOW)
    risk_ctx = RiskContext(Decimal("1000"), (), "XAU")

    decisions = orchestrator.scan(
        market, account=account, contract=contract, tick=tick, safety=safety, risk_context=risk_ctx,
        calc_profit=lambda s, sym, v, e, sl: Decimal("10"), calc_margin=lambda s, sym, v, e: Decimal("50"),
        now_utc=NOW,
    )

    assert len(decisions) == 1
    assert "NOT_EXECUTED_RUN_MODE" in decisions[0].blocked_reasons

    # Check scan_records_v1
    with session(db_path) as con:
        scan_row = con.execute("SELECT * FROM scan_records_v1 WHERE strategy_id='supertrend_volume_m5'").fetchone()
        assert scan_row is not None
        assert scan_row["has_setup"] == 1
        assert scan_row["run_mode"] == "observe"
        assert scan_row["candidate_id"] == "cand-obs-101"

        # Check admissibility_decisions_v1
        admiss_row = con.execute("SELECT * FROM admissibility_decisions_v1 WHERE candidate_id='cand-obs-101'").fetchone()
        assert admiss_row is not None
        assert admiss_row["admissible"] == 0
        assert admiss_row["reason"] == "NOT_EXECUTED_RUN_MODE"

        # Check missed_setups_v1 initial record
        missed_row = con.execute("SELECT * FROM missed_setups_v1 WHERE candidate_id='cand-obs-101'").fetchone()
        assert missed_row is not None
        assert missed_row["status"] == "WAITING_ENTRY"
        assert missed_row["reason"] == "CANDIDATE_GENERATED"


def test_missed_tracker_tick_waiting_entry_to_open_and_tp(tmp_path: Path):
    """Missed setup waits for next quote, enters OPEN_SIMULATED, and hits TP."""
    db_path = tmp_path / "journal.db"
    initialize(db_path)

    policy = SimulationPolicy(max_slippage_pct=0.1)
    tracker = MissedSetupTracker(db_path, policy=policy)

    cand = _make_candidate("cand-tp-001", side="BUY", entry=2750.0, sl=2740.0, tp=2765.0, now=NOW)
    setup = tracker.register_missed_candidate(cand, reason="OBSERVE_MODE")
    assert setup.status is MissedSetupStatus.WAITING_ENTRY

    # Tick 1: enters trade at ask 2750.20
    t1 = NOW + timedelta(seconds=1)
    updated = tracker.on_tick("XAUUSDm", bid=2749.90, ask=2750.20, time_utc=t1)
    assert len(updated) == 1
    assert updated[0].status is MissedSetupStatus.OPEN_SIMULATED
    assert updated[0].hypothetical_entry == 2750.20
    assert updated[0].entered_at_utc == t1

    # Tick 2: intermediate tick, no exit
    t2 = NOW + timedelta(minutes=5)
    updated2 = tracker.on_tick("XAUUSDm", bid=2755.00, ask=2755.30, time_utc=t2)
    assert len(updated2) == 0

    # Tick 3: bid touches TP at 2765.00
    t3 = NOW + timedelta(minutes=15)
    updated3 = tracker.on_tick("XAUUSDm", bid=2765.10, ask=2765.40, time_utc=t3)
    assert len(updated3) == 1
    s3 = updated3[0]
    assert s3.status is MissedSetupStatus.TP_HIT
    assert s3.hypothetical_exit == 2765.00
    assert s3.realized_r > 1.4
    assert s3.pnl_gross > 0
    assert s3.pnl_net > 0
    assert s3.outcome_known_at_utc == t3

    # Check persistence
    stored = load_missed_setup(db_path, "cand-tp-001", policy.policy_hash())
    assert stored is not None
    assert stored.status is MissedSetupStatus.TP_HIT
    assert stored.realized_r == s3.realized_r


def test_missed_tracker_tick_sl_hit(tmp_path: Path):
    """Missed setup enters and subsequently hits Stop Loss."""
    db_path = tmp_path / "journal.db"
    initialize(db_path)

    policy = SimulationPolicy()
    tracker = MissedSetupTracker(db_path, policy=policy)

    cand = _make_candidate("cand-sl-001", side="BUY", entry=2750.0, sl=2740.0, tp=2765.0, now=NOW)
    tracker.register_missed_candidate(cand, reason="GATE_VETO")

    # Enter trade
    t1 = NOW + timedelta(seconds=2)
    tracker.on_tick("XAUUSDm", bid=2749.80, ask=2750.00, time_utc=t1)

    # Hits SL at bid 2739.50
    t2 = NOW + timedelta(minutes=10)
    updated = tracker.on_tick("XAUUSDm", bid=2739.50, ask=2739.80, time_utc=t2)
    assert len(updated) == 1
    s = updated[0]
    assert s.status is MissedSetupStatus.SL_HIT
    assert s.hypothetical_exit == 2739.50
    assert s.realized_r == -1.05
    assert s.pnl_gross < 0
    assert s.pnl_net < s.pnl_gross


def test_missed_tracker_expired_unfilled(tmp_path: Path):
    """Missed setup expires when no fill occurs before expires_at_utc."""
    db_path = tmp_path / "journal.db"
    initialize(db_path)

    tracker = MissedSetupTracker(db_path)
    cand = _make_candidate("cand-exp-001", now=NOW, expires_in_minutes=15)
    tracker.register_missed_candidate(cand, reason="OBSERVE_MODE")

    # Tick arrives after 20 minutes (expired)
    t_after = NOW + timedelta(minutes=20)
    updated = tracker.on_tick("XAUUSDm", bid=2750.00, ask=2750.30, time_utc=t_after)
    assert len(updated) == 1
    assert updated[0].status is MissedSetupStatus.EXPIRED_UNFILLED
    assert updated[0].realized_r == 0.0
    assert updated[0].closed_at_utc == t_after


def test_missed_tracker_candle_ambiguous_same_bar(tmp_path: Path):
    """When a single candle touches both TP and SL, setup marks AMBIGUOUS with bounds."""
    db_path = tmp_path / "journal.db"
    initialize(db_path)

    tracker = MissedSetupTracker(db_path)
    cand = _make_candidate("cand-amb-001", side="BUY", entry=2750.0, sl=2740.0, tp=2765.0, now=NOW)
    tracker.register_missed_candidate(cand, reason="OBSERVE_MODE")

    # Candle 1 fills entry
    c1 = Candle(time_utc=NOW + timedelta(minutes=5), open=2750.0, high=2752.0, low=2748.0, close=2751.0, volume=100.0)
    tracker.on_candle("XAUUSDm", c1)

    # Candle 2 wipes both TP and SL (low 2738 <= 2740, high 2768 >= 2765)
    c2 = Candle(time_utc=NOW + timedelta(minutes=10), open=2751.0, high=2768.0, low=2738.0, close=2745.0, volume=500.0)
    updated = tracker.on_candle("XAUUSDm", c2)

    assert len(updated) == 1
    s = updated[0]
    assert s.status is MissedSetupStatus.AMBIGUOUS
    assert s.ambiguity_details is not None
    assert s.ambiguity_details["pessimistic_r"] == -1.0
    assert s.ambiguity_details["optimistic_r"] == 1.5
    assert s.hypothetical_exit is None and s.pnl_net is None and s.realized_r is None


def test_missed_tracker_holding_time_exit(tmp_path: Path):
    """Trade open past max_holding_minutes exits at market with TIME_EXIT."""
    db_path = tmp_path / "journal.db"
    initialize(db_path)

    policy = SimulationPolicy(max_holding_minutes=120)
    tracker = MissedSetupTracker(db_path, policy=policy)

    cand = _make_candidate("cand-time-001", side="BUY", entry=2750.0, sl=2720.0, tp=2790.0, now=NOW)
    tracker.register_missed_candidate(cand, reason="OBSERVE_MODE")

    t1 = NOW + timedelta(seconds=1)
    tracker.on_tick("XAUUSDm", bid=2750.00, ask=2750.00, time_utc=t1)

    # Tick after 130 minutes (exceeds 120 min max holding)
    t_exit = t1 + timedelta(minutes=130)
    updated = tracker.on_tick("XAUUSDm", bid=2755.00, ask=2755.30, time_utc=t_exit)
    assert len(updated) == 1
    assert updated[0].status is MissedSetupStatus.TIME_EXIT
    assert updated[0].hypothetical_exit == 2755.00
    assert updated[0].realized_r > 0


def test_missed_tracker_apply_correction_audit(tmp_path: Path):
    """apply_correction updates status and logs an immutable audit event in missed_corrections_v1."""
    db_path = tmp_path / "journal.db"
    initialize(db_path)

    policy = SimulationPolicy()
    tracker = MissedSetupTracker(db_path, policy=policy)

    cand = _make_candidate("cand-corr-001", side="BUY", entry=2750.0, sl=2740.0, tp=2765.0, now=NOW)
    tracker.register_missed_candidate(cand, reason="OBSERVE_MODE")

    # Manually correct from WAITING_ENTRY to SL_HIT due to late data reconciliation
    corr_time = NOW + timedelta(hours=1)
    corrected = tracker.apply_correction(
        candidate_id="cand-corr-001",
        policy_hash=policy.policy_hash(),
        new_status=MissedSetupStatus.SL_HIT,
        reason="M1_TICK_ORDER_VERIFIED",
        details={"hypothetical_exit": 2740.0, "source": "tick_archive"},
        time_utc=corr_time,
    )
    assert corrected.status is MissedSetupStatus.SL_HIT
    assert corrected.realized_r == -1.0
    assert "CORRECTED: M1_TICK_ORDER_VERIFIED" in corrected.reason

    # Verify audit record
    with session(db_path) as con:
        corr_row = con.execute("SELECT * FROM missed_corrections_v1 WHERE candidate_id='cand-corr-001'").fetchone()
        assert corr_row is not None
        assert corr_row["previous_status"] == "WAITING_ENTRY"
        assert corr_row["new_status"] == "SL_HIT"
        assert corr_row["reason"] == "M1_TICK_ORDER_VERIFIED"


def test_missed_tracker_resume_after_restart(tmp_path: Path):
    """MissedSetupTracker resumes active setups from SQLite after restart."""
    db_path = tmp_path / "journal.db"
    initialize(db_path)

    policy = SimulationPolicy()
    tracker1 = MissedSetupTracker(db_path, policy=policy)

    cand = _make_candidate("cand-restart-001", side="BUY", entry=2750.0, sl=2740.0, tp=2765.0, now=NOW)
    tracker1.register_missed_candidate(cand, reason="OBSERVE_MODE")

    # Enter trade in tracker 1
    t1 = NOW + timedelta(seconds=1)
    tracker1.on_tick("XAUUSDm", bid=2750.00, ask=2750.10, time_utc=t1)

    active_before = load_active_missed_setups(db_path)
    assert len(active_before) == 1
    assert active_before[0].status is MissedSetupStatus.OPEN_SIMULATED

    # Simulate restart: create brand new tracker instance pointing to same DB
    tracker2 = MissedSetupTracker(db_path, policy=policy)
    active_resumed = load_active_missed_setups(db_path)
    assert len(active_resumed) == 1
    assert active_resumed[0].status is MissedSetupStatus.OPEN_SIMULATED
    assert active_resumed[0].hypothetical_entry == 2750.10

    # New quote fed into tracker2 completes the trade cleanly
    t2 = NOW + timedelta(minutes=10)
    finished = tracker2.on_tick("XAUUSDm", bid=2765.50, ask=2765.80, time_utc=t2)
    assert len(finished) == 1
    assert finished[0].status is MissedSetupStatus.TP_HIT

    # Now active setups count should be 0
    assert len(load_active_missed_setups(db_path)) == 0


def test_missed_tracker_replay_deterministic(tmp_path: Path):
    """Replaying identical price stream produces identical terminal outcomes and realized R."""
    db1 = tmp_path / "run1.db"
    db2 = tmp_path / "run2.db"
    initialize(db1)
    initialize(db2)

    policy = SimulationPolicy()
    tr1 = MissedSetupTracker(db1, policy=policy)
    tr2 = MissedSetupTracker(db2, policy=policy)

    cand1 = _make_candidate("cand-rep-001", side="BUY", entry=2750.0, sl=2740.0, tp=2765.0, now=NOW)
    cand2 = _make_candidate("cand-rep-001", side="BUY", entry=2750.0, sl=2740.0, tp=2765.0, now=NOW)

    tr1.register_missed_candidate(cand1, reason="OBSERVE_MODE")
    tr2.register_missed_candidate(cand2, reason="OBSERVE_MODE")

    # Feed identical ticks
    ticks = [
        (NOW + timedelta(seconds=1), 2749.90, 2750.10),
        (NOW + timedelta(minutes=5), 2758.00, 2758.30),
        (NOW + timedelta(minutes=12), 2765.00, 2765.30),
    ]

    for t_time, bid, ask in ticks:
        tr1.on_tick("XAUUSDm", bid=bid, ask=ask, time_utc=t_time)
        tr2.on_tick("XAUUSDm", bid=bid, ask=ask, time_utc=t_time)

    res1 = load_missed_setup(db1, "cand-rep-001", policy.policy_hash())
    res2 = load_missed_setup(db2, "cand-rep-001", policy.policy_hash())

    assert res1 is not None and res2 is not None
    assert res1.status == res2.status == MissedSetupStatus.TP_HIT
    assert res1.hypothetical_entry == res2.hypothetical_entry
    assert res1.hypothetical_exit == res2.hypothetical_exit
    assert res1.realized_r == res2.realized_r
    assert res1.pnl_net == res2.pnl_net


def test_quote_gap_overlaps_waiting_entry_but_not_future_setup(tmp_path):
    db = tmp_path / "journal.db"
    initialize(db)
    tracker = MissedSetupTracker(db)
    tracker.register_missed_candidate(_make_candidate("overlap", now=NOW), "OBSERVE_MODE")
    end = NOW + timedelta(minutes=2)
    tracker.register_missed_candidate(_make_candidate("future", now=end), "OBSERVE_MODE")
    changed = tracker.on_gap("XAUUSDm", start_time_utc=NOW, end_time_utc=end)
    assert [setup.candidate_id for setup in changed] == ["overlap"]
    setup = changed[0]
    assert setup.status is MissedSetupStatus.AMBIGUOUS
    assert setup.hypothetical_entry is None and setup.hypothetical_exit is None
    assert setup.realized_r is None and setup.pnl_net is None
