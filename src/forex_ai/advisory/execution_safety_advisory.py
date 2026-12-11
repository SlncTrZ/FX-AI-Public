"""Durable, post-preflight D3 safety *advisory*; never authorizes or vetoes execution.

The execution worker only enqueues a strict field-allowlisted snapshot. The existing
observation worker performs inference later. No credentials, raw MT5 response, or
broker send permission enter this queue. The decision is historical telemetry.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json
import math
from types import SimpleNamespace
import uuid
from typing import Any

from forex_ai.advisory.decision_provider import GateUnavailable, SafetyVerdict
from forex_ai.journal.db import session

UTC = timezone.utc
_EVENT = "EXECUTION_SAFETY_ADVISORY_ASSESSMENT"
_SOURCE = "execution_safety_advisory"
_REQUEST_FIELDS = ("action", "symbol", "type", "volume", "price", "sl", "tp")
_MARKET_FIELDS = ("strategy_id", "tick_age_ms", "bid", "ask", "spread_points",
                  "stop_distance_points", "target_distance_points")
LEASE_SECONDS = 120
RETRY_DELAYS_SECONDS = (10, 30)
MAX_ATTEMPTS = 3
RECOVERY_GRACE_SECONDS = 120  # Let the execution owner enqueue after reconciliation.


def _allowlist(data: dict[str, Any], fields: tuple[str, ...]) -> dict[str, str]:
    """Take only primitive facts; omit comments, magic, secrets and raw payloads."""
    clean: dict[str, str] = {}
    for key in fields:
        value = data.get(key)
        if type(value) not in (str, int, float, Decimal):
            continue
        if isinstance(value, (float, Decimal)) and not math.isfinite(float(value)):
            continue
        text = str(value)
        if len(text) <= 80:
            clean[key] = text
    return clean


class ExecutionSafetyAdvisoryQueue:
    def __init__(self, db_path):
        self.db_path = db_path
        with session(db_path) as con:
            con.execute("""CREATE TABLE IF NOT EXISTS execution_safety_advisory_v1(
                intent_id TEXT PRIMARY KEY,
                candidate_id TEXT NOT NULL,
                input_json TEXT NOT NULL,
                result_json TEXT NOT NULL,
                status TEXT NOT NULL,
                enqueued_at_utc TEXT NOT NULL,
                owner TEXT,
                lease_until TEXT
            )""")

    @staticmethod
    def _publish(con, *, intent_id: str, candidate_id: str, now: datetime, result: dict):
        public = {
            "schema_version": "execution-safety-advisory-v1",
            "intent_id": intent_id,
            "candidate_id": candidate_id,
            "status": result["status"],
            "decision": result.get("decision"),
            "reason_code": result.get("reason_code"),
            "confidence": result.get("confidence"),
            "threshold": result.get("threshold"),
            "model_fingerprint": result.get("model_fingerprint"),
            "latency_ms": result.get("latency_ms"),
            "authority": "ADVISORY_ONLY",
            "execution_effect": False,
            "assessment_phase": result.get("assessment_phase", "ASYNC_POST_PREFLIGHT"),
            "snapshot_provenance": result.get("snapshot_provenance", "CAPTURED_PRE_DISPATCH"),
            "broker_send_evidence": result.get("broker_send_evidence"),
            "assessed_at_utc": result.get("assessed_at_utc"),
            "attempt_count": result.get("attempt_count", 0),
        }
        con.execute("""INSERT INTO audit_events(
            timestamp_utc,epoch_ms,event_type,source,entity_id,payload_json)
            VALUES(?,?,?,?,?,?)""", (
            now.astimezone(UTC).isoformat(), int(now.timestamp()*1000),
            _EVENT, _SOURCE, intent_id, json.dumps(public, sort_keys=True),
        ))

    def enqueue(self, intent, request: dict, *, context: dict | None = None,
                now_utc: datetime, captured_at_utc: datetime | None = None) -> bool:
        if now_utc.tzinfo is None:
            raise ValueError("now_utc must be timezone-aware")
        now = now_utc.astimezone(UTC)
        captured = captured_at_utc or now
        if captured.tzinfo is None:
            raise ValueError("captured_at_utc must be timezone-aware")
        request_clean = _allowlist(request, _REQUEST_FIELDS)
        market_clean = _allowlist(context or {}, _MARKET_FIELDS)
        market_clean["captured_at_utc"] = captured.astimezone(UTC).isoformat()
        snapshot = {
            "intent": {
                "intent_id": intent.intent_id, "candidate_id": intent.candidate_id,
                "symbol": intent.symbol, "side": intent.side,
                "volume": str(intent.volume), "entry": str(intent.entry),
                "stop_loss": str(intent.stop_loss), "take_profit": str(intent.take_profit),
                "created_at_utc": intent.created_at_utc.astimezone(UTC).isoformat(),
            },
            "request": request_clean, "context": market_clean,
        }
        initial = {"status": "PENDING", "decision": "PENDING", "reason_code": "AWAITING_ASYNC_ADVISORY",
                   "confidence": None, "threshold": None, "model_fingerprint": None,
                   "latency_ms": None, "attempt_count": 0, "assessed_at_utc": None}
        with session(self.db_path) as con:
            changed = con.execute("""INSERT OR IGNORE INTO execution_safety_advisory_v1(
                intent_id,candidate_id,input_json,result_json,status,enqueued_at_utc)
                VALUES(?,?,?,?,?,?)""", (
                intent.intent_id, intent.candidate_id,
                json.dumps(snapshot, sort_keys=True), json.dumps(initial),
                "PENDING", now.isoformat(),
            )).rowcount
            if not changed:
                # If the background recovery raced ahead of a slow owner,
                # upgrade ONLY the synthetic audit gap to the actual frozen
                # pre-dispatch snapshot. Never reset a real model verdict.
                changed = con.execute(
                    """UPDATE execution_safety_advisory_v1
                       SET input_json=?, result_json=?, status='PENDING',
                           enqueued_at_utc=?, owner=NULL, lease_until=NULL
                       WHERE intent_id=? AND status='UNAVAILABLE'
                         AND json_extract(result_json,'$.assessment_phase')
                             ='ASYNC_RECOVERY_AUDIT_GAP'""",
                    (json.dumps(snapshot, sort_keys=True), json.dumps(initial),
                     now.isoformat(), intent.intent_id),
                ).rowcount
            if changed:
                self._publish(con, intent_id=intent.intent_id,
                              candidate_id=intent.candidate_id, now=now, result=initial)
        return bool(changed)

    def get(self, intent_id: str):
        with session(self.db_path) as con:
            row = con.execute(
                "SELECT result_json FROM execution_safety_advisory_v1 WHERE intent_id=?",
                (intent_id,),
            ).fetchone()
        return json.loads(row["result_json"]) if row else None

    def enqueue_missing(self, *, now_utc: datetime, limit: int = 50) -> int:
        """Recover a missing advisory audit after a crash or journal lock.

        Broker send is NEVER reconstructed from inference. A durable SEND
        receipt or an uncertain SEND_STARTED/UNKNOWN state may prove only
        that advisory capture was lost, not what the model would have said.
        Emit a terminal UNAVAILABLE audit from allowlisted OrderIntent fields;
        never replay live ticks as if captured before the broker attempt.
        No model call or execution-authority mutation occurs on this path.
        """
        if now_utc.tzinfo is None:
            raise ValueError("now_utc must be timezone-aware")
        bounded = max(0, min(int(limit), 100))
        if not bounded:
            return 0
        now = now_utc.astimezone(UTC)
        safe_before = (now - timedelta(seconds=RECOVERY_GRACE_SECONDS)).isoformat()
        count = 0
        with session(self.db_path) as con:
            con.execute("BEGIN IMMEDIATE")
            rows = con.execute(
                """SELECT i.intent_id,i.candidate_id,i.symbol,i.side,i.volume,
                          i.entry,i.stop_loss,i.take_profit,i.created_at_utc,
                          i.state,i.updated_at_utc,
                          (SELECT e.timestamp_utc FROM execution_broker_events_v1 e
                            WHERE e.intent_id=i.intent_id AND e.phase='SEND'
                            ORDER BY e.id DESC LIMIT 1) AS send_event_at_utc
                   FROM order_intents_v1 i
                   LEFT JOIN execution_safety_advisory_v1 q ON q.intent_id=i.intent_id
                   WHERE q.intent_id IS NULL
                     AND julianday(i.updated_at_utc) <= julianday(?)
                     AND NOT EXISTS (
                         SELECT 1 FROM execution_broker_events_v1 recent
                         WHERE recent.intent_id=i.intent_id
                           AND recent.phase='SEND'
                           AND julianday(recent.timestamp_utc)>julianday(?)
                     )
                     AND (
                       i.state IN (
                           'SEND_STARTED','UNKNOWN','ACCEPTED','PARTIALLY_FILLED',
                           'FILLED','PROTECTION_VERIFIED','RECONCILED'
                       ) OR EXISTS (
                           SELECT 1 FROM execution_broker_events_v1 e2
                           WHERE e2.intent_id=i.intent_id AND e2.phase='SEND'
                       )
                     )
                   ORDER BY i.updated_at_utc DESC,i.intent_id LIMIT ?""",
                (safe_before, safe_before, bounded),
            ).fetchall()
            for row in rows:
                send_recorded = row["send_event_at_utc"] is not None
                result = {
                    "status": "UNAVAILABLE",
                    "decision": "UNAVAILABLE",
                    "reason_code": (
                        "ADVISORY_CAPTURE_MISSING_AFTER_SEND_EVENT"
                        if send_recorded else "ADVISORY_CAPTURE_MISSING_DISPATCH_UNKNOWN"
                    ),
                    "confidence": None, "threshold": None,
                    "model_fingerprint": None, "latency_ms": None,
                    "attempt_count": 0, "assessed_at_utc": now.isoformat(),
                    "assessment_phase": "ASYNC_RECOVERY_AUDIT_GAP",
                    "snapshot_provenance": "PERSISTED_INTENT_ONLY",
                    "broker_send_evidence": (
                        "SEND_EVENT_RECORDED" if send_recorded else "NOT_VERIFIED"
                    ),
                    "authority": "ADVISORY_ONLY", "execution_effect": False,
                }
                snapshot = {
                    "intent": {
                        field: str(row[field]) for field in (
                            "intent_id","candidate_id","symbol","side","volume",
                            "entry","stop_loss","take_profit","created_at_utc"
                        )
                    },
                    "request": {},  # No original broker request persisted.
                    "context": {
                        "captured_at_utc": None,  # No historical quote reconstruction.
                        "recovery_source": "DURABLE_JOURNAL_INTENT_ONLY",
                        "broker_send_event_at_utc": row["send_event_at_utc"],
                    },
                }
                inserted = con.execute(
                    """INSERT OR IGNORE INTO execution_safety_advisory_v1(
                        intent_id,candidate_id,input_json,result_json,status,enqueued_at_utc)
                       VALUES(?,?,?,?,?,?)""",
                    (row["intent_id"], row["candidate_id"],
                     json.dumps(snapshot, sort_keys=True),
                     json.dumps(result, sort_keys=True),
                     "UNAVAILABLE", now.isoformat()),
                ).rowcount
                if inserted:
                    self._publish(
                        con, intent_id=row["intent_id"],
                        candidate_id=row["candidate_id"], now=now, result=result,
                    )
                    count += 1
        return count

    def run_once(self, *, provider, now_utc: datetime | None = None) -> str | None:
        now = (now_utc or datetime.now(UTC)).astimezone(UTC)
        owner = uuid.uuid4().hex
        with session(self.db_path) as con:
            con.execute("BEGIN IMMEDIATE")
            row = con.execute("""SELECT * FROM execution_safety_advisory_v1
                WHERE status='PENDING' AND (owner IS NULL OR lease_until<=?)
                AND (json_extract(result_json,'$.next_retry_at_utc') IS NULL
                   OR julianday(json_extract(result_json,'$.next_retry_at_utc'))<=julianday(?))
                ORDER BY enqueued_at_utc,intent_id LIMIT 1""",
                (now.isoformat(), now.isoformat()),
            ).fetchone()
            if row is None:
                return None
            con.execute("""UPDATE execution_safety_advisory_v1 SET owner=?,lease_until=?
                WHERE intent_id=?""",
                (owner, (now + timedelta(seconds=LEASE_SECONDS)).isoformat(), row["intent_id"]),
            )
        result = json.loads(row["result_json"])
        attempt = int(result.get("attempt_count", 0)) + 1
        result.update(attempt_count=attempt, next_retry_at_utc=None)
        try:
            if provider is None:
                raise GateUnavailable("D3_PROVIDER_UNAVAILABLE")
            raw = json.loads(row["input_json"])
            info = raw["intent"]
            frozen = SimpleNamespace(**{
                **info, "created_at_utc": datetime.fromisoformat(info["created_at_utc"])
            })
            verdict = provider(frozen, raw["request"], context=raw["context"])
            if not isinstance(verdict, SafetyVerdict):
                raise ValueError("INVALID_SAFETY_ADVISORY_VERDICT")
            result.update(status="COMPLETED",
                          decision="ALLOW" if verdict.allowed else "BLOCK",
                          reason_code=verdict.reason_code, confidence=verdict.confidence,
                          threshold=verdict.threshold,
                          model_fingerprint=verdict.model_fingerprint,
                          latency_ms=verdict.latency_ms)
        except Exception as exc:
            reason = str(exc) if isinstance(exc, GateUnavailable) and str(exc) in {
                "D3_PROVIDER_TIMEOUT", "D3_PROVIDER_UNAVAILABLE", "D3_PROVIDER_RATE_LIMITED",
            } else "SAFETY_ADVISORY_" + type(exc).__name__
            retry = (isinstance(exc, (TimeoutError, ConnectionError))
                     or reason in {"D3_PROVIDER_TIMEOUT", "D3_PROVIDER_UNAVAILABLE", "D3_PROVIDER_RATE_LIMITED"})
            retry = retry and attempt < MAX_ATTEMPTS
            result.update(status="PENDING" if retry else "UNAVAILABLE",
                          decision="PENDING" if retry else "UNAVAILABLE",
                          reason_code=reason, confidence=None, threshold=None,
                          model_fingerprint=None, latency_ms=None,
                          next_retry_at_utc=(now + timedelta(seconds=RETRY_DELAYS_SECONDS[attempt - 1])).isoformat()
                          if retry else None)
        result["assessed_at_utc"] = now.isoformat()
        with session(self.db_path) as con:
            con.execute("BEGIN IMMEDIATE")
            updated = con.execute("""UPDATE execution_safety_advisory_v1
                SET status=?,result_json=?,owner=NULL,lease_until=NULL
                WHERE intent_id=? AND owner=?""", (
                result["status"], json.dumps(result, sort_keys=True), row["intent_id"], owner,
            )).rowcount
            if updated:
                self._publish(con, intent_id=row["intent_id"],
                              candidate_id=row["candidate_id"], now=now, result=result)
        return row["intent_id"]
