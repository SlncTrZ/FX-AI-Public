"""Tests for version-neutral strategy contracts (Protocol V3)."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import pytest

from forex_ai.strategy.contracts import (
    Candle,
    TimeframeSnapshot,
    MarketSnapshot,
    StrategyVersion,
    StrategyConfig,
    Invalidation,
    DecisionEvidence,
    StrategyResult,
    build_candidate,
    fingerprint,
)

UTC = timezone.utc




def test_candle_immutability_and_validation():
    now = datetime(2026, 11, 14, 10, 0, tzinfo=UTC)
    c = Candle(now, open=2650.0, high=2655.0, low=2648.0, close=2652.0, volume=100.0)
    assert c.open == 2650.0
    with pytest.raises(AttributeError):
        c.open = 2660.0  # type: ignore

    # Naive timezone rejected
    with pytest.raises(ValueError, match="timezone-aware"):
        Candle(datetime(2026, 11, 14, 10, 0), open=2650, high=2655, low=2648, close=2652)

    # Invalid OHLC rejected
    with pytest.raises(ValueError, match="invalid OHLC"):
        Candle(now, open=2650, high=2640, low=2648, close=2652)


def test_timeframe_snapshot_and_has_bars():
    t0 = datetime(2026, 11, 14, 9, 0, tzinfo=UTC)
    t1 = t0 + timedelta(minutes=15)
    t2 = t1 + timedelta(minutes=15)
    c1 = Candle(t0, open=100, high=105, low=99, close=102, volume=10)
    c2 = Candle(t1, open=102, high=108, low=101, close=107, volume=15)
    tf_m15 = TimeframeSnapshot.from_sequence("M15", [c1, c2])

    snap = MarketSnapshot(
        symbol="XAUUSD",
        captured_at_utc=t2,
        market_time_msc=int(t2.timestamp() * 1000),
        bid=107.0,
        ask=107.2,
        timeframes={"M15": tf_m15},
    )

    assert snap.has_bars("M15", min_count=2) is True
    assert snap.has_bars("M15", min_count=3) is False
    assert snap.has_bars("H1", min_count=1) is False
    assert len(snap.fingerprint) == 64
    assert len(snap.decision_fingerprint) == 64


def test_strategy_result_constructors():
    # 1. No setup constructor
    res_reject = StrategyResult.no_setup("DATA_INSUFFICIENT", {"bars_found": 5})
    assert res_reject.candidate is None
    assert res_reject.no_setup_reason_codes == ("DATA_INSUFFICIENT",)
    assert res_reject.evidence.reason_codes == ("DATA_INSUFFICIENT",)
    assert res_reject.evidence.values["bars_found"] == 5

    # 2. From candidate constructor
    now = datetime(2026, 11, 14, 12, 0, tzinfo=UTC)
    c1 = Candle(now - timedelta(minutes=15), open=2650, high=2655, low=2649, close=2652, volume=50)
    tf = TimeframeSnapshot.from_sequence("M15", [c1])
    snap = MarketSnapshot(
        symbol="XAUUSD",
        captured_at_utc=now,
        market_time_msc=int(now.timestamp() * 1000),
        bid=2652.0,
        ask=2652.3,
        timeframes={"M15": tf},
    )
    cfg = StrategyConfig(
        version=StrategyVersion("supertrend_stochastic", "2.0.0"),
        parameters={"decision_timeframe": "M15"},
        instance_id="gold_m15_01",
    )
    evidence = DecisionEvidence(("TREND_UP", "OVERSOLD_CROSS"), {"stoch_k": 15.0})
    cand = build_candidate(
        snapshot=snap,
        config=cfg,
        side="BUY",
        entry=2652.3,
        stop_loss=2645.0,
        take_profit=2665.0,
        generated_at_utc=now,
        expires_at_utc=now + timedelta(hours=1),
        evidence=evidence,
        decision_timeframe="M15",
    )

    res_cand = StrategyResult.from_candidate(cand, evidence)
    assert res_cand.candidate is not None
    assert res_cand.candidate.candidate_id == cand.candidate_id
    assert res_cand.candidate.side == "BUY"
    assert res_cand.candidate.instance_id == "gold_m15_01"
    assert res_cand.no_setup_reason_codes == ()

    # 3. Candidate with proposed volume & money management contract
    cand_mm = build_candidate(
        snapshot=snap,
        config=cfg,
        side="BUY",
        entry=2652.3,
        stop_loss=2645.0,
        take_profit=2665.0,
        generated_at_utc=now,
        expires_at_utc=now + timedelta(hours=1),
        evidence=evidence,
        decision_timeframe="M15",
        proposed_volume=0.05,
        sizing_mode="fixed_lot",
        proposed_risk_pct=1.5,
        money_management_fingerprint="mm-fingerprint-123",
    )
    assert cand_mm.proposed_volume == 0.05
    assert cand_mm.sizing_mode == "fixed_lot"
    assert cand_mm.proposed_risk_pct == 1.5
    assert cand_mm.money_management_fingerprint == "mm-fingerprint-123"


def test_fingerprint_deterministic_roundtrip():
    now = datetime(2026, 11, 14, 12, 0, tzinfo=UTC)
    d1 = {"b": 2, "a": 1, "t": now}
    d2 = {"a": 1, "b": 2, "t": now}
    assert fingerprint(d1) == fingerprint(d2)
