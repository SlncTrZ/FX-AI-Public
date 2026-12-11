"""Protocol-Neutral Decision 5-Minute Pulse Inquiry & M5 Entry Point Optimization Engine.

Evaluates trade readiness on M5 closed bars / current price every 5 minutes
while retaining M15 structural context, ATR-based SL protection, and target R.
Enforces the 0.60 confidence threshold mandated by Owner directive.

Wing: market | Topic: decision_m5_pulse | Updated: 2026-11-10
"""
from __future__ import annotations

import hashlib
import json
import math
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping, Sequence

from forex_ai.advisory.decision_provider import DecisionProviderProtocol, GateUnavailable
from forex_ai.journal.db import log_audit_event, session
from forex_ai.market.data_clock import bar_close_time, is_bar_closed
from forex_ai.market.indicators import (
    atr,
    bollinger_bands,
    choppiness_index,
    ema,
    kama,
    linear_regression,
    session_vwap,
)
from forex_ai.market.regime_classifier import classify_detailed_regime
from forex_ai.market.scoring_matrix import ScoringMatrixResult

UTC = timezone.utc
POLICY_VERSION = "decision-m5-pulse-v2"
EVENT = "DECISION_M5_PULSE_DECISION"
DECISION_M5_CONFIDENCE_THRESHOLD = 0.60

D3_POLICY_VERSION = "d3-m5-pulse-v2"
D3_EVENT = "D3_M5_PULSE_DECISION"
D3_M5_CONFIDENCE_THRESHOLD = DECISION_M5_CONFIDENCE_THRESHOLD

MIN_REQUIRED_BARS = 15  # Strict invariant: never call provider with < 15-20 bars


@dataclass(frozen=True)
class DecisionM5PulseVerdict:
    allowed: bool
    action: str  # "EXECUTE" | "REJECT" | "UNCERTAIN" | "UNAVAILABLE"
    confidence: float | None
    choice_probability: float | None
    reason_code: str
    symbol: str
    side: str
    entry_price: float
    sl_price: float
    tp_price: float
    sl_distance: float
    target_r: float
    model_fingerprint: str
    latency_ms: int
    context_fingerprint: str
    details: Mapping[str, Any] = field(default_factory=dict)

    def to_audit(self) -> dict[str, Any]:
        return asdict(self)


# Backward-compatibility alias
D3M5PulseVerdict = DecisionM5PulseVerdict


def _compute_series_ema(values: Sequence[float], period: int) -> list[float]:
    if not values:
        return []
    alpha = 2.0 / (period + 1.0)
    res = []
    cur = values[0]
    for v in values:
        cur += alpha * (v - cur)
        res.append(cur)
    return res


def _serialize_bars(bars: Sequence[Any], count: int = 20) -> list[dict[str, Any]]:
    """Serialize the most recent closed bars causally with full technical context."""
    closes = [float(b.close) for b in bars]
    ema20_all = _compute_series_ema(closes, 20)
    ema50_all = _compute_series_ema(closes, 50)
    ema200_all = _compute_series_ema(closes, 200)

    recent = bars[-count:]
    start_offset = len(bars) - len(recent)
    serialized = []
    for i, b in enumerate(recent):
        global_idx = start_offset + i
        t_val = getattr(b, "time_utc", None)
        dt_str = t_val.isoformat() if t_val and hasattr(t_val, "isoformat") else f"bar-{i}"
        o_val = float(getattr(b, "open", getattr(b, "close", 0.0)))
        vol_val = float(getattr(b, "volume", 0.0))

        # Intrabar bollinger bands up to this bar:
        sub_closes = closes[: global_idx + 1]
        bb = bollinger_bands(sub_closes, period=min(20, len(sub_closes)), stddev_multiplier=2.0)
        bb_dict = {
            "upper": round(bb.upper, 5),
            "lower": round(bb.lower, 5),
            "width": round(bb.upper - bb.lower, 5),
        } if bb else {"upper": round(float(b.close), 5), "lower": round(float(b.close), 5), "width": 0.0}

        sub_bars = bars[: global_idx + 1]
        atr_val = atr(sub_bars, 14) if len(sub_bars) >= 14 else float(b.high) - float(b.low)

        serialized.append({
            "time": dt_str,
            "open": round(o_val, 5),
            "high": round(float(b.high), 5),
            "low": round(float(b.low), 5),
            "close": round(float(b.close), 5),
            "volume": round(vol_val, 5),
            "ema20": round(ema20_all[global_idx], 5) if global_idx < len(ema20_all) else round(float(b.close), 5),
            "ema50": round(ema50_all[global_idx], 5) if global_idx < len(ema50_all) else round(float(b.close), 5),
            "ema200": round(ema200_all[global_idx], 5) if global_idx < len(ema200_all) else round(float(b.close), 5),
            "bollinger_bands": bb_dict,
            "atr14": round(atr_val, 5) if math.isfinite(atr_val) else 0.0,
        })
    return serialized


def _validate_bar_sequence(bars: Sequence[Any], tf: str, as_of: datetime) -> bool:
    """Validate strict ordering, timezone awareness, and closed-bar availability for every bar."""
    if len(bars) < MIN_REQUIRED_BARS:
        return False
    prev_t = None
    for b in bars:
        t = getattr(b, "time_utc", None)
        if t is None or t.tzinfo is None:
            return False
        if prev_t is not None and t <= prev_t:
            return False
        if not is_bar_closed(t, tf, as_of):
            return False
        prev_t = t
    return True


def _parse_decision_pulse_choice(document: object) -> tuple[str, float, float]:
    """Parse decision provider response for M5 entry inquiry."""
    if not isinstance(document, dict):
        raise GateUnavailable("PULSE_INVALID_RESPONSE")

    candidates = [document]
    for k in ("answers", "results", "decisions", "data"):
        child = document.get(k)
        if isinstance(child, dict):
            candidates.append(child)

    for container in candidates:
        item = container.get("m5_entry_safety") or container.get("action")
        if isinstance(item, dict) and isinstance(item.get("choice"), str):
            choice = item["choice"]
            probs = item.get("probabilities", {})
            confidence = item.get("confidence")
            if choice not in ("execute", "reject"):
                raise GateUnavailable("PULSE_UNKNOWN_CHOICE")
            if not isinstance(confidence, (float, int)) or not math.isfinite(confidence):
                raise GateUnavailable("PULSE_INVALID_CONFIDENCE")
            c_val = float(confidence)
            prob_val = probs.get(choice, c_val) if isinstance(probs, dict) else c_val
            f_prob = float(prob_val) if isinstance(prob_val, (float, int)) and math.isfinite(prob_val) else c_val
            return choice, c_val, f_prob

    raise GateUnavailable("PULSE_CHOICE_MISSING")


_parse_d3_pulse_choice = _parse_decision_pulse_choice


def inquire_decision_m5_pulse(
    *,
    symbol: str,
    side: str,  # "BUY" | "SELL"
    current_price: float,
    m5_bars: Sequence[Any],
    m15_bars: Sequence[Any],
    h1_bars: Sequence[Any] = (),
    current_time: datetime | None = None,
    scoring_matrix_result: ScoringMatrixResult | None = None,
    provider: DecisionProviderProtocol | None = None,
    db_path: Path | str | None = None,
    target_r_m15: float = 1.30,
    sl_atr_mult_m15: float = 1.40,
    confidence_threshold: float = DECISION_M5_CONFIDENCE_THRESHOLD,
    legacy_d3_reasons: bool = False,
    policy_version: str | None = None,
    event_type: str | None = None,
) -> DecisionM5PulseVerdict:
    """Evaluate M5 entry trigger with M15 SL/TP protection and 0.60 Decision confidence."""
    pol_ver = policy_version or (D3_POLICY_VERSION if legacy_d3_reasons else POLICY_VERSION)
    evt_type = event_type or (D3_EVENT if legacy_d3_reasons else EVENT)

    # Reason code templates based on architecture mode
    reason_approved = "D3_M5_ENTRY_APPROVED" if legacy_d3_reasons else "DECISION_M5_ENTRY_APPROVED"
    reason_rejected = "D3_M5_ENTRY_REJECTED" if legacy_d3_reasons else "DECISION_M5_ENTRY_REJECTED"
    reason_unconfigured = "D3_PROVIDER_UNCONFIGURED" if legacy_d3_reasons else "DECISION_PROVIDER_UNCONFIGURED"
    reason_below_prefix = "D3_CONFIDENCE_BELOW_THRESHOLD" if legacy_d3_reasons else "DECISION_CONFIDENCE_BELOW_THRESHOLD"
    reason_error = "D3_PULSE_ERROR" if legacy_d3_reasons else "DECISION_PULSE_ERROR"

    model_fp = provider.fingerprint if provider else reason_unconfigured

    # Trusted caller clock is mandatory; inferring it from the submitted bars
    # would let a future M5 bar authorize itself in offline replay.
    if not isinstance(current_time, datetime) or current_time.tzinfo is None or current_time.utcoffset() is None:
        return DecisionM5PulseVerdict(
            allowed=False, action="UNAVAILABLE", confidence=None, choice_probability=None,
            reason_code="TRUSTED_DECISION_TIME_REQUIRED", symbol=symbol, side=side,
            entry_price=current_price, sl_price=0.0, tp_price=0.0, sl_distance=0.0,
            target_r=target_r_m15, model_fingerprint=model_fp, latency_ms=0,
            context_fingerprint="", details={"error": "MISSING_OR_NAIVE_DECISION_TIME"},
        )

    # All three timeframes are required: no silent 'full-context' approval
    # when H1 evidence is absent.
    if any(len(bars) < MIN_REQUIRED_BARS for bars in (m5_bars, m15_bars, h1_bars)):
        return DecisionM5PulseVerdict(
            allowed=False,
            action="UNAVAILABLE",
            confidence=None,
            choice_probability=None,
            reason_code="INSUFFICIENT_BAR_CONTEXT",
            symbol=symbol,
            side=side,
            entry_price=current_price,
            sl_price=0.0,
            tp_price=0.0,
            sl_distance=0.0,
            target_r=target_r_m15,
            model_fingerprint=model_fp,
            latency_ms=0,
            context_fingerprint="",
            details={"min_required": MIN_REQUIRED_BARS, "m5_count": len(m5_bars), "m15_count": len(m15_bars), "h1_count": len(h1_bars)},
        )

    as_of = current_time.astimezone(UTC)

    # Defensively validate full sequence ordering and closed-bar availability for all bars
    if not _validate_bar_sequence(m5_bars, "M5", as_of):
        return DecisionM5PulseVerdict(
            allowed=False, action="UNAVAILABLE", confidence=None, choice_probability=None,
            reason_code="INSUFFICIENT_BAR_CONTEXT", symbol=symbol, side=side,
            entry_price=current_price, sl_price=0.0, tp_price=0.0, sl_distance=0.0, target_r=target_r_m15,
            model_fingerprint=model_fp, latency_ms=0, context_fingerprint="",
            details={"error": "M5_FORMING_FUTURE_OR_UNSORTED_BAR_DETECTED"},
        )
    if not _validate_bar_sequence(m15_bars, "M15", as_of):
        return DecisionM5PulseVerdict(
            allowed=False, action="UNAVAILABLE", confidence=None, choice_probability=None,
            reason_code="INSUFFICIENT_BAR_CONTEXT", symbol=symbol, side=side,
            entry_price=current_price, sl_price=0.0, tp_price=0.0, sl_distance=0.0, target_r=target_r_m15,
            model_fingerprint=model_fp, latency_ms=0, context_fingerprint="",
            details={"error": "M15_FORMING_FUTURE_OR_UNSORTED_BAR_DETECTED"},
        )
    if not _validate_bar_sequence(h1_bars, "H1", as_of):
        return DecisionM5PulseVerdict(
            allowed=False, action="UNAVAILABLE", confidence=None, choice_probability=None,
            reason_code="INSUFFICIENT_BAR_CONTEXT", symbol=symbol, side=side,
            entry_price=current_price, sl_price=0.0, tp_price=0.0, sl_distance=0.0, target_r=target_r_m15,
            model_fingerprint=model_fp, latency_ms=0, context_fingerprint="",
            details={"error": "H1_FORMING_FUTURE_OR_UNSORTED_BAR_DETECTED"},
        )

    # Freshness is checked against the trusted decision time, not data-derived close times.
    for tf, bars, max_age_seconds in (("M5", m5_bars, 300),
                                       ("M15", m15_bars, 900),
                                       ("H1", h1_bars, 3600)):
        age_seconds = (as_of - bar_close_time(bars[-1].time_utc, tf)).total_seconds()
        if not 0 <= age_seconds <= max_age_seconds:
            return DecisionM5PulseVerdict(
                allowed=False, action="UNAVAILABLE", confidence=None, choice_probability=None,
                reason_code="STALE_BAR_CONTEXT", symbol=symbol, side=side,
                entry_price=current_price, sl_price=0.0, tp_price=0.0, sl_distance=0.0,
                target_r=target_r_m15, model_fingerprint=model_fp, latency_ms=0,
                context_fingerprint="", details={"timeframe": tf, "age_seconds": age_seconds},
            )

    # 1. SL and TP calculated strictly from M15 ATR, protecting M5 entry
    atr_m15 = atr(m15_bars, 14)
    if not math.isfinite(atr_m15) or atr_m15 <= 0:
        atr_m15 = current_price * 0.005  # Safe fallback 0.5%

    sl_dist = round(sl_atr_mult_m15 * atr_m15, 5)
    if side == "BUY":
        sl_price = round(current_price - sl_dist, 5)
        tp_price = round(current_price + (target_r_m15 * sl_dist), 5)
    else:  # SELL
        sl_price = round(current_price + sl_dist, 5)
        tp_price = round(current_price - (target_r_m15 * sl_dist), 5)

    # 2. Build multi-frame context payload
    m5_serialized = _serialize_bars(m5_bars, count=20)
    m15_serialized = _serialize_bars(m15_bars, count=20)

    h1_macro_context = None
    if len(h1_bars) >= MIN_REQUIRED_BARS:
        h1_closes = [float(b.close) for b in h1_bars]
        h1_ema50 = ema(h1_closes, 50) if len(h1_closes) >= 50 else None
        h1_ema200 = ema(h1_closes, 200) if len(h1_closes) >= 200 else None
        h1_atr_val = atr(h1_bars, 14) if len(h1_bars) >= 14 else None
        h1_macro_context = {
            "h1_bars_count": len(h1_bars),
            "h1_ema50": round(float(h1_ema50), 5) if (h1_ema50 is not None and math.isfinite(h1_ema50)) else None,
            "h1_ema200": round(float(h1_ema200), 5) if (h1_ema200 is not None and math.isfinite(h1_ema200)) else None,
            "h1_atr14": round(float(h1_atr_val), 5) if (h1_atr_val is not None and math.isfinite(h1_atr_val)) else None,
            "h1_ema50_status": "READY" if h1_ema50 is not None else "INSUFFICIENT_WARMUP",
            "h1_ema200_status": "READY" if h1_ema200 is not None else "INSUFFICIENT_WARMUP",
        }

    matrix_score = scoring_matrix_result.total_score if scoring_matrix_result else 0.0
    regime = scoring_matrix_result.regime if scoring_matrix_result else "UNAVAILABLE"

    m15_regime_detail = classify_detailed_regime(m15_bars, period=min(30, len(m15_bars)))
    m5_vwap = session_vwap(m5_bars)
    m15_vwap = session_vwap(m15_bars)
    m15_chop = choppiness_index(m15_bars, 14)
    m15_closes = [float(b.close) for b in m15_bars]
    m15_linreg = linear_regression(m15_closes, min(20, len(m15_closes)), atr_value=atr_m15)
    m15_kama = kama(m15_closes, 10)

    packet = {
        "policy": pol_ver,
        "decision_as_of_utc": as_of.isoformat(),
        "time_provenance": "trusted_caller",
        "symbol": symbol,
        "side": side,
        "current_m5_price": round(current_price, 5),
        "m15_protection": {
            "atr_m15": round(atr_m15, 5),
            "sl_distance": sl_dist,
            "sl_price": sl_price,
            "tp_price": tp_price,
            "target_r": target_r_m15,
        },
        "scoring_matrix": {
            "total_score": matrix_score,
            "regime": regime,
        },
        "market_microstructure": {
            "detailed_regime": m15_regime_detail.regime if m15_regime_detail else None,
            "tradeable_range": m15_regime_detail.tradeable_range if m15_regime_detail else False,
            "recommended_tactic": m15_regime_detail.recommended_tactic if m15_regime_detail else None,
            "chop_index": m15_chop,
            "linreg_r2": m15_linreg.r_squared if m15_linreg else None,
            "linreg_slope": m15_linreg.slope if m15_linreg else None,
            "linreg_slope_atr": m15_linreg.slope_atr if m15_linreg else None,
            "linreg_angle_atr_deg": m15_linreg.angle_atr_deg if m15_linreg else None,
            "kama_val": m15_kama,
            "kama_direction": m15_regime_detail.kama_direction if m15_regime_detail else None,
            "vwap_m5": m5_vwap.vwap if m5_vwap else None,
            "vwap_m15": m15_vwap.vwap if m15_vwap else None,
            "vwap_m5_session": m5_vwap.session_name if m5_vwap else None,
            "vwap_m15_session": m15_vwap.session_name if m15_vwap else None,
            "vwap_m5_anchor_utc": m5_vwap.anchor_utc if m5_vwap else None,
            "vwap_volume_source": "broker_ohlcv_tick_volume_proxy",
            "vwap_status": "AVAILABLE" if m5_vwap and m15_vwap else "UNAVAILABLE",
            "price_vs_vwap_m5_atr": round((current_price - m5_vwap.vwap) / atr_m15, 3) if m5_vwap and atr_m15 > 0 else None,
            "macro_event_status": "UNVERIFIED_IN_OHLC_PACKET",
        },
        "m5_recent_20_bars": m5_serialized,
        "m15_recent_20_bars": m15_serialized,
        "h1_macro_context": h1_macro_context,
    }

    raw_context = json.dumps(packet, sort_keys=True, separators=(",", ":"))
    context_fp = hashlib.sha256(raw_context.encode()).hexdigest()

    # 3. Check SQLite cache (valid for 4 minutes to prevent re-inquiry inside same M5 bar)
    if db_path is not None:
        try:
            cache_key_decision = hashlib.sha256(f"{POLICY_VERSION}:{symbol}:{context_fp}:{model_fp}".encode()).hexdigest()
            cache_key_d3 = hashlib.sha256(f"{D3_POLICY_VERSION}:{symbol}:{context_fp}:{model_fp}".encode()).hexdigest()
            with session(Path(db_path)) as con:
                row = con.execute(
                    "SELECT timestamp_utc, payload_json FROM audit_events "
                    "WHERE event_type IN (?, ?) AND entity_id IN (?, ?) ORDER BY id DESC LIMIT 1",
                    (EVENT, D3_EVENT, cache_key_decision, cache_key_d3),
                ).fetchone()
            if row:
                cached_data = json.loads(row["payload_json"])
                age = (datetime.now(UTC) - datetime.fromisoformat(row["timestamp_utc"]).astimezone(UTC)).total_seconds()
                if 0 <= age < 240:
                    return DecisionM5PulseVerdict(**cached_data)
        except Exception:
            pass

    # 4. If provider not configured, fail-closed gracefully
    if provider is None:
        return DecisionM5PulseVerdict(
            allowed=False,
            action="UNAVAILABLE",
            confidence=None,
            choice_probability=None,
            reason_code=reason_unconfigured,
            symbol=symbol,
            side=side,
            entry_price=current_price,
            sl_price=sl_price,
            tp_price=tp_price,
            sl_distance=sl_dist,
            target_r=target_r_m15,
            model_fingerprint=model_fp,
            latency_ms=0,
            context_fingerprint=context_fp,
            details={"error": "NO_PROVIDER"},
        )

    # 5. Query decision remote model
    questions = {
        "m5_entry_safety": {
            "type": "choice",
            "instructions": (
                "Classify whether the current M5 entry price is safe to enter in the direction of the M15 setup. "
                "Choose execute only if the M5 micro-price action and M15 structure show no immediate collision or trap. "
                "Choose reject if there is adverse momentum, trap, or severe uncertainty."
            ),
            "criteria": {
                "execute": "Safe to enter M5 position with M15 SL/TP protection",
                "reject": "Material adverse momentum, trap, or severe uncertainty",
            },
        }
    }

    start_time = time.monotonic()
    try:
        raw_res = provider.decide_questions(state=raw_context, questions=questions)
        choice, confidence, prob = _parse_decision_pulse_choice(raw_res)
        latency = int((time.monotonic() - start_time) * 1000)

        # Enforce Owner's 0.60 Confidence Threshold
        if choice == "execute" and confidence >= confidence_threshold:
            allowed = True
            action = "EXECUTE"
            reason = reason_approved
        elif choice == "execute" and confidence < confidence_threshold:
            allowed = False
            action = "UNCERTAIN"
            reason = f"{reason_below_prefix}_{confidence_threshold}"
        else:
            allowed = False
            action = "REJECT"
            reason = reason_rejected

        verdict = DecisionM5PulseVerdict(
            allowed=allowed,
            action=action,
            confidence=round(confidence, 3),
            choice_probability=round(prob, 3),
            reason_code=reason,
            symbol=symbol,
            side=side,
            entry_price=current_price,
            sl_price=sl_price,
            tp_price=tp_price,
            sl_distance=sl_dist,
            target_r=target_r_m15,
            model_fingerprint=model_fp,
            latency_ms=latency,
            context_fingerprint=context_fp,
            details={"matrix_score": matrix_score, "regime": regime},
        )

        # Log to audit cache
        if db_path is not None:
            try:
                target_cache_key = hashlib.sha256(f"{pol_ver}:{symbol}:{context_fp}:{model_fp}".encode()).hexdigest()
                log_audit_event(
                    Path(db_path),
                    event_type=evt_type,
                    source="d3_m5_pulse" if legacy_d3_reasons else "decision_m5_pulse",
                    symbol=symbol,
                    entity_id=target_cache_key,
                    payload=verdict.to_audit(),
                )
            except Exception:
                pass

        return verdict

    except GateUnavailable as exc:
        latency = int((time.monotonic() - start_time) * 1000)
        return DecisionM5PulseVerdict(
            allowed=False,
            action="UNAVAILABLE",
            confidence=None,
            choice_probability=None,
            reason_code=str(exc),
            symbol=symbol,
            side=side,
            entry_price=current_price,
            sl_price=sl_price,
            tp_price=tp_price,
            sl_distance=sl_dist,
            target_r=target_r_m15,
            model_fingerprint=model_fp,
            latency_ms=latency,
            context_fingerprint=context_fp,
            details={"error": "GATE_UNAVAILABLE"},
        )
    except Exception as exc:
        latency = int((time.monotonic() - start_time) * 1000)
        return DecisionM5PulseVerdict(
            allowed=False,
            action="UNAVAILABLE",
            confidence=None,
            choice_probability=None,
            reason_code=reason_error,
            symbol=symbol,
            side=side,
            entry_price=current_price,
            sl_price=sl_price,
            tp_price=tp_price,
            sl_distance=sl_dist,
            target_r=target_r_m15,
            model_fingerprint=model_fp,
            latency_ms=latency,
            context_fingerprint=context_fp,
            details={"error": str(exc)},
        )


inquire_d3_m5_pulse = inquire_decision_m5_pulse


__all__ = [
    "D3M5PulseVerdict",
    "D3_EVENT",
    "D3_M5_CONFIDENCE_THRESHOLD",
    "D3_POLICY_VERSION",
    "DECISION_M5_CONFIDENCE_THRESHOLD",
    "DecisionM5PulseVerdict",
    "EVENT",
    "MIN_REQUIRED_BARS",
    "POLICY_VERSION",
    "_compute_series_ema",
    "_parse_d3_pulse_choice",
    "_parse_decision_pulse_choice",
    "_serialize_bars",
    "_validate_bar_sequence",
    "inquire_d3_m5_pulse",
    "inquire_decision_m5_pulse",
]
