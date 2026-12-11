"""Macro Fundamental V2 Two-Pass D3 Contract, Durable Flow Store, and Pass 2 Gate.

Wing: macro | Topic: macro_fundamental_v2 | Updated: 2026-11-11 13:10
"""
from __future__ import annotations

import hashlib
import json
import math
import sqlite3
import time
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping, Sequence

from forex_ai.advisory.decision_provider import DecisionProviderProtocol, GateUnavailable
from forex_ai.intelligence.sanitization import sanitize_text
from forex_ai.journal.db import log_audit_event

UTC = timezone.utc

POLICY_VERSION_V2 = "macro-fundamental-v2"

# Pass 1 is strict; Pass 2 includes the exact minimum (never round scores).
PASS1_IMPACT_MIN = 0.60
PASS1_DIRECTION_CONFIDENCE_MIN = 0.70
PASS2_SUITABILITY_CONFIDENCE_MIN = 0.50
PASS2_EVIDENCE_POLICY = "macro-pass2-evidence-v1"


def pass2_evidence_fingerprint(
    *, news_id: str, asset: str, symbol: str, side: str,
    candles_sha256: str, strategy_config_fingerprint: str,
) -> str:
    """Stable within one closed-bar evidence set; NEVER includes live quotes.

    Bid/ask, spread, tick timestamp, current bar and capture time remain checked
    by deterministic risk on every scan. A new closed M5 bar or strategy config
    changes the fingerprint and permits a new retrospective review.
    """
    stable = {
        "policy": PASS2_EVIDENCE_POLICY,
        "news_id": news_id,
        "asset": normalize_macro_asset(asset) or asset,
        "symbol": symbol,
        "side": side,
        "candles_sha256": candles_sha256,
        "strategy_config_fingerprint": strategy_config_fingerprint,
    }
    return hashlib.sha256(
        json.dumps(stable, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


EVENT_MACRO_SIGNAL = "MACRO_NEWS_SIGNAL"
EVENT_MACRO_PASS1_DECISION = "MACRO_PASS1_DECISION"
EVENT_MACRO_PASS1_APPROVED = "MACRO_PASS1_APPROVED"
EVENT_MACRO_CANDIDATE_PREPARED = "MACRO_CANDIDATE_PREPARED"
EVENT_MACRO_PASS2_DECISION = "MACRO_PASS2_DECISION"
EVENT_MACRO_FLOW_STAGE_CHANGED = "MACRO_FLOW_STAGE_CHANGED"

_MACRO_ASSETS = ("XAUUSD", "BTCUSD")
_DIRECTION_ALIASES = {
    "BUY": "BUY",
    "BULLISH": "BUY",
    "SELL": "SELL",
    "BEARISH": "SELL",
    "NONE": "NONE",
    "NEUTRAL": "NONE",
}
_SUITABILITY_CHOICES = ("SUITABLE", "NOT_SUITABLE")


def normalize_macro_asset(symbol: str | None) -> str | None:
    raw = str(symbol or "").strip().upper()
    if not raw:
        return None
    if "XAU" in raw or "GOLD" in raw:
        return "XAUUSD"
    if "BTC" in raw and "USDT" not in raw:
        return "BTCUSD"
    return None


def normalize_direction(raw: Any) -> str:
    if not isinstance(raw, str):
        return "NONE"
    return _DIRECTION_ALIASES.get(raw.strip().upper(), "NONE")


def to_probability(value: Any) -> float | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        f = float(value)
        if math.isfinite(f) and 0.0 <= f <= 1.0:
            return f
    return None


def is_valid_probability(value: Any) -> bool:
    return to_probability(value) is not None


def compute_news_id(
    *,
    text: str,
    source_title: str,
    published_at_utc: datetime,
) -> str:
    """Stable deterministic news_id from normalized content + source + published minute."""
    norm_text = " ".join(str(text or "").strip().lower().split())
    norm_src = " ".join(str(source_title or "").strip().lower().split())
    pub_iso = published_at_utc.astimezone(UTC).replace(microsecond=0).isoformat()
    raw = f"{norm_src}\0{pub_iso}\0{norm_text}".encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:24]


def make_macro_flow_id(news_id: str, asset: str) -> str:
    norm = normalize_macro_asset(asset) or asset.upper()
    return f"{news_id}:{norm}"


def make_meteor_id(news_id: str, asset: str) -> str:
    norm = normalize_macro_asset(asset) or asset.upper()
    tag = "xau" if norm == "XAUUSD" else "btc"
    return f"macro:{news_id}:{tag}"


def evaluate_pass1_gate(
    *,
    direction: str,
    impact_score: Any,
    direction_confidence: Any,
    min_impact: float = PASS1_IMPACT_MIN,
    min_confidence: float = PASS1_DIRECTION_CONFIDENCE_MIN,
) -> tuple[bool, str]:
    """Strict > gate for Pass 1 (no rounding before compare)."""
    clean_dir = normalize_direction(direction)
    if clean_dir not in ("BUY", "SELL"):
        return False, "PASS1_NO_DIRECTION"
    if not is_valid_probability(impact_score) or not is_valid_probability(direction_confidence):
        return False, "PASS1_INVALID_SCORE"
    imp = float(impact_score)
    conf = float(direction_confidence)
    if imp <= float(min_impact):
        return False, "PASS1_IMPACT_BELOW_THRESHOLD"
    if conf <= float(min_confidence):
        return False, "PASS1_DIRECTION_CONFIDENCE_LOW"
    return True, "PASS1_APPROVED"


def evaluate_pass2_gate(
    *,
    verdict: str,
    confidence: Any,
    min_confidence: float = PASS2_SUITABILITY_CONFIDENCE_MIN,
) -> tuple[bool, str]:
    """Inclusive >= gate for Pass 2 suitability (no rounding before compare)."""
    clean_verdict = str(verdict or "").strip().upper()
    if not is_valid_probability(min_confidence):
        return False, "PASS2_THRESHOLD_INVALID"
    if clean_verdict == "UNAVAILABLE":
        return False, "D3_UNAVAILABLE"
    if clean_verdict == "ID_MISMATCH":
        return False, "PASS2_ID_MISMATCH"
    if clean_verdict not in _SUITABILITY_CHOICES:
        return False, "PASS2_INVALID_RESPONSE"
    if not is_valid_probability(confidence):
        return False, "PASS2_INVALID_SCORE"
    conf = float(confidence)
    if clean_verdict != "SUITABLE":
        return False, "PASS2_NOT_SUITABLE"
    if conf < float(min_confidence):
        return False, "PASS2_CONFIDENCE_LOW"
    return True, "PASS2_APPROVED"


class MacroFlowStore:
    """Durable SQLite lifecycle projection & deduplication store for Macro Fundamental V2."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = Path(db_path)
        self._ensure_schema()

    def _connect(self) -> sqlite3.Connection:
        con = sqlite3.connect(str(self.db_path), timeout=5.0)
        con.row_factory = sqlite3.Row
        return con

    def _ensure_schema(self) -> None:
        with closing(self._connect()) as con:
            con.executescript(
                """
                CREATE TABLE IF NOT EXISTS macro_news_dedupe_v2 (
                    news_id TEXT PRIMARY KEY,
                    content_hash TEXT NOT NULL,
                    source_title TEXT NOT NULL,
                    published_at_utc TEXT NOT NULL,
                    first_ingested_at_utc TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS macro_flows_v2 (
                    macro_flow_id TEXT PRIMARY KEY,
                    news_id TEXT NOT NULL,
                    asset TEXT NOT NULL,
                    meteor_id TEXT NOT NULL,
                    published_at_utc TEXT NOT NULL,
                    ingested_at_utc TEXT NOT NULL,
                    headline TEXT NOT NULL,
                    source_title TEXT NOT NULL,
                    pass1_direction TEXT NOT NULL,
                    pass1_impact_score REAL,
                    pass1_direction_confidence REAL,
                    pass1_status TEXT NOT NULL,
                    pass1_passed INTEGER NOT NULL DEFAULT 0,
                    pass1_reason TEXT NOT NULL,
                    pass1_model_fp TEXT,
                    pass1_latency_ms INTEGER,
                    candidate_id TEXT,
                    candles_sha256 TEXT,
                    snapshot_fingerprint TEXT,
                    proposed_order_json TEXT,
                    pass2_verdict TEXT,
                    pass2_confidence REAL,
                    pass2_status TEXT,
                    pass2_passed INTEGER,
                    pass2_reason TEXT,
                    pass2_model_fp TEXT,
                    pass2_payload_hash TEXT,
                    pass2_latency_ms INTEGER,
                    stage TEXT NOT NULL,
                    stage_reason TEXT,
                    seq INTEGER NOT NULL DEFAULT 1,
                    account_fingerprint TEXT,
                    updated_at_utc TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_macro_flows_v2_news_asset
                    ON macro_flows_v2(news_id, asset);
                CREATE INDEX IF NOT EXISTS idx_macro_flows_v2_cand
                    ON macro_flows_v2(candidate_id);
                CREATE INDEX IF NOT EXISTS idx_macro_flows_v2_updated
                    ON macro_flows_v2(updated_at_utc DESC);
                """
            )
            con.commit()

    def has_news(self, news_id: str, content_hash: str | None = None) -> bool:
        with closing(self._connect()) as con:
            row = con.execute(
                "SELECT 1 FROM macro_news_dedupe_v2 WHERE news_id=? OR (? IS NOT NULL AND content_hash=?) LIMIT 1",
                (news_id, content_hash, content_hash),
            ).fetchone()
            return row is not None

    def register_news_once(
        self,
        *,
        news_id: str,
        content_hash: str,
        source_title: str,
        published_at_utc: datetime,
        ingested_at_utc: datetime,
    ) -> bool:
        """Atomically record news_id; returns False if already processed (never resets TTL)."""
        with closing(self._connect()) as con:
            cur = con.execute(
                "INSERT OR IGNORE INTO macro_news_dedupe_v2("
                "news_id, content_hash, source_title, published_at_utc, first_ingested_at_utc"
                ") VALUES (?,?,?,?,?)",
                (
                    news_id,
                    content_hash,
                    source_title[:80],
                    published_at_utc.astimezone(UTC).isoformat(),
                    ingested_at_utc.astimezone(UTC).isoformat(),
                ),
            )
            con.commit()
            return cur.rowcount == 1

    def record_pass1_asset(
        self,
        *,
        news_id: str,
        asset: str,
        published_at_utc: datetime,
        ingested_at_utc: datetime,
        headline: str,
        source_title: str,
        direction: str,
        impact_score: float | None,
        direction_confidence: float | None,
        status: str,
        passed: bool,
        reason: str,
        model_fingerprint: str,
        latency_ms: int,
    ) -> str:
        norm_asset = normalize_macro_asset(asset) or asset.upper()
        flow_id = make_macro_flow_id(news_id, norm_asset)
        meteor_id = make_meteor_id(news_id, norm_asset)
        pub_iso = published_at_utc.astimezone(UTC).isoformat()
        ing_iso = ingested_at_utc.astimezone(UTC).isoformat()
        stage = "PASS1_APPROVED" if passed else "PASS1_REJECTED"
        now_iso = datetime.now(UTC).isoformat()

        imp_clean = to_probability(impact_score)
        conf_clean = to_probability(direction_confidence)
        with closing(self._connect()) as con:
            existing = con.execute(
                "SELECT seq FROM macro_flows_v2 WHERE macro_flow_id=?",
                (flow_id,),
            ).fetchone()
            if existing is not None:
                # Never overwrite an already-recorded Pass 1 lifecycle on replay
                return flow_id
            con.execute(
                """INSERT INTO macro_flows_v2(
                    macro_flow_id, news_id, asset, meteor_id, published_at_utc, ingested_at_utc,
                    headline, source_title, pass1_direction, pass1_impact_score, pass1_direction_confidence,
                    pass1_status, pass1_passed, pass1_reason, pass1_model_fp, pass1_latency_ms,
                    stage, stage_reason, seq, updated_at_utc
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,1,?)""",
                (
                    flow_id,
                    news_id,
                    norm_asset,
                    meteor_id,
                    pub_iso,
                    ing_iso,
                    sanitize_text(headline)[:220],
                    sanitize_text(source_title)[:80],
                    normalize_direction(direction),
                    imp_clean,
                    conf_clean,
                    status,
                    1 if passed else 0,
                    reason,
                    model_fingerprint,
                    int(latency_ms),
                    stage,
                    reason,
                    now_iso,
                ),
            )
            con.commit()

        payload = {
            "policy_version": POLICY_VERSION_V2,
            "news_id": news_id,
            "asset": norm_asset,
            "macro_flow_id": flow_id,
            "meteor_id": meteor_id,
            "headline": sanitize_text(headline)[:220],
            "source_title": sanitize_text(source_title)[:80],
            "published_at_utc": pub_iso,
            "ingested_at_utc": ing_iso,
            "direction": normalize_direction(direction),
            "impact_score": imp_clean,
            "direction_confidence": conf_clean,
            "status": status,
            "passed": bool(passed),
            "reason": reason,
            "model_fingerprint": model_fingerprint,
            "latency_ms": int(latency_ms),
        }
        log_audit_event(
            self.db_path,
            event_type=EVENT_MACRO_PASS1_DECISION,
            source="telegram_news_daemon",
            symbol=norm_asset,
            entity_id=flow_id,
            payload=payload,
        )
        if passed:
            log_audit_event(
                self.db_path,
                event_type=EVENT_MACRO_PASS1_APPROVED,
                source="telegram_news_daemon",
                symbol=norm_asset,
                entity_id=flow_id,
                payload=payload,
            )
        log_audit_event(
            self.db_path,
            event_type=EVENT_MACRO_FLOW_STAGE_CHANGED,
            source="telegram_news_daemon",
            symbol=norm_asset,
            entity_id=flow_id,
            payload={
                "macro_flow_id": flow_id,
                "news_id": news_id,
                "asset": norm_asset,
                "meteor_id": meteor_id,
                "candidate_id": None,
                "stage": stage,
                "reason": reason,
                "seq": 1,
            },
        )
        return flow_id

    def record_candidate_prepared(
        self,
        *,
        macro_flow_id: str,
        candidate_id: str,
        candles_sha256: str,
        snapshot_fingerprint: str,
        proposed_order: Mapping[str, Any],
        as_of_utc: datetime,
        strategy_config_fingerprint: str | None = None,
    ) -> dict[str, Any]:
        now_iso = as_of_utc.astimezone(UTC).isoformat()
        with closing(self._connect()) as con:
            row = con.execute(
                "SELECT news_id, asset, meteor_id, seq, candidate_id, candles_sha256, snapshot_fingerprint, stage "
                "FROM macro_flows_v2 WHERE macro_flow_id=?",
                (macro_flow_id,),
            ).fetchone()
            if row is None:
                return {"recorded": False}
            unchanged = (
                row["candidate_id"] == candidate_id
                and row["candles_sha256"] == candles_sha256
                and row["snapshot_fingerprint"] == snapshot_fingerprint
            )
            if unchanged:
                return {"recorded": True, "seq": int(row["seq"] or 1)}
            # A fresh M5 bar must not erase a previously executed lifecycle.
            if row["stage"] in {"SENT", "ORDER_SENT", "BROKER_FILLED", "BROKER_REJECTED", "CLOSED"}:
                return {"recorded": False, "reason": "MACRO_FLOW_TERMINAL", "seq": int(row["seq"] or 1)}
            new_seq = int(row["seq"] or 0) + 1
            con.execute(
                """UPDATE macro_flows_v2
                   SET candidate_id=?, candles_sha256=?, snapshot_fingerprint=?,
                       proposed_order_json=?,
                       pass2_verdict=NULL, pass2_confidence=NULL, pass2_status=NULL,
                       pass2_passed=NULL, pass2_reason=NULL, pass2_model_fp=NULL,
                       pass2_payload_hash=NULL, pass2_latency_ms=NULL,
                       stage='CANDIDATE_PREPARED', stage_reason='M5_CANDIDATE_PREPARED',
                       seq=?, updated_at_utc=?
                   WHERE macro_flow_id=?""",
                (
                    candidate_id,
                    candles_sha256,
                    snapshot_fingerprint,
                    json.dumps(dict(proposed_order), sort_keys=True, default=str),
                    new_seq,
                    now_iso,
                    macro_flow_id,
                ),
            )
            con.commit()
            news_id = str(row["news_id"])
            asset = str(row["asset"])
            meteor_id = str(row["meteor_id"])

        log_audit_event(
            self.db_path,
            event_type=EVENT_MACRO_CANDIDATE_PREPARED,
            source="macro_fundamental_v2",
            symbol=asset,
            entity_id=macro_flow_id,
            payload={
                "policy_version": POLICY_VERSION_V2,
                "macro_flow_id": macro_flow_id,
                "news_id": news_id,
                "asset": asset,
                "meteor_id": meteor_id,
                "candidate_id": candidate_id,
                "candles_sha256": candles_sha256,
                "market_snapshot_fingerprint": snapshot_fingerprint,
                "strategy_config_fingerprint": strategy_config_fingerprint,
                "proposed_order": dict(proposed_order),
                "as_of_utc": now_iso,
            },
        )
        log_audit_event(
            self.db_path,
            event_type=EVENT_MACRO_FLOW_STAGE_CHANGED,
            source="macro_fundamental_v2",
            symbol=asset,
            entity_id=macro_flow_id,
            payload={
                "macro_flow_id": macro_flow_id,
                "news_id": news_id,
                "asset": asset,
                "meteor_id": meteor_id,
                "candidate_id": candidate_id,
                "stage": "CANDIDATE_PREPARED",
                "reason": "M5_CANDIDATE_PREPARED",
                "seq": new_seq,
            },
        )
        return {"recorded": True, "seq": new_seq}

    def get_cached_pass2(
        self,
        *,
        macro_flow_id: str,
        candidate_id: str,
        candles_sha256: str,
        snapshot_fingerprint: str,
    ) -> dict[str, Any] | None:
        with closing(self._connect()) as con:
            row = con.execute(
                """SELECT candidate_id, candles_sha256, snapshot_fingerprint,
                          pass2_verdict, pass2_confidence, pass2_status, pass2_passed,
                          pass2_reason, pass2_model_fp, pass2_payload_hash, pass2_latency_ms
                   FROM macro_flows_v2 WHERE macro_flow_id=?""",
                (macro_flow_id,),
            ).fetchone()
            if row is None:
                return None
            if (
                row["candidate_id"] != candidate_id
                or row["candles_sha256"] != candles_sha256
                or row["snapshot_fingerprint"] != snapshot_fingerprint
            ):
                return None
            if row["pass2_status"] != "REVIEWED" or row["pass2_verdict"] not in _SUITABILITY_CHOICES:
                return None
            # Preserve the threshold of the recorded decision; old receipts used 0.70.
            prior_threshold = 0.70
            for (raw,) in con.execute(
                """SELECT payload_json FROM audit_events
                   WHERE event_type=? AND source='macro_fundamental_v2'
                     AND entity_id=? ORDER BY id DESC LIMIT 32""",
                (EVENT_MACRO_PASS2_DECISION, macro_flow_id),
            ):
                try:
                    event = json.loads(raw)
                except (ValueError, TypeError):
                    continue
                if (not isinstance(event, dict)
                        or event.get("candidate_id") != candidate_id
                        or event.get("snapshot_fingerprint") != snapshot_fingerprint):
                    continue
                val = event.get("min_confidence")
                if is_valid_probability(val):
                    prior_threshold = float(val)
                break
            return {
                "verdict": row["pass2_verdict"],
                "confidence": row["pass2_confidence"],
                "status": row["pass2_status"],
                "passed": bool(row["pass2_passed"]),
                "reason": row["pass2_reason"],
                "model_fingerprint": row["pass2_model_fp"],
                "payload_hash": row["pass2_payload_hash"],
                "latency_ms": row["pass2_latency_ms"],
                "cached": True,
                "min_confidence": prior_threshold,
            }

    def record_pass2_decision(
        self,
        *,
        macro_flow_id: str,
        candidate_id: str,
        candles_sha256: str,
        snapshot_fingerprint: str,
        verdict: str,
        confidence: float | None,
        status: str,
        passed: bool,
        reason: str,
        model_fingerprint: str,
        payload_hash: str,
        latency_ms: int,
        now_utc: datetime,
        account_fingerprint: str | None = None,
        min_confidence: float | None = None,
        advisory_only: bool = False,
    ) -> int:
        now_iso = now_utc.astimezone(UTC).isoformat()
        # The model's scoring verdict remains intact; authority is separate.
        stage = (
            ("PASS2_ADVISORY_REVIEWED" if status == "REVIEWED" else "PASS2_ADVISORY_UNAVAILABLE")
            if advisory_only
            else ("PASS2_APPROVED" if passed else
                  ("D3_UNAVAILABLE" if status == "D3_UNAVAILABLE" else "PASS2_REJECTED"))
        )
        conf_clean = to_probability(confidence)
        with closing(self._connect()) as con:
            row = con.execute(
                "SELECT news_id, asset, meteor_id, seq, candidate_id, candles_sha256, snapshot_fingerprint "
                "FROM macro_flows_v2 WHERE macro_flow_id=?",
                (macro_flow_id,),
            ).fetchone()
            if row is None:
                return 0
            # Async reviews must not overwrite a newer candle, candidate, or
            # terminal broker/portfolio lifecycle after the model has replied.
            if advisory_only and (
                row["candidate_id"] != candidate_id
                or row["candles_sha256"] != candles_sha256
                or row["snapshot_fingerprint"] != snapshot_fingerprint
            ):
                return 0
            new_seq = int(row["seq"] or 0) + 1
            query = """UPDATE macro_flows_v2
                   SET candidate_id=?, candles_sha256=?, snapshot_fingerprint=?,
                       pass2_verdict=?, pass2_confidence=?, pass2_status=?, pass2_passed=?,
                       pass2_reason=?, pass2_model_fp=?, pass2_payload_hash=?, pass2_latency_ms=?,
                       stage=CASE WHEN ?=1 THEN stage ELSE ? END,
                       stage_reason=CASE WHEN ?=1 THEN stage_reason ELSE ? END,
                       seq=?, account_fingerprint=COALESCE(?, account_fingerprint),
                       updated_at_utc=?
                   WHERE macro_flow_id=?"""
            if advisory_only:
                query += " AND candidate_id=? AND candles_sha256=? AND snapshot_fingerprint=?"
            params = (
                    candidate_id,
                    candles_sha256,
                    snapshot_fingerprint,
                    verdict,
                    conf_clean,
                    status,
                    1 if passed else 0,
                    reason,
                    model_fingerprint,
                    payload_hash,
                    int(latency_ms),
                    int(advisory_only),
                    stage,
                    int(advisory_only),
                    reason,
                    new_seq,
                    account_fingerprint,
                    now_iso,
                    macro_flow_id,
                )
            if advisory_only:
                params += (candidate_id, candles_sha256, snapshot_fingerprint)
            cursor = con.execute(query, params)
            if not cursor.rowcount:
                return 0
            con.commit()
            news_id = str(row["news_id"])
            asset = str(row["asset"])
            meteor_id = str(row["meteor_id"])

        log_audit_event(
            self.db_path,
            event_type=EVENT_MACRO_PASS2_DECISION,
            source="macro_fundamental_v2",
            symbol=asset,
            entity_id=macro_flow_id,
            payload={
                "policy_version": POLICY_VERSION_V2,
                "macro_flow_id": macro_flow_id,
                "news_id": news_id,
                "asset": asset,
                "meteor_id": meteor_id,
                "candidate_id": candidate_id,
                "verdict": verdict,
                "confidence": conf_clean,
                "min_confidence": min_confidence,
                "status": status,
                "passed": bool(passed),
                "reason": reason,
                "authority": "ADVISORY_ONLY" if advisory_only else "MODEL_GATE",
                "execution_effect": not advisory_only,
                "assessment_mode": "CANDIDATE_SNAPSHOT",
                "snapshot_fingerprint": snapshot_fingerprint,
                "candles_sha256": candles_sha256,
                "model_fingerprint": model_fingerprint,
                "payload_hash": payload_hash,
                "latency_ms": int(latency_ms),
            },
        )
        if not advisory_only:
            log_audit_event(
                self.db_path,
                event_type=EVENT_MACRO_FLOW_STAGE_CHANGED,
                source="macro_fundamental_v2",
                symbol=asset,
                entity_id=macro_flow_id,
                payload={
                    "macro_flow_id": macro_flow_id,
                    "news_id": news_id,
                    "asset": asset,
                    "meteor_id": meteor_id,
                    "candidate_id": candidate_id,
                    "stage": stage,
                    "reason": reason,
                    "seq": new_seq,
                },
            )
        return new_seq

    def update_stage(
        self,
        *,
        macro_flow_id: str | None = None,
        candidate_id: str | None = None,
        stage: str,
        reason: str,
        now_utc: datetime | None = None,
        account_fingerprint: str | None = None,
    ) -> bool:
        now_iso = (now_utc or datetime.now(UTC)).astimezone(UTC).isoformat()
        with closing(self._connect()) as con:
            if macro_flow_id:
                row = con.execute(
                    "SELECT macro_flow_id, news_id, asset, meteor_id, candidate_id, seq "
                    "FROM macro_flows_v2 WHERE macro_flow_id=?",
                    (macro_flow_id,),
                ).fetchone()
            elif candidate_id:
                row = con.execute(
                    "SELECT macro_flow_id, news_id, asset, meteor_id, candidate_id, seq "
                    "FROM macro_flows_v2 WHERE candidate_id=? ORDER BY updated_at_utc DESC LIMIT 1",
                    (candidate_id,),
                ).fetchone()
            else:
                return False
            if row is None:
                return False
            flow_id = str(row["macro_flow_id"])
            new_seq = int(row["seq"] or 0) + 1
            con.execute(
                """UPDATE macro_flows_v2
                   SET stage=?, stage_reason=?, seq=?,
                       account_fingerprint=COALESCE(?, account_fingerprint),
                       updated_at_utc=?
                   WHERE macro_flow_id=?""",
                (stage, reason, new_seq, account_fingerprint, now_iso, flow_id),
            )
            con.commit()
            news_id = str(row["news_id"])
            asset = str(row["asset"])
            meteor_id = str(row["meteor_id"])
            cand = row["candidate_id"]

        log_audit_event(
            self.db_path,
            event_type=EVENT_MACRO_FLOW_STAGE_CHANGED,
            source="macro_fundamental_v2",
            symbol=asset,
            entity_id=flow_id,
            payload={
                "macro_flow_id": flow_id,
                "news_id": news_id,
                "asset": asset,
                "meteor_id": meteor_id,
                "candidate_id": cand,
                "stage": stage,
                "reason": reason,
                "seq": new_seq,
                "account_fingerprint": account_fingerprint,
            },
        )
        return True

    def load_active_approved_pass1(
        self,
        *,
        asset: str,
        now_utc: datetime,
        max_age_minutes: int = 120,
        min_impact: float = PASS1_IMPACT_MIN,
        min_confidence: float = PASS1_DIRECTION_CONFIDENCE_MIN,
    ) -> dict[str, Any] | None:
        norm_asset = normalize_macro_asset(asset)
        if norm_asset is None:
            return None
        now = now_utc.astimezone(UTC)
        with closing(self._connect()) as con:
            rows = con.execute(
                """SELECT * FROM macro_flows_v2
                   WHERE asset=? AND pass1_passed=1
                   ORDER BY published_at_utc DESC, updated_at_utc DESC LIMIT 20""",
                (norm_asset,),
            ).fetchall()
        for row in rows:
            try:
                pub = datetime.fromisoformat(str(row["published_at_utc"])).astimezone(UTC)
                age_min = (now - pub).total_seconds() / 60.0
                if not (0.0 <= age_min <= float(max_age_minutes)):
                    continue
                ok, _ = evaluate_pass1_gate(
                    direction=str(row["pass1_direction"]),
                    impact_score=row["pass1_impact_score"],
                    direction_confidence=row["pass1_direction_confidence"],
                    min_impact=min_impact,
                    min_confidence=min_confidence,
                )
                if not ok:
                    continue
                return {
                    "macro_flow_id": row["macro_flow_id"],
                    "news_id": row["news_id"],
                    "asset": row["asset"],
                    "meteor_id": row["meteor_id"],
                    "published_at_utc": row["published_at_utc"],
                    "ingested_at_utc": row["ingested_at_utc"],
                    "direction": row["pass1_direction"],
                    "impact_score": float(row["pass1_impact_score"]),
                    "direction_confidence": float(row["pass1_direction_confidence"]),
                    "headline": row["headline"],
                    "source_title": row["source_title"],
                    "age_minutes": round(age_min, 2),
                }
            except (ValueError, TypeError):
                continue
        return None

    def get_by_candidate_id(self, candidate_id: str) -> dict[str, Any] | None:
        if not candidate_id:
            return None
        with closing(self._connect()) as con:
            row = con.execute(
                "SELECT * FROM macro_flows_v2 WHERE candidate_id=? ORDER BY updated_at_utc DESC LIMIT 1",
                (candidate_id,),
            ).fetchone()
        return self._row_to_dict(row) if row is not None else None

    def list_flows(
        self,
        *,
        limit: int = 40,
        account_fingerprint: str | None = None,
    ) -> list[dict[str, Any]]:
        with closing(self._connect()) as con:
            if account_fingerprint:
                rows = con.execute(
                    """SELECT * FROM macro_flows_v2
                       WHERE account_fingerprint IS NULL OR account_fingerprint=?
                       ORDER BY updated_at_utc DESC LIMIT ?""",
                    (account_fingerprint, max(1, min(limit, 200))),
                ).fetchall()
            else:
                rows = con.execute(
                    "SELECT * FROM macro_flows_v2 ORDER BY updated_at_utc DESC LIMIT ?",
                    (max(1, min(limit, 200)),),
                ).fetchall()
        return [self._row_to_dict(r) for r in rows]

    @staticmethod
    def _row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
        proposed: dict[str, Any] | None = None
        if row["proposed_order_json"]:
            try:
                parsed = json.loads(row["proposed_order_json"])
                if isinstance(parsed, dict):
                    proposed = parsed
            except (ValueError, TypeError):
                proposed = None
        return {
            "macro_flow_id": row["macro_flow_id"],
            "news_id": row["news_id"],
            "asset": row["asset"],
            "meteor_id": row["meteor_id"],
            "published_at_utc": row["published_at_utc"],
            "ingested_at_utc": row["ingested_at_utc"],
            "headline": row["headline"],
            "source_title": row["source_title"],
            "pass1": {
                "direction": row["pass1_direction"],
                "impact_score": row["pass1_impact_score"],
                "direction_confidence": row["pass1_direction_confidence"],
                "status": row["pass1_status"],
                "passed": bool(row["pass1_passed"]),
                "reason": row["pass1_reason"],
                "model_fingerprint": row["pass1_model_fp"],
                "latency_ms": row["pass1_latency_ms"],
            },
            "candidate_id": row["candidate_id"],
            "candles_sha256": row["candles_sha256"],
            "snapshot_fingerprint": row["snapshot_fingerprint"],
            "proposed_order": proposed,
            "pass2": {
                "verdict": row["pass2_verdict"],
                "confidence": row["pass2_confidence"],
                "status": row["pass2_status"],
                "passed": None if row["pass2_passed"] is None else bool(row["pass2_passed"]),
                "reason": row["pass2_reason"],
                "model_fingerprint": row["pass2_model_fp"],
                "payload_hash": row["pass2_payload_hash"],
                "latency_ms": row["pass2_latency_ms"],
            },
            "stage": row["stage"],
            "stage_reason": row["stage_reason"],
            "seq": int(row["seq"] or 1),
            "account_fingerprint": row["account_fingerprint"],
            "updated_at_utc": row["updated_at_utc"],
        }


def _extract_suitability_answer(document: object) -> tuple[dict[str, Any] | None, str | None]:
    if not isinstance(document, dict):
        return None, None
    containers = [document]
    for k in ("answers", "results", "decisions", "data"):
        child = document.get(k)
        if isinstance(child, dict):
            containers.append(child)
            for nested in ("answers", "results"):
                if isinstance(child.get(nested), dict):
                    containers.append(child[nested])
    for box in containers:
        item = box.get("suitability")
        if isinstance(item, dict):
            return item, None
    return None, None


def _check_response_identity(
    doc: Mapping[str, Any],
    *,
    expected_news_id: str,
    expected_asset: str,
    expected_candidate_id: str,
    expected_snapshot_fp: str,
) -> bool:
    containers: list[Mapping[str, Any]] = [doc]
    for k in ("meta", "context", "identity", "answers", "data"):
        sub = doc.get(k)
        if isinstance(sub, Mapping):
            containers.append(sub)
    checks = {
        "news_id": expected_news_id,
        "asset": expected_asset,
        "candidate_id": expected_candidate_id,
        "snapshot_fingerprint": expected_snapshot_fp,
    }
    for container in containers:
        for field, expected in checks.items():
            if field in container and container[field] is not None:
                if str(container[field]).strip() != expected:
                    return False
    return True


def evaluate_macro_pass2_suitability(
    *,
    db_path: Path,
    candidate: Any,
    evidence_values: Mapping[str, Any],
    provider: DecisionProviderProtocol | None,
    now_utc: datetime,
    account_fingerprint: str | None = None,
    min_confidence: float = PASS2_SUITABILITY_CONFIDENCE_MIN,
    advisory_only: bool = False,
) -> dict[str, Any]:
    """Assess D3 suitability; execution authority is explicitly policy-controlled."""
    store = MacroFlowStore(db_path)
    news_id = str(evidence_values.get("news_id") or "")
    asset = normalize_macro_asset(str(evidence_values.get("asset") or candidate.symbol)) or candidate.symbol
    macro_flow_id = str(evidence_values.get("macro_flow_id") or make_macro_flow_id(news_id, asset))
    candles_sha256 = str(evidence_values.get("candles_sha256") or "")
    snapshot_fp = str(
        evidence_values.get("pass2_evidence_fingerprint")
        or evidence_values.get("market_snapshot_fingerprint")
        or candidate.market_snapshot_fingerprint or ""
    )

    if not news_id or not candles_sha256:
        return {
            "passed": False,
            "verdict": "UNAVAILABLE",
            "confidence": None,
            "status": "INVALID_CONTEXT",
            "reason": "PASS2_CONTEXT_MISSING",
            "macro_flow_id": macro_flow_id,
        }

    cached = store.get_cached_pass2(
        macro_flow_id=macro_flow_id,
        candidate_id=candidate.candidate_id,
        candles_sha256=candles_sha256,
        snapshot_fingerprint=snapshot_fp,
    )
    if (cached is not None and provider is not None
            and cached["model_fingerprint"] == getattr(provider, "fingerprint", "D3_PROVIDER")):
        # Cache raw evidence, not a policy decision: thresholds can change.
        passed, reason = evaluate_pass2_gate(
            verdict=cached["verdict"], confidence=cached["confidence"],
            min_confidence=min_confidence,
        )
        if (cached["passed"] != passed or cached["reason"] != reason
                or cached["min_confidence"] != float(min_confidence)):
            # One auditable policy re-evaluation on change; no duplicate provider call.
            store.record_pass2_decision(
                macro_flow_id=macro_flow_id,
                candidate_id=candidate.candidate_id,
                candles_sha256=candles_sha256,
                snapshot_fingerprint=snapshot_fp,
                verdict=cached["verdict"],
                confidence=cached["confidence"],
                status=cached["status"],
                passed=passed,
                reason=reason,
                model_fingerprint=cached["model_fingerprint"],
                payload_hash=cached["payload_hash"],
                latency_ms=cached["latency_ms"],
                now_utc=now_utc,
                account_fingerprint=account_fingerprint,
                min_confidence=min_confidence,
                advisory_only=advisory_only,
            )
        return {**cached, "passed": passed, "reason": reason,
                "min_confidence": float(min_confidence), "macro_flow_id": macro_flow_id}

    payload_dict = {
        "news_id": news_id,
        "asset": asset,
        "macro_flow_id": macro_flow_id,
        "candidate_id": candidate.candidate_id,
        "snapshot_fingerprint": snapshot_fp,
        "candles_sha256": candles_sha256,
        "headline": sanitize_text(str(evidence_values.get("macro_text") or ""))[:220],
        "published_at_utc": evidence_values.get("published_at_utc"),
        "pass1": {
            "direction": evidence_values.get("pass1_direction"),
            "impact_score": evidence_values.get("impact_score"),
            "direction_confidence": evidence_values.get("direction_confidence"),
        },
        "proposed_order": {
            "side": candidate.side,
            "entry": candidate.reference_entry,
            "stop_loss": candidate.stop_loss,
            "take_profit": candidate.take_profit,
            "spread": evidence_values.get("spread_at_signal"),
            "bid": evidence_values.get("bid"),
            "ask": evidence_values.get("ask"),
            "target_r": evidence_values.get("target_r"),
        },
        "m5_closed_bars": list(evidence_values.get("closed_bars_20") or ()),
    }
    state_json = json.dumps(payload_dict, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)
    payload_hash = hashlib.sha256(state_json.encode("utf-8")).hexdigest()[:24]

    if provider is None:
        store.record_pass2_decision(
            macro_flow_id=macro_flow_id,
            candidate_id=candidate.candidate_id,
            candles_sha256=candles_sha256,
            snapshot_fingerprint=snapshot_fp,
            verdict="UNAVAILABLE",
            confidence=None,
            status="D3_UNAVAILABLE",
            passed=False,
            reason="D3_UNAVAILABLE",
            model_fingerprint="D3_UNCONFIGURED",
            payload_hash=payload_hash,
            latency_ms=0,
            now_utc=now_utc,
            account_fingerprint=account_fingerprint,
            min_confidence=min_confidence,
            advisory_only=advisory_only,
        )
        return {
            "passed": False,
            "verdict": "UNAVAILABLE",
            "confidence": None,
            "status": "D3_UNAVAILABLE",
            "reason": "D3_UNAVAILABLE",
            "macro_flow_id": macro_flow_id,
            "payload_hash": payload_hash,
        }

    questions = {
        "suitability": {
            "type": "choice",
            "instructions": (
                "Macro Fundamental Pass 2 Order Suitability review. "
                "Using the headline, Pass 1 impact/direction, proposed entry/SL/TP, and 20 closed M5 candles, "
                "decide if executing this setup right now is structurally SUITABLE or NOT_SUITABLE."
            ),
            "criteria": {
                "SUITABLE": "20-bar M5 structure, quote spread, and SL/TP geometry align cleanly with the news catalyst",
                "NOT_SUITABLE": "Move is exhausted, structure contradicts order, spread excessive, or timing unsuitable",
            },
        }
    }

    t0 = time.monotonic()
    model_fp = getattr(provider, "fingerprint", "D3_PROVIDER")
    try:
        raw = provider.decide_questions(state=state_json, questions=questions)
        latency_ms = int((time.monotonic() - t0) * 1000)
        if not isinstance(raw, Mapping) or not _check_response_identity(
            raw,
            expected_news_id=news_id,
            expected_asset=asset,
            expected_candidate_id=candidate.candidate_id,
            expected_snapshot_fp=snapshot_fp,
        ):
            store.record_pass2_decision(
                macro_flow_id=macro_flow_id,
                candidate_id=candidate.candidate_id,
                candles_sha256=candles_sha256,
                snapshot_fingerprint=snapshot_fp,
                verdict="ID_MISMATCH",
                confidence=None,
                status="ID_MISMATCH",
                passed=False,
                reason="PASS2_ID_MISMATCH",
                model_fingerprint=model_fp,
                payload_hash=payload_hash,
                latency_ms=latency_ms,
                now_utc=now_utc,
                account_fingerprint=account_fingerprint,
                min_confidence=min_confidence,
                advisory_only=advisory_only,
            )
            return {
                "passed": False,
                "verdict": "ID_MISMATCH",
                "confidence": None,
                "status": "ID_MISMATCH",
                "reason": "PASS2_ID_MISMATCH",
                "macro_flow_id": macro_flow_id,
                "payload_hash": payload_hash,
            }

        item, _ = _extract_suitability_answer(raw)
        if item is None:
            store.record_pass2_decision(
                macro_flow_id=macro_flow_id,
                candidate_id=candidate.candidate_id,
                candles_sha256=candles_sha256,
                snapshot_fingerprint=snapshot_fp,
                verdict="UNAVAILABLE",
                confidence=None,
                status="D3_UNAVAILABLE",
                passed=False,
                reason="PASS2_CHOICE_MISSING",
                model_fingerprint=model_fp,
                payload_hash=payload_hash,
                latency_ms=latency_ms,
                now_utc=now_utc,
                account_fingerprint=account_fingerprint,
                min_confidence=min_confidence,
                advisory_only=advisory_only,
            )
            return {
                "passed": False,
                "verdict": "UNAVAILABLE",
                "confidence": None,
                "status": "D3_UNAVAILABLE",
                "reason": "PASS2_CHOICE_MISSING",
                "macro_flow_id": macro_flow_id,
                "payload_hash": payload_hash,
            }

        verdict = str(item.get("choice") or "").strip().upper()
        confidence_raw = item.get("confidence")
        passed, reason = evaluate_pass2_gate(
            verdict=verdict,
            confidence=confidence_raw,
            min_confidence=min_confidence,
        )
        clean_conf = to_probability(confidence_raw)
        status = "REVIEWED" if (verdict in _SUITABILITY_CHOICES and clean_conf is not None) else "INVALID_SCORE"
        store.record_pass2_decision(
            macro_flow_id=macro_flow_id,
            candidate_id=candidate.candidate_id,
            candles_sha256=candles_sha256,
            snapshot_fingerprint=snapshot_fp,
            verdict=verdict if verdict in _SUITABILITY_CHOICES else "UNAVAILABLE",
            confidence=clean_conf,
            status=status,
            passed=passed,
            reason=reason,
            model_fingerprint=model_fp,
            payload_hash=payload_hash,
            latency_ms=latency_ms,
            now_utc=now_utc,
            account_fingerprint=account_fingerprint,
            min_confidence=min_confidence,
            advisory_only=advisory_only,
        )
        return {
            "passed": passed,
            "verdict": verdict if verdict in _SUITABILITY_CHOICES else "UNAVAILABLE",
            "confidence": clean_conf,
            "status": status,
            "reason": reason,
            "macro_flow_id": macro_flow_id,
            "model_fingerprint": model_fp,
            "payload_hash": payload_hash,
            "latency_ms": latency_ms,
        }
    except (GateUnavailable, OSError, ValueError, TypeError):
        latency_ms = int((time.monotonic() - t0) * 1000)
        store.record_pass2_decision(
            macro_flow_id=macro_flow_id,
            candidate_id=candidate.candidate_id,
            candles_sha256=candles_sha256,
            snapshot_fingerprint=snapshot_fp,
            verdict="UNAVAILABLE",
            confidence=None,
            status="D3_UNAVAILABLE",
            passed=False,
            reason="D3_UNAVAILABLE",
            model_fingerprint=model_fp,
            payload_hash=payload_hash,
            latency_ms=latency_ms,
            now_utc=now_utc,
            account_fingerprint=account_fingerprint,
            min_confidence=min_confidence,
            advisory_only=advisory_only,
        )
        return {
            "passed": False,
            "verdict": "UNAVAILABLE",
            "confidence": None,
            "status": "D3_UNAVAILABLE",
            "reason": "D3_UNAVAILABLE",
            "macro_flow_id": macro_flow_id,
            "payload_hash": payload_hash,
            "latency_ms": latency_ms,
        }
