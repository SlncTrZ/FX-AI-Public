"""Condition coverage for every registered strategy, audited as research.

Ordinary strategies never use this as their entry evaluator. The explicit
Super Nova experiment may consume confirmed audit records through its own
candidate/risk pipeline; UI events never grant execution rights. Entry parity for
active strategies requires separate evidence/backtesting before changing gates.

Wing: code | Topic: market_conditions | Updated: 2026-12-03 23:09

Rows, instruments and decision timeframes come from the reviewed package catalog.
The indicator set is one documented diagnostic proxy shared by every row: it makes
no per-strategy claim and is never promoted to entry authority, so there is no
per-strategy ID table here.
"""
from __future__ import annotations

import hashlib
import math
import json
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from pathlib import Path
from typing import Callable, Mapping

from forex_ai.advisory.decision_provider import DecisionProviderProtocol, GateUnavailable, review_timeout_kwargs
from forex_ai.advisory.usage import measured_usage
from forex_ai.journal.db import log_audit_event, session
from forex_ai.market.signal_wall_decision import _parse_with_provenance

POLICY = "strategy-conditions-observe-v1"
# Keep the dashboard protocol, but rotate fingerprints so the first new
# snapshot cannot match reviews from the permissive parser.
_SCORE_EVIDENCE_POLICY = "provider-confidence-and-distribution-v1"
EVENT = "STRATEGY_CONDITION_REVIEW"
TRIGGER_RATIO = .40
UTC = timezone.utc

# Observational entry-condition proxies. They do NOT claim equivalence with any
# strategy's execution conditions, nor change admission. Every row reports the
# same five independently named checks.
DIAGNOSTIC_INDICATORS: tuple[str, ...] = ("ST", "EMA", "RSI", "ADX", "VOL")


@dataclass(frozen=True)
class ConditionSpec:
    """One catalog row: instrument, decision timeframe, diagnostic checks."""

    instrument: str
    timeframe: str
    indicators: tuple[str, ...] = DIAGNOSTIC_INDICATORS


@lru_cache(maxsize=1)
def catalog_conditions() -> Mapping[str, ConditionSpec]:
    """Registered package -> catalog metadata, sorted by package identity.

    Returns:
        Mapping of package id to its instrument/timeframe/diagnostic checks. An
        unreadable catalog yields an empty mapping (the observer then reports no
        rows instead of guessing).
    """
    from forex_ai.config import PROJECT_ROOT
    from forex_ai.strategy.v3.registry import REGISTRY, StrategyRegistryError

    try:
        REGISTRY.ensure_loaded(PROJECT_ROOT)
    except StrategyRegistryError:
        return {}
    return {
        package.descriptor.strategy_id: ConditionSpec(
            instrument=package.descriptor.instrument,
            timeframe=package.descriptor.decision_timeframe,
        )
        for package in REGISTRY.release_catalog()
    }


def _same_instrument(symbol: str, instrument: str) -> bool:
    from forex_ai.mt5.symbols import normalize_symbol

    try:
        return normalize_symbol(symbol) == normalize_symbol(instrument)
    except (TypeError, ValueError):
        return False


def evaluate_conditions(wall: dict, strategy_id: str, side: str, *,
                        enabled: bool = True) -> dict:
    spec = catalog_conditions().get(strategy_id)
    if spec is None or side not in ("BUY", "SELL"):
        raise ValueError("UNKNOWN_CONDITIONS_STRATEGY")
    tf, ids = spec.timeframe, spec.indicators
    frame = next((r for r in wall["timeframes"] if r["timeframe"] == tf), None)
    cells = {c["indicator"]:c for c in frame["cells"]} if frame else {}
    direction = "BULL" if side == "BUY" else "BEAR"
    checks = []
    for cid in ids:
        c = cells.get(cid, {})
        state = c.get("state", "UNKNOWN")
        freshness = c.get("closed_utc")
        available = state in ("BULL", "BEAR", "NEUTRAL") and bool(freshness)
        checks.append({"id": cid, "status": "PASS" if available and state == direction
                       else "FAIL" if available else "UNKNOWN",
                       "closed_utc": freshness if available else None,
                       "value": c.get("value") if available and type(c.get("value")) in (int,float) and math.isfinite(c["value"]) else None,
                       "rule": str(c.get("rule") or "")[:128] if available else ""})
    matched = sum(c["status"] == "PASS" for c in checks)
    available = sum(c["status"] != "UNKNOWN" for c in checks)
    ratio = matched / len(checks)
    # 40% means 2/5, not two arbitrarily visible cells. Require at least
    # four legitimate observations before requesting costly model inference.
    eligible = bool(wall.get("market_state") == "ACTIVE" and
                    available >= 4 and ratio >= TRIGGER_RATIO)
    signature = {"policy": POLICY, "score_evidence_policy": _SCORE_EVIDENCE_POLICY,
                 "symbol": wall["symbol"], "strategy_id":strategy_id,
                 "side":side, "checks":checks}
    digest = hashlib.sha256(json.dumps(signature, sort_keys=True).encode()).hexdigest()
    return {"policy_version":POLICY, "symbol":wall["symbol"],
            "strategy_id":strategy_id, "side":side, "timeframe":tf,
            "checks":checks, "passed":matched, "available":available,
            "total":len(checks), "match_ratio":round(ratio,4),
            "eligible_for_d3":eligible, "enabled":bool(enabled),
            "evidence_fingerprint":digest, "diagnostic_only":True}


CONDITION_BAR_COLUMNS: tuple[str, ...] = ("open", "high", "low", "close",
                                          "ema20", "ema50", "ema200")

# Evaluation policies are part of the audit identity, so every representation
# keeps a distinct one. "full" and "compact_context5" are frozen values already
# written into the journal; change them only with a migration.
CONDITION_EVALUATION_POLICIES: Mapping[str, str] = {
    "full": "continuous-d3-v3",
    "format_only": "continuous-d3-v4-format-only",
    "compact_context5": "continuous-d3-v4-compact-context5",
}

CONDITION_PROJECTION_INSTRUCTIONS: Mapping[str, str] = {
    "format_only": (
        " Arrays use bar_columns (closed_utc first). Every timeframe carries its "
        "complete closed-bar sequence ordered oldest to newest; summaries restate "
        "the same values as named fields."
    ),
    "compact_context5": (
        " Arrays use bar_columns. Decision-timeframe bars are ordered oldest to newest. "
        "Context frames provide five recent bars and summaries, not a full sequence."
    ),
}


def compact_condition_market(market: dict, decision_tf: str) -> dict:
    """Keep full decision-clock history; summarize contextual clocks explicitly."""
    columns = CONDITION_BAR_COLUMNS
    summaries = ("atr14", "adx14", "range_width_atr", "range_class", "ema50_slope_atr",
                 "chop_index", "linreg_slope_atr", "kama_direction")
    frames = {}
    for name, frame in market["timeframes"].items():
        bars = frame["bars"]
        if any(set(bar) != {"closed_utc", *columns} for bar in bars):
            raise ValueError("CONDITION_BAR_SCHEMA_UNSUPPORTED")
        projected = {k: frame[k] for k in ("status", "closed_utc", *summaries) if k in frame}
        if name == decision_tf:
            projected["bars"] = [[bar[column] for column in columns] for bar in bars]
        elif bars:
            # Keep a short contextual trajectory, not just a terminal snapshot.
            projected["recent_bars"] = [[bar[column] for column in columns] for bar in bars[-5:]]
        frames[name] = projected
    return {"symbol": market["symbol"], "diagnostic_only": True,
            "decision_timeframe": decision_tf, "bar_columns": columns, "timeframes": frames}


def format_only_condition_market(market: dict, decision_tf: str) -> dict:
    """Re-encode the complete packet without removing any evidence.

    Control condition for the compact projection: every timeframe keeps its full
    bar sequence (in source order), every bar keeps ``closed_utc`` plus every
    price/EMA column, and every frame summary/top-level field survives. Only the
    representation changes (columnar rows instead of per-bar mappings), so a
    decision that flips here cannot be explained by lost context.
    """
    columns = ("closed_utc", *CONDITION_BAR_COLUMNS)
    frames = {}
    for name, frame in market["timeframes"].items():
        bars = frame["bars"]
        if any(set(bar) != set(columns) for bar in bars):
            raise ValueError("CONDITION_BAR_SCHEMA_UNSUPPORTED")
        summaries = {k: v for k, v in frame.items()
                     if k not in ("bars", "status", "closed_utc")}
        frames[name] = {
            **summaries,
            **{k: frame[k] for k in ("status", "closed_utc") if k in frame},
            "bars": [[bar[column] for column in columns] for bar in bars],
        }
    envelope = {k: v for k, v in market.items()
                if k not in ("symbol", "diagnostic_only", "timeframes")}
    return {**envelope, "symbol": market["symbol"], "diagnostic_only": True,
            "decision_timeframe": decision_tf, "bar_columns": columns,
            "timeframes": frames}


def review_conditions(db_path: Path, *, evidence: dict, provider: DecisionProviderProtocol | None,
                      now_utc: datetime, retry_seconds: float = .5,
                      confidence_floor: float = .75, context: dict | None = None,
                      compact_bars: bool = False, projection: str = "full",
                      timeout_override: float | None = None) -> dict:
    """One D3 diagnostic per unique closed-bar input; retry only unavailable calls.

    A low model confidence is a completed REVIEWED result, not a reason to
    repeatedly spend inference latency on identical evidence. Live broker
    quotes are checked by the watcher but never used as changing prompt salt.

    ``projection`` selects how closed-bar evidence is encoded, never how much of
    it is kept: ``full`` (default), ``format_only`` (all data, columnar layout)
    or ``compact_context5`` (decision bars plus five contextual bars). Each
    projection stamps its own evaluation policy, so cached audits never mix.
    ``compact_bars=True`` is the legacy switch and wins over ``projection``.
    """
    if compact_bars:
        projection = "compact_context5"
    if projection not in CONDITION_EVALUATION_POLICIES:
        raise ValueError("CONDITION_PROJECTION_UNSUPPORTED")
    if not evidence.get("eligible_for_d3"):
        return {**evidence, "status": "BELOW_THRESHOLD", "confirmed": False}
    model_fp = provider.fingerprint if provider else "UNAVAILABLE"
    market = (context or {}).get("market_evidence")
    if not (isinstance(market, dict)
            and market.get("schema_version") in ("decision-market-evidence-v1", "d3-market-evidence-v1")
            and market.get("symbol") == evidence["symbol"]
            and market.get("diagnostic_only") is True
            and isinstance(market.get("fingerprint"), str)
            and len(market["fingerprint"]) == 64):
        market = None
    packet = {"symbol": evidence["symbol"], "strategy_id": evidence["strategy_id"],
              "side": evidence["side"], "timeframe": evidence["timeframe"],
              "match_ratio": evidence["match_ratio"], "checks": evidence["checks"],
              "scope": "research_only", "confirmation_floor": confidence_floor,
              "condition_fingerprint": evidence["evidence_fingerprint"],
              "market_context": {"status": "CLOSED_BAR_EVIDENCE" if market
                                 else "CLOSED_BAR_EVIDENCE_UNAVAILABLE"}}
    if market is not None:
        if projection == "format_only":
            packet["market_evidence"] = format_only_condition_market(market, evidence["timeframe"])
        elif projection == "compact_context5":
            packet["market_evidence"] = compact_condition_market(market, evidence["timeframe"])
        else:
            packet["market_evidence"] = market
    input_fp = hashlib.sha256(json.dumps(
        packet, sort_keys=True, separators=(",", ":"), allow_nan=False
    ).encode()).hexdigest()
    evaluation_policy = CONDITION_EVALUATION_POLICIES[projection]
    identity = hashlib.sha256(
        (evaluation_policy + ":" + POLICY + ":" + input_fp + ":" + model_fp).encode()
    ).hexdigest()
    with session(db_path) as conn:
        row = conn.execute(
            "SELECT payload_json FROM audit_events WHERE event_type=? "
            "AND entity_id=? ORDER BY id DESC LIMIT 1",
            (EVENT, identity),
        ).fetchone()
    now = now_utc.astimezone(UTC)
    if row:
        try:
            stored = json.loads(row["payload_json"])
            age = (now - datetime.fromisoformat(stored["observed_at"]).astimezone(UTC)).total_seconds()
            compatible = (stored.get("evaluation_policy") == evaluation_policy
                          and stored.get("input_fingerprint") == input_fp
                          and stored.get("model_fingerprint") == model_fp
                          and stored.get("score_evidence_policy") == _SCORE_EVIDENCE_POLICY
                          and 0 <= age)
            # Reviewed low-confidence results are just as immutable as high ones.
            if compatible and stored.get("status") == "REVIEWED":
                return stored
            if compatible and age < max(10, retry_seconds):
                return stored
        except (KeyError, ValueError, TypeError, OverflowError):
            pass

    choice, confidence, probability = None, None, None
    provider_scores = False
    status = "D3_UNAVAILABLE"
    usage = measured_usage({}, source="NO_PROVIDER_CALL")
    used_model = None
    error_code = None
    started = time.perf_counter()
    if provider:
        usage = measured_usage({})
        try:
            state = json.dumps(packet, sort_keys=True, separators=(",", ":"))
            questions = {"signal": {"type": "choice",
                    "instructions": (
                        "Classify documented CLOSED-candle evidence, OHLC trends and "
                        "MA sequences. BULLISH/BEARISH/MIXED/NO_SIGNAL describe "
                        "research direction only, NOT probability of trade profit "
                        "or permission to execute. Never infer missing data."
                    ),
                    "criteria": {"BULLISH": "Evidence predominantly bullish",
                                 "BEARISH": "Evidence predominantly bearish",
                                 "MIXED": "Conflicting evidence",
                                 "NO_SIGNAL": "Insufficient evidence"}}}
            if market is not None and projection in CONDITION_PROJECTION_INSTRUCTIONS:
                questions["signal"]["instructions"] += CONDITION_PROJECTION_INSTRUCTIONS[projection]
            with_meta = getattr(provider, "decide_questions_with_meta", None)
            if callable(with_meta):
                response = with_meta(state=state, questions=questions,
                                     **review_timeout_kwargs(with_meta, timeout_override))
                if not (isinstance(response, tuple) and len(response) == 2
                        and all(isinstance(item, dict) for item in response)):
                    raise ValueError("DECISION_METADATA_INVALID")
                doc, meta = response
                usage = measured_usage(meta)
                used_model = meta.get("model")
            else:
                doc = provider.decide_questions(state=state, questions=questions,
                                                **review_timeout_kwargs(provider.decide_questions, timeout_override))
            choice, confidence, probability, provider_scores = _parse_with_provenance(doc)
            status = "REVIEWED"
        except GateUnavailable as exc:
            reason = str(exc)
            error_code = reason if reason.startswith("D3_") and reason.isascii() and reason.replace("_", "").isalnum() and len(reason) <= 64 else "D3_UNAVAILABLE"
        except (ValueError, TypeError, OverflowError):
            error_code = "D3_INVALID_REVIEW"
    confirmed = bool(status == "REVIEWED" and provider_scores and choice ==
                     ("BULLISH" if evidence["side"] == "BUY" else "BEARISH") and
                     confidence is not None and probability is not None and
                     confidence >= confidence_floor and probability >= confidence_floor)
    if evidence.get("valid_until"):
        try:
            if now > datetime.fromisoformat(evidence["valid_until"]).astimezone(UTC):
                confirmed, status = False, "EXPIRED"
        except (ValueError, TypeError):
            confirmed, status = False, "EXPIRED"
    result = {**evidence, "observed_at": now.isoformat(),
              "evaluation_policy": evaluation_policy,
              "attempt_id": uuid.uuid4().hex,
              "completed_at": datetime.now(UTC).isoformat(),
              "input_fingerprint": input_fp,
              "market_evidence_fingerprint": market["fingerprint"] if market else None,
              "latency_ms": round((time.perf_counter() - started)*1000, 2),
              "confidence_floor": confidence_floor, "confirmed_for_trading": False,
              "model_fingerprint": model_fp, "used_model": used_model, **usage,
              "status": status, "error_code": error_code, "choice": choice,
              "confidence": confidence, "choice_probability": probability,
              "score_evidence_policy": _SCORE_EVIDENCE_POLICY,
              "score_provenance": ("PROVIDER_CONFIDENCE_AND_DISTRIBUTION" if provider_scores
                                   else "DIAGNOSTIC_ONLY" if status == "REVIEWED" else "UNAVAILABLE"),
              "confirmed": confirmed}
    log_audit_event(db_path, event_type=EVENT, source="condition_observer",
                    symbol=evidence["symbol"], entity_id=identity, payload=result)
    return result


SNAPSHOT_EVENT = "STRATEGY_CONDITIONS_SNAPSHOT"


def build_snapshot(wall: dict, *, enabled: Mapping[str, bool],
                   now_utc: datetime, market_evidence_ref: str | None = None) -> dict:
    """All sides and outcomes, including below threshold, for parity studies."""
    symbol = wall["symbol"]
    conditions = catalog_conditions()
    rows = [
        evaluate_conditions(wall, sid, side, enabled=enabled.get(sid, False))
        for sid, spec in conditions.items()
        if _same_instrument(symbol, spec.instrument)
        for side in ("BUY", "SELL")
    ]
    m15 = next((f for f in wall["timeframes"] if f["timeframe"] == "M15"), None)
    closed = m15["cells"][0].get("closed_utc") if m15 and m15["cells"] else None
    stable = {
        "policy_version": POLICY,
        "symbol": symbol,
        "closed_m15_utc": closed,
        "market_state": wall.get("market_state","UNKNOWN"),
        "rows": [{k: r[k] for k in ("strategy_id", "side", "timeframe",
                                   "passed", "available", "total", "match_ratio",
                                   "eligible_for_d3", "enabled",
                                   "evidence_fingerprint","checks")} for r in rows],
    }
    if market_evidence_ref is not None:
        if not isinstance(market_evidence_ref, str) or len(market_evidence_ref) != 64:
            raise ValueError("MARKET_EVIDENCE_REF_INVALID")
        stable["market_evidence_ref"] = market_evidence_ref
    digest = hashlib.sha256(json.dumps(stable, sort_keys=True).encode()).hexdigest()
    return {**stable, "observed_at": now_utc.astimezone(UTC).isoformat(),
            "snapshot_fingerprint": digest, "diagnostic_only": True}


def observe_snapshot(db_path: Path, wall: dict, *, enabled: Mapping[str, bool],
                     now_utc: datetime, market_evidence_ref: str | None = None) -> dict:
    """One heartbeat per minute for identical evidence; evidence fingerprint stays stable."""
    result = build_snapshot(wall, enabled=enabled, now_utc=now_utc,
                            market_evidence_ref=market_evidence_ref)
    identity = result["snapshot_fingerprint"]+":"+str(int(now_utc.timestamp())//60)
    with session(db_path) as con:
        exists = con.execute(
            "SELECT 1 FROM audit_events WHERE event_type=? AND entity_id=? LIMIT 1",
            (SNAPSHOT_EVENT, identity),
        ).fetchone()
    if not exists:
        log_audit_event(db_path, event_type=SNAPSHOT_EVENT,
                        source="condition_observer", symbol=wall["symbol"],
                        entity_id=identity, payload=result)
    return result


class ResearchBudgetExhausted(Exception):
    """Stop the current sweep while preserving completed reviews."""


def observe_all(db_path: Path, wall: dict, provider: DecisionProviderProtocol | None, *,
                enabled: Mapping[str, bool], now_utc: datetime,
                market_context: dict | None = None, timeout_override: float | None = None,
                remaining: Callable[[], float] | None = None) -> list[dict]:
    """Audit eligible side/strategy including observe-only; no orders, no permissions."""
    results = []
    conditions = catalog_conditions()
    # A candidate link requires the scanner's OWN accepted-candidate audit
    # plus exact M15 source candle and the strategy's decision candle window.
    # Merely matching symbol, side and recent time is insufficient evidence.
    m15 = next((f for f in wall["timeframes"] if f["timeframe"]=="M15"), None)
    m15_closed = m15["cells"][0].get("closed_utc") if m15 and m15["cells"] else None
    candidate_index: dict[tuple[str,str,str], set[str]] = {}
    with session(db_path) as conn:
        accepted = conn.execute(
            "SELECT payload_json FROM audit_events WHERE event_type='V1_CANDIDATE_ACCEPTED' "
            "ORDER BY id DESC LIMIT 160"
        ).fetchall()
    if m15_closed:
        for raw in accepted:
            try:
                entry = json.loads(raw["payload_json"])
                candidate = entry["candidate"]
                sid = entry["strategy_id"]
                sym, side, cid = (entry["symbol"], candidate["side"], candidate["candidate_id"])
                if (not isinstance(cid,str) or not 1<=len(cid)<=128 or
                        sym!=wall["symbol"] or sid not in conditions or
                        candidate.get("symbol")!=sym):
                    continue
                source_m15 = datetime.fromisoformat(
                    entry["closed_m15_time_utc"]).astimezone(UTC)+timedelta(minutes=15)
                if source_m15.isoformat()!=m15_closed:
                    continue
                tf = conditions[sid].timeframe
                frame = next((f for f in wall["timeframes"] if f["timeframe"]==tf), None)
                tf_close = frame["cells"][0].get("closed_utc") if frame and frame["cells"] else None
                if not tf_close:
                    continue
                ts = datetime.fromisoformat(candidate["generated_at_utc"]).astimezone(UTC)
                window_start = datetime.fromisoformat(tf_close).astimezone(UTC)
                interval = timedelta(minutes=15 if tf=="M15" else 5)
                if not window_start<=ts<window_start+interval:
                    continue
                candidate_index.setdefault((sid,sym,side),set()).add(cid)
            except (KeyError,ValueError,TypeError,OverflowError,AttributeError):
                continue
    candidates_for_review = []
    for sid, spec in conditions.items():
        if not _same_instrument(wall["symbol"], spec.instrument):
            continue
        for side in ("BUY","SELL"):
            evidence=evaluate_conditions(wall,sid,side,enabled=enabled.get(sid,False))
            if evidence["eligible_for_d3"]:
                matched_ids = candidate_index.get((sid,wall["symbol"],side),set())
                candidate_id = next(iter(matched_ids)) if len(matched_ids)==1 else None
                if candidate_id:
                    evidence["candidate_id"] = candidate_id
                    evidence["evidence_fingerprint"] = hashlib.sha256(
                        (evidence["evidence_fingerprint"]+":"+candidate_id).encode()
                    ).hexdigest()
                candidates_for_review.append(evidence)
    # Explicit research sweeps cover all eligible evidence. The deployed
    # continuous watcher performs fair, completion-paced requests separately.
    if candidates_for_review:
        offset=int(now_utc.astimezone(UTC).timestamp()//60)%len(candidates_for_review)
        rotated=candidates_for_review[offset:]+candidates_for_review[:offset]
        for evidence in rotated:
            timeout = timeout_override
            if remaining is not None:
                left = remaining()
                if left < 1.0:
                    raise ResearchBudgetExhausted
                timeout = min(timeout, left) if timeout is not None else left
            results.append(review_conditions(db_path,evidence=evidence,
                                             timeout_override=timeout,
                                             provider=provider,now_utc=now_utc,
                                             context={"market_evidence": market_context}))
    return results
