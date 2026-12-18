"""AI admission gate unit tests: regime, confluence and macro-bias vetoes."""
from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

from forex_ai.advisory.ai_gate import (
    AiGateDecision,
    evaluate_ai_admission_gate,
    load_fresh_macro_bias,
)
from forex_ai.advisory.confluence_scoring import ConfluenceDecision
from forex_ai.advisory.regime_router import RegimeDecision
from forex_ai.journal.db import initialize
from forex_ai.macro.two_pass import MacroFlowStore

NOW = datetime(2026, 12, 18, 8, 0, tzinfo=UTC)


def _regime(regime: str = "UPTREND", detailed: str | None = "UPTREND_EXPANSION") -> RegimeDecision:
    return RegimeDecision(
        symbol="XAUUSD",
        regime=regime,
        quant_regime=regime,
        model_regime=None,
        confidence=None,
        reason_code="REGIME_D3_UNAVAILABLE",
        closed_h1_utc=None,
        feature_fingerprint="f",
        model_fingerprint="m",
        latency_ms=0,
        detailed_regime=detailed,
    )


def _confluence(verdict: str, multiplier: str) -> ConfluenceDecision:
    return ConfluenceDecision(
        candidate_id="cand-1",
        strategy_id="strat-1",
        symbol="XAUUSD",
        regime="UPTREND",
        score=100,
        alignment_points=30,
        value_points=25,
        momentum_points=25,
        trigger_points=20,
        risk_multiplier=multiplier,
        verdict=verdict,
        reason_code=f"TEST_{verdict}",
        model_fingerprint="m",
        input_fingerprint="i",
        latency_ms=0,
    )


def test_regime_veto_blocks_candidate():
    decision = evaluate_ai_admission_gate(
        strategy_id="strat-1",
        side="SELL",
        symbol="XAUUSD",
        regime=_regime("UPTREND"),
        confluence=None,
    )
    assert not decision.allowed
    assert decision.risk_multiplier == Decimal(1)
    assert "REGIME_DIRECTION_VETO" in decision.reason_codes


def test_confluence_veto_and_reduce():
    veto = evaluate_ai_admission_gate(
        strategy_id="strat-1",
        side="BUY",
        symbol="XAUUSD",
        regime=_regime("UPTREND"),
        confluence=_confluence("VETO", "0.5"),
    )
    assert not veto.allowed
    assert "AI_GATE_CONFLUENCE_VETO" in veto.reason_codes

    reduce = evaluate_ai_admission_gate(
        strategy_id="strat-1",
        side="BUY",
        symbol="XAUUSD",
        regime=_regime("UPTREND"),
        confluence=_confluence("REDUCE", "0.5"),
    )
    assert reduce.allowed
    assert reduce.risk_multiplier == Decimal("0.5")
    assert reduce.reason_codes == ()


def test_macro_bias_veto_threshold_and_allow_below_threshold():
    veto = evaluate_ai_admission_gate(
        strategy_id="strat-1",
        side="SELL",
        symbol="XAUUSD",
        regime=_regime("DOWNTREND"),
        confluence=None,
        macro_bias_direction="BUY",
        macro_bias_confidence=0.75,
    )
    assert not veto.allowed
    assert "AI_GATE_MACRO_BIAS_VETO" in veto.reason_codes

    allow = evaluate_ai_admission_gate(
        strategy_id="strat-1",
        side="SELL",
        symbol="XAUUSD",
        regime=_regime("DOWNTREND"),
        confluence=None,
        macro_bias_direction="BUY",
        macro_bias_confidence=0.74,
    )
    assert allow.allowed
    assert allow.reason_codes == ()


def test_ai_gate_clean_allow():
    decision = evaluate_ai_admission_gate(
        strategy_id="strat-1",
        side="BUY",
        symbol="XAUUSD",
        regime=_regime("UPTREND"),
        confluence=_confluence("FULL", "1"),
        evidence_codes=("SETUP_CONFIRMED",),
    )
    assert decision == AiGateDecision(
        allowed=True,
        risk_multiplier=Decimal(1),
        reason_codes=(),
    )


def test_load_fresh_macro_bias_returns_fresh_record_only(tmp_path: Path):
    db = tmp_path / "macro.db"
    initialize(db)
    MacroFlowStore(db).record_pass1_asset(
        news_id="n-fresh",
        asset="XAUUSD",
        published_at_utc=NOW - timedelta(minutes=10),
        ingested_at_utc=NOW - timedelta(minutes=9),
        headline="Fresh macro event",
        source_title="TEST",
        direction="BUY",
        impact_score=0.9,
        direction_confidence=0.95,
        status="APPROVED",
        passed=True,
        reason="PASS1_APPROVED",
        model_fingerprint="test",
        latency_ms=0,
    )
    direction, confidence = load_fresh_macro_bias(db, "XAUUSD", NOW, max_age_minutes=30)
    assert direction == "BUY"
    assert confidence == 0.95

    stale_direction, stale_confidence = load_fresh_macro_bias(
        db, "XAUUSD", NOW + timedelta(minutes=31), max_age_minutes=30
    )
    assert (stale_direction, stale_confidence) == (None, None)

    missing_direction, missing_confidence = load_fresh_macro_bias(
        tmp_path / "missing-dir" / "none.db", "XAUUSD", NOW
    )
    assert (missing_direction, missing_confidence) == (None, None)
