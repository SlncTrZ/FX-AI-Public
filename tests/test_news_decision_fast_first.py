"""News-path fast-first decision provider with D3 fallback.
Wing: macro | Topic: news_decision_provider | Updated: 2026-11-27 10:05
"""
from __future__ import annotations

import json

import httpx

from forex_ai.advisory.decision_provider import UniversalDecisionProvider
from forex_ai.advisory.registry import DEFAULT_PROVIDER_REGISTRY

QUESTIONS = {
    "xau_relevance": {"type": "score", "instructions": "relevance", "criteria": ["none", "indirect", "direct"]},
    "xau_bias": {"type": "choice", "instructions": "bias", "criteria": {"BUY": "up", "SELL": "down", "NONE": "flat"}},
}
ANSWERS = {
    "answers": {
        "xau_relevance": {"type": "score", "score": 1.8, "confidence": 0.9,
                          "probabilities": {"0": 0.0, "1": 0.2, "2": 0.8}},
        "xau_bias": {"type": "choice", "choice": "BUY", "confidence": 0.9,
                     "probabilities": {"BUY": 0.9, "SELL": 0.05, "NONE": 0.05}},
    }
}


def test_systemone_protocol_is_registered():
    cap = DEFAULT_PROVIDER_REGISTRY.get("systemone_v1")
    assert cap.endpoint_path == "/v1/systemone"
    assert cap.requires_api_key is True
    assert cap.supports_calibrated_probabilities is False


def test_systemone_payload_matches_router_schema(monkeypatch):
    build, _ = DEFAULT_PROVIDER_REGISTRY.adapter_for("systemone_v1")
    payload = build("oc/jev-1.13-free", "state", {"q": {"type": "choice", "criteria": ["A", "B"]}})
    assert set(payload) == {"model", "state", "questions"}, "router rejects unknown fields"
    assert payload["model"] == "oc/jev-1.13-free"


def test_news_prefix_is_fast_first_with_base_as_fallback(monkeypatch):
    monkeypatch.setenv("DECISION_MODEL_URL", "https://d3.example")
    monkeypatch.setenv("DECISION_MODEL_NAME", "d3:4b")
    monkeypatch.setenv("DECISION_MODEL_KEY", "pk-d3")
    monkeypatch.setenv("NEWS_DECISION_MODEL_URL", "https://router.example/v1/systemone")
    monkeypatch.setenv("NEWS_DECISION_PROVIDER_TYPE", "systemone_v1")
    monkeypatch.setenv("NEWS_DECISION_MODEL_NAME", "oc/jev-1.13-free")
    monkeypatch.setenv("NEWS_DECISION_MODEL_KEY", "pk-news")
    monkeypatch.setenv("NEWS_DECISION_MODEL_TIMEOUT_SECONDS", "4")

    base = UniversalDecisionProvider.from_environment()
    news = UniversalDecisionProvider.from_environment(prefix="NEWS_", extra_fallbacks=(base,))

    assert (news.endpoint, news.protocol, news.model) == (
        "https://router.example/v1/systemone", "systemone_v1", "oc/jev-1.13-free")
    assert news.timeout_seconds == 4
    assert len(news.fallback_providers) == 1
    fallback = news.fallback_providers[0]
    assert (fallback.endpoint, fallback.protocol, fallback.model) == (
        "https://d3.example/api/v1/decisions", "decision_v1", "d3:4b")


def test_unprefixed_news_provider_deduplicates_identical_fallback(monkeypatch):
    monkeypatch.setenv("DECISION_MODEL_URL", "https://d3.example")
    monkeypatch.setenv("DECISION_MODEL_NAME", "d3:4b")
    monkeypatch.setenv("DECISION_MODEL_KEY", "pk-d3")
    monkeypatch.delenv("NEWS_DECISION_MODEL_URL", raising=False)
    monkeypatch.delenv("NEWS_DECISION_MODEL_NAME", raising=False)

    base = UniversalDecisionProvider.from_environment()
    news = UniversalDecisionProvider.from_environment(prefix="NEWS_", extra_fallbacks=(base,))
    assert news.endpoint == base.endpoint and news.model == base.model
    assert news.fallback_providers == ()


def _patched_client(monkeypatch, handler):
    real_client = httpx.Client

    def fake_client(**kwargs):
        return real_client(**kwargs, transport=httpx.MockTransport(handler))

    monkeypatch.setattr(httpx, "Client", fake_client)


def test_fast_primary_answers_without_touching_d3(monkeypatch):
    monkeypatch.setenv("DECISION_MODEL_URL", "https://d3.example")
    monkeypatch.setenv("DECISION_MODEL_NAME", "d3:4b")
    monkeypatch.setenv("DECISION_MODEL_KEY", "pk-d3")
    monkeypatch.setenv("NEWS_DECISION_MODEL_URL", "https://router.example/v1/systemone")
    monkeypatch.setenv("NEWS_DECISION_PROVIDER_TYPE", "systemone_v1")
    monkeypatch.setenv("NEWS_DECISION_MODEL_NAME", "oc/jev-1.13-free")
    monkeypatch.setenv("NEWS_DECISION_MODEL_KEY", "pk-news")
    monkeypatch.setenv("NEWS_DECISION_MODEL_TIMEOUT_SECONDS", "4")

    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.host)
        return httpx.Response(200, json=ANSWERS)

    _patched_client(monkeypatch, handler)
    base = UniversalDecisionProvider.from_environment()
    news = UniversalDecisionProvider.from_environment(prefix="NEWS_", extra_fallbacks=(base,))

    parsed = news.decide_questions(state=json.dumps({"text": "gold news"}), questions=QUESTIONS)
    assert calls == ["router.example"]
    assert parsed["answers"]["xau_bias"]["choice"] == "BUY"
    assert news.last_fallback_used is False
    assert news.last_used_fingerprint == news.fingerprint


def test_d3_is_used_only_when_fast_model_is_unavailable(monkeypatch):
    monkeypatch.setenv("DECISION_MODEL_URL", "https://d3.example")
    monkeypatch.setenv("DECISION_MODEL_NAME", "d3:4b")
    monkeypatch.setenv("DECISION_MODEL_KEY", "pk-d3")
    monkeypatch.setenv("NEWS_DECISION_MODEL_URL", "https://router.example/v1/systemone")
    monkeypatch.setenv("NEWS_DECISION_PROVIDER_TYPE", "systemone_v1")
    monkeypatch.setenv("NEWS_DECISION_MODEL_NAME", "oc/jev-1.13-free")
    monkeypatch.setenv("NEWS_DECISION_MODEL_KEY", "pk-news")
    monkeypatch.setenv("NEWS_DECISION_MODEL_TIMEOUT_SECONDS", "4")

    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.host)
        if request.url.host == "router.example":
            raise httpx.ReadTimeout("router timed out")
        return httpx.Response(200, json=ANSWERS)

    _patched_client(monkeypatch, handler)
    base = UniversalDecisionProvider.from_environment()
    news = UniversalDecisionProvider.from_environment(prefix="NEWS_", extra_fallbacks=(base,))

    parsed = news.decide_questions(state=json.dumps({"text": "gold news"}), questions=QUESTIONS)
    assert calls == ["router.example", "d3.example"]
    assert parsed["answers"]["xau_relevance"]["score"] == 1.8
    assert news.last_fallback_used is True
    assert news.last_fallback_reason == "D3_PROVIDER_TIMEOUT"
    assert news.last_used_fingerprint == base.fingerprint


def test_macro_bias_requires_provider_evidence_on_primary_and_fallback(monkeypatch):
    from forex_ai.macro.pass1 import evaluate_news

    for prefix, host in (("NEWS_", "fast.example"), ("", "backup.example")):
        monkeypatch.setenv(prefix + "DECISION_MODEL_URL", f"https://{host}/v1/systemone")
        monkeypatch.setenv(prefix + "DECISION_PROVIDER_TYPE", "systemone_v1")
        monkeypatch.setenv(prefix + "DECISION_MODEL_NAME", host)
        monkeypatch.setenv(prefix + "DECISION_MODEL_KEY", "fixture")
    base = UniversalDecisionProvider.from_environment()
    news = UniversalDecisionProvider.from_environment(prefix="NEWS_", extra_fallbacks=(base,))

    def handler(request):
        if fallback and request.url.host == "fast.example":
            return httpx.Response(503)
        return httpx.Response(200, json={"answers": {
            "xau_relevance": ANSWERS["answers"]["xau_relevance"],
            "xau_bias": {"type": "choice", "choice": "BUY", **evidence},
        }})

    _patched_client(monkeypatch, handler)
    for fallback in (False, True):
        for evidence, expected in (({}, False), ({"confidence": True}, False), ({"confidence": .9}, True)):
            result = evaluate_news(news, "Gold news", "fixture")
            assert result["status"] == "REVIEWED"
            assert result["fallback_used"] is fallback
            assert result["pass1"]["xau"]["passed"] is expected
