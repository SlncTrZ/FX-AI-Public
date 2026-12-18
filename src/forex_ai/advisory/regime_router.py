"""H1 regime context for Forex-AI candidate evaluation.

Uses only completed H1 bars, deterministic ADX/DMI and EMA features, and the
existing authenticated D3 scoring transport. Quant remains the operative
regime; D3 confidence/disagreement is diagnostic and cannot grant or veto entry.
Missing H1 evidence remains UNCERTAIN. Cached results bind features and model.
"""
from __future__ import annotations

import hashlib
import json
import math
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

from forex_ai.advisory.decision_provider import DecisionProviderProtocol, GateUnavailable
from forex_ai.journal.db import log_audit_event, session
from forex_ai.market.indicators import atr, bollinger_bands, dmi_adx, ema
from forex_ai.strategy.contracts import MarketSnapshot, fingerprint

UTC = timezone.utc
REGIMES = ("UPTREND", "DOWNTREND", "SIDEWAY")  # 3 macro regimes
MACRO_REGIMES = REGIMES
DETAILED_REGIMES = (
    "UPTREND_EXPANSION", "DOWNTREND_EXPANSION", "TREND_PULLBACK",
    "SIDEWAY_WIDE", "SIDEWAY_TIGHT", "ACCUMULATION", "DISTRIBUTION",
    "PRE_EVENT_COMPRESSION", "TRANSITION",
)
MACRO_TO_DETAILED: dict[str, tuple[str, ...]] = {
    "UPTREND": ("UPTREND_EXPANSION", "TREND_PULLBACK", "TRANSITION"),
    "DOWNTREND": ("DOWNTREND_EXPANSION", "TREND_PULLBACK", "TRANSITION"),
    "SIDEWAY": ("SIDEWAY_WIDE", "SIDEWAY_TIGHT", "ACCUMULATION", "DISTRIBUTION", "PRE_EVENT_COMPRESSION", "TRANSITION"),
}
DETAILED_TO_MACRO: dict[str, str] = {
    "UPTREND_EXPANSION": "UPTREND",
    "DOWNTREND_EXPANSION": "DOWNTREND",
    "TREND_PULLBACK": "TREND",  # Compatible with either UPTREND or DOWNTREND
    "SIDEWAY_WIDE": "SIDEWAY",
    "SIDEWAY_TIGHT": "SIDEWAY",
    "ACCUMULATION": "SIDEWAY",
    "DISTRIBUTION": "SIDEWAY",
    "PRE_EVENT_COMPRESSION": "SIDEWAY",
    "TRANSITION": "ANY",
}


def validate_regime_taxonomy(macro: str, detailed: str | None) -> bool:
    """Verify consistency between 3 macro regimes and 9 detailed sub-regimes."""
    if macro not in MACRO_REGIMES:
        return False
    if detailed is None:
        return True
    if detailed not in DETAILED_REGIMES:
        return False
    expected = DETAILED_TO_MACRO[detailed]
    if expected == "ANY":
        return True
    if expected == "TREND":
        return macro in ("UPTREND", "DOWNTREND")
    return expected == macro
def _confirmation_codes(evidence_codes: tuple[str, ...] | list[str] | Any) -> tuple[str, ...]:
    """Package-owned confirmation codes carried by the candidate's own evidence.

    Every package declares its signal with a ``<NAME>_CONFIRMED`` evidence code,
    so the regime fence reads evidence, never a strategy-ID table.
    """
    if not isinstance(evidence_codes, (tuple, list, set, frozenset)):
        return ()
    return tuple(code for code in evidence_codes
                 if isinstance(code, str) and code.endswith("_CONFIRMED"))

POLICY_VERSION = "regime-h1-v4"
MIN_H1_BARS = 220
REGIME_CONFIDENCE_FLOOR = 0.75
REGIME_UNCERTAIN_RESOLVE_FLOOR = 0.60


@dataclass(frozen=True)
class RegimeFeatures:
    symbol: str
    closed_h1_utc: str
    ema_fast: float
    ema_slow: float
    ema_slope_atr: float
    ema_gap_atr: float
    adx: float
    plus_di: float
    minus_di: float
    bb_width_atr: float
    atr_h1: float
    volume_ratio: float
    quant_regime: str
    fingerprint: str
    detailed_regime: str | None = None
    tradeable_range: bool = False
    chop_index: float | None = None
    linreg_r2: float | None = None
    kama_val: float | None = None
    linreg_slope_atr: float | None = None
    kama_direction: str | None = None


@dataclass(frozen=True)
class RegimeDecision:
    symbol: str
    regime: str
    quant_regime: str
    model_regime: str | None
    confidence: float | None
    reason_code: str
    closed_h1_utc: str | None
    feature_fingerprint: str
    model_fingerprint: str
    latency_ms: int
    policy_version: str = POLICY_VERSION
    atr_h1: float | None = None
    choice_probability: float | None = None
    detailed_regime: str | None = None
    tradeable_range: bool = False
    chop_index: float | None = None
    linreg_r2: float | None = None
    kama_val: float | None = None
    linreg_slope_atr: float | None = None
    kama_direction: str | None = None
    model_detailed_regime: str | None = None

    def to_audit(self) -> dict[str, Any]:
        return asdict(self)


def _deterministic_quant_regime(detailed_regime: str | None, kama_direction: str | None,
                                ema_gap_atr: float) -> str | None:
    if detailed_regime == "UPTREND_EXPANSION":
        return "UPTREND"
    if detailed_regime == "DOWNTREND_EXPANSION":
        return "DOWNTREND"
    if detailed_regime == "TREND_PULLBACK":
        return "UPTREND" if (kama_direction == "UP" or ema_gap_atr >= 0) else "DOWNTREND"
    if detailed_regime in (
        "SIDEWAY_WIDE", "SIDEWAY_TIGHT", "ACCUMULATION", "DISTRIBUTION",
        "PRE_EVENT_COMPRESSION",
    ):
        return "SIDEWAY"
    if detailed_regime == "TRANSITION":
        return "TRANSITION"
    return None


def quant_features(market: MarketSnapshot) -> RegimeFeatures | None:
    """Use completed H1 bars only; MT5 timestamps designate bar OPEN time."""
    tf = market.timeframes.get("H1")
    if tf is None:
        return None
    asof = market.captured_at_utc.astimezone(UTC)
    bars = [
        b for b in tf.closed_bars
        if b.time_utc.astimezone(UTC) + timedelta(hours=1) <= asof
    ]
    if len(bars) < MIN_H1_BARS:
        return None
    bars = bars[-300:]
    if asof - (bars[-1].time_utc.astimezone(UTC) + timedelta(hours=1)) > timedelta(hours=3):
        return None
    dmi = dmi_adx(bars, 14)
    a = atr(bars, 14)
    if dmi is None or not math.isfinite(a) or a <= 0:
        return None
    closes = [b.close for b in bars]
    fast = ema(closes, 50)
    slow = ema(closes, 200)
    prior = ema(closes[:-4], 50)
    slope = (fast - prior) / a
    gap = (fast - slow) / a
    bb = bollinger_bands(closes, 20, 2.0)
    width = (bb.upper - bb.lower) / a if bb else float("inf")
    avg_volume = sum(b.volume for b in bars[-21:-1]) / 20
    volume = bars[-1].volume / avg_volume if avg_volume > 0 else 0.0
    adx = dmi.adx
    if (adx >= 22 and gap >= 0.3 and slope >= 0.08
            and dmi.plus_di > dmi.minus_di):
        quant = "UPTREND"
    elif (adx >= 22 and gap <= -0.3 and slope <= -0.08
            and dmi.minus_di > dmi.plus_di):
        quant = "DOWNTREND"
    elif (adx < 20 and abs(slope) <= 0.22
            and (abs(gap) <= 1.5 or width <= 2.0)):
        quant = "SIDEWAY"
    else:
        quant = "UNCERTAIN"

    from forex_ai.market.regime_classifier import classify_detailed_regime
    detailed = classify_detailed_regime(bars, period=30)
    detailed_reg = detailed.regime if detailed else None
    tradeable = detailed.tradeable_range if detailed else False
    chop = detailed.chop_index if detailed else None
    lr_r2 = detailed.linreg_r2 if detailed else None
    k_val = detailed.kama_val if detailed else None
    lr_slope = detailed.linreg_slope_atr if detailed else None
    kama_direction = detailed.kama_direction if detailed else None
    if quant == "UNCERTAIN":
        mapped = _deterministic_quant_regime(detailed_reg, kama_direction, gap)
        if mapped is not None:
            quant = mapped

    closed = (bars[-1].time_utc.astimezone(UTC) + timedelta(hours=1)).isoformat()
    evidence: dict[str, Any] = {
        "symbol": market.symbol, "closed_h1_utc": closed,
        "ema_fast": round(fast, 8), "ema_slow": round(slow, 8),
        "ema_slope_atr": round(slope, 5), "ema_gap_atr": round(gap, 5),
        "adx": round(adx, 4), "plus_di": round(dmi.plus_di, 4),
        "minus_di": round(dmi.minus_di, 4),
        "bb_width_atr": round(width, 5), "atr_h1": round(a, 8),
        "volume_ratio": round(volume, 5), "quant_regime": quant,
        "detailed_regime": detailed_reg,
        "tradeable_range": tradeable,
        "chop_index": round(chop, 2) if chop is not None else None,
        "linreg_r2": round(lr_r2, 4) if lr_r2 is not None else None,
        "kama_val": round(k_val, 5) if k_val is not None else None,
        "linreg_slope_atr": round(lr_slope, 6) if lr_slope is not None else None,
        "kama_direction": kama_direction,
    }
    numeric_values = [v for v in evidence.values() if isinstance(v, (float, int))]
    if not all(math.isfinite(v) for v in numeric_values):
        return None
    return RegimeFeatures(**evidence, fingerprint=fingerprint({"version": POLICY_VERSION, **evidence}))


def _model_choice_detail(document: object) -> tuple[str, float, float]:
    """Validate D3 confidence separately from selected-choice probability."""
    if not isinstance(document, dict):
        raise GateUnavailable("REGIME_INVALID_RESPONSE")
    candidates = [document]
    for k in ("answers", "results", "decisions", "data"):
        child = document.get(k)
        if isinstance(child, dict):
            candidates.append(child)
            for nested in ("answers", "results"):
                if isinstance(child.get(nested), dict):
                    candidates.append(child[nested])
    for container in candidates:
        item = container.get("regime")
        if not isinstance(item, dict) or not isinstance(item.get("choice"), str):
            continue
        choice = item["choice"]
        probs = item.get("probabilities")
        confidence = item.get("confidence")
        if choice not in REGIMES or not isinstance(probs, dict):
            raise GateUnavailable("REGIME_INVALID_CHOICE")
        if type(confidence) not in (float, int) or not math.isfinite(confidence) or not 0 <= confidence <= 1:
            raise GateUnavailable("REGIME_INVALID_CONFIDENCE")
        probabilities = [probs.get(k) for k in REGIMES]
        if any(type(x) not in (float, int) or not math.isfinite(x) or not 0 <= x <= 1 for x in probabilities):
            raise GateUnavailable("REGIME_INVALID_PROBABILITIES")
        if abs(sum(probabilities)-1) > 0.05:
            raise GateUnavailable("REGIME_PROBABILITY_MISMATCH")
        chosen = probs[choice]
        if chosen + 1e-6 < max(probabilities):
            raise GateUnavailable("REGIME_CHOICE_CONFLICT")
        return choice, float(confidence), float(chosen)
    raise GateUnavailable("REGIME_CHOICE_MISSING")


def _optional_detailed_choice(document: object, macro_regime: str) -> str | None:
    """Read optional D3 9-class detailed_regime classification when provider emits it."""
    if not isinstance(document, dict):
        return None
    candidates = [document]
    for k in ("answers", "results", "decisions", "data"):
        child = document.get(k)
        if isinstance(child, dict):
            candidates.append(child)
            for nested in ("answers", "results"):
                if isinstance(child.get(nested), dict):
                    candidates.append(child[nested])
    for container in candidates:
        item = container.get("detailed_regime")
        if not isinstance(item, dict):
            continue
        choice = item.get("choice")
        conf = item.get("confidence")
        if isinstance(choice, str) and choice in DETAILED_REGIMES:
            if isinstance(conf, (float, int)) and not isinstance(conf, bool) and math.isfinite(conf) and conf >= 0.50:
                if validate_regime_taxonomy(macro_regime, choice):
                    return choice
    return None


def _model_choice(document: object) -> tuple[str, float]:
    """Compatibility wrapper: confidence is not the selected class probability."""
    choice, confidence, _ = _model_choice_detail(document)
    return choice, confidence



def route_candidate(regime: RegimeDecision, *, strategy_id: str, side: str,
                    evidence_codes: tuple[str, ...] = ()) -> str | None:
    """Fail-closed compatibility matrix. Never changes risk, lot, SL or TP.

    Raw evidence codes from a strategy cannot override a verified micro-regime
    or grant permission to an unrelated strategy. The macro execution fence is
    an independent mandatory control; this function adds only vetoes.
    """
    if regime.regime not in REGIMES and regime.regime != "TRANSITION":
        return "REGIME_UNCERTAIN_VETO"
    if side not in ("BUY", "SELL"):
        return "REGIME_INVALID_SIDE"
    detail = regime.detailed_regime
    if detail is not None and detail not in DETAILED_REGIMES:
        return "REGIME_UNCERTAIN_VETO"
    if detail == "PRE_EVENT_COMPRESSION":
        return "REGIME_MACRO_EVENT_VETO"
    if regime.regime == "TRANSITION":
        return "REGIME_TRANSITION_VETO"
    if regime.regime == "UPTREND" and side != "BUY":
        return "REGIME_DIRECTION_VETO"
    if regime.regime == "DOWNTREND" and side != "SELL":
        return "REGIME_DIRECTION_VETO"
    if regime.regime != "SIDEWAY":
        return None

    confirmed = _confirmation_codes(evidence_codes)
    if detail == "SIDEWAY_TIGHT":
        # A tight squeeze needs the candidate's own confirmed release evidence.
        return None if confirmed else "REGIME_SIDEWAY_VETO"
    if detail in ("SIDEWAY_WIDE", "ACCUMULATION", "DISTRIBUTION"):
        return None if (regime.tradeable_range and confirmed) else "REGIME_SIDEWAY_VETO"
    if detail in ("TRANSITION", "TREND_PULLBACK", "UPTREND_EXPANSION", "DOWNTREND_EXPANSION"):
        return "REGIME_SIDEWAY_VETO"

    # Legacy coarse SIDEWAY with no detailed proof: the package's own confirmed
    # evidence is the only exception, not a broad range override.
    if confirmed:
        return None
    return "REGIME_SIDEWAY_VETO"


def _decision(features: RegimeFeatures | None, symbol: str, provider: DecisionProviderProtocol | None) -> RegimeDecision:
    model_fp = provider.fingerprint if provider else "D3_UNCONFIGURED"
    if features is None:
        return RegimeDecision(symbol, "UNCERTAIN", "UNCERTAIN", None, None,
                              "REGIME_H1_DATA_UNAVAILABLE", None, "", model_fp, 0)
    base: dict[str, Any] = dict(
        symbol=symbol,
        regime=features.quant_regime,
        quant_regime=features.quant_regime,
        model_regime=None,
        confidence=None,
        closed_h1_utc=features.closed_h1_utc,
        feature_fingerprint=features.fingerprint,
        model_fingerprint=model_fp,
        latency_ms=0,
        atr_h1=features.atr_h1,
        detailed_regime=features.detailed_regime,
        tradeable_range=features.tradeable_range,
        chop_index=features.chop_index,
        linreg_r2=features.linreg_r2,
        kama_val=features.kama_val,
        linreg_slope_atr=features.linreg_slope_atr,
        kama_direction=features.kama_direction,
    )
    if provider is None:
        if features.quant_regime == "UNCERTAIN":
            return RegimeDecision(**base, reason_code="REGIME_QUANT_UNCERTAIN")
        return RegimeDecision(**base, reason_code="REGIME_D3_UNAVAILABLE")
    # The model sees measured features only, not the Quant label. This
    # prevents answer leakage that would inflate apparent model agreement.
    payload = {k: v for k, v in asdict(features).items()
               if k not in ("fingerprint", "quant_regime")}
    import time
    start = time.monotonic()
    try:
        result = provider.decide_questions(
            state=json.dumps(payload, sort_keys=True, separators=(",", ":")),
            questions={
                "regime": {
                    "type": "choice",
                    "instructions": (
                        "Classify ONLY these closed-H1 observed market features into one of 3 macro regimes. "
                        "UPTREND requires strong positive directional evidence; "
                        "DOWNTREND requires strong negative directional evidence; "
                        "SIDEWAY requires low ADX plus compression/flat structure. "
                        "Do not infer missing news or future bars."
                    ),
                    "criteria": {
                        "UPTREND": "Evidence supports sustained positive H1 trend",
                        "DOWNTREND": "Evidence supports sustained negative H1 trend",
                        "SIDEWAY": "Evidence supports confirmed range/compression rather than a directional trend",
                    },
                },
                "detailed_regime": {
                    "type": "choice",
                    "instructions": (
                        "Classify closed-H1 features into one of the 9 detailed market sub-regimes "
                        "consistent with the macro regime."
                    ),
                    "criteria": {
                        "UPTREND_EXPANSION": "Strong directional uptrend expansion",
                        "DOWNTREND_EXPANSION": "Strong directional downtrend expansion",
                        "TREND_PULLBACK": "Retracement/pullback within established macro trend",
                        "SIDEWAY_WIDE": "Tradeable wide horizontal range with repeated boundary rejections",
                        "SIDEWAY_TIGHT": "Tight Bollinger/range compression squeeze",
                        "ACCUMULATION": "Low-slope range with bullish volume absorption near lows",
                        "DISTRIBUTION": "Low-slope range with bearish volume distribution near highs",
                        "PRE_EVENT_COMPRESSION": "Pre-event volatility compression before scheduled macro release",
                        "TRANSITION": "Mixed directional structure transitioning between regimes",
                    },
                },
            },
        )
        model_regime, confidence, probability = _model_choice_detail(result)
        model_detailed = _optional_detailed_choice(result, model_regime)
        elapsed = int((time.monotonic() - start) * 1000)
        resolvable = features.quant_regime in ("UNCERTAIN", "TRANSITION")
        floor = REGIME_UNCERTAIN_RESOLVE_FLOOR if resolvable else REGIME_CONFIDENCE_FLOOR
        if confidence < floor:
            reason = "REGIME_LOW_CONFIDENCE"
        elif probability < floor:
            reason = "REGIME_LOW_CHOICE_PROBABILITY"
        elif not resolvable and model_regime != features.quant_regime:
            reason = "REGIME_MODEL_QUANT_CONFLICT"
        else:
            confirm_code = "REGIME_CONFIRMED" if features.quant_regime == model_regime else "REGIME_D3_RESOLVED"
            resolved_regime = model_regime if resolvable else features.quant_regime
            return RegimeDecision(**{**base, "regime": resolved_regime, "model_regime": model_regime,
                                     "model_detailed_regime": model_detailed,
                                     "confidence": confidence, "choice_probability": probability, "latency_ms": elapsed},
                                  reason_code=confirm_code)
        return RegimeDecision(**{**base, "model_regime": model_regime, "model_detailed_regime": model_detailed,
                                 "confidence": confidence, "choice_probability": probability, "latency_ms": elapsed},
                              reason_code=reason)
    except GateUnavailable as exc:
        reason = str(exc)
        if not reason.startswith("REGIME_") or not reason.replace("_", "").isalnum():
            reason = "REGIME_D3_UNAVAILABLE"
        return RegimeDecision(**{**base, "latency_ms": int((time.monotonic() - start) * 1000)},
                              reason_code=reason)
    except (ValueError, TypeError):
        return RegimeDecision(**{**base, "latency_ms": int((time.monotonic() - start) * 1000)},
                              reason_code="REGIME_INVALID_RESPONSE")


def resolve_regime(market: MarketSnapshot, *, db_path, provider: DecisionProviderProtocol | None) -> RegimeDecision:
    """Audit/cache one decision per closed H1 feature+model fingerprint."""
    features = quant_features(market)
    fp = features.fingerprint if features else fingerprint({
        "symbol": market.symbol, "captured_h1_hour": market.captured_at_utc.astimezone(UTC).strftime("%Y-%m-%dT%H")
    })
    model_fp = provider.fingerprint if provider else "D3_UNCONFIGURED"
    key = hashlib.sha256(f"{POLICY_VERSION}:{market.symbol}:{fp}:{model_fp}".encode()).hexdigest()
    with session(db_path) as con:
        row = con.execute(
            "SELECT timestamp_utc,payload_json FROM audit_events WHERE event_type='D3_REGIME_DECISION' "
            "AND entity_id=? ORDER BY id DESC LIMIT 1", (key,),
        ).fetchone()
    if row:
        try:
            data = json.loads(row["payload_json"])
            age = (datetime.now(UTC) - datetime.fromisoformat(row["timestamp_utc"]).astimezone(UTC)).total_seconds()
            valid = (data.get("policy_version") == POLICY_VERSION
                     and data.get("symbol") == market.symbol
                     and data.get("model_fingerprint") == model_fp
                     and data.get("feature_fingerprint") == fp)
            if data.get("reason_code") in ("REGIME_CONFIRMED", "REGIME_D3_RESOLVED"):
                if data.get("reason_code") == "REGIME_D3_RESOLVED":
                    expected_match = (data.get("quant_regime") in ("UNCERTAIN", "TRANSITION")
                                      and data.get("regime") == data.get("model_regime")
                                      and data.get("model_regime") in REGIMES
                                      and data.get("model_regime") != data.get("quant_regime"))
                    floor = REGIME_UNCERTAIN_RESOLVE_FLOOR
                else:
                    expected_match = (data.get("regime") == data.get("quant_regime")
                                      == data.get("model_regime"))
                    floor = REGIME_CONFIDENCE_FLOOR
                valid = (valid and expected_match and
                         type(data.get("confidence")) in (int, float) and
                         type(data.get("choice_probability")) in (int, float) and
                         math.isfinite(data["confidence"]) and
                         math.isfinite(data["choice_probability"]) and
                         floor <= data["confidence"] <= 1 and
                         floor <= data["choice_probability"] <= 1)
            if valid and (data.get("reason_code") in ("REGIME_CONFIRMED", "REGIME_D3_RESOLVED") or 0 <= age < 600):
                return RegimeDecision(**{k: data[k] for k in RegimeDecision.__dataclass_fields__
                                         if k in data})
        except (ValueError, TypeError, KeyError):
            pass
    decision = _decision(features, market.symbol, provider)
    log_audit_event(db_path, event_type="D3_REGIME_DECISION",
                    source="production_v1_scanner", symbol=market.symbol,
                    entity_id=key, payload=decision.to_audit())
    return decision
