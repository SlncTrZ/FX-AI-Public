"""Pass 1 (news direction/impact) runner independent of any chat daemon.

Wing: macro | Topic: pass1_runner | Updated: 2026-12-04 09:25
"""
from __future__ import annotations

from datetime import UTC, datetime
import json
import logging
import time
from typing import Any

from forex_ai.journal.db import log_audit_event
from forex_ai.macro.observation_symbols import MACRO_SYMBOLS
from forex_ai.macro.two_pass import (
    EVENT_MACRO_SIGNAL,
    evaluate_pass1_gate,
    normalize_direction,
    to_probability,
)
from forex_ai.macro.two_phase import PASS1_ATTEMPT_LIMIT, TwoPhaseMacroFlowStore

logger = logging.getLogger(__name__)

POLICY_VERSION = "macro-news-ingest-v2"
EVENT_NEWS_RELEVANCE = "NEWS_D3_RELEVANCE"

QUESTIONS: dict[str, Any] = {
    "eur_relevance": {
        "type": "score",
        "instructions": "Rate EURUSD relevance: 0=none, 1=indirect, 2=direct impact",
        "criteria": ["none", "indirect", "direct"],
    },
    "eur_bias": {
        "type": "choice", "instructions": "Expected EURUSD direction from this news",
        "criteria": {"BUY": "Euro strengthens against USD", "SELL": "Euro weakens against USD", "NONE": "No clear bias"},
    },
    "xau_relevance": {
        "type": "score",
        "instructions": "Rate market relevance for Gold (XAUUSD): 0=none/noise, 1=indirect link, 2=direct strong market impact",
        "criteria": ["none", "indirect", "direct"],
    },
    "xau_bias": {
        "type": "choice",
        "instructions": "Expected Gold (XAUUSD) trade direction from this news",
        "criteria": {
            "BUY": "Bullish for Gold / safe-haven surge",
            "SELL": "Bearish for Gold / USD strength",
            "NONE": "No clear directional bias or negligible impact",
        },
    },
    "btc_relevance": {
        "type": "score",
        "instructions": "Rate market relevance for Bitcoin (BTCUSD): 0=none/noise, 1=indirect link, 2=direct strong market impact",
        "criteria": ["none", "indirect", "direct"],
    },
    "btc_bias": {
        "type": "choice",
        "instructions": "Expected Bitcoin (BTCUSD) trade direction from this news",
        "criteria": {
            "BUY": "Bullish for Bitcoin / risk-on",
            "SELL": "Bearish for Bitcoin / risk-off selling",
            "NONE": "No clear directional bias or negligible impact",
        },
    },
}


def _unavailable(model_fp: str, status: str, latency_ms: int = 0) -> dict[str, Any]:
    result = parse_d3_results({})
    for decision in result["pass1"].values():
        decision["reason"] = "D3_UNAVAILABLE"
    return {
        **result, "model_fingerprint": model_fp,
        "status": status, "latency_ms": latency_ms,
    }


def parse_d3_results(doc: dict) -> dict[str, Any]:
    answers = doc.get("answers", {}) if isinstance(doc, dict) else {}
    if not isinstance(answers, dict):
        answers = {}

    def get_score(ans: Any) -> float | None:
        if not isinstance(ans, dict):
            return None
        direct_impact = to_probability(ans.get("impact_score"))
        if direct_impact is not None:
            return direct_impact
        if ans.get("type") != "score":
            return None
        probs = ans.get("probabilities")
        if isinstance(probs, dict):
            p0 = to_probability(probs.get("0"))
            p1 = to_probability(probs.get("1"))
            p2 = to_probability(probs.get("2"))
            if p0 is not None and p1 is not None and p2 is not None and abs((p0 + p1 + p2) - 1.0) <= 0.05:
                return max(0.0, min(1.0, (p1 + 2.0 * p2) / 2.0))
        score = ans.get("score")
        if isinstance(score, (int, float)) and not isinstance(score, bool):
            val = float(score) / 2.0
            if 0.0 <= val <= 1.0:
                return val
        return None

    def get_choice_and_conf(ans: Any) -> tuple[str, float | None, str | None]:
        if not isinstance(ans, dict):
            return "NONE", None, None
        direction = normalize_direction(ans.get("choice"))
        conf = to_probability(ans.get("confidence"))
        if conf is not None:
            return direction, conf, "provider-confidence-v1"
        if ans.get("confidence") is None and isinstance(ans.get("probabilities"), dict):
            raw_choice = str(ans.get("choice") or "")
            probabilities = ans["probabilities"]
            conf = to_probability(probabilities.get(raw_choice, probabilities.get(direction)))
            if conf is not None:
                return direction, conf, "provider-distribution-v1"
        return direction, None, None

    fields = {}
    decisions = {}
    legacy_bias = {"BUY": "BULLISH", "SELL": "BEARISH", "NONE": "NEUTRAL"}
    for key, asset in MACRO_SYMBOLS.items():
        rel = get_score(answers.get(f"{key}_relevance"))
        direction, conf, origin = get_choice_and_conf(answers.get(f"{key}_bias"))
        passed, reason = evaluate_pass1_gate(direction=direction, impact_score=rel, direction_confidence=conf)
        fields.update({f"{key}_relevance": rel or 0.0, f"{key}_bias": legacy_bias[direction],
                       f"{key}_direction": direction, f"{key}_direction_confidence": conf})
        decisions[key] = dict(asset=asset, direction=direction, impact_score=rel,
                              direction_confidence=conf, confidence_origin=origin, passed=passed, reason=reason)
    impact_score = max(d["impact_score"] or 0.0 for d in decisions.values())
    if impact_score >= 0.75:
        level = "CRITICAL"
    elif impact_score >= 0.50:
        level = "HIGH"
    elif impact_score >= 0.25:
        level = "MEDIUM"
    elif impact_score > 0.0:
        level = "LOW"
    else:
        level = "NO_IMPACT"
    return {
        **fields,
        "impact_score": impact_score,
        "impact_level": level,
        "is_tradable": any(d["passed"] for d in decisions.values()),
        "pass1": decisions,
    }


def evaluate_news(provider: Any, text: str, source_title: str) -> dict[str, Any]:
    model_fp = getattr(provider, "fingerprint", "UNCONFIGURED") if provider else "UNCONFIGURED"
    if provider is None:
        return _unavailable(model_fp, "D3_UNAVAILABLE")
    started = time.monotonic()
    state = json.dumps({"news_source": source_title, "news_content": text}, ensure_ascii=False)
    try:
        with_meta = getattr(provider, "decide_questions_with_meta", None)
        if callable(with_meta):
            raw_res, call_meta = with_meta(state=state, questions=QUESTIONS)
        else:
            raw_res = provider.decide_questions(state=state, questions=QUESTIONS)
            call_meta = {
                "model_fingerprint": getattr(provider, "last_used_fingerprint", model_fp),
                "fallback_used": bool(getattr(provider, "last_fallback_used", False)),
                "fallback_reason": str(getattr(provider, "last_fallback_reason", "")),
            }
        parsed = parse_d3_results(raw_res)
        parsed["latency_ms"] = int((time.monotonic() - started) * 1000)
        parsed["model_fingerprint"] = call_meta.get("model_fingerprint", model_fp)
        parsed["fallback_used"] = bool(call_meta.get("fallback_used", False))
        parsed["fallback_reason"] = str(call_meta.get("fallback_reason", ""))[:80]
        parsed["status"] = "REVIEWED"
        return parsed
    except Exception as exc:  # provider failures are telemetry, never ENTRY authority
        logger.error("Pass 1 decision error: %s", type(exc).__name__)
        return _unavailable(model_fp, "D3_ERROR", int((time.monotonic() - started) * 1000))


def run_cycle(db_path: Any, provider: Any, *, now: datetime | None = None) -> int:
    """Process due PENDING news exactly through the existing claim/attempt flow."""
    store = TwoPhaseMacroFlowStore(db_path)
    moment = (now or datetime.now(UTC)).astimezone(UTC)
    processed = 0
    for news_id in store.due_pass1(moment):
        pending = store.claim_pass1(news_id, moment)
        if pending is None:
            continue
        pub_dt = datetime.fromisoformat(pending["published_at_utc"])
        ingested_at = datetime.fromisoformat(pending["first_ingested_at_utc"])
        source_title = str(pending["source_title"] or "fx_news")
        eval_result = evaluate_news(provider, str(pending["text"]), source_title)
        status = str(eval_result.get("status", "REVIEWED"))
        if status in ("D3_UNAVAILABLE", "D3_ERROR") and pending["attempts"] + 1 < PASS1_ATTEMPT_LIMIT:
            continue
        headline = str(pending.get("text") or "")[:220]
        model_fp = str(eval_result.get("model_fingerprint", ""))
        latency_ms = int(eval_result.get("latency_ms", 0) or 0)
        pass1_map = eval_result.get("pass1") or {}
        for key, asset in MACRO_SYMBOLS.items():
            p1 = pass1_map.get(key) or {}
            store.record_pass1_asset(
                news_id=news_id, asset=asset, published_at_utc=pub_dt,
                ingested_at_utc=ingested_at, headline=headline, source_title=source_title,
                direction=str(p1.get("direction") or "NONE"),
                impact_score=p1.get("impact_score"),
                direction_confidence=p1.get("direction_confidence"),
                confidence_origin=p1.get("confidence_origin"),
                status=status, passed=bool(p1.get("passed")) and status == "REVIEWED",
                reason=str(p1.get("reason") or status), model_fingerprint=model_fp,
                latency_ms=latency_ms, source="fx_news",
            )
        rel_out = {key: eval_result.get(f"{key}_relevance") if status == "REVIEWED" else None for key in MACRO_SYMBOLS}
        log_audit_event(
            db_path, event_type=EVENT_NEWS_RELEVANCE, source="fx_news", symbol="MACRO",
            entity_id=str(pending["content_hash"]),
            payload={
                "policy_version": "news-relevance-v2", "news_id": news_id,
                "fingerprint": pending["content_hash"], "model_fingerprint": model_fp,
                "fallback_used": bool(eval_result.get("fallback_used", False)),
                "fallback_reason": str(eval_result.get("fallback_reason") or "")[:80],
                "translation_status": "DISABLED", "translation_model": "NONE",
                "translation_fallback_used": False, "translation_chunks": 0,
                "translation_latency_ms": 0,
                "status": "REVIEWED" if status == "REVIEWED" else "D3_UNAVAILABLE",
                "headline": headline, "source": source_title[:80],
                "published_at": pub_dt.isoformat(), "reviewed_at": moment.isoformat(),
                "relevance": rel_out, "pass1": pass1_map, "latency_ms": latency_ms,
                "diagnostic_only": True,
            },
        )
        log_audit_event(
            db_path, event_type=EVENT_MACRO_SIGNAL, source="fx_news", symbol="MACRO",
            entity_id=str(pending["content_hash"]),
            payload={
                "policy_version": POLICY_VERSION, "news_id": news_id,
                "content_hash": pending["content_hash"], "source_id": pending.get("source_id"),
                "external_id": pending.get("external_id"),
                "chat_id": pending.get("chat_id"), "chat_title": source_title,
                "telegram_message_id": pending.get("msg_id"),
                "published_at_utc": pub_dt.isoformat(), "ingested_at_utc": ingested_at.isoformat(),
                "text": pending["text"], "original_text": pending["text"],
                "translation_status": "DISABLED", "translation_model": "NONE",
                "translation_fallback_used": False, "translation_chunks": 0,
                "translation_latency_ms": 0, "analysis": eval_result,
            },
        )
        store.finish_pass1(news_id)
        processed += 1
    return processed
