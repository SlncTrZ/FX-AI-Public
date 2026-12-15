"""Protocol-Neutral Decision Provider Architecture & Contracts.

Standardized decision provider supporting D3, AI Jev (TypeSafe AI), LAYA,
and arbitrary semantic routers / decision models with immutable ADVISORY_ONLY authority.
Updated: 2026-11-10 15:00.
"""
from __future__ import annotations

import hashlib
import inspect
import ipaddress
import json
import math
import os
import re
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any, Mapping, Protocol, runtime_checkable
from urllib.parse import urlsplit

import httpx

from forex_ai.advisory.registry import (
    AUTHORITY_MODE,
    DEFAULT_PROVIDER_REGISTRY,
    DecisionCapability,
    ProviderCapability,
    ProviderRegistry,
    endpoint_identity_digest,
    get_provider_capability,
    list_provider_protocols,
    register_provider_protocol,
)
from forex_ai.advisory.usage import measured_usage, provider_usage
from forex_ai.intelligence.sanitization import sanitize_text

UTC = timezone.utc
VERSION = "d3-pre-execution-v2"
DECISION_PATH = "/api/v1/decisions"
EXPECTED_MODEL = "d3:4b"
ADVISORY_CONFIDENCE_REFERENCE = 0.8
MODEL_RE = re.compile(r"^[A-Za-z0-9._:/-]{1,160}$")
REVISION_RE = re.compile(r"^[A-Za-z0-9._:/-]{0,160}$")


def review_timeout_kwargs(method, seconds: float | None) -> dict[str, float]:
    """Support legacy providers without retrying a failed inference."""
    if seconds is not None:
        try:
            inspect.signature(method).bind_partial(timeout_override=seconds)
        except (TypeError, ValueError):
            return {}
        return {"timeout_override": seconds}
    return {}


def observation_model_id() -> str:
    """Resolve the unscoped worker route without constructing a provider."""
    return (os.getenv("DECISION_MODEL_NAME") or os.getenv("ADVISORY_MODEL_NAME")
            or os.getenv("FOREX_AI_SAFETY_GATE_MODEL") or EXPECTED_MODEL).strip()


class GateUnavailable(RuntimeError):
    """Unavailable or unusable decision response. Must fail closed / stay advisory."""


class _ProviderAnswers(dict[str, Any]):
    """Carry transport usage outside the adapter-controlled answer fields."""

    def __init__(self, parsed: dict[str, Any], usage: dict[str, Any]):
        super().__init__(parsed)
        self.usage = usage


@dataclass(frozen=True)
class SafetyVerdict:
    allowed: bool
    reason_code: str
    model_fingerprint: str
    latency_ms: int
    request_digest: str
    confidence: float | None = None
    threshold: float | None = None
    authority: str = AUTHORITY_MODE
    protocol: str = "decision_v1"
    model_revision: str = ""
    endpoint_digest: str = ""

    def __post_init__(self) -> None:
        if self.authority != AUTHORITY_MODE:
            raise ValueError(f"SafetyVerdict authority must equal {AUTHORITY_MODE}")


@runtime_checkable
class DecisionProviderProtocol(Protocol):
    """Protocol-neutral decision provider interface."""

    @property
    def authority(self) -> str: ...

    @property
    def protocol_name(self) -> str: ...

    @property
    def model_name(self) -> str: ...

    @property
    def fingerprint(self) -> str: ...

    @property
    def capability(self) -> DecisionCapability: ...

    def decide_questions(
        self, state: str = "", questions: dict[str, Any] | None = None, **kwargs: Any
    ) -> dict[str, Any]: ...

    def assess_intent_safety(
        self, intent: Any, request: dict[str, Any], context: dict[str, Any] | None = None
    ) -> SafetyVerdict: ...

    def __call__(
        self, intent: Any, request: dict[str, Any], *, context: dict[str, Any] | None = None
    ) -> SafetyVerdict: ...


def _decision_url(
    endpoint: str,
    *,
    protocol: str = "decision_v1",
    registry: ProviderRegistry | None = None,
) -> str:
    """Validate origin against protocol capability; allow loopback HTTP only when adapter permits it."""
    reg = registry or DEFAULT_PROVIDER_REGISTRY
    try:
        cap = reg.get(protocol)
    except KeyError as exc:
        raise GateUnavailable("D3_INVALID_PROTOCOL") from exc

    try:
        parsed = urlsplit(endpoint)
        host = parsed.hostname
    except ValueError as exc:
        raise GateUnavailable("D3_INVALID_ENDPOINT") from exc
    if (
        not host
        or parsed.scheme not in ("http", "https")
        or parsed.username
        or parsed.password
        or parsed.query
        or parsed.fragment
        or parsed.path not in ("", "/", cap.endpoint_path)
    ):
        raise GateUnavailable("D3_INVALID_ENDPOINT")
    if parsed.scheme == "http":
        if host.lower() == "localhost":
            if not cap.allows_loopback_http:
                raise GateUnavailable("D3_HTTP_ENDPOINT_NOT_PRIVATE")
        else:
            try:
                addr = ipaddress.ip_address(host)
            except ValueError as exc:
                raise GateUnavailable("D3_HTTP_REQUIRES_PRIVATE_IP") from exc
            allowed_ip = (
                (addr.is_private or (cap.allows_loopback_http and addr.is_loopback))
                and not addr.is_link_local
                and not addr.is_multicast
                and not addr.is_unspecified
            )
            if not cap.allows_loopback_http and addr.is_loopback:
                allowed_ip = False
            if not allowed_ip:
                raise GateUnavailable("D3_HTTP_ENDPOINT_NOT_PRIVATE")
    origin = f"{parsed.scheme}://{parsed.netloc}"
    return origin + cap.endpoint_path


def _snapshot(intent: Any, request: dict, context: dict | None) -> dict:
    """Strict field allowlist: no account login, broker server or raw payload."""
    # For asynchronous assessments, freeze the intent age at the captured
    # preflight timestamp, not when the observation worker eventually runs.
    captured = (context or {}).get("captured_at_utc")
    try:
        measured_at = datetime.fromisoformat(captured) if isinstance(captured, str) else datetime.now(UTC)
        if measured_at.tzinfo is None:
            raise ValueError("NAIVE_CAPTURE_TIME")
    except ValueError:
        measured_at = datetime.now(UTC)
    fields: dict[str, Any] = {
        "intent_id": intent.intent_id,
        "candidate_id": intent.candidate_id,
        "symbol": intent.symbol,
        "side": intent.side,
        "volume": str(intent.volume),
        "entry": str(intent.entry),
        "stop_loss": str(intent.stop_loss),
        "take_profit": str(intent.take_profit),
        "age_seconds": max(
            0,
            round((measured_at.astimezone(UTC) - intent.created_at_utc.astimezone(UTC)).total_seconds(), 2),
        ),
    }
    safe_request: dict[str, str] = {}
    for key in ("action", "symbol", "type", "volume", "price", "sl", "tp"):
        value = request.get(key)
        if type(value) in (str, int, float, Decimal):
            safe_request[key] = sanitize_text(str(value))[:60]
    fields["order_request"] = safe_request
    safe_market: dict[str, str] = {}
    for key in (
        "strategy_id",
        "tick_age_ms",
        "bid",
        "ask",
        "spread_points",
        "stop_distance_points",
        "target_distance_points",
    ):
        value = (context or {}).get(key)
        if type(value) in (str, int, float):
            safe_market[key] = sanitize_text(str(value))[:75]
    fields["market"] = safe_market
    fields["unavailable_features"] = [
        "verified_red_news",
        "verified_smc_structure",
        "verified_volume_context",
        "verified_multi_timeframe_trend",
    ]
    return fields


def _deterministic_block(intent: Any, request: dict) -> str | None:
    """Non-negotiable pre-model protections; AI ALLOW can never override these."""
    try:
        entry, stop, target, volume = (
            Decimal(str(intent.entry)),
            Decimal(str(intent.stop_loss)),
            Decimal(str(intent.take_profit)),
            Decimal(str(intent.volume)),
        )
        if not all(v.is_finite() and v > 0 for v in (entry, stop, target, volume)):
            return "D3_INVALID_ORDER_VALUES"
        if intent.side == "BUY":
            if not stop < entry < target:
                return "D3_BUY_PROTECTION_CONFLICT"
        elif intent.side == "SELL":
            if not target < entry < stop:
                return "D3_SELL_PROTECTION_CONFLICT"
        else:
            return "D3_INVALID_ORDER_SIDE"
        if request.get("symbol") not in (None, intent.symbol):
            return "D3_ORDER_SYMBOL_MISMATCH"
        for field, intended in (("volume", volume), ("sl", stop), ("tp", target)):
            if field in request and Decimal(str(request[field])) != intended:
                return "D3_ORDER_REQUEST_MISMATCH"
    except (ArithmeticError, ValueError, TypeError):
        return "D3_INVALID_ORDER_VALUES"
    return None


def _answer(document: object) -> dict:
    """D3 responses may wrap answers in results/answers/decisions/questions/data; never infer a choice."""
    if not isinstance(document, dict):
        raise GateUnavailable("D3_INVALID_RESPONSE")
    candidates = [document]
    for name in ("results", "answers", "decisions", "questions", "data"):
        child = document.get(name)
        if isinstance(child, dict):
            candidates.append(child)
            for inner in ("results", "answers", "decisions"):
                if isinstance(child.get(inner), dict):
                    candidates.append(child[inner])
    for item in candidates:
        action = item.get("action")
        if isinstance(action, dict) and isinstance(action.get("choice"), str):
            return action
    raise GateUnavailable("D3_ACTION_MISSING")


def _unit(value: object) -> float | None:
    if not isinstance(value, (float, int)) or isinstance(value, bool):
        return None
    f = float(value)
    return f if math.isfinite(f) and 0 <= f <= 1 else None


def _verdict(document: object) -> tuple[bool, str]:
    action = _answer(document)
    choice = action["choice"]
    if choice not in ("execute", "reject"):
        raise GateUnavailable("D3_UNKNOWN_CHOICE")
    confidence = _unit(action.get("confidence"))
    probabilities = action.get("probabilities")
    if not isinstance(probabilities, dict):
        raise GateUnavailable("D3_PROBABILITIES_MISSING")
    p_execute = _unit(probabilities.get("execute"))
    p_reject = _unit(probabilities.get("reject"))
    if confidence is None or p_execute is None or p_reject is None:
        raise GateUnavailable("D3_INVALID_PROBABILITIES")
    if abs(p_execute + p_reject - 1) > 0.05:
        raise GateUnavailable("D3_PROBABILITIES_INCONSISTENT")
    if choice == "reject":
        return False, "D3_MODEL_REJECT"
    if (
        confidence < ADVISORY_CONFIDENCE_REFERENCE
        or p_execute < ADVISORY_CONFIDENCE_REFERENCE
        or p_execute < p_reject
    ):
        return False, "D3_UNCERTAIN_EXECUTE"
    return True, "D3_EXECUTE_PASS"


def decode_decision_verdict_payload(payload: Mapping[str, Any]) -> dict[str, Any]:
    """Dual-decode legacy AI_SAFETY_GATE_DECISION and neutral ADVISORY_DECISION_ASSESSMENT records."""
    if not isinstance(payload, Mapping):
        raise ValueError("Verdict payload must be a mapping")
    if "suggested_action" in payload or payload.get("schema_version") == "advisory-assessment-v1":
        decision = str(payload.get("suggested_action") or payload.get("status") or "HOLD_ADVISORY")
        return {
            "source_format": "ADVISORY_V1",
            "authority": AUTHORITY_MODE,
            "candidate_id": payload.get("candidate_id"),
            "decision": decision,
            "status": str(payload.get("status") or "AVAILABLE"),
            "reason_code": str(payload.get("reason_code") or "ADVISORY_OBSERVED"),
            "confidence": payload.get("confidence"),
            "threshold": payload.get("threshold"),
            "suggested_multiplier": payload.get("suggested_multiplier"),
            "model_fingerprint": str(payload.get("model_fingerprint") or ""),
            "model_revision": str(payload.get("model_revision") or ""),
            "cutoff_utc": payload.get("cutoff_utc"),
        }
    return {
        "source_format": "LEGACY_D3",
        "authority": AUTHORITY_MODE,
        "candidate_id": payload.get("candidate_id"),
        "decision": str(payload.get("decision") or "UNAVAILABLE"),
        "status": str(payload.get("decision") or "UNAVAILABLE"),
        "reason_code": str(payload.get("reason_code") or ""),
        "confidence": payload.get("confidence"),
        "threshold": payload.get("threshold"),
        "suggested_multiplier": None,
        "model_fingerprint": str(payload.get("model_fingerprint") or ""),
        "model_revision": str(payload.get("model_revision") or ""),
        "cutoff_utc": payload.get("cutoff_utc"),
    }


decode_d3_verdict_payload = decode_decision_verdict_payload


class _TerminalClientError(GateUnavailable):
    """Keep legacy classification for non-candidate callers."""


def _classify_http_status(response: httpx.Response) -> None:
    code = response.status_code
    if 300 <= code < 400:
        raise GateUnavailable("D3_REDIRECT_BLOCKED")
    if code == 400:
        body_lower = response.text[:500].lower()
        if any(tok in body_lower for tok in ("context", "token", "length", "max_tokens", "too long")):
            raise GateUnavailable("D3_PROVIDER_HTTP_400_CONTEXT_LIMIT")
        raise GateUnavailable("D3_PROVIDER_HTTP_400")
    if code in (401, 403):
        raise GateUnavailable("D3_PROVIDER_AUTH_ERROR")
    if code == 429:
        raise GateUnavailable("D3_PROVIDER_RATE_LIMITED")
    if 400 <= code < 500 and code != 408:
        raise _TerminalClientError("D3_PROVIDER_UNAVAILABLE")
    if code >= 400:
        raise GateUnavailable("D3_PROVIDER_UNAVAILABLE")


_FALLBACK_ELIGIBLE_REASONS = frozenset({
    "D3_PROVIDER_TIMEOUT",
    "D3_PROVIDER_RATE_LIMITED",
    "D3_PROVIDER_UNAVAILABLE",
})
_MAX_FALLBACK_PROVIDERS = 4
_MAX_TOTAL_BUDGET_SECONDS = 90.0
_MAX_TIMEOUT_SECONDS = 60.0
_MAX_CONCURRENCY = 8
DEFAULT_MAX_CONCURRENCY = 2
BURST_SHED_REASON = "D3_BURST_SHED"
# Bounded outbound state: the D3 request is a small JSON object. Refuse an
# oversized prompt before any network call instead of paying for it or silently
# truncating evidence.
_MAX_STATE_CHARS = 16000


class UniversalDecisionProvider:
    """Universal protocol-neutral advisory decision provider; immutable ADVISORY_ONLY authority.

    Dynamically loads adapters from ProviderRegistry for D3, AI Jev, LAYA, OpenAI chat, Ollama chat,
    and custom registered protocols.
    """

    def __init__(
        self,
        *,
        endpoint: str,
        model: str = EXPECTED_MODEL,
        api_key: str | None = None,
        timeout_seconds: float = 8,
        protocol: str = "decision_v1",
        model_revision: str = "",
        registry: ProviderRegistry | None = None,
        fallback_providers: tuple[UniversalDecisionProvider, ...] | list[UniversalDecisionProvider] = (),
        total_timeout_budget_seconds: float | None = None,
        max_concurrency: int = DEFAULT_MAX_CONCURRENCY,
        burst_fallback: bool = True,
    ):
        self.registry: ProviderRegistry = registry or DEFAULT_PROVIDER_REGISTRY
        self.protocol = str(protocol or "").strip().lower()
        try:
            self.capability: DecisionCapability = self.registry.get(self.protocol)
        except KeyError as exc:
            raise GateUnavailable("D3_INVALID_PROTOCOL") from exc
        self.endpoint = _decision_url(endpoint, protocol=self.protocol, registry=self.registry)
        if not MODEL_RE.fullmatch(model):
            raise GateUnavailable("D3_INVALID_MODEL")
        if not REVISION_RE.fullmatch(model_revision):
            raise GateUnavailable("D3_INVALID_MODEL_REVISION")
        if not 1 <= timeout_seconds <= _MAX_TIMEOUT_SECONDS:
            raise GateUnavailable("D3_INVALID_TIMEOUT")
        if not isinstance(max_concurrency, int) or isinstance(max_concurrency, bool) or not 1 <= max_concurrency <= _MAX_CONCURRENCY:
            raise GateUnavailable("D3_INVALID_TIMEOUT")
        self.model = model
        self.model_revision = model_revision
        self.timeout_seconds = timeout_seconds
        self._api_key = (
            api_key
            if api_key is not None
            else (
                os.getenv("DECISION_MODEL_KEY")
                or os.getenv("DECISION_MODEL_API_KEY")
                or os.getenv("ADVISORY_API_KEY")
                or os.getenv("OLLAMA_KEY", "")
            )
        )
        if any(ch in self._api_key for ch in "\r\n"):
            raise GateUnavailable("D3_AUTH_NOT_CONFIGURED")
        if self.capability.requires_api_key and not self._api_key:
            raise GateUnavailable("D3_AUTH_NOT_CONFIGURED")
        self.endpoint_digest = endpoint_identity_digest(self.endpoint)
        self.fingerprint = hashlib.sha256(
            f"{VERSION}:{self.protocol}:{self.model}:{self.model_revision}:{self.endpoint_digest}".encode()
        ).hexdigest()[:16]
        seen_identities = {(self.endpoint, self.model, self.protocol)}
        clean_fallbacks: list[UniversalDecisionProvider] = []
        for fb in fallback_providers:
            if not isinstance(fb, UniversalDecisionProvider):
                raise GateUnavailable("D3_INVALID_FALLBACK_PROVIDER")
            ident = (fb.endpoint, fb.model, fb.protocol)
            if ident in seen_identities:
                continue
            seen_identities.add(ident)
            clean_fallbacks.append(fb)
            if len(clean_fallbacks) >= _MAX_FALLBACK_PROVIDERS:
                break
        self.fallback_providers: tuple[UniversalDecisionProvider, ...] = tuple(clean_fallbacks)
        self.max_concurrency = max_concurrency
        self.burst_fallback = bool(burst_fallback)
        self._shed_guard = threading.BoundedSemaphore(max_concurrency)
        self._telemetry_lock = threading.Lock()
        if total_timeout_budget_seconds is None:
            raw_budget = float(timeout_seconds) + sum(float(fb.timeout_seconds) for fb in self.fallback_providers)
            self.total_timeout_budget_seconds = min(_MAX_TOTAL_BUDGET_SECONDS, raw_budget)
        else:
            if not 1 <= float(total_timeout_budget_seconds) <= _MAX_TOTAL_BUDGET_SECONDS:
                raise GateUnavailable("D3_INVALID_TIMEOUT")
            self.total_timeout_budget_seconds = float(total_timeout_budget_seconds)
        self.last_used_model: str = self.model
        self.last_used_protocol: str = self.protocol
        self.last_used_fingerprint: str = self.fingerprint
        self.last_used_revision: str = self.model_revision
        self.last_used_endpoint_digest: str = self.endpoint_digest
        self.last_fallback_used: bool = False
        self.last_fallback_reason: str = ""

    @property
    def authority(self) -> str:
        return AUTHORITY_MODE

    @property
    def protocol_name(self) -> str:
        return self.protocol

    @property
    def model_name(self) -> str:
        return self.model

    @classmethod
    def from_environment(
        cls,
        *,
        registry: ProviderRegistry | None = None,
        prefix: str = "",
        extra_fallbacks: tuple["UniversalDecisionProvider", ...] | list["UniversalDecisionProvider"] = (),
    ) -> UniversalDecisionProvider:
        scope = str(prefix or "").upper()

        def _env(name: str) -> str | None:
            if scope:
                scoped = os.getenv(scope + name)
                if scoped is not None and str(scoped).strip():
                    return scoped
            return os.getenv(name)
        endpoint = (
            _env("DECISION_MODEL_URL")
            or os.getenv("ADVISORY_ENDPOINT_URL")
            or os.getenv("FOREX_AI_SAFETY_GATE_URL")
            or ""
        ).strip()
        if not endpoint:
            raise GateUnavailable("D3_ENDPOINT_NOT_CONFIGURED")
        protocol = (
            _env("DECISION_PROVIDER_TYPE")
            or _env("DECISION_MODEL_PROTOCOL")
            or os.getenv("ADVISORY_PROTOCOL")
            or "decision_v1"
        ).strip().lower()
        model = (
            _env("DECISION_MODEL_NAME")
            or os.getenv("ADVISORY_MODEL_NAME")
            or os.getenv("FOREX_AI_SAFETY_GATE_MODEL")
            or EXPECTED_MODEL
        ).strip()
        model_revision = (
            _env("DECISION_MODEL_REVISION")
            or os.getenv("ADVISORY_MODEL_REVISION")
            or ""
        ).strip()
        try:
            timeout = float(
                _env("DECISION_MODEL_TIMEOUT_SECONDS")
                or os.getenv("FOREX_AI_SAFETY_GATE_TIMEOUT_SECONDS", "8")
            )
        except ValueError as exc:
            raise GateUnavailable("D3_INVALID_TIMEOUT") from exc
        api_key = (
            _env("DECISION_MODEL_KEY")
            or _env("DECISION_MODEL_API_KEY")
            or os.getenv("ADVISORY_API_KEY")
            or os.getenv("OLLAMA_KEY")
        )
        fallbacks: list[UniversalDecisionProvider] = []
        for suffix in ("", "2"):
            fb_endpoint = (
                _env(f"DECISION_FALLBACK{suffix}_MODEL_URL")
                or ("" if suffix else os.getenv("ADVISORY_FALLBACK_ENDPOINT_URL"))
                or ("" if suffix else os.getenv("FOREX_AI_SAFETY_GATE_FALLBACK_URL"))
                or ""
            ).strip()
            fb_model = (
                _env(f"DECISION_FALLBACK{suffix}_MODEL_NAME")
                or ("" if suffix else os.getenv("FOREX_AI_SAFETY_GATE_FALLBACK_MODEL"))
                or ""
            ).strip()
            fb_protocol = (
                _env(f"DECISION_FALLBACK{suffix}_PROVIDER_TYPE")
                or _env(f"DECISION_FALLBACK{suffix}_MODEL_PROTOCOL")
                or protocol
            ).strip().lower()
            if not (fb_endpoint or fb_model):
                continue
            resolved_fb_endpoint = fb_endpoint or endpoint
            resolved_fb_model = fb_model or model
            if (resolved_fb_endpoint, resolved_fb_model, fb_protocol) == (endpoint, model, protocol):
                continue
            fb_revision = (_env(f"DECISION_FALLBACK{suffix}_MODEL_REVISION") or "").strip()
            fb_key = (
                _env(f"DECISION_FALLBACK{suffix}_MODEL_KEY")
                or _env(f"DECISION_FALLBACK{suffix}_API_KEY")
                or (api_key if resolved_fb_endpoint == endpoint else "")
            )
            try:
                fb_timeout = float(_env(f"DECISION_FALLBACK{suffix}_TIMEOUT_SECONDS") or timeout)
            except ValueError as exc:
                raise GateUnavailable("D3_INVALID_TIMEOUT") from exc
            fallbacks.append(
                cls(
                    endpoint=resolved_fb_endpoint,
                    model=resolved_fb_model,
                    api_key=fb_key,
                    timeout_seconds=fb_timeout,
                    protocol=fb_protocol,
                    model_revision=fb_revision,
                    registry=registry,
                )
            )
        raw_budget = _env("DECISION_TOTAL_TIMEOUT_BUDGET_SECONDS")
        total_budget: float | None = None
        if raw_budget is not None and raw_budget.strip():
            try:
                total_budget = float(raw_budget)
            except ValueError as exc:
                raise GateUnavailable("D3_INVALID_TIMEOUT") from exc
        try:
            max_concurrency = int(_env("DECISION_MAX_CONCURRENCY") or DEFAULT_MAX_CONCURRENCY)
        except ValueError as exc:
            raise GateUnavailable("D3_INVALID_TIMEOUT") from exc
        raw_burst = (_env("DECISION_BURST_FALLBACK") or "1").strip().lower()
        burst_fallback = raw_burst not in ("0", "false", "no", "off")
        for extra in extra_fallbacks:
            if not isinstance(extra, UniversalDecisionProvider):
                raise GateUnavailable("D3_INVALID_FALLBACK_PROVIDER")
            fallbacks.append(extra)
        return cls(
            endpoint=endpoint,
            model=model,
            api_key=api_key,
            timeout_seconds=timeout,
            protocol=protocol,
            model_revision=model_revision,
            registry=registry,
            fallback_providers=tuple(fallbacks),
            total_timeout_budget_seconds=total_budget,
            max_concurrency=max_concurrency,
            burst_fallback=burst_fallback,
        )

    def _headers(self) -> dict[str, str]:
        headers = {"Content-Type": "application/json"}
        if self._api_key:
            headers["Authorization"] = "Bearer " + self._api_key
        return headers

    def _record_used_provider(
        self,
        provider: UniversalDecisionProvider,
        *,
        fallback_used: bool,
        fallback_reason: str,
    ) -> dict[str, Any]:
        meta = {
            "model_fingerprint": provider.fingerprint,
            "fallback_used": bool(fallback_used),
            "fallback_reason": str(fallback_reason or ""),
            "model": provider.model,
            "protocol": provider.protocol,
            "revision": provider.model_revision,
            "endpoint_digest": provider.endpoint_digest,
        }
        with self._telemetry_lock:
            self.last_used_model = meta["model"]
            self.last_used_protocol = meta["protocol"]
            self.last_used_fingerprint = meta["model_fingerprint"]
            self.last_used_revision = meta["revision"]
            self.last_used_endpoint_digest = meta["endpoint_digest"]
            self.last_fallback_used = meta["fallback_used"]
            self.last_fallback_reason = meta["fallback_reason"]
        return meta

    def _post_questions(
        self,
        safe_state: str,
        q_dict: dict[str, Any],
        *,
        timeout_override: float | None = None,
    ) -> dict[str, Any]:
        build_req, parse_resp = self.registry.adapter_for(self.protocol)
        payload = build_req(self.model, safe_state, q_dict)
        eff_timeout = (
            float(self.timeout_seconds)
            if timeout_override is None
            else max(1.0, min(float(self.timeout_seconds), float(timeout_override)))
        )
        try:
            with httpx.Client(
                timeout=httpx.Timeout(eff_timeout, connect=min(2.0, eff_timeout)),
                follow_redirects=False,
                trust_env=False,
            ) as client:
                response = client.post(
                    self.endpoint,
                    json=payload,
                    headers=self._headers(),
                )
                _classify_http_status(response)
                if len(response.content) > 65536:
                    raise GateUnavailable("D3_RESPONSE_TOO_LARGE")
                raw = response.json()
                if not isinstance(raw, dict):
                    raise GateUnavailable("D3_INVALID_RESPONSE")
                usage = provider_usage(raw, protocol=self.protocol)
                parsed = parse_resp(raw, q_dict)
                if not isinstance(parsed, dict):
                    raise GateUnavailable("D3_INVALID_RESPONSE")
                return _ProviderAnswers(parsed, usage)
        except GateUnavailable:
            raise
        except httpx.TimeoutException as exc:
            raise GateUnavailable("D3_PROVIDER_TIMEOUT") from exc
        except (httpx.HTTPError, ValueError, TypeError, KeyError) as exc:
            raise GateUnavailable("D3_PROVIDER_UNAVAILABLE") from exc

    def decide_questions_with_meta(
        self,
        state: str = "",
        questions: dict[str, Any] | None = None,
        **kwargs: Any,
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        """Thread-safe decision call returning (parsed_answers, per_call_provider_meta)."""
        if not state and "state" in kwargs:
            state = kwargs["state"]
        q_dict: dict[str, Any] = questions if questions is not None else (kwargs.get("questions") or {})
        safe_state = sanitize_text(str(state))
        if len(safe_state) > _MAX_STATE_CHARS:
            raise GateUnavailable("D3_INPUT_TOO_LARGE")
        required_protocol = kwargs.get("required_protocol")
        skip_primary = bool(required_protocol and self.protocol != required_protocol)
        compatible_fallback = any(not required_protocol or fb.protocol == required_protocol
                                  for fb in self.fallback_providers)
        if skip_primary and not compatible_fallback:
            raise GateUnavailable("CONFIDENCE_PROVENANCE_UNAVAILABLE")
        override = kwargs.get("timeout_override")
        budget = self.total_timeout_budget_seconds
        if override is not None:
            budget = min(budget, max(1.0, float(override)))
        deadline = time.monotonic() + budget
        timeout = min(self.timeout_seconds, budget)
        acquired = self._shed_guard.acquire(blocking=False)
        if not acquired:
            if self.burst_fallback and compatible_fallback and not skip_primary:
                return self._run_fallback_chain_with_meta(
                    safe_state, q_dict, BURST_SHED_REASON, deadline, required_protocol=required_protocol
                )
            rem = deadline - time.monotonic()
            if rem < 1.0 or not self._shed_guard.acquire(timeout=max(0.1, min(budget, rem))):
                raise GateUnavailable("D3_PROVIDER_TIMEOUT")
            timeout = min(timeout, deadline - time.monotonic())
        try:
            if timeout < 1.0:
                raise GateUnavailable("D3_PROVIDER_TIMEOUT")
            if skip_primary:
                return self._run_fallback_chain_with_meta(
                    safe_state, q_dict, "CONFIDENCE_PROVENANCE_UNAVAILABLE", deadline,
                    required_protocol=required_protocol,
                )
            parsed = self._post_questions(safe_state, q_dict, timeout_override=timeout)
            meta = self._record_used_provider(self, fallback_used=False, fallback_reason="")
            return dict(parsed), {**meta, **getattr(parsed, "usage", measured_usage({}))}
        except GateUnavailable as primary_exc:
            if required_protocol and isinstance(primary_exc, _TerminalClientError):
                raise GateUnavailable("D3_PROVIDER_CLIENT_ERROR") from primary_exc
            reason = str(primary_exc)
            if skip_primary or reason not in _FALLBACK_ELIGIBLE_REASONS or not compatible_fallback:
                raise
            return self._run_fallback_chain_with_meta(safe_state, q_dict, reason, deadline, primary_exc, required_protocol=required_protocol)
        finally:
            self._shed_guard.release()

    def decide_questions(
        self,
        state: str = "",
        questions: dict[str, Any] | None = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        """Protocol-neutral advisory classification transport.

        Never executes broker orders. Sanitizes outbound state strings, enforces response size
        and redirect blocks, and translates transport/HTTP errors without leaking URLs or secrets.
        """
        parsed, _ = self.decide_questions_with_meta(state=state, questions=questions, **kwargs)
        return parsed

    def _run_fallback_chain(
        self,
        safe_state: str,
        q_dict: dict[str, Any],
        reason: str,
        deadline: float,
        last_exc: GateUnavailable | None = None,
    ) -> dict[str, Any]:
        parsed, _ = self._run_fallback_chain_with_meta(safe_state, q_dict, reason, deadline, last_exc)
        return parsed

    def _run_fallback_chain_with_meta(
        self,
        safe_state: str,
        q_dict: dict[str, Any],
        reason: str,
        deadline: float,
        last_exc: GateUnavailable | None = None,
        *, required_protocol: str | None = None,
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        for fb in self.fallback_providers:
            if required_protocol and fb.protocol != required_protocol:
                continue
            remaining = min(self.total_timeout_budget_seconds, deadline - time.monotonic())
            if remaining < 1.0:
                if last_exc is not None:
                    raise last_exc
                raise GateUnavailable("D3_PROVIDER_TIMEOUT")
            try:
                parsed = fb._post_questions(safe_state, q_dict, timeout_override=remaining)
                meta = self._record_used_provider(fb, fallback_used=True, fallback_reason=reason)
                return dict(parsed), {**meta, **getattr(parsed, "usage", measured_usage({}))}
            except GateUnavailable as fb_exc:
                if required_protocol and isinstance(fb_exc, _TerminalClientError):
                    raise GateUnavailable("D3_PROVIDER_CLIENT_ERROR") from fb_exc
                last_exc = fb_exc
                if str(fb_exc) not in _FALLBACK_ELIGIBLE_REASONS:
                    raise
        if last_exc is not None:
            raise last_exc
        raise GateUnavailable("D3_PROVIDER_UNAVAILABLE")

    def assess_intent_safety(
        self,
        intent: Any,
        request: dict[str, Any],
        context: dict[str, Any] | None = None,
    ) -> SafetyVerdict:
        """Classify order intent safety according to DecisionProviderProtocol."""
        return self(intent, request, context=context)

    def __call__(
        self,
        intent: Any,
        request: dict[str, Any],
        *args: Any,
        context: dict[str, Any] | None = None,
        **kwargs: Any,
    ) -> SafetyVerdict:
        ctx = context
        if ctx is None and args:
            ctx = args[0]
        elif ctx is None and "context" in kwargs:
            ctx = kwargs["context"]

        state = _snapshot(intent, request, ctx)
        raw_state = json.dumps(state, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        digest = hashlib.sha256(raw_state.encode()).hexdigest()
        violation = _deterministic_block(intent, request)
        if violation:
            return SafetyVerdict(
                allowed=False,
                reason_code=violation,
                model_fingerprint=self.fingerprint,
                latency_ms=0,
                request_digest=digest,
                authority=AUTHORITY_MODE,
                protocol=self.protocol,
                model_revision=self.model_revision,
                endpoint_digest=self.endpoint_digest,
            )
        if not self.capability.supports_calibrated_probabilities:
            return SafetyVerdict(
                allowed=False,
                reason_code="D3_UNCALIBRATED_PROVIDER",
                model_fingerprint=self.fingerprint,
                latency_ms=0,
                request_digest=digest,
                authority=AUTHORITY_MODE,
                protocol=self.protocol,
                model_revision=self.model_revision,
                endpoint_digest=self.endpoint_digest,
            )
        questions = {
            "action": {
                "type": "choice",
                "instructions": (
                    "Pre-execution risk classification on supplied verified facts only. "
                    "Choose reject for inconsistent BUY/SELL protection, invalid values, "
                    "stale tick, excessive spread, or a known material conflict. "
                    "Choose execute only if no material blocker is evident. "
                    "Do not infer news, trend, SMC or volume that were not supplied. "
                    "This is advisory, never permission to bypass broker risk checks."
                ),
                "criteria": {
                    "execute": "No identified material safety conflict in provided facts",
                    "reject": "Detected material safety conflict or unacceptable uncertainty",
                },
            },
            "safety_score": {
                "type": "score",
                "instructions": "Grade only the safety evidenced by supplied facts.",
                "criteria": ["Danger", "Caution", "Safe"],
            },
        }
        start = time.monotonic()
        data = self.decide_questions(state=raw_state, questions=questions)
        allowed, reason = _verdict(data)
        return SafetyVerdict(
            allowed=allowed,
            reason_code=reason,
            model_fingerprint=self.last_used_fingerprint,
            latency_ms=int((time.monotonic() - start) * 1000),
            request_digest=digest,
            confidence=_unit(_answer(data).get("confidence")),
            threshold=ADVISORY_CONFIDENCE_REFERENCE,
            authority=AUTHORITY_MODE,
            protocol=self.last_used_protocol,
            model_revision=self.last_used_revision,
            endpoint_digest=self.last_used_endpoint_digest,
        )


def load_decision_provider(
    registry: ProviderRegistry | None = None, **kwargs: Any
) -> DecisionProviderProtocol | None:
    """Factory function for DecisionProviderProtocol with graceful fallback.

    Returns None if configuration is missing, incomplete or fails to validate.
    """
    reg = registry or DEFAULT_PROVIDER_REGISTRY
    if kwargs:
        try:
            return UniversalDecisionProvider(registry=reg, **kwargs)
        except Exception:
            return None
    try:
        return UniversalDecisionProvider.from_environment(registry=reg)
    except Exception:
        return None


def public_decision_status(*, registry: ProviderRegistry | None = None) -> dict[str, Any]:
    """Return sanitized configuration status; never leaks endpoint URLs or credentials."""
    reg = registry or DEFAULT_PROVIDER_REGISTRY
    try:
        gate = UniversalDecisionProvider.from_environment(registry=reg)
        return {
            "state": "CONFIGURED",
            "reason": "ENDPOINT_CONFIGURED_NOT_LIVE_VERIFIED",
            "authority": AUTHORITY_MODE,
            "execution_advisory_only": True,
            "protocol": gate.protocol,
            "model": gate.model,
            "model_revision": gate.model_revision,
            "model_fingerprint": gate.fingerprint,
            "endpoint_digest": gate.endpoint_digest,
            "capabilities": gate.capability.to_public_dict(),
        }
    except GateUnavailable as exc:
        protocol = (
            os.getenv("DECISION_PROVIDER_TYPE")
            or os.getenv("DECISION_MODEL_PROTOCOL")
            or os.getenv("ADVISORY_PROTOCOL")
            or "decision_v1"
        ).strip().lower()
        model = (
            os.getenv("DECISION_MODEL_NAME")
            or os.getenv("ADVISORY_MODEL_NAME")
            or os.getenv("FOREX_AI_SAFETY_GATE_MODEL")
            or EXPECTED_MODEL
        ).strip()
        model_revision = (
            os.getenv("DECISION_MODEL_REVISION")
            or os.getenv("ADVISORY_MODEL_REVISION")
            or ""
        ).strip()
        cap_dict = reg.get(protocol).to_public_dict() if reg.supports(protocol) else {}
        return {
            "state": "UNAVAILABLE",
            "reason": str(exc),
            "authority": AUTHORITY_MODE,
            "execution_advisory_only": True,
            "protocol": protocol,
            "model": model,
            "model_revision": model_revision,
            "model_fingerprint": "",
            "endpoint_digest": "",
            "capabilities": cap_dict,
        }


# Backward-compatibility aliases
D3DecisionSafetyGate = UniversalDecisionProvider
OllamaSafetyGate = UniversalDecisionProvider
AdvisoryDecisionGate = UniversalDecisionProvider
DecisionProvider = UniversalDecisionProvider
DecisionAssessment = SafetyVerdict
DecisionUnavailable = GateUnavailable
public_advisory_status = public_decision_status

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
    "get_provider_capability",
    "list_provider_protocols",
    "load_decision_provider",
    "public_advisory_status",
    "public_decision_status",
    "register_provider_protocol",
]
