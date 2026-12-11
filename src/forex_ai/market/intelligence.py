"""Read-only per-symbol closed-H1 intelligence, independent of candidate scans.

No owner-control, execution, order or risk imports. Audit is the only side effect.
"""
from __future__ import annotations

import hashlib
import json
import time
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable

from forex_ai.advisory.decision_provider import DecisionProviderProtocol, GateUnavailable
from forex_ai.advisory.regime_router import (POLICY_VERSION, REGIME_CONFIDENCE_FLOOR,
    _decision, _model_choice_detail, quant_features)
from forex_ai.integration.adapters import raw_tick_time_msc, timeframe_snapshot
from forex_ai.journal.db import log_audit_event, session
from forex_ai.runtime.market_schedule import new_entries_allowed
from forex_ai.strategy.contracts import MarketSnapshot, TimeframeSnapshot, fingerprint

UTC = timezone.utc
EVENT = "MARKET_INTELLIGENCE_OBSERVATION"
DECISION_EVENT = "MARKET_INTELLIGENCE_DECISION"
SOURCE = "market_intelligence_h1"
MAX_TICK_AGE = 15
RETRY_SECONDS = 300
D3_OBSERVATION_TTL = 1800  # Bound inference when H1 Quant is uncertain.


def _closed_h1(rows: Iterable[dict], now: datetime) -> TimeframeSnapshot:
    """MT5 bar.time is bar OPEN, and some off-session requests omit a forming bar."""
    ordered = sorted(rows, key=lambda x: int(x["time"]))
    tf = timeframe_snapshot("H1", ordered)
    if tf.current_bar and tf.current_bar.time_utc + timedelta(hours=1) <= now:
        tf = TimeframeSnapshot("H1", (*tf.closed_bars, tf.current_bar))
    return tf


def _audit_observation(db_path: Path, response: dict[str, Any], now: datetime) -> dict[str, Any]:
    """A fresh broker observation each one-minute bucket, even on D3 cache hit.

    Unlike the immutable D3 decision this heartbeat proves the worker is alive.
    No execution service consumes this event.
    """
    bucket = int(now.timestamp()) // 60
    key = hashlib.sha256(
        f"{EVENT}:{response['symbol']}:{response.get('market_state')}:"
        f"{response.get('feature_fingerprint')}:{bucket}".encode()
    ).hexdigest()
    with session(db_path) as con:
        existing = con.execute(
            "SELECT 1 FROM audit_events WHERE event_type=? AND entity_id=? LIMIT 1", (EVENT, key)
        ).fetchone()
    if not existing:
        log_audit_event(db_path, event_type=EVENT, source=SOURCE, symbol=response["symbol"],
                        entity_id=key, payload=response)
    return response



def _observe_uncertain_quant_d3(features, symbol: str,
                                provider: DecisionProviderProtocol | None) -> dict[str, Any]:
    """Independent closed-H1 D3 research only. Never a trading regime decision.

    No call is made from the candidate/regime router, so this cannot lift a
    candidate veto or mark an order as approved even if D3 is confident.
    """
    base = {"regime": "UNCERTAIN", "reason_code": "REGIME_QUANT_UNCERTAIN",
            "model_regime": None, "confidence": None, "choice_probability": None,
            "latency_ms": 0, "d3_state": "NOT_CONFIGURED" if provider is None else "UNAVAILABLE",
            "decision_state": "NOT_CONFIGURED" if provider is None else "UNAVAILABLE",
            "d3_observation_only": True, "decision_observation_only": True}
    if provider is None:
        return base
    # Never tell D3 the Quant classification. Avoid anchoring/answer leakage.
    evidence = {k: v for k, v in asdict(features).items()
                if k not in ("fingerprint", "quant_regime")}
    start = time.monotonic()
    try:
        raw = provider.decide_questions(
            state=json.dumps(evidence, sort_keys=True, separators=(",", ":")),
            questions={"regime": {
                "type": "choice",
                "instructions": (
                    "Research-only classification of the observed closed-H1 features. "
                    "UPTREND, DOWNTREND or SIDEWAY must be supported by measurable "
                    "evidence. No trade approval "
                    "or future price assumptions. Return distribution and confidence."
                ),
                "criteria": {
                    "UPTREND": "Directional upward H1 evidence",
                    "DOWNTREND": "Directional downward H1 evidence",
                    "SIDEWAY": "H1 range or consolidation evidence",
                },
            }},
        )
        choice, confidence, probability = _model_choice_detail(raw)
        base.update(model_regime=choice, confidence=confidence,
                    choice_probability=probability, d3_state="REVIEWED", decision_state="REVIEWED")
    except (GateUnavailable, ValueError, TypeError):
        pass
    base["latency_ms"] = int((time.monotonic() - start) * 1000)
    return base


def observe_symbol(
    symbol: str, *, rows: list[dict], tick: dict | None,
    provider: DecisionProviderProtocol | None, db_path: Path, now_utc: datetime,
    retry_seconds: float = RETRY_SECONDS, confidence_floor: float = REGIME_CONFIDENCE_FLOOR,
) -> dict[str, Any]:
    """Persist a sanitized observation, never an execution authorization."""
    now = now_utc.astimezone(UTC)
    tf = _closed_h1(rows, now)
    last_close = (tf.closed_bars[-1].time_utc + timedelta(hours=1)) if tf.closed_bars else None
    off_session = not new_entries_allowed(now, symbol)
    tick_time_ms = raw_tick_time_msc(tick)
    tick_age = (now.timestamp() * 1000 - tick_time_ms) / 1000 if tick_time_ms > 0 else None
    fresh_tick = tick_age is not None and -2 <= tick_age <= MAX_TICK_AGE
    market_state = "OFF_SESSION" if off_session else ("ACTIVE" if fresh_tick else "STALE_TICK")
    model_fp = provider.fingerprint if provider else "D3_UNCONFIGURED"
    closed_iso = last_close.isoformat() if last_close else None
    response = {
        "symbol": symbol, "timeframe": "H1", "market_state": market_state,
        "closed_h1_utc": closed_iso, "quant_regime": "UNCERTAIN",
        "regime": "UNCERTAIN", "model_regime": None, "confidence": None,
        "choice_probability": None, "reason_code": "REGIME_H1_DATA_UNAVAILABLE",
        "feature_fingerprint": "", "model_fingerprint": model_fp,
        "latency_ms": 0, "policy_version": POLICY_VERSION,
        "tick_age_seconds": round(tick_age, 1) if tick_age is not None else None,
        "observed_at": now.isoformat(), "confirmed_for_trading": False,
        "d3_state": "NOT_EVALUATED", "decision_state": "NOT_EVALUATED",
        "d3_observation_only": False, "decision_observation_only": False,
    }
    if off_session:
        response["reason_code"] = "OFF_SESSION"
    elif not fresh_tick:
        response["reason_code"] = "STALE_TICK"
    elif len(tf.closed_bars) < 220:
        response["reason_code"] = "INSUFFICIENT_H1_BARS"
    else:
        price = float((tick or {}).get("bid") or 0)
        ask = float((tick or {}).get("ask") or 0)
        if price > 0 and ask >= price:
            market = MarketSnapshot(
                symbol, now, tick_time_ms, price, ask, {"H1": tf},
            )
            features = quant_features(market)
            if features is not None:
                response["quant_regime"] = features.quant_regime
                response["feature_fingerprint"] = features.fingerprint
                response["reason_code"] = "REGIME_QUANT_UNCERTAIN" if features.quant_regime == "UNCERTAIN" else "REGIME_D3_UNAVAILABLE"
                # Avoid repeat inference within the H1 context; never cache stale
                # provider failures for the full lifetime of the closed bar.
                context_key = hashlib.sha256(
                    f"{EVENT}:{symbol}:{features.fingerprint}:{model_fp}:{POLICY_VERSION}".encode()
                ).hexdigest()
                with session(db_path) as con:
                    row = con.execute(
                        "SELECT timestamp_utc,payload_json FROM audit_events WHERE event_type=? AND entity_id=? "
                        "ORDER BY id DESC LIMIT 1", (DECISION_EVENT, context_key),
                    ).fetchone()
                if row:
                    try:
                        previous = json.loads(row["payload_json"])
                        age = (now - datetime.fromisoformat(previous.get("observed_at") or row["timestamp_utc"]).astimezone(UTC)).total_seconds()
                        valid = (previous.get("policy_version") == POLICY_VERSION
                                 and previous.get("symbol") == symbol
                                 and previous.get("feature_fingerprint") == features.fingerprint
                                 and previous.get("model_fingerprint") == model_fp)
                        if previous.get("reason_code") == "REGIME_CONFIRMED":
                            c, p = previous.get("confidence"), previous.get("choice_probability")
                            valid = (valid and previous.get("regime") == features.quant_regime
                                     == previous.get("model_regime") and
                                     type(c) in (float, int) and type(p) in (float, int) and
                                     REGIME_CONFIDENCE_FLOOR <= c <= 1 and
                                     REGIME_CONFIDENCE_FLOOR <= p <= 1)
                        # Old pre-observation cache entries must not suppress
                        # a newly approved independent Quant-uncertain D3 review.
                        if features.quant_regime == "UNCERTAIN" and ("d3_state" not in previous and "decision_state" not in previous):
                            valid = False
                        ttl = (D3_OBSERVATION_TTL
                               if (previous.get("d3_state") == "REVIEWED" or previous.get("decision_state") == "REVIEWED")
                               and features.quant_regime == "UNCERTAIN"
                               else RETRY_SECONDS)
                        if retry_seconds != RETRY_SECONDS:
                            ttl = retry_seconds
                            if previous.get("confidence",0) is None or previous.get("confidence",0) < confidence_floor:
                                valid = valid and age < retry_seconds
                        if valid and ((previous.get("reason_code") == "REGIME_CONFIRMED" and
                                       (previous.get("confidence") or 0)>=confidence_floor and
                                       (previous.get("choice_probability") or 0)>=confidence_floor)
                                      or 0 <= age < ttl):
                            # Return current observation with cached decision evidence.
                            for k in ("quant_regime", "regime", "model_regime", "confidence",
                                      "choice_probability", "reason_code", "feature_fingerprint", "latency_ms"):
                                response[k] = previous.get(k)
                            d3_st = previous.get("decision_state") or previous.get("d3_state")
                            d3_obs = previous.get("decision_observation_only", previous.get("d3_observation_only", False))
                            response["d3_state"] = d3_st
                            response["decision_state"] = d3_st
                            response["d3_observation_only"] = d3_obs
                            response["decision_observation_only"] = d3_obs
                            response["confirmed_for_trading"] = False
                            response["cache_hit"] = True
                            return _audit_observation(db_path, response, now)
                    except (ValueError, TypeError, KeyError):
                        pass
                if features.quant_regime == "UNCERTAIN":
                    response.update(_observe_uncertain_quant_d3(features, symbol, provider))
                else:
                    d3 = _decision(features, symbol, provider)
                    response.update(asdict(d3))
                    st = ("REVIEWED" if d3.model_regime else
                          "NOT_CONFIGURED" if provider is None else "UNAVAILABLE")
                    response["d3_state"] = st
                    response["decision_state"] = st
                    response["d3_observation_only"] = False
                    response["decision_observation_only"] = False
                response["confirmed_for_trading"] = False
                response["cache_hit"] = False
                log_audit_event(db_path, event_type=DECISION_EVENT, source=SOURCE, symbol=symbol,
                                entity_id=context_key, payload=response)
                return _audit_observation(db_path, response, now)
    # Session errors and insufficient evidence are separate per-symbol audits,
    # throttled by 5-minute buckets rather than every tick.
    response["feature_fingerprint"] = fingerprint({
        "symbol": symbol, "closed_h1_utc": closed_iso, "market_state": market_state,
        "reason_code": response["reason_code"], "policy_version": POLICY_VERSION,
    })
    return _audit_observation(db_path, response, now)


def observe_unavailable(symbol: str, *, reason: str, db_path: Path, now_utc: datetime) -> None:
    """Audit strictly bounded failure codes without capturing exception details."""
    if reason not in ("SYMBOL_UNRESOLVED", "MT5_BARS_UNAVAILABLE", "MT5_TICK_UNAVAILABLE", "OBSERVATION_FAILED"):
        reason = "OBSERVATION_FAILED"
    bucket = int(now_utc.timestamp()) // RETRY_SECONDS
    key = hashlib.sha256(f"{EVENT}:{symbol}:{reason}:{bucket}".encode()).hexdigest()
    with session(db_path) as con:
        existing = con.execute("SELECT 1 FROM audit_events WHERE event_type=? AND entity_id=? LIMIT 1", (EVENT, key)).fetchone()
    if not existing:
        log_audit_event(db_path, event_type=EVENT, source=SOURCE, symbol=symbol, entity_id=key,
                        payload={"symbol": symbol, "timeframe": "H1", "market_state": "UNAVAILABLE",
                                 "regime": "UNCERTAIN", "quant_regime": "UNCERTAIN",
                                 "model_regime": None, "confidence": None, "choice_probability": None,
                                 "reason_code": reason, "closed_h1_utc": None,
                                 "policy_version": POLICY_VERSION, "confirmed_for_trading": False,
                                 "observed_at": now_utc.astimezone(UTC).isoformat()})
