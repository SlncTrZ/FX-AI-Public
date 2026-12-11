"""D3 decision-model pre-execution safety filter & protocol-neutral advisory gate shim.

Re-exports from decision_provider.py for full backward-compatibility.
Authority is strictly and immutably ADVISORY_ONLY: it never creates, increases, modifies or sends
an order. The caller owns deterministic risk, broker preflight and trading-control checks.
All failures are fail-closed. No raw model response, endpoint URL or credential is logged.
Updated: 2026-11-10 15:00.
"""
from __future__ import annotations

from forex_ai.advisory.decision_provider import (
    ADVISORY_CONFIDENCE_REFERENCE,
    AUTHORITY_MODE,
    DECISION_PATH,
    DEFAULT_PROVIDER_REGISTRY,
    EXPECTED_MODEL,
    MODEL_RE,
    REVISION_RE,
    VERSION,
    AdvisoryDecisionGate,
    D3DecisionSafetyGate,
    DecisionAssessment,
    DecisionCapability,
    DecisionProvider,
    DecisionProviderProtocol,
    DecisionUnavailable,
    GateUnavailable,
    OllamaSafetyGate,
    ProviderCapability,
    ProviderRegistry,
    SafetyVerdict,
    UniversalDecisionProvider,
    _answer,
    _classify_http_status,
    _decision_url,
    _deterministic_block,
    _snapshot,
    _unit,
    _verdict,
    decode_d3_verdict_payload,
    decode_decision_verdict_payload,
    endpoint_identity_digest,
    load_decision_provider,
    public_advisory_status,
    public_decision_status,
)

__all__ = [
    "ADVISORY_CONFIDENCE_REFERENCE",
    "AUTHORITY_MODE",
    "AdvisoryDecisionGate",
    "D3DecisionSafetyGate",
    "DECISION_PATH",
    "DEFAULT_PROVIDER_REGISTRY",
    "DecisionAssessment",
    "DecisionCapability",
    "DecisionProvider",
    "DecisionProviderProtocol",
    "DecisionUnavailable",
    "EXPECTED_MODEL",
    "GateUnavailable",
    "MODEL_RE",
    "OllamaSafetyGate",
    "ProviderCapability",
    "ProviderRegistry",
    "REVISION_RE",
    "SafetyVerdict",
    "UniversalDecisionProvider",
    "VERSION",
    "_answer",
    "_classify_http_status",
    "_decision_url",
    "_deterministic_block",
    "_snapshot",
    "_unit",
    "_verdict",
    "decode_d3_verdict_payload",
    "decode_decision_verdict_payload",
    "endpoint_identity_digest",
    "load_decision_provider",
    "public_advisory_status",
    "public_decision_status",
]

