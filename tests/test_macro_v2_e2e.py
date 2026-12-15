"""End-to-end Macro Fundamental V2 tests covering M-01..M-20."""
from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path

from types import SimpleNamespace
from typing import Any

import pytest

from forex_ai.advisory.decision_provider import GateUnavailable
from forex_ai.dashboard import market_projection, server
from forex_ai.dashboard.execution_workflow import _read_execution_workflow
from forex_ai.journal.db import initialize, log_audit_event, session
from forex_ai.macro.two_pass import (
    EVENT_MACRO_FLOW_STAGE_CHANGED,
    EVENT_MACRO_PASS1_APPROVED,
    MacroFlowStore,
    compute_news_id,
    evaluate_macro_pass2_suitability,
    evaluate_pass1_gate,
    evaluate_pass2_gate,
    make_macro_flow_id,
    make_meteor_id,
)
from forex_ai.strategy.contracts import (
    Candle,
    MarketSnapshot,
    StrategyConfig,
    StrategyVersion,
    TimeframeSnapshot,
)
from tests.package_fixture import load_strategy

macro_fundamental_event_v1 = load_strategy("deploy/strategies/XAUUSD/M5_Macro_Fundamental_Event")

UTC = timezone.utc


class _StubProvider:
    def __init__(self, response: dict | Exception):
        self._response = response
        self.calls: list[dict] = []
        self.fingerprint = "stub-d3-v2"

    def decide_questions(self, *, state: str, questions: dict) -> dict:
        self.calls.append({"state": state, "questions": questions})
        if isinstance(self._response, Exception):
            raise self._response
        return self._response


def _closed_m5_bars(n: int = 20, end_time: datetime | None = None, base: float = 2700.0) -> list[Candle]:
    t_end = end_time or datetime(2026, 11, 11, 10, 0, tzinfo=UTC)
    bars: list[Candle] = []
    for i in range(n):
        t = t_end - timedelta(minutes=5 * (n - i))
        op = base + (0.2 * i)
        cl = op - 0.8 if i == n - 1 else op + 0.4
        bars.append(
            Candle(
                time_utc=t,
                open=op,
                high=max(op, cl) + 1.5,
                low=min(op, cl) - 1.5,
                close=cl,
                volume=120.0,
            )
        )
    return bars


def _insert_candidate_and_shadow(
    db_path: Path,
    *,
    candidate_id: str,
    symbol: str,
    side: str,
    cohort: str,
    ts_utc: datetime,
    with_intent: bool = True,
    with_send: bool = False,
    with_fill: bool = False,
) -> None:
    payload = {
        "reference_entry": 2700.0,
        "stop_loss": 2694.0 if side == "BUY" else 2706.0,
        "take_profit": 2712.0 if side == "BUY" else 2688.0,
    }
    with session(db_path) as con:
        con.execute(
            "INSERT INTO candidate_decisions VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                candidate_id,
                f"corr-{candidate_id}",
                "macro_fundamental_event_v1",
                "2.0.0",
                "cfg-v2",
                symbol,
                side,
                ts_utc.isoformat(),
                (ts_utc + timedelta(minutes=15)).isoformat(),
                "ev-hash",
                "snap-hash",
                json.dumps(payload),
            ),
        )
        con.execute(
            """INSERT INTO missed_setups_v1(
                candidate_id, simulation_policy_hash, strategy_id, symbol, side,
                status, reason, reference_entry, stop_loss, take_profit,
                generated_at_utc, expires_at_utc, cost_assumptions_json, payload_json
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                candidate_id,
                "policy-v2",
                "macro_fundamental_event_v1",
                symbol,
                side,
                "WAITING_ENTRY",
                "shadow",
                2700.0,
                payload["stop_loss"],
                payload["take_profit"],
                ts_utc.isoformat(),
                (ts_utc + timedelta(minutes=15)).isoformat(),
                "{}",
                json.dumps({"account_identity_fingerprint": cohort}),
            ),
        )
        if with_intent:
            intent_id = f"int-{candidate_id}"
            state = "FILLED" if with_fill else ("SEND_STARTED" if with_send else "CREATED")
            con.execute(
                "INSERT INTO order_intents_v1 VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    intent_id,
                    candidate_id,
                    f"idem-{candidate_id}",
                    symbol,
                    side,
                    0.01,
                    payload["reference_entry"],
                    payload["stop_loss"],
                    payload["take_profit"],
                    state,
                    ts_utc.isoformat(),
                    998877 if with_fill else None,
                    None,
                    0.01 if with_fill else 0.0,
                    None,
                    ts_utc.isoformat(),
                ),
            )
            if with_send:
                con.execute(
                    """INSERT INTO execution_broker_events_v1(
                        intent_id, timestamp_utc, phase, request_sha256, outcome_class, payload_json
                    ) VALUES (?,?,?,?,?,?)""",
                    (
                        intent_id,
                        ts_utc.isoformat(),
                        "SEND",
                        "req-hash",
                        "ACCEPTED",
                        json.dumps({"retcode": 10009}),
                    ),
                )


# M-01..M-05: Pass 1 strict gate & dedupe & NewsTerminal projection
def test_m01_pass1_strict_boundaries_and_invalid_inputs():
    assert evaluate_pass1_gate(direction="BUY", impact_score=0.60, direction_confidence=0.90) == (
        False,
        "PASS1_IMPACT_BELOW_THRESHOLD",
    )
    assert evaluate_pass1_gate(direction="SELL", impact_score=0.61, direction_confidence=0.70) == (
        False,
        "PASS1_DIRECTION_CONFIDENCE_LOW",
    )
    assert evaluate_pass1_gate(direction="NONE", impact_score=0.95, direction_confidence=0.95) == (
        False,
        "PASS1_NO_DIRECTION",
    )
    assert evaluate_pass1_gate(direction="BUY", impact_score=float("nan"), direction_confidence=0.8) == (
        False,
        "PASS1_INVALID_SCORE",
    )
    assert evaluate_pass1_gate(direction="BUY", impact_score=0.6001, direction_confidence=0.7001) == (
        True,
        "PASS1_APPROVED",
    )


def test_m02_news_dedupe_never_resets_ttl_and_single_meteor(tmp_path):
    db_path = tmp_path / "macro_v2.db"
    initialize(db_path)
    store = MacroFlowStore(db_path)
    pub = datetime(2026, 11, 11, 9, 0, tzinfo=UTC)
    ing = datetime(2026, 11, 11, 9, 1, tzinfo=UTC)
    nid = compute_news_id(text="Fed cuts 50bps unexpectedly", source_title="Slnc_finance", published_at_utc=pub)

    assert store.register_news_once(
        news_id=nid,
        content_hash="a" * 64,
        source_title="Slnc_finance",
        published_at_utc=pub,
        ingested_at_utc=ing,
    ) is True
    assert store.register_news_once(
        news_id=nid,
        content_hash="a" * 64,
        source_title="Slnc_finance",
        published_at_utc=pub,
        ingested_at_utc=ing + timedelta(minutes=30),
    ) is False

    flow_id = store.record_pass1_asset(
        news_id=nid,
        asset="XAUUSD",
        published_at_utc=pub,
        ingested_at_utc=ing,
        headline="Fed cuts 50bps unexpectedly",
        source_title="Slnc_finance",
        direction="BUY",
        impact_score=0.88,
        direction_confidence=0.86,
        status="REVIEWED",
        passed=True,
        reason="PASS1_APPROVED",
        model_fingerprint="d3-v2",
        latency_ms=120,
    )
    assert flow_id == make_macro_flow_id(nid, "XAUUSD")
    # Replaying pass1 keeps seq=1 without duplicating MACRO_PASS1_APPROVED
    store.record_pass1_asset(
        news_id=nid,
        asset="XAUUSD",
        published_at_utc=pub,
        ingested_at_utc=ing + timedelta(minutes=1),
        headline="Fed cuts 50bps unexpectedly",
        source_title="Slnc_finance",
        direction="SELL",
        impact_score=0.99,
        direction_confidence=0.99,
        status="REVIEWED",
        passed=True,
        reason="REPLAY",
        model_fingerprint="d3-v2",
        latency_ms=100,
    )

    research = market_projection.read_research_events(db_path)
    approved = [e for e in research["events"] if e.get("kind") == "news"]
    assert len(approved) == 1
    assert approved[0]["meteor_id"] == make_meteor_id(nid, "XAUUSD")
    assert approved[0]["side"] == "BUY"


def test_m03_news_terminal_projects_v2_pass1_and_rejects_v2_meteor_duplication(tmp_path, monkeypatch):
    db_path = tmp_path / "news_v2.db"
    initialize(db_path)
    now = datetime.now(UTC)
    nid = "news001"
    log_audit_event(
        db_path,
        event_type="NEWS_D3_RELEVANCE",
        source="telegram_news_daemon",
        symbol="MACRO",
        entity_id="fp1",
        payload={
            "policy_version": "news-relevance-v2",
            "news_id": nid,
            "fingerprint": "b" * 64,
            "model_fingerprint": "d3-v2",
            "status": "REVIEWED",
            "headline": "CPI drops sharply below forecast",
            "source": "Slnc_finance",
            "published_at": (now - timedelta(minutes=2)).isoformat(),
            "reviewed_at": now.isoformat(),
            "relevance": {"xau": 0.88, "btc": 0.45},
            "pass1": {
                "xau": {
                    "asset": "XAUUSD",
                    "direction": "BUY",
                    "impact_score": 0.88,
                    "direction_confidence": 0.84,
                    "passed": True,
                    "reason": "PASS1_APPROVED",
                },
                "btc": {
                    "asset": "BTCUSD",
                    "direction": "NONE",
                    "impact_score": 0.45,
                    "direction_confidence": 0.50,
                    "passed": False,
                    "reason": "PASS1_NO_DIRECTION",
                },
            },
            "latency_ms": 90,
            "diagnostic_only": True,
        },
    )
    monkeypatch.setattr(server, "load_runtime_config", lambda: SimpleNamespace(db_path=db_path))
    terminal = server.read_news_terminal()
    assert len(terminal["news"]) == 1
    item = terminal["news"][0]
    assert item["news_id"] == nid
    assert item["pass1"]["xau"]["passed"] is True
    assert item["pass1"]["xau"]["direction"] == "BUY"
    assert item["pass1"]["btc"]["passed"] is False
    # V2 NEWS_D3_RELEVANCE must NOT generate legacy duplicate meteor in research_events
    research = market_projection.read_research_events(db_path)
    assert [e for e in research["events"] if e.get("kind") == "news"] == []


# M-06..M-10: 20 closed M5 bars, unclosed bar filter, candles_sha256 binding
def test_m06_strategy_rejects_unclosed_bar_and_binds_20_closed_bars(tmp_path):
    db_path = tmp_path / "strat_v2.db"
    initialize(db_path)
    store = MacroFlowStore(db_path)
    now = datetime(2026, 11, 11, 10, 0, tzinfo=UTC)
    nid = "news-strat-1"
    store.record_pass1_asset(
        news_id=nid,
        asset="XAUUSD",
        published_at_utc=now - timedelta(minutes=10),
        ingested_at_utc=now - timedelta(minutes=9),
        headline="ECB emergency liquidity line",
        source_title="Slnc_finance",
        direction="BUY",
        impact_score=0.90,
        direction_confidence=0.86,
        status="REVIEWED",
        passed=True,
        reason="PASS1_APPROVED",
        model_fingerprint="d3-v2",
        latency_ms=110,
    )

    # 19 closed bars + 1 STILL-OPEN bar starting at 09:56 -> strictly < 20 closed bars
    closed_19 = _closed_m5_bars(19, end_time=now - timedelta(minutes=5))
    unclosed = Candle(
        time_utc=now - timedelta(minutes=3),
        open=2705.0,
        high=2707.0,
        low=2704.0,
        close=2706.0,
        volume=50.0,
    )
    snap_open = MarketSnapshot(
        symbol="XAUUSDm",
        captured_at_utc=now,
        market_time_msc=int(now.timestamp() * 1000),
        bid=2705.0,
        ask=2705.5,
        timeframes={"M5": TimeframeSnapshot("M5", tuple(closed_19 + [unclosed]), None)},
        spread_cost=0.5,
        context={"db_path": db_path},
    )
    cfg = StrategyConfig(StrategyVersion("xauusd_m5_macro_fundamental_event", "2.0.0"), {"closed_m5_bars": 20, "decision_timeframe": "M5"}, symbols=("XAUUSD",))
    r_bad = macro_fundamental_event_v1.evaluate(snap_open, cfg, now)
    assert r_bad.candidate is None
    assert "INVALID_MARKET_DATA" in r_bad.no_setup_reason_codes

    # Now supply 20 closed M5 bars (with bearish last closed bar!)
    closed_20 = _closed_m5_bars(20, end_time=now)
    snap_ok = MarketSnapshot(
        symbol="XAUUSDm",
        captured_at_utc=now,
        market_time_msc=int(now.timestamp() * 1000),
        bid=2705.0,
        ask=2705.5,
        timeframes={"M5": TimeframeSnapshot("M5", tuple(closed_20), None)},
        spread_cost=0.5,
        context={"db_path": db_path},
    )
    r_ok = macro_fundamental_event_v1.evaluate(snap_ok, cfg, now)
    assert r_ok.candidate is not None
    ev = r_ok.evidence.values
    assert ev["macro_flow_id"] == f"{nid}:XAUUSD"
    assert len(ev["closed_bars_20"]) == 20
    assert len(ev["candles_sha256"]) == 64


# M-11..M-15: Pass 2 suitability gate & fail-closed guarantees
def test_m11_pass2_suitability_gate_and_fail_closed(tmp_path):
    db_path = tmp_path / "pass2_v2.db"
    initialize(db_path)
    store = MacroFlowStore(db_path)
    now = datetime(2026, 11, 11, 10, 0, tzinfo=UTC)
    nid = "news-pass2-1"
    flow_id = store.record_pass1_asset(
        news_id=nid,
        asset="XAUUSD",
        published_at_utc=now - timedelta(minutes=8),
        ingested_at_utc=now - timedelta(minutes=7),
        headline="BOJ surprise intervention",
        source_title="Slnc_finance",
        direction="SELL",
        impact_score=0.91,
        direction_confidence=0.89,
        status="REVIEWED",
        passed=True,
        reason="PASS1_APPROVED",
        model_fingerprint="d3-v2",
        latency_ms=95,
    )
    closed_20 = _closed_m5_bars(20, end_time=now)
    snap = MarketSnapshot(
        symbol="XAUUSDm",
        captured_at_utc=now,
        market_time_msc=int(now.timestamp() * 1000),
        bid=2705.0,
        ask=2705.5,
        timeframes={"M5": TimeframeSnapshot("M5", tuple(closed_20), None)},
        spread_cost=0.5,
        context={"db_path": db_path},
    )
    cfg = StrategyConfig(StrategyVersion("xauusd_m5_macro_fundamental_event", "2.0.0"), {"closed_m5_bars": 20, "decision_timeframe": "M5"}, symbols=("XAUUSD",))
    res = macro_fundamental_event_v1.evaluate(snap, cfg, now)
    cand = res.candidate
    assert cand is not None
    ev: dict[str, Any] = dict(res.evidence.values)
    store.record_candidate_prepared(
        macro_flow_id=flow_id,
        candidate_id=cand.candidate_id,
        candles_sha256=ev["candles_sha256"],
        snapshot_fingerprint=ev["pass2_evidence_fingerprint"],
        proposed_order={"side": cand.side, "entry": cand.reference_entry, "sl": cand.stop_loss, "tp": cand.take_profit},
        as_of_utc=now,
    )

    p_bad_id: Any = _StubProvider({"meta": {"candidate_id": "wrong-id"}, "suitability": {"choice": "SUITABLE", "confidence": 0.99}})
    bad_id = evaluate_macro_pass2_suitability(
        db_path=db_path,
        candidate=cand,
        evidence_values=ev,
        provider=p_bad_id,
        now_utc=now,
        account_fingerprint="acct-1",
    )
    assert bad_id["passed"] is False and bad_id["reason"] == "PASS2_ID_MISMATCH"

    # M-13: Provider outage fails closed
    p_outage: Any = _StubProvider(GateUnavailable("timeout"))
    outage = evaluate_macro_pass2_suitability(
        db_path=db_path,
        candidate=cand,
        evidence_values=ev,
        provider=p_outage,
        now_utc=now,
        account_fingerprint="acct-1",
    )
    assert outage["passed"] is False and outage["status"] == "D3_UNAVAILABLE"

    # M-14: Pass 2 remains fail-closed below 0.50 (equality is accepted)
    p_low: Any = _StubProvider({"suitability": {"choice": "SUITABLE", "confidence": 0.49}})
    low_conf = evaluate_macro_pass2_suitability(
        db_path=db_path,
        candidate=cand,
        evidence_values=ev,
        provider=p_low,
        now_utc=now,
        account_fingerprint="acct-1",
    )
    assert low_conf["passed"] is False and low_conf["reason"] == "PASS2_CONFIDENCE_LOW"

    # M-15: Fresh candidate/snapshot with SUITABLE + >0.70 passes AND caches on identical snapshot+candles
    now2 = now + timedelta(minutes=5)
    closed_20_b = _closed_m5_bars(20, end_time=now2)
    snap2 = MarketSnapshot(
        symbol="XAUUSDm",
        captured_at_utc=now2,
        market_time_msc=int(now2.timestamp() * 1000),
        bid=2706.0,
        ask=2706.5,
        timeframes={"M5": TimeframeSnapshot("M5", tuple(closed_20_b), None)},
        spread_cost=0.5,
        context={"db_path": db_path},
    )
    res2 = macro_fundamental_event_v1.evaluate(snap2, cfg, now2)
    cand2 = res2.candidate
    assert cand2 is not None
    ev2: dict[str, Any] = dict(res2.evidence.values)
    stub_ok: Any = _StubProvider(
        {
            "meta": {
                "news_id": nid,
                "asset": "XAUUSD",
                "candidate_id": cand2.candidate_id,
                "snapshot_fingerprint": ev2["pass2_evidence_fingerprint"],
            },
            "suitability": {"choice": "SUITABLE", "confidence": 0.84},
        }
    )
    ok1 = evaluate_macro_pass2_suitability(
        db_path=db_path,
        candidate=cand2,
        evidence_values=ev2,
        provider=stub_ok,
        now_utc=now2,
        account_fingerprint="acct-1",
    )
    ok2 = evaluate_macro_pass2_suitability(
        db_path=db_path,
        candidate=cand2,
        evidence_values=ev2,
        provider=stub_ok,
        now_utc=now2,
        account_fingerprint="acct-1",
    )
    assert ok1["passed"] is True and ok1["confidence"] == 0.84
    assert ok2["passed"] is True and ok2.get("cached") is True
    assert len(stub_ok.calls) == 1
    assert evaluate_pass2_gate(verdict="NOT_SUITABLE", confidence=0.95) == (False, "PASS2_NOT_SUITABLE")
    assert evaluate_pass2_gate(verdict="SUITABLE", confidence=0.499999) == (False, "PASS2_CONFIDENCE_LOW")
    assert evaluate_pass2_gate(verdict="SUITABLE", confidence=0.50) == (True, "PASS2_APPROVED")
    assert evaluate_pass2_gate(verdict="SUITABLE", confidence=0.70) == (True, "PASS2_APPROVED")
    assert evaluate_pass2_gate(verdict="UNAVAILABLE", confidence=0.99) == (False, "D3_UNAVAILABLE")


# M-16..M-20: ExecutionWorkflow projection (SENT vs FILLED, macro_flow, cohort isolation)
def test_m16_execution_workflow_distinguishes_sent_vs_filled_and_projects_macro_flow(tmp_path):
    db_path = tmp_path / "wf_v2.db"
    initialize(db_path)
    store = MacroFlowStore(db_path)
    now = datetime.now(UTC) - timedelta(seconds=30)
    nid = "news-wf-1"
    cohort = "acct-macro-cohort"
    flow_id = store.record_pass1_asset(
        news_id=nid,
        asset="BTCUSD",
        published_at_utc=now - timedelta(minutes=5),
        ingested_at_utc=now - timedelta(minutes=4),
        headline="Spot BTC ETF record inflow",
        source_title="Slnc_finance",
        direction="BUY",
        impact_score=0.93,
        direction_confidence=0.90,
        status="REVIEWED",
        passed=True,
        reason="PASS1_APPROVED",
        model_fingerprint="d3-v2",
        latency_ms=100,
    )
    cid = "cand-macro-wf-1"
    store.record_candidate_prepared(
        macro_flow_id=flow_id,
        candidate_id=cid,
        candles_sha256="c" * 64,
        snapshot_fingerprint="snap-1",
        proposed_order={"side": "BUY", "entry": 89000.0, "sl": 88400.0, "tp": 90200.0},
        as_of_utc=now,
    )
    store.record_pass2_decision(
        macro_flow_id=flow_id,
        candidate_id=cid,
        candles_sha256="c" * 64,
        snapshot_fingerprint="snap-1",
        verdict="SUITABLE",
        confidence=0.81,
        status="REVIEWED",
        passed=True,
        reason="PASS2_APPROVED",
        model_fingerprint="d3-v2",
        payload_hash="p" * 24,
        latency_ms=140,
        now_utc=now,
        account_fingerprint=cohort,
        min_confidence=0.50,
    )
    store.update_stage(
        macro_flow_id=flow_id,
        stage="ORDER_SENT",
        reason="BROKER_SEND_OK",
        now_utc=now,
        account_fingerprint=cohort,
    )

    _insert_candidate_and_shadow(
        db_path,
        candidate_id=cid,
        symbol="BTCUSDm",
        side="BUY",
        cohort=cohort,
        ts_utc=now,
        with_intent=True,
        with_send=True,
        with_fill=False,
    )

    wf_sent = _read_execution_workflow(db_path, cohort=cohort, now=now + timedelta(seconds=5))
    assert wf_sent["send_observed"] is True
    assert wf_sent["broker_fill_confirmed"] is False
    assert wf_sent["macro_flow"]["macro_flow_id"] == flow_id
    assert wf_sent["macro_flow"]["pass1"]["direction"] == "BUY"
    assert wf_sent["macro_flow"]["pass2"]["confidence"] == 0.81
    assert wf_sent["macro_flow"]["pass2"]["threshold"] == 0.50
    assert wf_sent["macro_flow"]["pass2"]["threshold_basis"] == "DECISION_AUDIT"
    point = wf_sent["confidence_history"][-1]
    assert point["macro"] == wf_sent["macro_flow"]
    assert point["macro"]["stage"] == "ORDER_SENT"
    assert point["confidence"] is None and point["threshold"] is None
    assert point["decision"] == "UNKNOWN"
    assert point["assessment_status"] == "NOT_ASSESSED"

    with closing(sqlite3.connect(str(db_path))) as con:
        con.execute(
            "INSERT INTO audit_events(timestamp_utc,epoch_ms,event_type,source,entity_id,payload_json) VALUES(?,?,?,?,?,?)",
            (now.isoformat(), int(now.timestamp() * 1000), "CANDIDATE_ADVISORY_ASSESSMENT", "candidate_advisory", cid,
             json.dumps({"candidate_id": cid, "status": "COMPLETED", "confidence": 0.67,
                         "threshold": 0.80, "decision": "OPPOSE"})),
        )
        con.commit()
    reviewed = _read_execution_workflow(db_path, cohort=cohort, now=now + timedelta(seconds=5))
    assessed = reviewed["confidence_history"][-1]
    assert assessed["macro"]["pass2"] == point["macro"]["pass2"]
    assert assessed["confidence"] == 0.67 and assessed["threshold"] == 0.80
    assert assessed["decision"] == "OPPOSE"
    assert assessed["assessment_status"] == "COMPLETED"

    # Now mark broker fill confirmed
    with closing(sqlite3.connect(str(db_path))) as con:
        con.execute(
            "UPDATE order_intents_v1 SET state='FILLED', filled_volume=0.01, broker_position_ticket=777 WHERE candidate_id=?",
            (cid,),
        )
        con.commit()
    store.update_stage(
        macro_flow_id=flow_id,
        stage="BROKER_FILLED",
        reason="DEAL_FILLED",
        now_utc=now + timedelta(seconds=2),
        account_fingerprint=cohort,
    )

    wf_filled = _read_execution_workflow(db_path, cohort=cohort, now=now + timedelta(seconds=5))
    assert wf_filled["broker_fill_confirmed"] is True
    assert wf_filled["macro_flow"]["stage"] == "BROKER_FILLED"
    # Wrong cohort remains strictly isolated
    wf_other = _read_execution_workflow(db_path, cohort="other-account", now=now + timedelta(seconds=5))
    assert wf_other["candidate"] is None
    assert wf_other["macro_flow"] is None
