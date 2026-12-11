"""COST-01: bounded advisory prompt/input/output and idempotent D3 enqueue."""
from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from forex_ai.advisory.decision_provider import UniversalDecisionProvider
from forex_ai.advisory.d3_history import (
    D3_MAX_CASES_PER_SIDE,
    D3_MAX_FEATURE_CHARS,
    D3_MAX_FEATURES_PER_CASE,
    D3EvaluationQueue,
    HistoricalCase,
    bounded_history_cases,
)
from forex_ai.advisory.registry import (
    MAX_ADVISORY_OUTPUT_TOKENS,
    _build_ollama_chat_request,
    _build_openai_chat_request,
)
from forex_ai.journal.db import initialize, session
from forex_ai.journal.integration_repository import persist_candidate
from forex_ai.strategy.contracts import CandidateEnvelope

NOW = datetime(2026, 11, 26, 12, tzinfo=UTC)


def _case(index: int, *, features: dict | None = None) -> HistoricalCase:
    return HistoricalCase(
        candidate_id=f"case-{index}", symbol="XAUUSD", strategy_id="s" * 40,
        side="BUY", decision_time_utc=NOW - timedelta(hours=2),
        outcome_known_at_utc=NOW - timedelta(hours=1), origin="MISSED_SIMULATED",
        realized_r=1.0, pnl_net=1.0, exit_reason="TP",
        features=features if features is not None else {},
    )


def _candidate(candidate_id: str = "cand-1") -> CandidateEnvelope:
    return CandidateEnvelope(
        candidate_id, "corr", "xauusd_m15_supertrend_volume", "2.0.0", "XAUUSD", "BUY",
        2000.0, 1999.0, 2001.0, NOW, int(NOW.timestamp() * 1000), NOW + timedelta(minutes=5),
        "e" * 64, "m" * 64,
    )


def test_history_projection_is_balanced_and_bounded():
    winners = [_case(i, features={f"k{j}": "x" * 400 for j in range(20)}) for i in range(10)]
    losers = [_case(100 + i) for i in range(10)]

    cases, truncated = bounded_history_cases(winners, losers)

    assert truncated is True
    assert len(cases) == D3_MAX_CASES_PER_SIDE * 2
    for record in cases:
        assert len(record["features"]) <= D3_MAX_FEATURES_PER_CASE
        assert all(len(value) <= D3_MAX_FEATURE_CHARS
                   for value in record["features"].values() if isinstance(value, str))
        assert len(record["strategy_id"]) <= 120


def test_request_builders_cap_output_tokens():
    openai = _build_openai_chat_request("m", "state", {"q": {"type": "choice"}})
    ollama = _build_ollama_chat_request("m", "state", {"q": {"type": "choice"}})
    assert openai["max_tokens"] == MAX_ADVISORY_OUTPUT_TOKENS
    assert ollama["options"]["num_predict"] == MAX_ADVISORY_OUTPUT_TOKENS
    assert openai["temperature"] == ollama["options"]["temperature"] == 0


def test_oversized_state_is_refused_before_transport():
    provider = UniversalDecisionProvider(
        endpoint="http://127.0.0.1:9", model="m", protocol="openai_chat", api_key="k",
    )
    with pytest.raises(Exception, match="D3_INPUT_TOO_LARGE"):
        provider.decide_questions(state="x" * 16001, questions={})


def test_enqueue_is_idempotent_within_window(tmp_path):
    db = tmp_path / "d3.db"
    initialize(db)
    persist_candidate(db, _candidate())
    queue = D3EvaluationQueue(db, model_id="m")
    first = queue.enqueue(_candidate(), evaluation_window="W1", policy_hash="p", now_utc=NOW)
    second = queue.enqueue(_candidate(), evaluation_window="W1", policy_hash="p", now_utc=NOW)
    assert first == second
    with session(db) as con:
        rows = con.execute("SELECT COUNT(*) FROM d3_requests_queue_v1").fetchone()[0]
    assert rows == 1
    other_window = queue.enqueue(_candidate(), evaluation_window="W2", policy_hash="p", now_utc=NOW)
    assert other_window != first
