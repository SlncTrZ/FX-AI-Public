"""P4a & P4b Tests — Sanitization, Capability Registry, Advisory Authority, Cache Lineage,
CVD Continuity, Local-First Evidence v2, and Offline Telethon Compatibility.
Updated: 2026-11-10 14:35.
"""
from __future__ import annotations

import hashlib
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest

UTC = timezone.utc
NOW = datetime(2026, 11, 10, 10, 0, tzinfo=UTC)


# =========================================================================
# 1. P4a Sanitization (sanitization.py, context_builder, deepseek, deepseek_web)
# =========================================================================

def test_sanitization_strips_account_server_comment_and_secrets():
    from forex_ai.intelligence.sanitization import (
        sanitize_account,
        sanitize_context,
        sanitize_error_text,
        sanitize_positions,
    )

    raw = {
        "symbol": "XAUUSDm",
        "account": {
            "login": 12345678,
            "account_login": "12345678",
            "server": "Exness-Real12",
            "company": "Exness Ltd",
            "currency": "USD",
            "balance": 1000.0,
            "equity": 1015.0,
            "password": "my-secret-password",
            "token": "Bearer secret-tok-999",
        },
        "positions": [
            {
                "symbol": "XAUUSDm",
                "type": 0,
                "volume": 0.01,
                "price_open": 2700.0,
                "comment": "manual override secret note",
                "magic": 999,
            }
        ],
        "nested": {
            "api_key": "sk-live-secret-123456",
            "endpoint_url": "https://user:pass123@private-model.internal/v1/chat",
            "note": "Authorization: Bearer tok_abc_123 and https://example.com/public",
        },
    }
    clean = sanitize_context(raw)
    serialized = json.dumps(clean)

    # Original input is never mutated
    assert raw["account"]["login"] == 12345678
    assert raw["account"]["server"] == "Exness-Real12"

    # Sensitive keys and secret values stripped
    for forbidden in (
        "12345678",
        "Exness-Real12",
        "Exness Ltd",
        "my-secret-password",
        "secret-tok-999",
        "manual override secret note",
        "sk-live-secret-123456",
        "pass123",
        "tok_abc_123",
        '"login"',
        '"server"',
        '"comment"',
        '"api_key"',
        '"password"',
    ):
        assert forbidden not in serialized

    assert clean["symbol"] == "XAUUSDm"
    assert clean["account"]["currency"] == "USD"
    assert clean["account"]["balance"] == 1000.0
    assert "https://example.com/public" in clean["nested"]["note"]

    acc_clean = sanitize_account(raw["account"])
    assert set(acc_clean.keys()) <= {"currency", "balance", "equity", "profit", "margin", "margin_free", "margin_level", "leverage", "trade_allowed", "trade_expert"}
    assert "server" not in acc_clean and "login" not in acc_clean

    pos_clean = sanitize_positions(raw["positions"])
    assert len(pos_clean) == 1
    assert "comment" not in pos_clean[0] and "magic" not in pos_clean[0]

    err = sanitize_error_text("HTTP 401 Bearer secret-abc at https://u:pw@host.internal/api?k=1")
    assert "secret-abc" not in err and "pw" not in err and "u:" not in err


def test_context_builder_strips_server_comment_and_defaults_macro_unavailable(tmp_path):
    from forex_ai.config import RuntimeConfig
    from forex_ai.intelligence.context_builder import build_symbol_context
    from forex_ai.journal.db import initialize

    db = tmp_path / "ctx.db"
    initialize(db)
    cfg = RuntimeConfig(
        mode="OBSERVE",
        symbols=("XAUUSD",),
        db_path=db,
        log_dir=tmp_path / "logs",
        poll_seconds=60,
        mt5_host="127.0.0.1",
        mt5_port=18812,
        mt5_ui_host="127.0.0.1",
        mt5_ui_port=8080,
        mt5_engine="docker",
    )

    class FakeMT5:
        def account_info(self):
            return {
                "login": 88887777,
                "server": "Exness-MT5Real9",
                "company": "Exness",
                "currency": "USD",
                "balance": 500.0,
                "equity": 510.0,
                "profit": 10.0,
                "margin": 20.0,
                "margin_free": 490.0,
                "margin_level": 2550.0,
                "leverage": 500,
                "trade_allowed": True,
                "trade_expert": True,
                "password": "do-not-leak-password",
            }

        def symbols(self):
            return [{"name": "XAUUSDm", "currency_base": "XAU", "currency_profit": "USD", "currency_margin": "USD", "trade_contract_size": 100.0, "trade_mode": 4, "visible": True}]

        def positions(self):
            return [
                {
                    "symbol": "XAUUSDm",
                    "type": 0,
                    "volume": 0.01,
                    "price_open": 2700.0,
                    "sl": 2690.0,
                    "tp": 2720.0,
                    "price_current": 2705.0,
                    "swap": 0.0,
                    "profit": 5.0,
                    "comment": "secret-trader-comment",
                    "ticket": 777111,
                }
            ]

        def symbol_info(self, symbol):
            return {"digits": 2, "point": 0.01, "trade_contract_size": 100.0}

        def tick(self, symbol):
            return {"bid": 2705.0, "ask": 2705.3, "time": int(NOW.timestamp()), "time_msc": int(NOW.timestamp() * 1000)}

        def constants(self):
            return {"M5": 5, "M15": 15, "H1": 60, "H4": 240}

        def bars(self, symbol, tf, count):
            t0 = int(NOW.timestamp()) - 3600 * 30
            return [
                {"time": t0 + i * 300, "open": 2700.0 + i * 0.1, "high": 2702.0 + i * 0.1, "low": 2699.0 + i * 0.1, "close": 2701.0 + i * 0.1, "tick_volume": 100}
                for i in range(60)
            ]

    ctx = build_symbol_context(FakeMT5(), cfg, "XAUUSD")
    dumped = json.dumps(ctx, default=str)
    assert "88887777" not in dumped
    assert "Exness-MT5Real9" not in dumped
    assert "secret-trader-comment" not in dumped
    assert "do-not-leak-password" not in dumped
    assert "server" not in ctx["account"]
    assert all("comment" not in p for p in ctx["all_open_positions"])
    assert all("comment" not in p for p in ctx["positions_for_symbol"])
    assert ctx["macro_context_requirements"]["external_macro_news_available"] is False


def test_deepseek_reviewers_sanitize_prompt_and_tool_state(tmp_path, monkeypatch):
    from forex_ai.config import RuntimeConfig
    from forex_ai.intelligence.deepseek import DeepSeekError, DeepSeekReviewer
    from forex_ai.intelligence.deepseek_web import DeepSeekWebReviewer
    from forex_ai.journal.db import initialize

    db = tmp_path / "ds.db"
    initialize(db)
    cfg = RuntimeConfig(
        mode="OBSERVE",
        symbols=("XAUUSD",),
        db_path=db,
        log_dir=tmp_path / "logs",
        poll_seconds=60,
        mt5_host="127.0.0.1",
        mt5_port=18812,
        mt5_ui_host="127.0.0.1",
        mt5_ui_port=8080,
        mt5_engine="docker",
    )
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-secret-key-do-not-expose")

    sent_payloads = []

    class FakeMT5:
        def account_info(self):
            return {"login": 991122, "server": "SecretBrokerSrv", "currency": "USD", "balance": 1000.0, "equity": 1000.0}

        def positions(self):
            return [{"symbol": "XAUUSDm", "type": 0, "volume": 0.02, "comment": "hidden-pos-comment"}]

    class FakeClient:
        def __init__(self, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def post(self, url, headers, json):
            sent_payloads.append((url, json))
            if "responses" in url:
                return httpx.Response(
                    200,
                    json={
                        "id": "resp-1",
                        "status": "completed",
                        "usage": {"input_tokens": 10, "output_tokens": 10},
                        "output": [
                            {"type": "web_search_call", "id": "ws1", "status": "completed", "action": "search"},
                            {
                                "type": "message",
                                "content": [
                                    {
                                        "type": "output_text",
                                        "text": '{"action":"NO_TRADE","confidence":0.4,"thesis":"ok","invalidation":"none","risk_flags":[],"lesson_references":[],"web_search_used":true,"current_context_checks":[]}',
                                    }
                                ],
                            },
                        ],
                    },
                    request=httpx.Request("POST", url),
                )
            return httpx.Response(
                200,
                json={
                    "usage": {"prompt_tokens": 10, "completion_tokens": 10},
                    "choices": [
                        {
                            "message": {
                                "content": '{"action":"NO_TRADE","confidence":0.4,"thesis":"ok","invalidation":"none","risk_flags":[],"lesson_references":[]}'
                            }
                        }
                    ],
                },
                request=httpx.Request("POST", url),
            )

    monkeypatch.setattr(httpx, "Client", FakeClient)

    dirty_ctx = {
        "symbol": "XAUUSDm",
        "account": {"login": 991122, "server": "SecretBrokerSrv", "currency": "USD", "balance": 1000.0},
        "positions_for_symbol": [{"symbol": "XAUUSDm", "comment": "hidden-pos-comment", "volume": 0.02}],
        "secret_token": "Bearer secret-bearer-999",
    }

    reviewer = DeepSeekReviewer(cfg=cfg, mt5=FakeMT5())
    acc_state = reviewer._tool_result("get_account_state", dirty_ctx)
    acc_dump = json.dumps(acc_state)
    assert "991122" not in acc_dump
    assert "SecretBrokerSrv" not in acc_dump
    assert "hidden-pos-comment" not in acc_dump

    reviewer.review(dirty_ctx)
    web_reviewer = DeepSeekWebReviewer()
    web_reviewer.review(dirty_ctx)

    for _url, body in sent_payloads:
        text = json.dumps(body)
        assert "991122" not in text
        assert "SecretBrokerSrv" not in text
        assert "hidden-pos-comment" not in text
        assert "secret-bearer-999" not in text
        assert "sk-secret-key-do-not-expose" not in text


# =========================================================================
# 2. P4a Capability Registry, Dual D3 Decoding, Immutable ADVISORY_ONLY & Faults
# =========================================================================

def test_capability_registry_supports_builtin_and_custom_protocols(monkeypatch):
    from decimal import Decimal
    from forex_ai.advisory.decision_provider import (
        AUTHORITY_MODE,
        DecisionAssessment,
        DecisionProvider,
        DecisionUnavailable,
        public_decision_status,
    )
    from forex_ai.advisory.ollama_safety_gate import (
        D3DecisionSafetyGate,
        GateUnavailable,
        SafetyVerdict,
        public_advisory_status,
    )
    from forex_ai.advisory.registry import ProviderCapability, ProviderRegistry
    from forex_ai.execution.state import ExecutionState, OrderIntent

    assert AUTHORITY_MODE == "ADVISORY_ONLY"
    assert DecisionProvider is D3DecisionSafetyGate
    assert DecisionAssessment is SafetyVerdict
    assert DecisionUnavailable is GateUnavailable
    assert public_decision_status is public_advisory_status

    reg = ProviderRegistry()
    assert set(reg.protocols()) >= {"decision_v1", "openai_chat", "ollama_chat"}
    assert reg.get("decision_v1").supports_calibrated_probabilities is True
    assert reg.get("openai_chat").supports_calibrated_probabilities is False
    assert reg.get("ollama_chat").supports_calibrated_probabilities is False

    # Cannot register non-advisory authority
    with pytest.raises(ValueError, match="ADVISORY_ONLY"):
        ProviderCapability(
            protocol="bad_proto",
            endpoint_path="/v1/bad",
            supports_calibrated_probabilities=False,
            authority_mode="LIVE_EXECUTE",
        )

    # Register custom adapter dynamically without modifying gate source
    reg.register(
        "custom_local_v1",
        ProviderCapability(
            protocol="custom_local_v1",
            endpoint_path="/v1/custom-decide",
            supports_calibrated_probabilities=False,
            requires_api_key=False,
            allows_loopback_http=True,
        ),
        build_request=lambda model, state, questions: {"m": model, "s": state, "q": list(questions)},
        parse_response=lambda resp, questions: {"answers": resp["custom_answers"]},
    )

    seen = []

    class FakeCustomClient:
        def __init__(self, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def post(self, url, json, headers):
            seen.append((url, json, headers))
            return httpx.Response(
                200,
                json={"custom_answers": {"regime": {"choice": "UPTREND", "confidence": 0.9, "probabilities": {"UPTREND": 0.9, "DOWNTREND": 0.05, "SIDEWAY": 0.05}}}},
                request=httpx.Request("POST", url),
            )

    monkeypatch.setattr(httpx, "Client", FakeCustomClient)
    gate = D3DecisionSafetyGate(
        endpoint="http://127.0.0.1:8090",
        model="qwen-custom",
        model_revision="rev-2026-11-10",
        protocol="custom_local_v1",
        registry=reg,
    )
    assert gate.authority == "ADVISORY_ONLY"
    with pytest.raises(AttributeError):
        gate.authority = "LIVE"  # type: ignore[misc]

    out = gate.decide_questions(state='{"k":1}', questions={"regime": {"type": "choice"}})
    assert out["answers"]["regime"]["choice"] == "UPTREND"
    assert seen[0][0] == "http://127.0.0.1:8090/v1/custom-decide"
    assert seen[0][1]["m"] == "qwen-custom"

    # Uncalibrated adapter fails closed on pre-execution call while remaining ADVISORY_ONLY
    intent = OrderIntent(
        intent_id="intent-1",
        candidate_id="cand-1",
        idempotency_key="idem-1",
        symbol="EURUSD",
        side="BUY",
        volume=Decimal("0.1"),
        entry=Decimal("1.1000"),
        stop_loss=Decimal("1.0900"),
        take_profit=Decimal("1.1200"),
        state=ExecutionState.RISK_APPROVED,
        created_at_utc=NOW,
    )
    verdict = gate(intent, {})
    assert not verdict.allowed
    assert verdict.reason_code == "D3_UNCALIBRATED_PROVIDER"
    assert verdict.authority == "ADVISORY_ONLY"


def test_dual_d3_decoding_and_immutable_advisory_authority(monkeypatch):
    from decimal import Decimal
    from forex_ai.advisory.ollama_safety_gate import (
        D3DecisionSafetyGate,
        GateUnavailable,
        SafetyVerdict,
        decode_d3_verdict_payload,
        public_advisory_status,
    )
    from forex_ai.execution.state import OrderIntent

    # 1. SafetyVerdict rejects any non-ADVISORY_ONLY authority
    with pytest.raises(ValueError, match="ADVISORY_ONLY"):
        SafetyVerdict(True, "D3_EXECUTE_PASS", "fp", 10, "a" * 64, authority="TRADE_OWNER")

    # 2. Dual audit decoding: legacy AI_SAFETY_GATE_DECISION + modern ADVISORY_DECISION_ASSESSMENT
    legacy_decoded = decode_d3_verdict_payload({
        "candidate_id": "c-legacy",
        "decision": "BLOCK",
        "reason_code": "D3_MODEL_REJECT",
        "confidence": 0.42,
        "threshold": 0.8,
        "model_fingerprint": "fp1",
    })
    assert legacy_decoded["authority"] == "ADVISORY_ONLY"
    assert legacy_decoded["source_format"] == "LEGACY_D3"
    assert legacy_decoded["decision"] == "BLOCK"

    modern_decoded = decode_d3_verdict_payload({
        "schema_version": "advisory-assessment-v1",
        "authority": "ADVISORY_ONLY",
        "candidate_id": "c-mod",
        "status": "AVAILABLE",
        "suggested_action": "REDUCE_RISK",
        "suggested_multiplier": 0.5,
        "reason_code": "MACRO_EVENT_RISK",
        "model_fingerprint": "fp2",
    })
    assert modern_decoded["authority"] == "ADVISORY_ONLY"
    assert modern_decoded["source_format"] == "ADVISORY_V1"
    assert modern_decoded["decision"] == "REDUCE_RISK"

    # 3. Dual D3 response decoding: chat response using 'answers' OR 'results'
    for wrapper_key in ("results", "answers"):
        class ChatClient:
            def __init__(self, **kwargs):
                pass

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def post(self, url, json, headers):
                content = json_dumps({
                    wrapper_key: {
                        "regime": {
                            "choice": "SIDEWAY",
                            "confidence": 0.82,
                            "probabilities": {"UPTREND": 0.08, "DOWNTREND": 0.10, "SIDEWAY": 0.82},
                        }
                    },
                    "authority": "EXECUTE_OVERRIDE",  # Ignored injection
                })
                return httpx.Response(
                    200,
                    json={"choices": [{"message": {"content": content}}]},
                    request=httpx.Request("POST", url),
                )

        def json_dumps(obj):
            return __import__("json").dumps(obj)

        monkeypatch.setattr(httpx, "Client", ChatClient)
        g = D3DecisionSafetyGate(endpoint="http://127.0.0.1:8080", model="llama3.2", protocol="openai_chat")
        res = g.decide_questions(state="{}", questions={"regime": {"type": "choice"}})
        assert res[wrapper_key]["regime"]["choice"] == "SIDEWAY"

    # 4. Fault handling (400 context limit, 429, 500, timeout, oversize, invalid JSON) + sanitized status
    class FaultClient:
        mode = "400_ctx"

        def __init__(self, **kwargs):
            assert kwargs["follow_redirects"] is False
            assert kwargs["trust_env"] is False

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def post(self, url, json, headers):
            if self.mode == "400_ctx":
                return httpx.Response(400, json={"error": "context length exceeded"}, request=httpx.Request("POST", url))
            if self.mode == "timeout":
                raise httpx.ReadTimeout("timeout https://secret-host/api?token=abc")
            if self.mode == "oversize":
                return httpx.Response(200, content=b"{" + b"a" * 70000 + b"}", request=httpx.Request("POST", url))
            return httpx.Response(503, text="Bearer leaked-secret", request=httpx.Request("POST", url))

    monkeypatch.setattr(httpx, "Client", FaultClient)
    gate_d3 = D3DecisionSafetyGate(endpoint="https://decision.example.invalid", api_key="secret-k", model_revision="rev1")
    for mode, expected in (
        ("400_ctx", "D3_PROVIDER_HTTP_400_CONTEXT_LIMIT"),
        ("timeout", "D3_PROVIDER_TIMEOUT"),
        ("oversize", "D3_RESPONSE_TOO_LARGE"),
        ("503", "D3_PROVIDER_UNAVAILABLE"),
    ):
        FaultClient.mode = mode
        with pytest.raises(GateUnavailable, match=expected) as exc_info:
            gate_d3.decide_questions(state="{}", questions={"a": {"type": "choice"}})
        assert "secret-k" not in str(exc_info.value)
        assert "decision.example.invalid" not in str(exc_info.value)

    # Revision / endpoint identity changes fingerprint
    gate_rev2 = D3DecisionSafetyGate(endpoint="https://decision.example.invalid", api_key="secret-k", model_revision="rev2")
    gate_ep2 = D3DecisionSafetyGate(endpoint="https://decision2.example.invalid", api_key="secret-k", model_revision="rev1")
    assert gate_d3.fingerprint != gate_rev2.fingerprint
    assert gate_d3.fingerprint != gate_ep2.fingerprint

    # public_advisory_status never leaks endpoint URL or key
    monkeypatch.setenv("ADVISORY_ENDPOINT_URL", "https://secret-endpoint.internal/v1/chat/completions")
    monkeypatch.setenv("ADVISORY_PROTOCOL", "openai_chat")
    monkeypatch.setenv("ADVISORY_MODEL_NAME", "qwen3-4b")
    monkeypatch.setenv("ADVISORY_MODEL_REVISION", "sha-rev-001")
    monkeypatch.setenv("ADVISORY_API_KEY", "sk-never-leak-this")
    status = public_advisory_status()
    status_json = json.dumps(status)
    assert status["state"] == "CONFIGURED"
    assert status["reason"] == "ENDPOINT_CONFIGURED_NOT_LIVE_VERIFIED"
    assert status["authority"] == "ADVISORY_ONLY"
    assert status["execution_advisory_only"] is True
    assert status["model_revision"] == "sha-rev-001"
    assert "secret-endpoint.internal" not in status_json
    assert "sk-never-leak-this" not in status_json


# =========================================================================
# 3. P4a Cache Lineage & Append-Only Candidate-Linked Audit Events
# =========================================================================

def test_advisory_runtime_cache_key_lineage_and_append_only_audit(tmp_path):
    import sqlite3
    from contextlib import closing
    from forex_ai.advisory.models import AdvisoryAction, AdvisoryEvidence, AdvisoryStatus, ProviderResult
    from forex_ai.advisory.ollama_safety_gate import decode_d3_verdict_payload
    from forex_ai.advisory.provider import BudgetPolicy, CircuitBreakerPolicy
    from forex_ai.advisory.runtime import AdvisoryRuntime, AdvisoryRuntimePolicy
    from forex_ai.journal.db import initialize
    from forex_ai.strategy.contracts import CandidateEnvelope

    db = tmp_path / "advisory_audit.db"
    initialize(db)

    class CountingProvider:
        provider_id = "prov-a"

        def __init__(self):
            self.calls = 0

        def review(self, candidates, macro_context, now_utc):
            self.calls += 1
            return [
                ProviderResult(
                    status=AdvisoryStatus.AVAILABLE,
                    evidence=AdvisoryEvidence(
                        evidence_id=f"ev-{self.calls}",
                        reason_code="ADVISORY_CONFIRMED",
                        source_backed=True,
                        material_conflict=False,
                    ),
                    suggested_action=AdvisoryAction.REDUCE_RISK,
                    suggested_multiplier=0.5,
                    model_fingerprint="fp-model",
                    cost=0.01,
                )
                for _ in candidates
            ]

    cand = CandidateEnvelope(
        candidate_id="cand-p4a-1",
        correlation_id="corr-p4a-1",
        strategy_id="supertrend_cci",
        strategy_version="v2",
        symbol="XAUUSDm",
        side="BUY",
        reference_entry=2700.0,
        stop_loss=2690.0,
        take_profit=2720.0,
        generated_at_utc=NOW,
        market_time_msc=int(NOW.timestamp() * 1000),
        expires_at_utc=NOW + timedelta(hours=1),
        evidence_hash="e" * 32,
        market_snapshot_fingerprint="m" * 32,
    )

    prov = CountingProvider()
    policy = AdvisoryRuntimePolicy(
        BudgetPolicy(max_calls=20, max_tokens=10000, max_cost=5.0),
        cache_ttl_seconds=300,
        circuit_breaker=CircuitBreakerPolicy(3, 60),
    )
    rt = AdvisoryRuntime(
        provider=prov,
        provider_model_id="qwen3:4b",
        policy=policy,
        endpoint_digest="ep-digest-1",
        model_revision="rev-1",
        protocol="openai_chat",
        audit_db_path=db,
    )

    # 1. Initial call -> miss
    rt.review_batch(
        (cand,),
        macro_context={},
        macro_cache_key="mk-1",
        now_utc=NOW,
        config_fingerprint="cfg-1",
        cutoff_utc=NOW,
        estimated_tokens=10,
        estimated_cost=0.01,
    )
    assert prov.calls == 1

    # 2. Exact same lineage -> cache hit
    rt.review_batch(
        (cand,),
        macro_context={},
        macro_cache_key="mk-1",
        now_utc=NOW + timedelta(seconds=10),
        config_fingerprint="cfg-1",
        cutoff_utc=NOW,
        estimated_tokens=10,
        estimated_cost=0.01,
    )
    assert prov.calls == 1

    # 3. Changing cutoff_utc, config_fingerprint, endpoint_digest, or model_revision invalidates cache!
    rt.review_batch(
        (cand,),
        macro_context={},
        macro_cache_key="mk-1",
        now_utc=NOW + timedelta(seconds=20),
        config_fingerprint="cfg-1",
        cutoff_utc=NOW + timedelta(minutes=5),
        estimated_tokens=10,
        estimated_cost=0.01,
    )
    assert prov.calls == 2

    rt.review_batch(
        (cand,),
        macro_context={},
        macro_cache_key="mk-1",
        now_utc=NOW + timedelta(seconds=30),
        config_fingerprint="cfg-2",
        cutoff_utc=NOW,
        estimated_tokens=10,
        estimated_cost=0.01,
    )
    assert prov.calls == 3

    rt_ep2 = AdvisoryRuntime(
        provider=prov,
        provider_model_id="qwen3:4b",
        policy=policy,
        endpoint_digest="ep-digest-2",
        model_revision="rev-1",
        protocol="openai_chat",
        audit_db_path=db,
        cache=rt.cache,
    )
    rt_ep2.review_batch(
        (cand,),
        macro_context={},
        macro_cache_key="mk-1",
        now_utc=NOW + timedelta(seconds=40),
        config_fingerprint="cfg-1",
        cutoff_utc=NOW,
        estimated_tokens=10,
        estimated_cost=0.01,
    )
    assert prov.calls == 4

    rt_rev2 = AdvisoryRuntime(
        provider=prov,
        provider_model_id="qwen3:4b",
        policy=policy,
        endpoint_digest="ep-digest-1",
        model_revision="rev-2",
        protocol="openai_chat",
        audit_db_path=db,
        cache=rt.cache,
    )
    rt_rev2.review_batch(
        (cand,),
        macro_context={},
        macro_cache_key="mk-1",
        now_utc=NOW + timedelta(seconds=50),
        config_fingerprint="cfg-1",
        cutoff_utc=NOW,
        estimated_tokens=10,
        estimated_cost=0.01,
    )
    assert prov.calls == 5

    # 4. Append-only candidate-linked audit_events persisted (all 6 invocations recorded!)
    with closing(sqlite3.connect(db)) as con:
        rows = con.execute(
            "SELECT entity_id, correlation_id, symbol, payload_json FROM audit_events "
            "WHERE event_type='ADVISORY_DECISION_ASSESSMENT' ORDER BY id ASC"
        ).fetchall()
    assert len(rows) == 6
    for entity_id, corr_id, sym, payload_str in rows:
        assert entity_id == "cand-p4a-1"
        assert corr_id == "corr-p4a-1"
        assert sym == "XAUUSDm"
        decoded = decode_d3_verdict_payload(json.loads(payload_str))
        assert decoded["authority"] == "ADVISORY_ONLY"
        assert decoded["source_format"] == "ADVISORY_V1"
        assert decoded["decision"] == "REDUCE_RISK"


# =========================================================================
# 4. P4b CVD Continuity, Gap Cursor, SHA-256 Checkpoint & Local-First Evidence v2
# =========================================================================

def test_cvd_continuity_gap_cursor_and_sha256_checkpoint(tmp_path):
    from forex_ai.advisory.cvd_continuity import (
        CvdCheckpoint,
        CvdCheckpointStore,
        TradeTick,
        compute_cvd_checkpoint,
    )
    from forex_ai.journal.db import initialize

    db = tmp_path / "cvd.db"
    initialize(db)

    # 1. Continuous sequence -> CONTINUOUS + deterministic SHA-256
    batch1 = [
        TradeTick(trade_id=101, timestamp_ms=1_700_000_001_000, price=90000.0, qty=2.5, is_buyer_maker=False),  # +2.5
        TradeTick(trade_id=102, timestamp_ms=1_700_000_002_000, price=90001.0, qty=1.0, is_buyer_maker=True),   # -1.0
        TradeTick(trade_id=103, timestamp_ms=1_700_000_003_000, price=90002.0, qty=0.5, is_buyer_maker=False),  # +0.5
    ]
    cp1 = compute_cvd_checkpoint("BTCUSDm", batch1)
    assert cp1.continuity_status == "CONTINUOUS"
    assert cp1.last_trade_id == 103
    assert cp1.cumulative_delta == pytest.approx(2.0)
    assert cp1.total_volume == pytest.approx(4.0)
    assert cp1.trade_count == 3
    assert cp1.gap_count == 0
    assert len(cp1.checkpoint_sha256) == 64
    assert cp1.verify() is True

    # 2. Idempotent overlap + continuous extension
    batch2 = [
        TradeTick(trade_id=103, timestamp_ms=1_700_000_003_000, price=90002.0, qty=0.5, is_buyer_maker=False),  # duplicate ignored
        TradeTick(trade_id=104, timestamp_ms=1_700_000_004_000, price=90003.0, qty=3.0, is_buyer_maker=False),  # +3.0
    ]
    cp2 = compute_cvd_checkpoint("BTCUSDm", batch2, prior_checkpoint=cp1)
    assert cp2.continuity_status == "CONTINUOUS"
    assert cp2.last_trade_id == 104
    assert cp2.cumulative_delta == pytest.approx(5.0)
    assert cp2.trade_count == 4
    assert cp2.verify() is True

    # 3. Gap detection across cursor boundary (104 -> 107 skips 105, 106)
    batch3 = [
        TradeTick(trade_id=107, timestamp_ms=1_700_000_007_000, price=89990.0, qty=1.5, is_buyer_maker=True),  # -1.5
    ]
    cp3 = compute_cvd_checkpoint("BTCUSDm", batch3, prior_checkpoint=cp2)
    assert cp3.continuity_status == "GAP_DETECTED"
    assert cp3.gap_count == 1
    assert cp3.gaps[0]["expected_next_id"] == 105
    assert cp3.gaps[0]["actual_id"] == 107
    assert cp3.gaps[0]["missing_count"] == 2
    assert cp3.cumulative_delta == pytest.approx(3.5)
    assert cp3.verify() is True

    # 4. Persistence & tamper check
    store = CvdCheckpointStore()
    store.save(db, cp3, now_utc=NOW)
    loaded = store.load_latest(db, "BTCUSDm")
    assert loaded == cp3

    tampered = CvdCheckpoint(
        symbol=cp3.symbol,
        source=cp3.source,
        last_trade_id=cp3.last_trade_id,
        last_timestamp_ms=cp3.last_timestamp_ms,
        cumulative_delta=999999.0,
        total_volume=cp3.total_volume,
        trade_count=cp3.trade_count,
        continuity_status=cp3.continuity_status,
        gap_count=cp3.gap_count,
        gaps=cp3.gaps,
        checkpoint_sha256=cp3.checkpoint_sha256,
    )
    assert tampered.verify() is False
    with pytest.raises(ValueError, match="CVD_CHECKPOINT_HASH_MISMATCH"):
        compute_cvd_checkpoint("BTCUSDm", [], prior_checkpoint=tampered)


def test_evidence_v2_ttl_cache_unknown_flow_outage_fallback_and_telethon_offline(tmp_path):
    from forex_ai.advisory.cvd_continuity import TradeTick
    from forex_ai.advisory.evidence_v2 import (
        EVIDENCE_V2_SCHEMA,
        EvidenceCache,
        build_local_evidence_v2,
    )
    from forex_ai.journal.db import initialize, log_audit_event
    from forex_ai.macro.pass1 import EVENT_NEWS_RELEVANCE
    from forex_ai.macro.two_pass import EVENT_MACRO_SIGNAL

    db = tmp_path / "ev2.db"
    initialize(db)

    # Seed offline Telethon events (1 past causal, 1 future excluded)
    log_audit_event(
        db,
        event_type=EVENT_MACRO_SIGNAL,
        source="telegram_news_daemon",
        symbol="MACRO",
        entity_id="hash-past",
        payload={
            "policy_version": "macro-telegram-d3-v1",
            "chat_id": -1001,
            "chat_title": "Slnc_finance",
            "telegram_message_id": 501,
            "published_at_utc": (NOW - timedelta(minutes=20)).isoformat(),
            "ingested_at_utc": (NOW - timedelta(minutes=19)).isoformat(),
            "text": "FOMC surprise hawkish commentary lifts USD yields",
            "analysis": {
                "xau_relevance": 0.9,
                "xau_bias": "BEARISH",
                "btc_relevance": 0.6,
                "btc_bias": "BEARISH",
                "impact_score": 0.9,
                "impact_level": "CRITICAL",
                "is_tradable": True,
            },
        },
    )
    log_audit_event(
        db,
        event_type=EVENT_NEWS_RELEVANCE,
        source="telegram_news_daemon",
        symbol="MACRO",
        entity_id="hash-future",
        payload={
            "headline": "FUTURE LEAK SHOULD BE EXCLUDED",
            "source": "FutureChannel",
            "published_at": (NOW + timedelta(minutes=15)).isoformat(),
            "relevance": {"xau": 1.0, "btc": 1.0},
        },
    )

    # Valid closed M5/M15/H1 bars
    def _bars(tf_minutes: int):
        aligned = (int(NOW.timestamp()) // (tf_minutes * 60)) * (tf_minutes * 60)
        return [
            {
                "time": aligned - (260 - i) * tf_minutes * 60,
                "open": 2700.0 + i * 0.1,
                "high": 2701.0 + i * 0.1,
                "low": 2699.5 + i * 0.1,
                "close": 2700.5 + i * 0.1,
                "tick_volume": 100,
            }
            for i in range(261)
        ]

    bars_by_tf = {"M5": _bars(5), "M15": _bars(15), "H1": _bars(60)}
    trades = [
        TradeTick(1, int(NOW.timestamp() * 1000) - 2000, 2705.0, 4.0, False),
        TradeTick(2, int(NOW.timestamp() * 1000) - 1000, 2705.2, 1.0, True),
    ]

    # Case A: Missing flow provider + outage macro provider -> local-first fallback + explicit UNKNOWN flow!
    cache = EvidenceCache(default_ttl_seconds=60)
    flow_calls = 0

    def broken_macro(_sym: str):
        raise ConnectionError("macro upstream timeout https://secret-macro.internal?api_key=leak")

    pkt1 = build_local_evidence_v2(
        "XAUUSDm",
        now_utc=NOW,
        bars_by_tf=bars_by_tf,
        trades=trades,
        fetch_flow=None,
        fetch_macro=broken_macro,
        db_path=db,
        cache=cache,
        cache_ttl_seconds=60,
    )
    assert pkt1["schema_version"] == EVIDENCE_V2_SCHEMA
    assert pkt1["authority"] == "ADVISORY_ONLY"
    assert pkt1["diagnostic_only"] is True
    assert pkt1["exchange_flow"]["status"] == "UNKNOWN"
    assert pkt1["exchange_flow"]["net_flow"] is None
    assert "EXCHANGE_FLOW_UNKNOWN" in pkt1["unknown_flags"]
    assert pkt1["cvd"]["continuity_status"] == "CONTINUOUS"
    assert pkt1["cvd"]["cumulative_delta"] == pytest.approx(3.0)
    assert pkt1["market"]["status"] == "AVAILABLE"
    assert pkt1["macro_offline"]["status"] == "AVAILABLE"
    assert pkt1["macro_offline"]["provider_fallback_status"] == "OUTAGE_LOCAL_FALLBACK"
    assert len(pkt1["macro_offline"]["events"]) == 1
    assert "FOMC surprise" in pkt1["macro_offline"]["events"][0]["headline"]
    assert "FUTURE LEAK" not in json.dumps(pkt1)
    assert "leak" not in json.dumps(pkt1)

    # Case B: TTL cache behavior for flow provider (hit within TTL, miss after TTL, outage falls back to UNKNOWN/stale)
    def ok_flow(_sym: str):
        nonlocal flow_calls
        flow_calls += 1
        return {"net_flow": 125.5, "inflow": 200.0, "outflow": 74.5, "source": "onchain_local"}

    pkt2 = build_local_evidence_v2(
        "XAUUSDm",
        now_utc=NOW,
        bars_by_tf=bars_by_tf,
        trades=trades,
        fetch_flow=ok_flow,
        db_path=db,
        cache=cache,
        cache_ttl_seconds=60,
    )
    assert flow_calls == 1
    assert pkt2["exchange_flow"]["status"] == "AVAILABLE"
    assert pkt2["exchange_flow"]["net_flow"] == 125.5

    pkt3 = build_local_evidence_v2(
        "XAUUSDm",
        now_utc=NOW + timedelta(seconds=30),
        bars_by_tf=bars_by_tf,
        trades=trades,
        fetch_flow=ok_flow,
        db_path=db,
        cache=cache,
        cache_ttl_seconds=60,
    )
    assert flow_calls == 1  # Served from TTL cache
    assert pkt3["exchange_flow"]["cache_hit"] is True

    # After TTL expires and flow provider fails -> graceful degraded fallback (never crashes!)
    def broken_flow(_sym: str):
        raise TimeoutError("flow outage")

    pkt4 = build_local_evidence_v2(
        "XAUUSDm",
        now_utc=NOW + timedelta(seconds=120),
        bars_by_tf=bars_by_tf,
        trades=trades,
        fetch_flow=broken_flow,
        db_path=db,
        cache=cache,
        cache_ttl_seconds=60,
    )
    assert pkt4["exchange_flow"]["status"] == "UNKNOWN"
    assert pkt4["exchange_flow"]["net_flow"] is None
    assert "EXCHANGE_FLOW_UNKNOWN" in pkt4["unknown_flags"]



