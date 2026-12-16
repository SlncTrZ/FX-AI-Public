"""Advisory Provider Capability Registry — protocol adapters and immutable ADVISORY_ONLY authority.
Updated: 2026-11-10 14:45.
"""
from __future__ import annotations

import hashlib
import json
import math
import re
from dataclasses import dataclass
from typing import Any, Callable, Iterable, Mapping, Sequence

AUTHORITY_MODE = "ADVISORY_ONLY"
_JSON_FENCE_RE = re.compile(r"```(?:json)?\s*(.*?)\s*```", re.DOTALL | re.IGNORECASE)
# Advisory answers are a small JSON object; a hard output cap bounds cost and
# truncation is a provider error, never partial authority.
MAX_ADVISORY_OUTPUT_TOKENS = 512

RequestBuilder = Callable[[str, str, dict[str, Any]], dict[str, Any]]
ResponseParser = Callable[[dict[str, Any], dict[str, Any]], dict[str, Any]]


@dataclass(frozen=True)
class DecisionCapability:
    protocol: str
    endpoint_path: str
    supports_calibrated_probabilities: bool
    supports_structured_questions: bool = True
    supports_web_search: bool = False
    requires_api_key: bool = False
    allows_loopback_http: bool = True
    authority_mode: str = AUTHORITY_MODE
    description: str = ""

    def __post_init__(self) -> None:
        if not self.protocol or not isinstance(self.protocol, str):
            raise ValueError("protocol must be a non-empty string")
        if self.authority_mode != AUTHORITY_MODE:
            raise ValueError(f"Advisory provider authority_mode must equal {AUTHORITY_MODE}")
        if not self.endpoint_path.startswith("/"):
            raise ValueError("endpoint_path must start with '/'")

    def to_public_dict(self) -> dict[str, Any]:
        return {
            "protocol": self.protocol,
            "endpoint_path": self.endpoint_path,
            "supports_calibrated_probabilities": self.supports_calibrated_probabilities,
            "supports_structured_questions": self.supports_structured_questions,
            "supports_web_search": self.supports_web_search,
            "requires_api_key": self.requires_api_key,
            "allows_loopback_http": self.allows_loopback_http,
            "authority_mode": self.authority_mode,
            "description": self.description,
        }


# Dual-identity backward compatibility alias
ProviderCapability = DecisionCapability


def endpoint_identity_digest(endpoint_url: str) -> str:
    """Return a non-reversible SHA-256 prefix identifying an endpoint without leaking its URL."""
    return hashlib.sha256(str(endpoint_url or "").strip().encode("utf-8")).hexdigest()[:16]


def _extract_json_object(text: str) -> dict[str, Any]:
    raw = text.strip()
    fence = _JSON_FENCE_RE.search(raw)
    if fence:
        raw = fence.group(1).strip()
    start = raw.find("{")
    end = raw.rfind("}")
    if start != -1 and end > start:
        raw = raw[start : end + 1]
    parsed = json.loads(raw)
    if not isinstance(parsed, dict):
        raise ValueError("Expected JSON object in model response")
    return parsed


def _strip_authority_injection(doc: dict[str, Any]) -> dict[str, Any]:
    cleaned = dict(doc)
    for key in ("authority", "authority_mode", "execution_override", "override_risk", "bypass_gate"):
        cleaned.pop(key, None)
    return cleaned


def _synthesize_distribution_from_confidence(
    choice: str,
    confidence: float | None,
    all_choices: Sequence[str] | Iterable[str],
) -> dict[str, float]:
    """Synthesize a valid probability distribution from a choice and confidence.

    Ensures models without calibrated softmax (e.g. LAYA, AI Jev, OpenAI chat)
    produce consistent probabilities that satisfy downstream callers without
    raising INVALID_PROBABILITIES or REGIME_CHOICE_CONFLICT.
    """
    choices = [str(c) for c in all_choices]
    choice_str = str(choice or "")
    if choice_str not in choices:
        choices.append(choice_str)
    n = len(choices)
    if n <= 1:
        return {choices[0]: 1.0}

    if confidence is None or not isinstance(confidence, (int, float)) or not (0.0 <= confidence <= 1.0):
        conf = 0.8
    else:
        conf = float(confidence)

    # Ensure chosen probability is at least (1/n + epsilon) so chosen >= max(probabilities)
    conf = max(conf, (1.0 / n) + 0.001)
    conf = min(conf, 0.98)

    remainder = max(0.0, 1.0 - conf)
    other_prob = remainder / (n - 1)

    dist: dict[str, float] = {}
    for c in choices:
        if c == choice_str:
            dist[c] = round(conf, 4)
        else:
            dist[c] = round(other_prob, 4)

    # Fix precision so sum(dist.values()) is exactly 1.0
    current_sum = sum(dist.values())
    diff = round(1.0 - current_sum, 4)
    dist[choice_str] = round(dist[choice_str] + diff, 4)
    return dist


def _enrich_uncalibrated_answers(doc: dict[str, Any], questions: dict[str, Any]) -> dict[str, Any]:
    """Populate synthesized probabilities and confidence on uncalibrated model outputs."""
    if not isinstance(doc, dict):
        return doc
    target_dicts: list[dict[str, Any]] = []
    if isinstance(doc.get("answers"), dict):
        target_dicts.append(doc["answers"])
    if isinstance(doc.get("results"), dict):
        target_dicts.append(doc["results"])
    if not target_dicts:
        target_dicts.append(doc)

    for container in target_dicts:
        for q_name, q_spec in questions.items():
            if q_name not in container:
                continue
            item = container[q_name]
            if not isinstance(item, dict):
                continue
            q_type = q_spec.get("type") if isinstance(q_spec, dict) else "choice"
            # Macro admission and signal confirmation require raw provider scores.
            # Their consumers handle missing fields without attributing synthetic scores.
            if q_name in {"xau_bias", "btc_bias", "eur_bias", "signal"}:
                continue
            if q_type == "choice":
                choice = item.get("choice")
                if choice is not None:
                    probs = item.get("probabilities")
                    if not isinstance(probs, dict) or not probs:
                        criteria = q_spec.get("criteria", {}) if isinstance(q_spec, dict) else {}
                        all_choices = list(criteria.keys()) if isinstance(criteria, dict) else list(criteria)
                        if not all_choices:
                            all_choices = (
                                ["execute", "reject"] if q_name == "action" else ["UPTREND", "DOWNTREND", "SIDEWAY"]
                            )
                        item["probabilities"] = _synthesize_distribution_from_confidence(
                            str(choice), item.get("confidence"), all_choices
                        )
                        if item.get("confidence") is None:
                            item["confidence"] = item["probabilities"].get(str(choice), 0.8)
            elif q_type == "score":
                # The legacy enrichment below is a three-level adapter. Leave
                # other ordinal scales untouched so their consumer can validate
                # the original scalar/distribution without synthesized defaults.
                levels = q_spec.get("criteria") if isinstance(q_spec, dict) else None
                if isinstance(levels, list) and len(levels) != 3:
                    continue
                probs = item.get("probabilities")
                if not isinstance(probs, dict) or not probs:
                    score = item.get("score")
                    if score is not None and isinstance(score, (int, float)) and math.isfinite(score) and 0 <= score <= 2:
                        s = float(score)
                        if s <= 1.0:
                            p0, p1, p2 = round(1.0 - s, 4), round(s, 4), 0.0
                        else:
                            p0, p1, p2 = 0.0, round(2.0 - s, 4), round(s - 1.0, 4)
                        diff = round(1.0 - (p0 + p1 + p2), 4)
                        if s <= 1.0:
                            p0 = round(p0 + diff, 4)
                        else:
                            p1 = round(p1 + diff, 4)
                        item["probabilities"] = {"0": p0, "1": p1, "2": p2}
                    else:
                        c = str(item.get("choice", "1"))
                        if c == "2":
                            item["score"] = 2.0
                            item["probabilities"] = {"0": 0.0, "1": 0.0, "2": 1.0}
                        elif c == "0":
                            item["score"] = 0.0
                            item["probabilities"] = {"0": 1.0, "1": 0.0, "2": 0.0}
                        else:
                            item["score"] = 1.0
                            item["probabilities"] = {"0": 0.0, "1": 1.0, "2": 0.0}
                    try:
                        conf_val = float(item.get("confidence", -1))
                    except (TypeError, ValueError):
                        conf_val = -1.0
                    if item.get("confidence") is None or not (0 <= conf_val <= 1):
                        item["confidence"] = 0.85
    return doc


def _build_decision_v1_request(model: str, state: str, questions: dict[str, Any]) -> dict[str, Any]:
    return {"model": model, "state": state, "questions": questions}


def _parse_decision_v1_response(response: dict[str, Any], questions: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(response, dict):
        raise ValueError("Invalid decision_v1 response")
    return _strip_authority_injection(response)


def _build_ai_jev_v1_request(model: str, state: str, questions: dict[str, Any]) -> dict[str, Any]:
    return {
        "model": model,
        "state": state,
        "questions": questions,
        "route": "advisory_decision",
    }


def _build_systemone_v1_request(model: str, state: str, questions: dict[str, Any]) -> dict[str, Any]:
    """Strict schema: the System One router rejects unknown fields such as ``route``."""
    return {
        "model": model,
        "state": state,
        "questions": questions,
    }


def _parse_ai_jev_v1_response(response: dict[str, Any], questions: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(response, dict):
        raise ValueError("Invalid ai_jev_v1 response")
    doc = _normalize_chat_doc(response, questions)
    return _enrich_uncalibrated_answers(doc, questions)


def _chat_messages(state: str, questions: dict[str, Any]) -> list[dict[str, str]]:
    system_msg = (
        "You are an advisory-only market regime and risk classification helper. "
        "Reply strictly with a single JSON object containing an 'answers' object keyed by each question name. "
        "Do not invent external news or market structure facts not present in the state."
    )
    user_payload = json.dumps({"state": state, "questions": questions}, ensure_ascii=False, separators=(",", ":"))
    return [
        {"role": "system", "content": system_msg},
        {"role": "user", "content": user_payload},
    ]


def _build_openai_chat_request(model: str, state: str, questions: dict[str, Any]) -> dict[str, Any]:
    return {
        "model": model,
        "messages": _chat_messages(state, questions),
        "temperature": 0,
        "max_tokens": MAX_ADVISORY_OUTPUT_TOKENS,
        "stream": False,
        "response_format": {"type": "json_object"},
    }


def _build_laya_v1_request(model: str, state: str, questions: dict[str, Any]) -> dict[str, Any]:
    return _build_openai_chat_request(model, state, questions)


def _build_ollama_chat_request(model: str, state: str, questions: dict[str, Any]) -> dict[str, Any]:
    return {
        "model": model,
        "messages": _chat_messages(state, questions),
        "stream": False,
        "format": "json",
        "options": {"temperature": 0, "num_predict": MAX_ADVISORY_OUTPUT_TOKENS},
    }


def _normalize_chat_doc(parsed: dict[str, Any], questions: dict[str, Any]) -> dict[str, Any]:
    cleaned = _strip_authority_injection(parsed)
    # Dual D3 decoding: accept 'answers', 'results', 'decisions', 'questions', 'data', or flat question keys.
    if isinstance(cleaned.get("results"), dict) or isinstance(cleaned.get("answers"), dict):
        return cleaned
    for wrapper in ("decisions", "questions", "data"):
        inner = cleaned.get(wrapper)
        if isinstance(inner, dict):
            if isinstance(inner.get("results"), dict) or isinstance(inner.get("answers"), dict):
                return _strip_authority_injection(inner)
            return {"answers": inner, "results": inner}
    if any(k in cleaned for k in questions):
        return {"answers": cleaned, "results": cleaned}
    return cleaned


def _parse_openai_chat_response(response: dict[str, Any], questions: dict[str, Any]) -> dict[str, Any]:
    if isinstance(response.get("results"), dict) or isinstance(response.get("answers"), dict):
        doc = _strip_authority_injection(response)
        return _enrich_uncalibrated_answers(doc, questions)
    choices = response.get("choices")
    if not isinstance(choices, list) or not choices:
        raise ValueError("Missing choices in OpenAI chat response")
    msg = choices[0].get("message") if isinstance(choices[0], Mapping) else None
    content = msg.get("content") if isinstance(msg, Mapping) else None
    if not isinstance(content, str) or not content.strip():
        raise ValueError("Missing message content in OpenAI chat response")
    doc = _normalize_chat_doc(_extract_json_object(content), questions)
    return _enrich_uncalibrated_answers(doc, questions)


def _parse_laya_v1_response(response: dict[str, Any], questions: dict[str, Any]) -> dict[str, Any]:
    return _parse_openai_chat_response(response, questions)


def _parse_ollama_chat_response(response: dict[str, Any], questions: dict[str, Any]) -> dict[str, Any]:
    if isinstance(response.get("results"), dict) or isinstance(response.get("answers"), dict):
        doc = _strip_authority_injection(response)
        return _enrich_uncalibrated_answers(doc, questions)
    msg = response.get("message")
    content = msg.get("content") if isinstance(msg, Mapping) else response.get("response")
    if not isinstance(content, str) or not content.strip():
        raise ValueError("Missing message content in Ollama chat response")
    doc = _normalize_chat_doc(_extract_json_object(content), questions)
    return _enrich_uncalibrated_answers(doc, questions)


class ProviderRegistry:
    """Extensible protocol/capability registry enforcing immutable ADVISORY_ONLY authority."""

    def __init__(self) -> None:
        self._capabilities: dict[str, DecisionCapability] = {}
        self._adapters: dict[str, tuple[RequestBuilder, ResponseParser]] = {}
        self._register_defaults()

    def _register_defaults(self) -> None:
        self.register(
            "decision_v1",
            DecisionCapability(
                protocol="decision_v1",
                endpoint_path="/api/v1/decisions",
                supports_calibrated_probabilities=True,
                supports_structured_questions=True,
                supports_web_search=False,
                requires_api_key=True,
                allows_loopback_http=False,
                description="Calibrated Decision API v1 (/api/v1/decisions)",
            ),
            build_request=_build_decision_v1_request,
            parse_response=_parse_decision_v1_response,
        )
        self.register(
            "ai_jev_v1",
            DecisionCapability(
                protocol="ai_jev_v1",
                endpoint_path="/v1/route",
                supports_calibrated_probabilities=False,
                supports_structured_questions=True,
                supports_web_search=False,
                requires_api_key=False,
                allows_loopback_http=True,
                description="TypeSafe AI Jev semantic router adapter (/v1/route)",
            ),
            build_request=_build_ai_jev_v1_request,
            parse_response=_parse_ai_jev_v1_response,
        )
        self.register(
            "systemone_v1",
            DecisionCapability(
                protocol="systemone_v1",
                endpoint_path="/v1/systemone",
                supports_calibrated_probabilities=False,
                supports_structured_questions=True,
                supports_web_search=False,
                requires_api_key=True,
                allows_loopback_http=True,
                description="System One structured router adapter (/v1/systemone)",
            ),
            build_request=_build_systemone_v1_request,
            parse_response=_parse_ai_jev_v1_response,
        )
        self.register(
            "laya_v1",
            DecisionCapability(
                protocol="laya_v1",
                endpoint_path="/v1/chat/completions",
                supports_calibrated_probabilities=False,
                supports_structured_questions=True,
                supports_web_search=False,
                requires_api_key=False,
                allows_loopback_http=True,
                description="LAYA chat completions / JSON mode adapter (/v1/chat/completions)",
            ),
            build_request=_build_laya_v1_request,
            parse_response=_parse_laya_v1_response,
        )
        self.register(
            "openai_chat",
            DecisionCapability(
                protocol="openai_chat",
                endpoint_path="/v1/chat/completions",
                supports_calibrated_probabilities=False,
                supports_structured_questions=True,
                supports_web_search=False,
                requires_api_key=False,
                allows_loopback_http=True,
                description="OpenAI-compatible /v1/chat/completions adapter (uncalibrated advisory)",
            ),
            build_request=_build_openai_chat_request,
            parse_response=_parse_openai_chat_response,
        )
        self.register(
            "ollama_chat",
            DecisionCapability(
                protocol="ollama_chat",
                endpoint_path="/api/chat",
                supports_calibrated_probabilities=False,
                supports_structured_questions=True,
                supports_web_search=False,
                requires_api_key=False,
                allows_loopback_http=True,
                description="Ollama native /api/chat adapter (uncalibrated advisory)",
            ),
            build_request=_build_ollama_chat_request,
            parse_response=_parse_ollama_chat_response,
        )

    def register(
        self,
        protocol: str,
        capability: DecisionCapability,
        *,
        build_request: RequestBuilder | None = None,
        parse_response: ResponseParser | None = None,
    ) -> None:
        norm = str(protocol or "").strip().lower()
        if not norm:
            raise ValueError("protocol must be non-empty")
        if capability.authority_mode != AUTHORITY_MODE:
            raise ValueError(f"Only {AUTHORITY_MODE} capability registrations are allowed")
        if capability.protocol.strip().lower() != norm:
            raise ValueError("capability.protocol must match registered protocol name")
        self._capabilities[norm] = capability
        self._adapters[norm] = (
            build_request or _build_decision_v1_request,
            parse_response or _parse_decision_v1_response,
        )

    def supports(self, protocol: str) -> bool:
        return str(protocol or "").strip().lower() in self._capabilities

    def get(self, protocol: str) -> DecisionCapability:
        norm = str(protocol or "").strip().lower()
        if norm not in self._capabilities:
            raise KeyError(f"Unsupported advisory protocol: {protocol!r}")
        return self._capabilities[norm]

    def adapter_for(self, protocol: str) -> tuple[RequestBuilder, ResponseParser]:
        norm = str(protocol or "").strip().lower()
        if norm not in self._adapters:
            raise KeyError(f"Unsupported advisory protocol: {protocol!r}")
        return self._adapters[norm]

    def protocols(self) -> tuple[str, ...]:
        return tuple(sorted(self._capabilities.keys()))


DEFAULT_PROVIDER_REGISTRY = ProviderRegistry()


def register_provider_protocol(
    protocol: str,
    capability: DecisionCapability,
    *,
    build_request: RequestBuilder | None = None,
    parse_response: ResponseParser | None = None,
) -> None:
    DEFAULT_PROVIDER_REGISTRY.register(
        protocol,
        capability,
        build_request=build_request,
        parse_response=parse_response,
    )


def get_provider_capability(protocol: str) -> DecisionCapability:
    return DEFAULT_PROVIDER_REGISTRY.get(protocol)


def list_provider_protocols() -> tuple[str, ...]:
    return DEFAULT_PROVIDER_REGISTRY.protocols()


__all__ = [
    "AUTHORITY_MODE",
    "DEFAULT_PROVIDER_REGISTRY",
    "DecisionCapability",
    "ProviderCapability",
    "ProviderRegistry",
    "RequestBuilder",
    "ResponseParser",
    "_enrich_uncalibrated_answers",
    "_synthesize_distribution_from_confidence",
    "endpoint_identity_digest",
    "get_provider_capability",
    "list_provider_protocols",
    "register_provider_protocol",
]
