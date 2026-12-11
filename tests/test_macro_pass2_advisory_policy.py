"""Macro Pass2 verdict never overrides run mode, deterministic gate or broker risk.

Uses disposable SQLite and fixture strategies. No MT5, HTTP or live orders.
"""
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest

import forex_ai.integration.engine as engine
import forex_ai.macro.two_pass as macro
from forex_ai.journal.db import initialize, session
from forex_ai.risk.broker_engine import RiskContext
from forex_ai.strategy.config import RunMode
from forex_ai.strategy.contracts import Candle, MarketSnapshot, TimeframeSnapshot
from tests.test_integration_phase import (
    NOW,
    _account,
    _calc_margin,
    _calc_profit,
    _contract,
    _fixture_strategy,
    _profile,
    _safety,
    _tick,
)


@pytest.mark.parametrize("verdict", [
    {"passed": False, "status": "REVIEWED", "reason": "PASS2_CONFIDENCE_LOW",
     "verdict": "SUITABLE", "confidence": 0.02},
    {"passed": False, "status": "D3_UNAVAILABLE", "reason": "D3_UNAVAILABLE",
     "verdict": "UNAVAILABLE", "confidence": None},
])
@pytest.mark.parametrize("case", ["trade", "observe", "deterministic_block", "risk_block"])
def test_model_verdict_is_advisory_but_hard_safety_remains(tmp_path, monkeypatch, verdict, case):
    from tests.execution_fixture import certified_test_config
    db = tmp_path / "macro_policy.db"
    initialize(db)
    cfg = certified_test_config(
        db, sid="fixture", version="1", symbol="EURUSD", decision_timeframe="M5",
        parameters={"sizing_mode": "risk_budget", "proposed_risk_pct": "1", "decision_timeframe": "M5"},
        now=NOW,
    )
    published = NOW - timedelta(minutes=119)

    def fresh_macro_fixture(snapshot, config, at):
        result = _fixture_strategy(snapshot, config, at)
        assert result.candidate is not None
        return replace(result, candidate=replace(result.candidate, expires_at_utc=at + timedelta(hours=2)),
                       evidence=replace(result.evidence, values={**result.evidence.values,
                                                                 "published_at_utc": published.isoformat()}))

    binding = engine.StrategyBinding(
        fresh_macro_fixture, cfg,
        run_mode=RunMode.OBSERVE if case == "observe" else RunMode.TRADE,
    )
    profile = _profile()
    if case == "risk_block":
        profile = profile.model_copy(update={"kill_switch": True})
    orch = engine.DecisionOrchestrator(
        db_path=db, risk_profile=profile, strategies=(binding,),
    )
    monkeypatch.setattr(engine, "package_declares",
                        lambda cfg, field: field == "pass2_min_confidence")
    observed = []
    def fake_pass2(**kwargs):
        observed.append(kwargs)
        return dict(verdict)
    # The scanner must never enter the synchronous Macro D3 evaluator.
    monkeypatch.setattr(macro, "evaluate_macro_pass2_suitability",
                        lambda **kwargs: pytest.fail("D3_INFERENCE_CALLED_IN_SCANNER"))
    m5 = TimeframeSnapshot("M5", (Candle(NOW - timedelta(minutes=5), 1.099, 1.101, 1.098, 1.1, 100),))
    market = MarketSnapshot(
        symbol="EURUSD", captured_at_utc=NOW,
        market_time_msc=int(NOW.timestamp()*1000),
        bid=1.0999, ask=1.1, timeframes={"M5": m5},
    )
    result = orch.scan(
        market, account=_account(), contract=_contract(),
        tick=_tick(), safety=_safety(),
        risk_context=RiskContext(daily_reference_equity=Decimal("10000"),
                                 weekly_reference_equity=Decimal("10000")),
        calc_profit=_calc_profit, calc_margin=_calc_margin, now_utc=NOW,
        deterministic_gate_ok=case != "deterministic_block",
        deterministic_gate_reason="WEEKEND_ENTRY_CUTOFF",
    )
    assert observed == []  # The background worker alone owns Pass2 inference.
    assert len(result) == 1
    item = result[0]
    assert item.strategy_result.candidate is not None
    assert item.strategy_result.candidate.expires_at_utc == NOW + timedelta(minutes=1)
    if case == "trade":
        assert item.risk_result is not None and item.risk_result.approved
        assert item.executable
        assert "PASS2_CONFIDENCE_LOW" not in item.blocked_reasons
        with session(db) as con:
            admission = con.execute(
                "SELECT admissible,reason FROM admissibility_decisions_v1"
            ).fetchone()
        assert admission["admissible"] == 1
    elif case == "observe":
        assert not item.executable and item.risk_result is None
        assert "NOT_EXECUTED_RUN_MODE" in item.blocked_reasons
    elif case == "deterministic_block":
        assert not item.executable and item.risk_result is None
        assert "WEEKEND_ENTRY_CUTOFF" in item.blocked_reasons
    else:
        assert not item.executable
        assert item.risk_result is not None and not item.risk_result.approved
        assert "KILL_SWITCH_ACTIVE" in item.risk_result.reason_codes


def test_macro_pass2_advisory_audit_preserves_raw_verdict_and_authority(tmp_path):
    db = tmp_path / "macro_audit.db"
    initialize(db)
    store = macro.MacroFlowStore(db)
    at = datetime(2026, 11, 11, 10, 0, tzinfo=timezone.utc)
    flow = store.record_pass1_asset(
        news_id="test-policy-news", asset="XAUUSD",
        published_at_utc=at, ingested_at_utc=at,
        headline="Synthetic test headline", source_title="fixture",
        direction="BUY", impact_score=.9, direction_confidence=.9,
        status="REVIEWED", passed=True, reason="PASS1_APPROVED",
        model_fingerprint="fixture", latency_ms=0,
    )
    store.record_candidate_prepared(
        macro_flow_id=flow, candidate_id="test-candidate", candles_sha256="b"*64,
        snapshot_fingerprint="c"*64, proposed_order={"side": "BUY"},
        as_of_utc=at,
    )
    store.record_pass2_decision(
        macro_flow_id=flow, candidate_id="test-candidate",
        candles_sha256="b"*64, snapshot_fingerprint="c"*64,
        verdict="SUITABLE", confidence=.02, status="REVIEWED",
        passed=False, reason="PASS2_CONFIDENCE_LOW",
        model_fingerprint="fixture", payload_hash="d"*24,
        latency_ms=15, now_utc=at, min_confidence=.5,
        advisory_only=True,
    )
    with session(db) as con:
        raw = con.execute(
            "SELECT payload_json FROM audit_events WHERE event_type='MACRO_PASS2_DECISION'"
        ).fetchone()[0]
        stage = con.execute(
            "SELECT stage,pass2_passed,pass2_reason FROM macro_flows_v2"
        ).fetchone()
    import json
    published = json.loads(raw)
    assert published["authority"] == "ADVISORY_ONLY"
    assert published["execution_effect"] is False
    assert published["passed"] is False
    assert published["reason"] == "PASS2_CONFIDENCE_LOW"
    assert stage["stage"] == "CANDIDATE_PREPARED"  # Async review never rewrites the trade lifecycle.
    assert stage["pass2_passed"] == 0
    from forex_ai.dashboard.execution_workflow import _read_macro_flows_by_candidate
    with session(db) as con:
        projections = _read_macro_flows_by_candidate(con, ["test-candidate"], "fixture-cohort")
    p2 = projections["test-candidate"]["pass2"]
    assert p2["authority"] == "ADVISORY_ONLY"
    assert p2["execution_effect"] is False
    assert p2["passed"] is False
