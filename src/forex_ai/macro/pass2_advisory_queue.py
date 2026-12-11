"""Durable background review of Macro Pass2 evidence.

Never authorizes, vetoes, sizes or sends trades. The scanner enqueues an
immutable candidate snapshot keyed on closed M5 evidence, not live ticks.
The Observation Worker performs the D3 inference independently of Risk.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
import hashlib
import json
import math
from types import SimpleNamespace
import uuid
from typing import Any, Mapping

from forex_ai.intelligence.sanitization import sanitize_text
from forex_ai.journal.db import session
from forex_ai.macro.two_pass import (
    MacroFlowStore, evaluate_macro_pass2_suitability,
)

UTC = timezone.utc
POLICY_VERSION = "macro-pass2-async-v1"
LEASE_SECONDS = 120
RETRY_SECONDS = (10, 30)
MAX_ATTEMPTS = 3
_EVENT = "MACRO_PASS2_ASYNC_QUEUE"
_REQUIRED_EVIDENCE = (
    "news_id", "macro_flow_id", "candles_sha256", "pass2_evidence_fingerprint",
)
_CONTEXT_FIELDS = (
    "news_id", "asset", "macro_flow_id", "candles_sha256",
    "pass2_evidence_fingerprint", "published_at_utc", "pass1_direction",
    "impact_score", "direction_confidence", "spread_at_signal",
    "bid", "ask", "target_r",
)
_CANDLE_FIELDS = ("t", "o", "h", "l", "c", "v")


def _safe_value(value: Any) -> str | float | int | None:
    if type(value) is str:
        return value[:200]
    if type(value) in (int, float, Decimal):
        number = float(value)
        return value if math.isfinite(number) else None
    return None


def _frozen_input(candidate: Any, evidence: Mapping[str, Any]) -> dict[str, Any]:
    for key in _REQUIRED_EVIDENCE:
        if not isinstance(evidence.get(key), str) or not evidence[key]:
            raise ValueError("MACRO_PASS2_EVIDENCE_MISSING")
    fp = evidence["pass2_evidence_fingerprint"]
    if len(fp) != 64 or any(c not in "0123456789abcdef" for c in fp):
        raise ValueError("MACRO_PASS2_FINGERPRINT_INVALID")
    bars = evidence.get("closed_bars_20")
    if not isinstance(bars, (list, tuple)) or len(bars) != 20:
        raise ValueError("MACRO_PASS2_CLOSED_BARS_MISSING")
    clean_bars = []
    for bar in bars:
        if not isinstance(bar, Mapping) or not all(k in bar for k in _CANDLE_FIELDS):
            raise ValueError("MACRO_PASS2_BAR_INVALID")
        snap = {key: _safe_value(bar[key]) for key in _CANDLE_FIELDS}
        if any(val is None for val in snap.values()):
            raise ValueError("MACRO_PASS2_BAR_INVALID")
        clean_bars.append(snap)
    safe_evidence = {
        key: _safe_value(evidence[key])
        for key in _CONTEXT_FIELDS if key in evidence
    }
    safe_evidence["macro_text"] = sanitize_text(str(evidence.get("macro_text") or ""))[:220]
    safe_evidence["closed_bars_20"] = clean_bars
    frozen = {
        "candidate": {
            "candidate_id": str(candidate.candidate_id),
            "symbol": str(candidate.symbol),
            "side": str(candidate.side),
            "reference_entry": str(candidate.reference_entry),
            "stop_loss": str(candidate.stop_loss),
            "take_profit": str(candidate.take_profit),
            "market_snapshot_fingerprint": str(candidate.market_snapshot_fingerprint),
            "expires_at_utc": candidate.expires_at_utc.astimezone(UTC).isoformat(),
        },
        "evidence": safe_evidence,
        "model_quote_policy": "FIRST_CAPTURE_ONLY_LIVE_QUOTES_RECHECKED_BY_RISK",
    }
    encoded = json.dumps(frozen, sort_keys=True, separators=(",", ":"), allow_nan=False)
    if len(encoded.encode("utf-8")) > 32000:
        raise ValueError("MACRO_PASS2_INPUT_TOO_LARGE")
    return frozen


class MacroPass2AdvisoryQueue:
    """Lease/retry queue, idempotent across scanner cycles and worker crashes."""

    def __init__(self, db_path):
        self.db_path = db_path
        with session(db_path) as con:
            con.execute("""CREATE TABLE IF NOT EXISTS macro_pass2_advisory_queue_v1(
                task_key TEXT PRIMARY KEY, macro_flow_id TEXT NOT NULL,
                candidate_id TEXT NOT NULL, candles_sha256 TEXT NOT NULL,
                evidence_fingerprint TEXT NOT NULL, model_fingerprint TEXT NOT NULL,
                input_json TEXT NOT NULL, status TEXT NOT NULL,
                result_json TEXT NOT NULL, enqueued_at_utc TEXT NOT NULL,
                owner TEXT, lease_until TEXT
            )""")
            con.execute("""CREATE INDEX IF NOT EXISTS idx_macro_pass2_queue_pending_v1
                ON macro_pass2_advisory_queue_v1(status,enqueued_at_utc)""")

    @staticmethod
    def _audit(con, task: Mapping[str, Any], result: Mapping[str, Any], now: datetime) -> None:
        payload = {
            "schema_version": POLICY_VERSION,
            "task_key": task["task_key"],
            "macro_flow_id": task["macro_flow_id"],
            "candidate_id": task["candidate_id"],
            "candles_sha256": task["candles_sha256"],
            "evidence_fingerprint": task["evidence_fingerprint"],
            "status": result["status"],
            "reason_code": result.get("reason_code"),
            "attempt_count": result.get("attempt_count", 0),
            "authority": "ADVISORY_ONLY",
            "execution_effect": False,
            "model_fingerprint": result.get("model_fingerprint"),
        }
        con.execute("""INSERT INTO audit_events(
            timestamp_utc, epoch_ms, event_type, source, entity_id, payload_json)
            VALUES(?,?,?,?,?,?)""", (
            now.astimezone(UTC).isoformat(), int(now.timestamp() * 1000),
            _EVENT, "macro_pass2_advisory", task["macro_flow_id"],
            json.dumps(payload, sort_keys=True),
        ))

    def enqueue(self, *, candidate: Any, evidence: Mapping[str, Any],
                now_utc: datetime, provider_fingerprint: str | None = None,
                account_fingerprint: str | None = None,
                min_confidence: float = 0.50) -> bool:
        if now_utc.tzinfo is None:
            raise ValueError("MACRO_PASS2_TIMESTAMP_NAIVE")
        frozen = _frozen_input(candidate, evidence)
        sem = evidence["pass2_evidence_fingerprint"]
        flow = evidence["macro_flow_id"]
        model = (provider_fingerprint or "D3_UNCONFIGURED")[:120]
        basis = json.dumps((POLICY_VERSION, flow, candidate.candidate_id, sem, model))
        key = hashlib.sha256(basis.encode("utf-8")).hexdigest()
        now = now_utc.astimezone(UTC)
        result = {"status": "PENDING", "reason_code": "AWAITING_ASYNC_D3",
                  "attempt_count": 0, "authority": "ADVISORY_ONLY",
                  "execution_effect": False}
        frozen["account_fingerprint"] = account_fingerprint
        frozen["min_confidence"] = float(min_confidence)
        task = {
            "task_key": key, "macro_flow_id": flow,
            "candidate_id": candidate.candidate_id,
            "candles_sha256": evidence["candles_sha256"],
            "evidence_fingerprint": sem, "model_fingerprint": model,
        }
        with session(self.db_path) as con:
            con.execute("BEGIN IMMEDIATE")
            live = con.execute(
                """SELECT candidate_id,candles_sha256,snapshot_fingerprint
                   FROM macro_flows_v2 WHERE macro_flow_id=?""", (flow,),
            ).fetchone()
            if (live is None or live["candidate_id"] != candidate.candidate_id
                    or live["candles_sha256"] != evidence["candles_sha256"]
                    or live["snapshot_fingerprint"] != sem):
                # Macro flow was executed, superseded or replaced; never queue
                # research for an identity the strategy no longer owns.
                return False
            # Replacements are only for a changed CLOSED bar/model/strategy,
            # never for bid/ask, spread or tick timestamp updates.
            con.execute("""UPDATE macro_pass2_advisory_queue_v1
                SET status='SUPERSEDED', owner=NULL, lease_until=NULL,
                    result_json=?
                WHERE macro_flow_id=? AND task_key<>? AND status='PENDING'""",
                (json.dumps({"status": "SUPERSEDED",
                             "reason_code": "NEW_CLOSED_BAR_EVIDENCE",
                             "authority": "ADVISORY_ONLY",
                             "execution_effect": False}),
                 flow, key))
            inserted = con.execute("""INSERT OR IGNORE INTO macro_pass2_advisory_queue_v1(
                task_key,macro_flow_id,candidate_id,candles_sha256,
                evidence_fingerprint,model_fingerprint,input_json,
                status,result_json,enqueued_at_utc)
                VALUES(?,?,?,?,?,?,?,?,?,?)""", (
                key, flow, candidate.candidate_id, evidence["candles_sha256"],
                sem, model, json.dumps(frozen, sort_keys=True, default=str),
                "PENDING", json.dumps(result), now.isoformat(),
            )).rowcount
            if inserted:
                self._audit(con, task, result, now)
        return bool(inserted)

    def _is_current(self, task: Mapping[str, Any]) -> bool:
        with session(self.db_path) as con:
            row = con.execute("""SELECT candidate_id,candles_sha256,snapshot_fingerprint
                FROM macro_flows_v2 WHERE macro_flow_id=?""",
                (task["macro_flow_id"],)).fetchone()
        return bool(row and row["candidate_id"] == task["candidate_id"]
                    and row["candles_sha256"] == task["candles_sha256"]
                    and row["snapshot_fingerprint"] == task["evidence_fingerprint"])

    def get(self, task_key: str):
        with session(self.db_path) as con:
            row = con.execute(
                "SELECT status,result_json FROM macro_pass2_advisory_queue_v1 WHERE task_key=?",
                (task_key,),
            ).fetchone()
        return {"status": row["status"], **json.loads(row["result_json"])} if row else None

    def run_once(self, *, provider, now_utc: datetime | None = None) -> str | None:
        now = (now_utc or datetime.now(UTC)).astimezone(UTC)
        owner = uuid.uuid4().hex
        with session(self.db_path) as con:
            con.execute("BEGIN IMMEDIATE")
            row = con.execute("""SELECT * FROM macro_pass2_advisory_queue_v1
                WHERE status='PENDING' AND (owner IS NULL OR lease_until<=?)
                  AND (json_extract(result_json,'$.next_retry_at_utc') IS NULL
                   OR julianday(json_extract(result_json,'$.next_retry_at_utc'))<=julianday(?))
                ORDER BY enqueued_at_utc,task_key LIMIT 1""",
                (now.isoformat(), now.isoformat()),
            ).fetchone()
            if row is None:
                return None
            claimed = con.execute("""UPDATE macro_pass2_advisory_queue_v1
                SET owner=?,lease_until=? WHERE task_key=? AND status='PENDING'""",
                (owner, (now + timedelta(seconds=LEASE_SECONDS)).isoformat(),
                 row["task_key"])).rowcount
            if not claimed:
                return None
        task = dict(row)
        result = json.loads(task["result_json"])
        attempt = int(result.get("attempt_count", 0)) + 1
        result.update(attempt_count=attempt, assessed_at_utc=now.isoformat(),
                      next_retry_at_utc=None)
        try:
            if not self._is_current(task):
                result.update(status="SUPERSEDED",
                              reason_code="EVIDENCE_NO_LONGER_CURRENT")
            elif (provider is not None and
                  task["model_fingerprint"] not in (
                      "D3_UNCONFIGURED", getattr(provider, "fingerprint", None)
                  )):
                # Never label another model's response as the queued model.
                # The scanner will enqueue a new model-scoped task next cycle.
                result.update(status="SUPERSEDED",
                              reason_code="PROVIDER_FINGERPRINT_CHANGED")
            else:
                frozen = json.loads(task["input_json"])
                candidate = frozen["candidate"]
                if datetime.fromisoformat(candidate["expires_at_utc"]) <= now:
                    result.update(status="EXPIRED", reason_code="CANDIDATE_EXPIRED")
                elif provider is None:
                    raise RuntimeError("D3_PROVIDER_UNAVAILABLE")
                else:
                    view = SimpleNamespace(**{
                        **candidate,
                        "reference_entry": Decimal(candidate["reference_entry"]),
                        "stop_loss": Decimal(candidate["stop_loss"]),
                        "take_profit": Decimal(candidate["take_profit"]),
                    })
                    response = evaluate_macro_pass2_suitability(
                        db_path=self.db_path, candidate=view,
                        evidence_values=frozen["evidence"], provider=provider,
                        now_utc=now,
                        account_fingerprint=frozen.get("account_fingerprint"),
                        min_confidence=frozen["min_confidence"],
                        advisory_only=True,
                    )
                    if not self._is_current(task):
                        result.update(status="SUPERSEDED",
                                      reason_code="EVIDENCE_CHANGED_DURING_INFERENCE")
                    elif response.get("status") == "REVIEWED":
                        result.update(status="COMPLETED",
                                      reason_code=str(response.get("reason") or "REVIEWED"),
                                      verdict=response.get("verdict"),
                                      confidence=response.get("confidence"),
                                      model_fingerprint=response.get("model_fingerprint"),
                                      latency_ms=response.get("latency_ms"))
                    elif response.get("status") == "D3_UNAVAILABLE":
                        raise RuntimeError("D3_PROVIDER_UNAVAILABLE")
                    else:
                        result.update(status="UNAVAILABLE",
                                      reason_code=str(response.get("reason") or "INVALID_MODEL_RESPONSE"))
        except Exception as exc:
            code = type(exc).__name__
            if str(exc) == "D3_PROVIDER_UNAVAILABLE":
                code = "D3_PROVIDER_UNAVAILABLE"
            retry = (code in {"D3_PROVIDER_UNAVAILABLE", "TimeoutError",
                              "ConnectionError", "GateUnavailable"} and attempt < MAX_ATTEMPTS)
            result.update(status="PENDING" if retry else "UNAVAILABLE",
                          reason_code=code,
                          next_retry_at_utc=(now + timedelta(seconds=RETRY_SECONDS[attempt - 1])).isoformat()
                          if retry else None)
        with session(self.db_path) as con:
            con.execute("BEGIN IMMEDIATE")
            saved = con.execute("""UPDATE macro_pass2_advisory_queue_v1
                SET status=?,result_json=?,owner=NULL,lease_until=NULL
                WHERE task_key=? AND owner=? AND status='PENDING'""",
                (result["status"], json.dumps(result, sort_keys=True),
                 task["task_key"], owner)).rowcount
            if saved:
                self._audit(con, task, result, now)
        return task["task_key"] if saved else None
