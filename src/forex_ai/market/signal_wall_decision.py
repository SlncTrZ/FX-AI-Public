"""Read-only, evidence-bound protocol-neutral decision review of closed-candle Signal Wall observations.

Not a strategy approval. The decision provider receives bounded, deterministic evidence once per
meaningful fingerprint; no broker-order or control API is reachable here.
"""
from __future__ import annotations

import hashlib
import json
import math
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from forex_ai.advisory.decision_provider import DecisionProviderProtocol, GateUnavailable, review_timeout_kwargs
from forex_ai.journal.db import log_audit_event, session
from forex_ai.market.signal_wall import POLICY as WALL_POLICY

POLICY = "signal-wall-decision-review-v1"
EVENT = "DECISION_SIGNAL_WALL_REVIEW"

D3_POLICY = "signal-wall-d3-review-v1"
D3_EVENT = "SIGNAL_WALL_D3_REVIEW"

VALID_CHOICES = ("BULLISH", "BEARISH", "MIXED", "NO_SIGNAL")
EVENT_KEYS = ("ENG", "PIN", "STAR", "INS", "BOS", "SWP", "FVG")
UTC = timezone.utc


def _parse_with_provenance(document: Any) -> tuple[str, float, float, bool]:
    """Parse decision provider classification response.
    
    Tolerates downstream models without full calibrated distributions (e.g. LAYA
    or uncalibrated router) by synthesizing a valid probability distribution
    from confidence instead of raising INVALID_PROBABILITIES. The final flag
    requires independently supplied confidence and a complete distribution.
    """
    if not isinstance(document, dict):
        raise ValueError("INVALID_RESPONSE")
    candidates = [document]
    for outer in ("answers", "results", "decisions", "data"):
        child = document.get(outer)
        if isinstance(child, dict):
            candidates.append(child)
            for nested in ("answers", "results"):
                if isinstance(child.get(nested), dict):
                    candidates.append(child[nested])
    for container in candidates:
        answer = container.get("signal")
        if not isinstance(answer, dict):
            continue
        choice = answer.get("choice")
        if choice not in VALID_CHOICES:
            raise ValueError("INVALID_CHOICE")

        confidence = answer.get("confidence")
        conf_val = float(confidence) if (
            isinstance(confidence, (int, float)) and math.isfinite(confidence) and 0 <= float(confidence) <= 1
        ) else None
        supplied_confidence = conf_val is not None and type(confidence) in (int, float)

        probs = answer.get("probabilities")
        if isinstance(probs, dict):
            all_present = all(
                k in probs and type(probs[k]) in (int, float) and math.isfinite(probs[k]) and probs[k] >= 0
                for k in VALID_CHOICES
            )
            if all_present:
                values = [float(probs[k]) for k in VALID_CHOICES]
                total = sum(values)
                if math.isfinite(total) and total > 0:
                    probs_norm = {k: float(probs[k]) / total for k in VALID_CHOICES}
                    if probs_norm[choice] + 1e-6 < max(probs_norm.values()):
                        raise ValueError("INVALID_PROBABILITIES")
                    if conf_val is None:
                        conf_val = probs_norm[choice]
                    return choice, round(conf_val, 5), round(probs_norm[choice], 5), supplied_confidence

        # Relaxed parser: synthesize valid probabilities distribution from confidence
        # when downstream model does not supply complete or calibrated probabilities
        if conf_val is None:
            if isinstance(probs, dict) and type(probs.get(choice)) in (int, float) and math.isfinite(probs[choice]) and 0 <= probs[choice] <= 1:
                conf_val = float(probs[choice])
            else:
                conf_val = 0.5

        p_choice = max(conf_val, 0.25)
        rem = (1.0 - p_choice) / (len(VALID_CHOICES) - 1)
        synth_probs = {k: (p_choice if k == choice else rem) for k in VALID_CHOICES}
        return choice, round(conf_val, 5), round(synth_probs[choice], 5), False

    raise ValueError("MISSING_SIGNAL")


def _parse(document: Any) -> tuple[str, float, float]:
    """Return diagnostic display scores, including fallback scores."""
    choice, confidence, probability, _ = _parse_with_provenance(document)
    return choice, confidence, probability


def evidence_packet(wall: dict) -> dict:
    """Only event-direction & context for closed bars, never raw tick/trade data."""
    events = []
    for row in wall["timeframes"]:
        if row["timeframe"] not in ("M1", "M5", "M15", "H1"):
            continue
        for cell in row["cells"]:
            if cell["indicator"] in EVENT_KEYS and cell["state"] in ("BULL", "BEAR"):
                events.append({
                    "tf": row["timeframe"],
                    "signal": cell["indicator"],
                    "direction": cell["state"],
                    "closed_utc": cell["closed_utc"],
                })
    source = {"version": WALL_POLICY, "symbol": wall["symbol"], "events": events[:24]}
    evidence_fp = hashlib.sha256(
        json.dumps(source, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    return {**source, "evidence_fingerprint": evidence_fp}


def observe_review(
    db_path: Path,
    *,
    wall: dict,
    provider: DecisionProviderProtocol | None,
    now_utc: datetime,
    policy: str = POLICY,
    event_type: str = EVENT,
    timeout_override: float | None = None,
) -> dict:
    """Observe and review closed-bar directional events with dual cache lookup support."""
    packet = evidence_packet(wall)
    model_fp = provider.fingerprint if provider else "UNCONFIGURED"

    identity_decision = hashlib.sha256(
        f"{POLICY}:{wall['symbol']}:{packet['evidence_fingerprint']}:{model_fp}".encode()
    ).hexdigest()
    identity_d3 = hashlib.sha256(
        f"{D3_POLICY}:{wall['symbol']}:{packet['evidence_fingerprint']}:{model_fp}".encode()
    ).hexdigest()

    now = now_utc.astimezone(UTC)
    previous = None
    with session(db_path) as con:
        previous = con.execute(
            "SELECT timestamp_utc, payload_json FROM audit_events "
            "WHERE (event_type=? AND entity_id=?) OR (event_type=? AND entity_id=?) "
            "ORDER BY id DESC LIMIT 1",
            (EVENT, identity_decision, D3_EVENT, identity_d3),
        ).fetchone()

    if previous:
        try:
            stored = json.loads(previous["payload_json"])
            age = now - datetime.fromisoformat(stored["observed_at"]).astimezone(UTC)
            if stored.get("status") in ("REVIEWED", "REVIEWED_DECISION", "REVIEWED_D3") or timedelta(0) <= age < timedelta(minutes=15):
                return stored
        except (ValueError, TypeError, KeyError):
            pass

    status, choice, confidence, probability = "INSUFFICIENT_EVENT_EVIDENCE", None, None, None
    if wall.get("market_state") != "ACTIVE":
        status = "MARKET_INACTIVE"
    elif not packet["events"]:
        status = "INSUFFICIENT_EVENT_EVIDENCE"
    elif provider is None:
        status = "D3_UNAVAILABLE" if event_type == D3_EVENT else "DECISION_UNAVAILABLE"
    else:
        try:
            meta = getattr(provider, 'decide_questions_with_meta', None) if timeout_override is not None else None
            decide = meta if callable(meta) else provider.decide_questions
            raw = decide(
                **review_timeout_kwargs(decide, timeout_override),
                state=json.dumps(packet, sort_keys=True, separators=(",", ":")),
                questions={"signal": {
                    "type": "choice",
                    "instructions": (
                        "Classify only supplied, verified CLOSED-candle events for research. "
                        "BULLISH if evidence predominantly supports higher prices, BEARISH "
                        "for lower, MIXED if conflicting, NO_SIGNAL if insufficient. "
                        "Do not infer future bars, news, fills or orders; never approve a trade."
                    ),
                    "criteria": {
                        "BULLISH": "Closed event evidence favors upside",
                        "BEARISH": "Closed event evidence favors downside",
                        "MIXED": "Observed directional evidence conflicts",
                        "NO_SIGNAL": "No conclusive directional event evidence",
                    },
                }},
            )
            if callable(meta):
                raw, _ = raw
            choice, confidence, probability = _parse(raw)
            status = "REVIEWED"
        except (GateUnavailable, ValueError, TypeError):
            status = "D3_UNAVAILABLE" if event_type == D3_EVENT else "DECISION_UNAVAILABLE"

    target_identity = identity_d3 if (event_type == D3_EVENT or policy == D3_POLICY) else identity_decision
    source = "signal_wall_d3_research" if (event_type == D3_EVENT or policy == D3_POLICY) else "signal_wall_decision_review"

    result = {
        "policy_version": policy,
        "symbol": wall["symbol"],
        "evidence_fingerprint": packet["evidence_fingerprint"],
        "model_fingerprint": model_fp,
        "status": status,
        "choice": choice,
        "confidence": confidence,
        "choice_probability": probability,
        "event_count": len(packet["events"]),
        "observed_at": now.isoformat(),
        "diagnostic_only": True,
    }
    log_audit_event(
        db_path,
        event_type=event_type,
        source=source,
        symbol=wall["symbol"],
        entity_id=target_identity,
        payload=result,
    )
    return result


__all__ = [
    "D3_EVENT",
    "D3_POLICY",
    "EVENT",
    "EVENT_KEYS",
    "POLICY",
    "VALID_CHOICES",
    "_parse",
    "evidence_packet",
    "observe_review",
]
