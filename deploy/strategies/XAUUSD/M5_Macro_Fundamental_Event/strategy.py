"""Macro Fundamental Event — self-contained XAUUSD/M5 Strategy Package evaluator.

Wing: code | Topic: strategy_package | Updated: 2026-11-25 13:22

Evaluator moved verbatim from the reviewed built-in source `src/forex_ai/strategy/v3/plugins/macro_fundamental_event.py`;
signal rules, indicators and SL/TP math are unchanged. FX-AI owns financial
authority; this package carries no certification and no trade grant.
"""
from __future__ import annotations

import json
import math
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from forex_ai.journal.db import session
from forex_ai.macro.two_pass import (
    EVENT_MACRO_SIGNAL,
    EVENT_MACRO_PASS1_APPROVED,
    PASS1_DIRECTION_CONFIDENCE_MIN,
    PASS1_IMPACT_MIN,
    MacroFlowStore,
    compute_news_id,
    evaluate_pass1_gate,
    make_macro_flow_id,
    make_meteor_id,
    pass2_evidence_fingerprint,
    normalize_direction,
    normalize_macro_asset,
    to_probability,
)
from forex_ai.market.indicators import atr
from forex_ai.strategy.contracts import (
    Candle,
    DecisionEvidence,
    Invalidation,
    MarketSnapshot,
    StrategyConfig,
    StrategyResult,
    build_candidate,
    fingerprint,
)

UTC = timezone.utc
REQUIRED_CLOSED_M5_BARS = 20
BAR_DURATION_M5 = timedelta(minutes=5)


def _parse_utc(raw: Any) -> datetime | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        dt = datetime.fromisoformat(raw.strip())
    except ValueError:
        return None
    if dt.tzinfo is None:
        return None
    return dt.astimezone(UTC)


def _extract_pass1_from_audit_row(
    payload: dict[str, Any],
    *,
    asset: str,
    now_utc: datetime,
    max_age_minutes: int,
    min_impact: float,
    min_confidence: float,
) -> dict[str, Any] | None:
    pub_dt = _parse_utc(payload.get("published_at_utc"))
    if pub_dt is None:
        return None
    age_min = (now_utc - pub_dt).total_seconds() / 60.0
    if not (0.0 <= age_min <= float(max_age_minutes)):
        return None

    # Format A: MACRO_PASS1_APPROVED payload
    if payload.get("asset") == asset and "direction" in payload and "impact_score" in payload:
        direction = normalize_direction(payload.get("direction"))
        impact = to_probability(payload.get("impact_score"))
        dir_conf = to_probability(payload.get("direction_confidence"))
        ok, _ = evaluate_pass1_gate(
            direction=direction,
            impact_score=impact,
            direction_confidence=dir_conf,
            min_impact=min_impact,
            min_confidence=min_confidence,
        )
        if not ok or impact is None or dir_conf is None:
            return None
        news_id = str(payload.get("news_id") or "")
        if not news_id:
            news_id = compute_news_id(
                text=str(payload.get("headline") or payload.get("text") or ""),
                source_title=str(payload.get("source_title") or payload.get("chat_title") or ""),
                published_at_utc=pub_dt,
            )
        return {
            "news_id": news_id,
            "macro_flow_id": str(payload.get("macro_flow_id") or make_macro_flow_id(news_id, asset)),
            "meteor_id": str(payload.get("meteor_id") or make_meteor_id(news_id, asset)),
            "asset": asset,
            "published_at_utc": pub_dt.isoformat(),
            "ingested_at_utc": str(payload.get("ingested_at_utc") or pub_dt.isoformat()),
            "direction": direction,
            "impact_score": impact,
            "direction_confidence": dir_conf,
            "headline": str(payload.get("headline") or "")[:220],
            "source_title": str(payload.get("source_title") or "")[:80],
            "age_minutes": round(age_min, 2),
        }

    # Format B: MACRO_NEWS_SIGNAL payload with V2 per-asset analysis
    analysis = payload.get("analysis")
    if not isinstance(analysis, dict):
        return None
    sym_key = "xau" if asset == "XAUUSD" else "btc"
    pass1_map = analysis.get("pass1")
    node = pass1_map.get(sym_key) if isinstance(pass1_map, dict) else None
    if isinstance(node, dict):
        direction = normalize_direction(node.get("direction"))
        impact = to_probability(node.get("impact_score"))
        dir_conf = to_probability(node.get("direction_confidence"))
    else:
        direction = normalize_direction(analysis.get(f"{sym_key}_direction") or analysis.get(f"{sym_key}_bias"))
        impact = to_probability(
            analysis.get(f"{sym_key}_impact_score")
            if f"{sym_key}_impact_score" in analysis
            else analysis.get(f"{sym_key}_relevance")
        )
        dir_conf = to_probability(analysis.get(f"{sym_key}_direction_confidence"))

    ok, _ = evaluate_pass1_gate(
        direction=direction,
        impact_score=impact,
        direction_confidence=dir_conf,
        min_impact=min_impact,
        min_confidence=min_confidence,
    )
    if not ok or impact is None or dir_conf is None:
        return None
    text = str(payload.get("text") or "")
    source = str(payload.get("chat_title") or "")
    news_id = str(payload.get("news_id") or "") or compute_news_id(
        text=text, source_title=source, published_at_utc=pub_dt
    )
    return {
        "news_id": news_id,
        "macro_flow_id": make_macro_flow_id(news_id, asset),
        "meteor_id": make_meteor_id(news_id, asset),
        "asset": asset,
        "published_at_utc": pub_dt.isoformat(),
        "ingested_at_utc": str(payload.get("ingested_at_utc") or pub_dt.isoformat()),
        "direction": direction,
        "impact_score": impact,
        "direction_confidence": dir_conf,
        "headline": text[:220],
        "source_title": source[:80],
        "age_minutes": round(age_min, 2),
    }


def _get_latest_macro_signal_v2(
    db_path: Path | None,
    symbol: str,
    now_utc: datetime,
    *,
    max_age_minutes: int = 120,
    min_impact: float = PASS1_IMPACT_MIN,
    min_direction_confidence: float = PASS1_DIRECTION_CONFIDENCE_MIN,
) -> tuple[dict[str, Any] | None, str]:
    """Return (active Pass 1 signal, reason_code). Never accepts unverified or expired signals."""
    if not db_path or not Path(db_path).is_file():
        return None, "NO_ACTIVE_MACRO_SIGNAL"
    asset = normalize_macro_asset(symbol)
    if asset is None:
        return None, "NO_ACTIVE_MACRO_SIGNAL"
    now = now_utc.astimezone(UTC)
    db = Path(db_path)

    # 1. Primary durable source: macro_flows_v2
    store = MacroFlowStore(db)
    flow_sig = store.load_active_approved_pass1(
        asset=asset,
        now_utc=now,
        max_age_minutes=max_age_minutes,
        min_impact=min_impact,
        min_confidence=min_direction_confidence,
    )
    if flow_sig is not None:
        return flow_sig, "PASS1_APPROVED"

    # 2. Audit fallback (for tests/projections writing directly to audit_events)
    with session(db) as con:
        rows = con.execute(
            "SELECT timestamp_utc, payload_json FROM audit_events "
            "WHERE event_type IN (?, ?) ORDER BY id DESC LIMIT 40",
            (EVENT_MACRO_PASS1_APPROVED, EVENT_MACRO_SIGNAL),
        ).fetchall()

    saw_expired = False
    for row in rows:
        try:
            payload = json.loads(row[1])
            if not isinstance(payload, dict):
                continue
            pub_dt = _parse_utc(payload.get("published_at_utc"))
            if pub_dt is not None:
                age_min = (now - pub_dt).total_seconds() / 60.0
                if age_min > float(max_age_minutes):
                    saw_expired = True
            sig = _extract_pass1_from_audit_row(
                payload,
                asset=asset,
                now_utc=now,
                max_age_minutes=max_age_minutes,
                min_impact=min_impact,
                min_confidence=min_direction_confidence,
            )
            if sig is not None:
                store.record_pass1_asset(
                    news_id=sig["news_id"],
                    asset=asset,
                    published_at_utc=_parse_utc(sig["published_at_utc"]) or now,
                    ingested_at_utc=_parse_utc(sig["ingested_at_utc"]) or now,
                    headline=sig["headline"],
                    source_title=sig["source_title"],
                    direction=sig["direction"],
                    impact_score=sig["impact_score"],
                    direction_confidence=sig["direction_confidence"],
                    status="REVIEWED",
                    passed=True,
                    reason="PASS1_APPROVED",
                    model_fingerprint=str(payload.get("model_fingerprint") or "audit_v2"),
                    latency_ms=0,
                )
                return sig, "PASS1_APPROVED"
        except (ValueError, TypeError, KeyError):
            continue

    with session(db) as con:
        has_table = con.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='macro_flows_v2'"
        ).fetchone()
        if has_table:
            old_row = con.execute(
                "SELECT published_at_utc FROM macro_flows_v2 WHERE asset=? AND pass1_passed=1 "
                "ORDER BY published_at_utc DESC LIMIT 1",
                (asset,),
            ).fetchone()
            if old_row is not None:
                pub_dt = _parse_utc(old_row[0])
                if pub_dt is not None and (now - pub_dt).total_seconds() / 60.0 > float(max_age_minutes):
                    saw_expired = True

    return None, ("MACRO_SIGNAL_EXPIRED" if saw_expired else "NO_ACTIVE_MACRO_SIGNAL")


def _validate_closed_m5_bars(bars: tuple[Candle, ...], now_utc: datetime) -> tuple[bool, str]:
    if len(bars) != REQUIRED_CLOSED_M5_BARS:
        return False, "INSUFFICIENT_CLOSED_BARS"
    now = now_utc.astimezone(UTC)
    prev_ts: datetime | None = None
    for bar in bars:
        bt = bar.time_utc.astimezone(UTC)
        if prev_ts is not None and bt <= prev_ts:
            return False, "INVALID_MARKET_DATA"
        prev_ts = bt
        if bt + BAR_DURATION_M5 > now:
            return False, "INVALID_MARKET_DATA"
        vals = (float(bar.open), float(bar.high), float(bar.low), float(bar.close))
        if not all(math.isfinite(v) and v > 0 for v in vals):
            return False, "INVALID_MARKET_DATA"
        if not math.isfinite(float(bar.volume)) or float(bar.volume) < 0:
            return False, "INVALID_MARKET_DATA"
    return True, "OK"


def evaluate(snapshot: MarketSnapshot, config: StrategyConfig, now_utc: datetime) -> StrategyResult:
    p = config.parameters
    tf_name = str(p.get("decision_timeframe", "M5"))
    tf = snapshot.timeframes.get(tf_name)
    req_bars = max(REQUIRED_CLOSED_M5_BARS, int(p.get("required_closed_bars", REQUIRED_CLOSED_M5_BARS)))
    if tf_name != "M5" or not tf or len(tf.closed_bars) < req_bars:
        evidence = DecisionEvidence(("INSUFFICIENT_CLOSED_BARS",), {"required": req_bars, "timeframe": tf_name})
        return StrategyResult(None, None, evidence, ("INSUFFICIENT_CLOSED_BARS",))

    closed_20 = tuple(tf.closed_bars[-REQUIRED_CLOSED_M5_BARS:])
    bars_ok, bars_reason = _validate_closed_m5_bars(closed_20, now_utc)
    if not bars_ok:
        evidence = DecisionEvidence((bars_reason,), {"timeframe": tf_name, "count": len(closed_20)})
        return StrategyResult(None, None, evidence, (bars_reason,))

    # Validate current live quote & tick freshness
    bid = float(getattr(snapshot, "bid", 0.0) or 0.0)
    ask = float(getattr(snapshot, "ask", 0.0) or 0.0)
    if not (math.isfinite(bid) and math.isfinite(ask) and bid > 0 and ask >= bid):
        evidence = DecisionEvidence(("INVALID_MARKET_DATA",), {"bid": bid, "ask": ask})
        return StrategyResult(None, None, evidence, ("INVALID_MARKET_DATA",))

    max_tick_age_s = int(p.get("max_tick_age_seconds", 15))
    quote_age_s = (now_utc.astimezone(UTC).timestamp() * 1000.0 - float(snapshot.market_time_msc)) / 1000.0
    if quote_age_s < -5.0 or quote_age_s > float(max_tick_age_s):
        evidence = DecisionEvidence(("INVALID_MARKET_DATA",), {"quote_age_seconds": round(quote_age_s, 2)})
        return StrategyResult(None, None, evidence, ("INVALID_MARKET_DATA",))

    # 1. Lookup Pass 1 approved macro signal (strict > 0.60 impact & > 0.70 direction_confidence, TTL from published_at_utc)
    raw_db = getattr(snapshot, "context", {}).get("db_path")
    db_path = Path(raw_db) if raw_db else None
    max_age_min = int(p.get("max_signal_age_minutes", 120))
    min_impact = float(p.get("min_relevance_score", PASS1_IMPACT_MIN))
    min_dir_conf = float(p.get("min_direction_confidence", PASS1_DIRECTION_CONFIDENCE_MIN))
    macro_sig, sig_reason = _get_latest_macro_signal_v2(
        db_path,
        snapshot.symbol,
        now_utc,
        max_age_minutes=max_age_min,
        min_impact=min_impact,
        min_direction_confidence=min_dir_conf,
    )
    if not macro_sig:
        reasons = ("NO_ACTIVE_MACRO_SIGNAL",) if sig_reason == "NO_ACTIVE_MACRO_SIGNAL" else (sig_reason, "NO_ACTIVE_MACRO_SIGNAL")
        evidence = DecisionEvidence(reasons, {"symbol": snapshot.symbol})
        return StrategyResult(None, None, evidence, reasons)

    side = macro_sig["direction"]
    if side not in ("BUY", "SELL"):
        evidence = DecisionEvidence(("NEUTRAL_MACRO_BIAS",), {})
        return StrategyResult(None, None, evidence, ("NEUTRAL_MACRO_BIAS",))

    # 2. Candidate preparation from 20 closed M5 candles + live quote (NO same-color PA rule in V2)
    atr_period = min(14, int(p.get("atr_period", 14)))
    atr_val = atr(closed_20, atr_period)
    if not math.isfinite(atr_val) or atr_val <= 0:
        evidence = DecisionEvidence(("INDICATOR_UNAVAILABLE",), {})
        return StrategyResult(None, None, evidence, ("INDICATOR_UNAVAILABLE",))

    entry = ask if side == "BUY" else bid
    from forex_ai.strategy.common.sl_normalization import resolve_symbol_min_stop, resolve_symbol_sl_bounds

    min_stop_dist = resolve_symbol_min_stop(snapshot.symbol, float(p.get("min_stop_distance", 5.0)), snapshot=snapshot)
    stop_buffer_atr = float(p.get("stop_buffer_atr", 0.2))
    buffer = stop_buffer_atr * atr_val
    recent_swing = closed_20[-5:]
    if side == "BUY":
        raw_stop = min(b.low for b in recent_swing) - buffer
        raw_risk = entry - raw_stop
    else:
        raw_stop = max(b.high for b in recent_swing) + buffer
        raw_risk = raw_stop - entry

    risk = max(raw_risk, min_stop_dist)
    ceiling = float(p.get("max_risk_usd", 10.0))
    if not 0 < ceiling < 12 or min_stop_dist > ceiling:
        return StrategyResult.no_setup("INVALID_RISK_RANGE", {"min_allowed": min_stop_dist})
    risk = min(risk, ceiling)
    min_risk_atr = float(p.get("min_risk_atr", 0.2))
    max_risk_atr = float(p.get("max_risk_atr", 6.0))
    lo_bound, hi_bound = resolve_symbol_sl_bounds(
        snapshot,
        {**p, "min_risk_atr": min_risk_atr, "max_risk_atr": max_risk_atr},
        atr_val=atr_val,
        default_min_sl_atr=min_risk_atr,
        default_max_sl_atr=max_risk_atr,
    )
    if risk < lo_bound or risk > hi_bound:
        evidence = DecisionEvidence(("INVALID_RISK_RANGE",), {"risk": risk, "atr": atr_val, "min_allowed": lo_bound, "max_allowed": hi_bound})
        return StrategyResult(None, None, evidence, ("INVALID_RISK_RANGE",))

    stop = entry - risk if side == "BUY" else entry + risk
    target_r = float(p.get("target_r", 2.0))
    target = entry + risk * target_r if side == "BUY" else entry - risk * target_r

    closed_20_dicts = [
        {
            "t": b.time_utc.astimezone(UTC).isoformat(),
            "o": float(b.open),
            "h": float(b.high),
            "l": float(b.low),
            "c": float(b.close),
            "v": float(b.volume),
        }
        for b in closed_20
    ]
    candles_sha256 = fingerprint(closed_20_dicts)
    # Evidence is stable for the same 20 closed M5 bars + strategy version.
    # Dynamic bid/ask/spread/tick freshness remain deterministic risk inputs.
    pass2_fp = pass2_evidence_fingerprint(
        news_id=str(macro_sig["news_id"]), asset=str(macro_sig["asset"]),
        symbol=snapshot.symbol, side=side,
        candles_sha256=candles_sha256,
        strategy_config_fingerprint=config.fingerprint,
    )
    spread = round(ask - bid, 8)
    news_id = str(macro_sig["news_id"])
    macro_flow_id = str(macro_sig["macro_flow_id"])
    meteor_id = str(macro_sig["meteor_id"])
    asset = str(macro_sig["asset"])

    expiry = now_utc + timedelta(minutes=int(p.get("expiry_minutes", 120)))
    evidence = DecisionEvidence(
        ("MACRO_FUNDAMENTAL_V2_CANDIDATE_PREPARED",),
        {
            "side": side,
            "news_id": news_id,
            "asset": asset,
            "macro_flow_id": macro_flow_id,
            "meteor_id": meteor_id,
            "published_at_utc": macro_sig["published_at_utc"],
            "ingested_at_utc": macro_sig["ingested_at_utc"],
            "macro_source": macro_sig["source_title"],
            "macro_text": macro_sig["headline"],
            "impact_score": macro_sig["impact_score"],
            "macro_relevance": macro_sig["impact_score"],
            "direction_confidence": macro_sig["direction_confidence"],
            "pass1_direction": macro_sig["direction"],
            "candles_sha256": candles_sha256,
            "pass2_evidence_fingerprint": pass2_fp,
            "candles_count": REQUIRED_CLOSED_M5_BARS,
            "closed_bars_20": closed_20_dicts,
            "market_snapshot_fingerprint": snapshot.decision_fingerprint,
            "bid": bid,
            "ask": ask,
            "spread_at_signal": spread,
            "entry": entry,
            "stop": stop,
            "target": target,
            "risk": risk,
            "target_r": target_r,
            "timeframe": "M5",
        },
    )

    candidate = build_candidate(
        snapshot=snapshot,
        config=config,
        side=side,
        entry=entry,
        stop_loss=stop,
        take_profit=target,
        generated_at_utc=now_utc,
        expires_at_utc=expiry,
        evidence=evidence,
        decision_timeframe=tf_name,
        opportunity_key=f"macro-v2:{macro_flow_id}",
    )

    if db_path is not None and db_path.is_file():
        MacroFlowStore(db_path).record_candidate_prepared(
            macro_flow_id=macro_flow_id,
            candidate_id=candidate.candidate_id,
            candles_sha256=candles_sha256,
            snapshot_fingerprint=pass2_fp,
            proposed_order={
                "side": side,
                "entry": entry,
                "stop_loss": stop,
                "take_profit": target,
                "risk": risk,
                "target_r": target_r,
                "spread": spread,
                "timeframe": "M5",
                "closed_bars": REQUIRED_CLOSED_M5_BARS,
                "quote_bid": bid,
                "quote_ask": ask,
            },
            as_of_utc=now_utc,
            strategy_config_fingerprint=config.fingerprint,
        )

    return StrategyResult(
        candidate=candidate,
        invalidation=Invalidation("MACRO_MOMENTUM_VIOLATED", stop, "Giá phá vỡ ngưỡng phòng thủ cấu trúc M5"),
        evidence=evidence,
        no_setup_reason_codes=(),
    )


from forex_ai.strategy.v3.base import BaseStrategy, register_strategy

class _Evaluator(BaseStrategy):
    """Self-contained Strategy V3 plugin for macro_fundamental_event."""

    def history_requirements(self, params: Any) -> dict[str, int]:
        p = params.model_dump() if hasattr(params, 'model_dump') else dict(params)
        dtf = str(p.get('decision_timeframe') or 'M5')
        return {dtf: 60}

    def evaluate(self, snapshot: MarketSnapshot, config: StrategyConfig, now_utc: datetime) -> StrategyResult:
        return evaluate(snapshot, config, now_utc)

# --- Package binding: exact identity/scope, then the unchanged evaluator.
from forex_ai.strategy.contracts import DecisionEvidence, StrategyResult
from forex_ai.strategy.scope import market_scope_reason

from .parameters import Parameters


@register_strategy("xauusd_m5_macro_fundamental_event", "2.0.0", Parameters,
                   symbols=("XAUUSD",), signal_clock="closed_bar",
                   description="Macro Fundamental Event XAUUSD/M5 scoped package")
class Strategy(_Evaluator):
    """Package binding: exact identity/scope, then the unchanged evaluator."""

    def evaluate(self, snapshot, config, now_utc):
        if (config.version.strategy_id != self.metadata.strategy_id
                or config.version.version != self.metadata.version
                or config.symbols != self.metadata.symbols
                or config.parameters.get("decision_timeframe") != "M5"):
            reason = "PACKAGE_BINDING_MISMATCH"
        else:
            reason = market_scope_reason(config, snapshot)
        if reason:
            return StrategyResult(None, None, DecisionEvidence((reason,), {}), (reason,))
        return super().evaluate(snapshot, config, now_utc)
