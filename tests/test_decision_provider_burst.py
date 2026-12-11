"""Burst shedding and extended timeout for the decision provider.
Wing: macro | Topic: decision_provider_burst | Updated: 2026-11-27 11:40
"""
from __future__ import annotations

import pytest

from forex_ai.advisory.decision_provider import (
    BURST_SHED_REASON,
    GateUnavailable,
    UniversalDecisionProvider,
)

QUESTIONS = {"q": {"type": "choice", "criteria": {"A": "a", "B": "b"}}}
ANSWER = {"answers": {"q": {"type": "choice", "choice": "A", "confidence": 0.9,
                            "probabilities": {"A": 0.9, "B": 0.1}}}}


def _provider(**kwargs) -> UniversalDecisionProvider:
    return UniversalDecisionProvider(
        endpoint="https://primary.example",
        model="d3:2b-128k",
        api_key="k",
        timeout_seconds=45,
        **kwargs,
    )


def test_extended_timeout_is_accepted_and_oversize_rejected():
    provider = _provider()
    assert provider.timeout_seconds == 45
    with pytest.raises(GateUnavailable) as exc:
        UniversalDecisionProvider(
            endpoint="https://primary.example", model="d3:2b-128k",
            api_key="k", timeout_seconds=61,
        )
    assert str(exc.value) == "D3_INVALID_TIMEOUT"


def test_second_fallback_slot_is_ordered_after_first(monkeypatch):
    base = dict(
        DECISION_MODEL_URL="https://d3.example",
        DECISION_MODEL_NAME="d3:2b-128k",
        DECISION_MODEL_KEY="pk-d3",
        DECISION_FALLBACK_MODEL_URL="https://router.example/v1/systemone",
        DECISION_FALLBACK_PROVIDER_TYPE="systemone_v1",
        DECISION_FALLBACK_MODEL_NAME="oc/jev-1.13-free",
        DECISION_FALLBACK_MODEL_KEY="pk-router",
        DECISION_FALLBACK_TIMEOUT_SECONDS="8",
        DECISION_FALLBACK2_MODEL_URL="http://192.168.1.152:11435/v1/systemone",
        DECISION_FALLBACK2_PROVIDER_TYPE="systemone_v1",
        DECISION_FALLBACK2_MODEL_NAME="d1-omni-600M",
        DECISION_FALLBACK2_MODEL_KEY="pk-edge",
        DECISION_FALLBACK2_TIMEOUT_SECONDS="10",
    )
    for key, value in base.items():
        monkeypatch.setenv(key, value)
    provider = UniversalDecisionProvider.from_environment()
    assert [(fb.protocol, fb.model) for fb in provider.fallback_providers] == [
        ("systemone_v1", "oc/jev-1.13-free"),
        ("systemone_v1", "d1-omni-600M"),
    ]
    assert provider.fallback_providers[1].timeout_seconds == 10


def test_burst_sheds_to_fallback_without_waiting(monkeypatch):
    fallback = UniversalDecisionProvider(
        endpoint="https://router.example/v1/systemone",
        model="oc/jev-1.13-free",
        api_key="k",
        protocol="systemone_v1",
        timeout_seconds=8,
    )
    primary = _provider(fallback_providers=(fallback,), max_concurrency=1,
                        total_timeout_budget_seconds=60)

    calls: list[str] = []

    def handler(request):
        calls.append(request.url.host)
        import httpx
        return httpx.Response(200, json=ANSWER)

    import httpx
    real_client = httpx.Client

    def fake_client(**kwargs):
        return real_client(**kwargs, transport=httpx.MockTransport(handler))

    monkeypatch.setattr(httpx, "Client", fake_client)

    # Saturate the primary guard as another in-flight heavy request would.
    assert primary._shed_guard.acquire(blocking=False) is True
    try:
        parsed = primary.decide_questions(state="x" * 100, questions=QUESTIONS)
    finally:
        primary._shed_guard.release()

    assert calls == ["router.example"], "saturated primary must not be called"
    assert parsed["answers"]["q"]["choice"] == "A"
    assert primary.last_fallback_used is True
    assert primary.last_fallback_reason == BURST_SHED_REASON
    assert primary.last_used_model == "oc/jev-1.13-free"


def test_guard_is_released_after_success(monkeypatch):
    import httpx
    real_client = httpx.Client

    def fake_client(**kwargs):
        return real_client(**kwargs, transport=httpx.MockTransport(
            lambda request: httpx.Response(200, json=ANSWER)))

    monkeypatch.setattr(httpx, "Client", fake_client)
    provider = _provider(max_concurrency=1)
    provider.decide_questions(state="x" * 50, questions=QUESTIONS)
    assert provider._shed_guard.acquire(blocking=False) is True
    provider._shed_guard.release()
