"""Durable candidate-only advisory telemetry. Never grants execution authority.

Audit contract: CANDIDATE_ADVISORY_ASSESSMENT / candidate_advisory;
entity_id=candidate_id. Latest event id wins. Confidence is model-reported
classification confidence, NOT win probability or regime confidence.
"""
from __future__ import annotations

from dataclasses import asdict
from datetime import datetime, timedelta, timezone
import json
import math
import uuid
from time import monotonic

from forex_ai.advisory.decision_provider import (
    ADVISORY_CONFIDENCE_REFERENCE, DecisionProviderProtocol, GateUnavailable, UniversalDecisionProvider,
)
from forex_ai.journal.db import session

UTC = timezone.utc
MAX_ATTEMPTS = 3
RETRY_DELAYS_SECONDS = (10, 30)
LEASE_SECONDS = 120
_MAX_ADVISORY_STATE_CHARS = 15000


def _compact_advisory_state(raw_json: str, *, max_chars: int = _MAX_ADVISORY_STATE_CHARS) -> str:
    """Trim oversized evidence.market_context.closed_bars to stay below the D3 state ceiling."""
    if len(raw_json) <= max_chars:
        return raw_json
    try:
        payload = json.loads(raw_json)
    except Exception:
        return raw_json
    if not isinstance(payload, dict):
        return raw_json
    evidence = payload.get("evidence")
    market_context = evidence.get("market_context") if isinstance(evidence, dict) else None
    if isinstance(market_context, dict) and isinstance(market_context.get("closed_bars"), dict):
        raw_bars: dict[str, list] = {
            str(tf): list(bars)
            for tf, bars in market_context["closed_bars"].items()
            if isinstance(bars, list)
        }
        primary_tf = str((payload.get("candidate") or {}).get("decision_timeframe") or "")
        for primary_keep, other_keep in ((12, 6), (8, 4), (5, 2), (3, 0)):
            trimmed: dict[str, list] = {}
            for tf, bars in raw_bars.items():
                keep = primary_keep if (tf == primary_tf or (not primary_tf and not trimmed)) else other_keep
                if keep > 0:
                    trimmed[tf] = bars[-keep:]
            market_context["closed_bars"] = trimmed
            market_context["closed_bars_compacted"] = True
            serialized = json.dumps(payload, default=str, separators=(",", ":"))
            if len(serialized) <= max_chars:
                return serialized
        market_context.pop("closed_bars", None)
        market_context["closed_bars_compacted"] = True
        market_context["closed_bars_dropped"] = True
    serialized = json.dumps(payload, default=str, separators=(",", ":"))
    return serialized if len(serialized) < len(raw_json) else raw_json


class CandidateAdvisoryQueue:
    def __init__(self, db_path):
        self.db_path = db_path
        with session(db_path) as con:
            con.execute("""CREATE TABLE IF NOT EXISTS candidate_advisory_v1(
                candidate_id TEXT PRIMARY KEY, input_json TEXT NOT NULL,
                result_json TEXT NOT NULL, enqueued_at_utc TEXT NOT NULL,
                status TEXT NOT NULL, owner TEXT, lease_until TEXT)""")

    def _publish(self, con, payload, now):
        con.execute("""INSERT INTO audit_events(
            timestamp_utc,epoch_ms,event_type,source,entity_id,payload_json)
            VALUES(?,?,?,?,?,?)""", (
                now.astimezone(UTC).isoformat(), int(now.timestamp() * 1000),
                "CANDIDATE_ADVISORY_ASSESSMENT", "candidate_advisory",
                payload["candidate_id"], json.dumps(payload),
            ))

    def enqueue(self, candidate, *, evidence, now_utc):
        payload = {
            "schema_version": "candidate-advisory-v1",
            "candidate_id": candidate.candidate_id, "status": "PENDING",
            "confidence": None, "threshold": ADVISORY_CONFIDENCE_REFERENCE,
            "confidence_source": None,
            "threshold_source": "ADVISORY_CONFIDENCE_REFERENCE",
            "reason": "AWAITING_CANDIDATE_ASSESSMENT", "choice": None,
            "decision": "PENDING",
            "authority": "ADVISORY_ONLY", "model_fingerprint": None,
            "model_name": None, "protocol": None,
            "assessed_at_utc": None,
        }
        request = {"candidate": asdict(candidate), "evidence": evidence}
        compacted_request = _compact_advisory_state(json.dumps(request, default=str))
        with session(self.db_path) as con:
            cur = con.execute("""INSERT OR IGNORE INTO candidate_advisory_v1(
                candidate_id,input_json,result_json,enqueued_at_utc,status)
                VALUES(?,?,?,?, 'PENDING')""", (
                    candidate.candidate_id, compacted_request,
                    json.dumps(payload), now_utc.astimezone(UTC).isoformat(),
                ))
            if cur.rowcount:
                self._publish(con, payload, now_utc)
        return candidate.candidate_id

    def enqueue_missing(self, *, now_utc, limit=50):
        """Recover persisted candidates missed by older scanners or a crash.

        Historical candidate timestamps and evidence remain unchanged; recovery
        grants no execution authority and never resets an existing assessment.
        """
        from forex_ai.journal.integration_repository import load_candidate

        with session(self.db_path) as con:
            rows = con.execute("""SELECT d.candidate_id FROM candidate_decisions d
                LEFT JOIN candidate_advisory_v1 q ON q.candidate_id=d.candidate_id
                WHERE q.candidate_id IS NULL
                ORDER BY d.generated_at_utc DESC LIMIT ?""", (limit,)).fetchall()
        for row in rows:
            candidate = load_candidate(self.db_path, row["candidate_id"])
            if candidate is not None:
                self.enqueue(candidate, evidence={"recovered_from": "persisted_candidate"},
                             now_utc=now_utc)
        return len(rows)

    def get(self, candidate_id):
        with session(self.db_path) as con:
            row = con.execute("SELECT result_json FROM candidate_advisory_v1 WHERE candidate_id=?",
                              (candidate_id,)).fetchone()
        return json.loads(row["result_json"]) if row else None

    def run_once(self, *, provider: DecisionProviderProtocol | None, now_utc=None, clock=None):
        now = now_utc or datetime.now(UTC)
        token = uuid.uuid4().hex
        with session(self.db_path) as con:
            con.execute("BEGIN IMMEDIATE")
            row = con.execute("""SELECT * FROM candidate_advisory_v1
                WHERE status='PENDING' AND (owner IS NULL OR lease_until<=?)
                AND (json_extract(result_json,'$.next_retry_at_utc') IS NULL
                     OR julianday(json_extract(result_json,'$.next_retry_at_utc'))<=julianday(?))
                ORDER BY enqueued_at_utc,candidate_id LIMIT 1""",
                (now.astimezone(UTC).isoformat(), now.astimezone(UTC).isoformat())).fetchone()
            if row is None:
                return None
            con.execute("UPDATE candidate_advisory_v1 SET owner=?,lease_until=? WHERE candidate_id=?",
                        (token, (now + timedelta(seconds=LEASE_SECONDS)).isoformat(), row["candidate_id"]))
        result = json.loads(row["result_json"])
        attempt = int(result.get("attempt_count", 0)) + 1
        result.update(attempt_count=attempt, started_at_utc=now.astimezone(UTC).isoformat(),
                      next_retry_at_utc=None)
        started = monotonic()
        result.update(queue_age_ms=max(0, int((now - datetime.fromisoformat(row["enqueued_at_utc"])).total_seconds()*1000)),
                      budget_seconds=getattr(provider, "total_timeout_budget_seconds", None),
                      model_name=None, protocol=None, model_fingerprint=None,
                      fallback_used=False, fallback_reason="")
        retry = False
        try:
            if provider is None:
                raise ValueError("PROVIDER_UNAVAILABLE")
            if (not isinstance(provider, UniversalDecisionProvider)
                    and getattr(provider, "protocol_name", None) != "decision_v1"):
                raise ValueError("CONFIDENCE_PROVENANCE_UNAVAILABLE")
            questions = {"action": {
                "type": "choice",
                "instructions": "Assess this candidate using supplied strategy evidence and price levels only. "
                                "This is retrospective/advisory telemetry, not execution permission. "
                                "Do not infer missing market facts; choose insufficient if evidence is inadequate.",
                "criteria": {"support": "Evidence supports candidate", "oppose": "Evidence conflicts",
                             "insufficient": "Evidence inadequate"},
            }}
            state_json = _compact_advisory_state(row["input_json"])
            if hasattr(provider, "decide_questions_with_meta"):
                document, meta = provider.decide_questions_with_meta(
                    **({"required_protocol": "decision_v1"} if isinstance(provider, UniversalDecisionProvider) else {}),
                    state=state_json,
                    questions=questions,
                )
                used_model = meta.get("model") or getattr(provider, "model_name", None)
                used_protocol = meta.get("protocol") or getattr(provider, "protocol_name", None)
                used_fingerprint = meta.get("model_fingerprint") or getattr(provider, "fingerprint", None)
                fallback_used = bool(meta.get("fallback_used", False))
                fallback_reason = str(meta.get("fallback_reason") or "")
            else:
                used_model = getattr(provider, "model_name", None)
                used_protocol = getattr(provider, "protocol_name", None)
                used_fingerprint = getattr(provider, "fingerprint", None)
                fallback_used = False
                fallback_reason = ""
                if used_protocol != "decision_v1":
                    raise ValueError("CONFIDENCE_PROVENANCE_UNAVAILABLE")
                document = provider.decide_questions(state=state_json, questions=questions)

            result.update(
                model_name=used_model,
                protocol=used_protocol,
                model_fingerprint=used_fingerprint,
                fallback_used=fallback_used,
                fallback_reason=fallback_reason,
            )
            # Other adapters currently synthesize missing confidence without provenance.
            # Do not publish their synthetic values as candidate measurements.
            if used_protocol != "decision_v1":
                raise ValueError("CONFIDENCE_PROVENANCE_UNAVAILABLE")
            answers = document.get("results", document.get("answers", document))
            action = answers.get("action", {})
            confidence = action.get("confidence")
            choice = action.get("choice")
            if (choice not in {"support", "oppose", "insufficient"}
                    or isinstance(confidence, bool) or not isinstance(confidence, (int, float))
                    or not math.isfinite(confidence) or not 0 <= confidence <= 1):
                raise ValueError("INVALID_CANDIDATE_RESPONSE")
            result.update(status="COMPLETED", choice=choice, confidence=float(confidence),
                          confidence_source="decision_provider.action.confidence",
                          reason="CANDIDATE_ASSESSED")
        except Exception as exc:
            safe_reason = str(exc) if str(exc) in {
                "PROVIDER_UNAVAILABLE", "CONFIDENCE_PROVENANCE_UNAVAILABLE",
                "INVALID_CANDIDATE_RESPONSE", "D3_INPUT_TOO_LARGE",
                "D3_PROVIDER_TIMEOUT", "D3_PROVIDER_RATE_LIMITED",
                "D3_PROVIDER_UNAVAILABLE", "D3_PROVIDER_AUTH_ERROR", "D3_INVALID_RESPONSE", "D3_PROVIDER_CLIENT_ERROR",
            } else "CANDIDATE_ASSESSMENT_" + type(exc).__name__
            transient = provider is None or isinstance(exc, (TimeoutError, ConnectionError))
            if isinstance(exc, GateUnavailable):
                transient = str(exc) in {
                    "D3_PROVIDER_TIMEOUT", "D3_PROVIDER_RATE_LIMITED", "D3_PROVIDER_UNAVAILABLE",
                }
            retry = transient and attempt < MAX_ATTEMPTS
            result.update(status="PENDING" if retry else "UNAVAILABLE", confidence=None,
                          confidence_source=None, choice=None, reason=safe_reason)
        now = clock() if clock else (now_utc or datetime.now(UTC))
        result["latency_ms"] = int((monotonic() - started) * 1000)
        if retry:
            delay = timedelta(seconds=RETRY_DELAYS_SECONDS[attempt - 1])
            result["next_retry_at_utc"] = (now + delay).astimezone(UTC).isoformat()
        result["decision"] = (result["choice"].upper() if result["status"] == "COMPLETED"
                              else result["status"])
        result["assessed_at_utc"] = now.astimezone(UTC).isoformat()
        with session(self.db_path) as con:
            con.execute("BEGIN IMMEDIATE")
            cur = con.execute("""UPDATE candidate_advisory_v1 SET status=?,result_json=?,owner=NULL,lease_until=NULL
                WHERE candidate_id=? AND owner=?""",
                (result["status"], json.dumps(result), row["candidate_id"], token))
            if cur.rowcount:
                self._publish(con, result, now)
        return row["candidate_id"]
