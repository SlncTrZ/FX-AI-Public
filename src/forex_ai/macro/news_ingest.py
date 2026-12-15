"""Validated English news ingest for the FX-News webhook.

Wing: macro | Topic: news_ingest | Updated: 2026-12-04 09:20
"""
from __future__ import annotations

from datetime import UTC, datetime, timedelta
import hashlib
import json
import re
import sqlite3
import unicodedata
from typing import Any

from forex_ai.journal.db import utc_now_parts
from forex_ai.macro.observation_symbols import MACRO_SYMBOLS
from forex_ai.macro.two_phase import TwoPhaseMacroFlowStore

EVENT_NEWS_RELEVANCE = "NEWS_D3_RELEVANCE"
MAX_TITLE_CHARS = 512
MAX_TEXT_CHARS = 20_000
MAX_FUTURE_SKEW = timedelta(minutes=5)

_SOURCE_ID = re.compile(r"^[a-z0-9_]{3,32}$")
_EXTERNAL_ID = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")
_RESEARCH = re.compile(r"^SCAN\b", re.IGNORECASE)


class IngestError(ValueError):
    """Rejected webhook payload with its HTTP mapping."""

    def __init__(self, code: str, status: int = 400):
        super().__init__(code)
        self.code = code
        self.status = status


def _normalize(value: str) -> str:
    return unicodedata.normalize("NFC", value).strip()


def _parse_published(value: Any) -> datetime:
    if not isinstance(value, str) or not value.strip():
        raise IngestError("INVALID_PUBLISHED_AT")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise IngestError("INVALID_PUBLISHED_AT") from exc
    if parsed.tzinfo is None:
        raise IngestError("PUBLISHED_AT_REQUIRES_TIMEZONE")
    return parsed.astimezone(UTC)


def payload_hash(source_id: str, title: str, text: str) -> str:
    material = "\x00".join((source_id, _normalize(title), _normalize(text)))
    return hashlib.sha256(material.encode("utf-8")).hexdigest()


def content_hash_for(text: str) -> str:
    flat = " ".join(text.split())
    return hashlib.sha256(flat.encode("utf-8")).hexdigest()


def make_news_id(source_id: str, external_id: str, published_at_utc: datetime) -> str:
    stamp = published_at_utc.astimezone(UTC).strftime("%Y%m%dT%H%M%S")
    digest = hashlib.sha256(f"{source_id}\x00{external_id}".encode("utf-8")).hexdigest()[:6]
    return f"wb-{stamp}-{digest}"


def validate_payload(data: Any, *, now: datetime | None = None) -> dict[str, Any]:
    if not isinstance(data, dict):
        raise IngestError("INVALID_BODY")
    required = {"source_id", "external_id", "published_at_utc", "title", "text"}
    if set(data) != required:
        raise IngestError("INVALID_FIELDS")
    for name in ("source_id", "external_id", "title", "text"):
        if not isinstance(data[name], str):
            raise IngestError(f"INVALID_{name.upper()}")
    source_id = data["source_id"]
    external_id = data["external_id"]
    title = _normalize(data["title"])
    text = _normalize(data["text"])
    if not _SOURCE_ID.fullmatch(source_id):
        raise IngestError("INVALID_SOURCE_ID")
    if not _EXTERNAL_ID.fullmatch(external_id):
        raise IngestError("INVALID_EXTERNAL_ID")
    if not title or len(title) > MAX_TITLE_CHARS:
        raise IngestError("INVALID_TITLE")
    if not text or len(text) > MAX_TEXT_CHARS:
        raise IngestError("INVALID_TEXT")
    published = _parse_published(data["published_at_utc"])
    current = (now or datetime.now(UTC)).astimezone(UTC)
    if published > current + MAX_FUTURE_SKEW:
        raise IngestError("PUBLISHED_AT_IN_FUTURE")
    return {
        "source_id": source_id,
        "external_id": external_id,
        "published_at_utc": published,
        "title": title,
        "text": text,
    }


def ingest_news(db_path: Any, data: Any, *, now: datetime | None = None) -> dict[str, Any]:
    """Validate, store and enqueue one news item. Raises IngestError on rejection."""
    normalized_now = (now or datetime.now(UTC)).astimezone(UTC)
    payload = validate_payload(data, now=normalized_now)
    published = payload["published_at_utc"]
    digest = payload_hash(payload["source_id"], payload["title"], payload["text"])
    news_id = make_news_id(payload["source_id"], payload["external_id"], published)
    store = TwoPhaseMacroFlowStore(db_path)
    research_only = (payload["external_id"].startswith("research-")
                     or any(_RESEARCH.match(payload[field]) for field in ("title", "text")))

    def record_receipt(con: sqlite3.Connection) -> None:
        pending_pass1 = {
            key: {"asset": asset, "direction": "NONE", "impact_score": None,
                  "direction_confidence": None, "passed": False,
                  "reason": "RESEARCH_ONLY" if research_only else "AWAITING_D3"}
            for key, asset in MACRO_SYMBOLS.items()
        }
        receipt = {
            "policy_version": "news-relevance-v2",
            "news_id": news_id,
            "fingerprint": digest,
            "model_fingerprint": "NOT_APPLICABLE" if research_only else "PENDING",
            "status": "RESEARCH_ONLY" if research_only else "INGESTED",
            "headline": payload["title"][:220],
            **({"research_text": payload["text"][:600]} if research_only else {}),
            "source": payload["source_id"],
            "published_at": published.isoformat(),
            "reviewed_at": normalized_now.isoformat(),
            "relevance": dict.fromkeys(MACRO_SYMBOLS),
            "pass1": pending_pass1,
            "latency_ms": 0,
            "diagnostic_only": True,
        }
        # Dedupe, receipt and optional Pass 1 rows must share one commit.
        timestamp, epoch_ms = utc_now_parts()
        con.execute(
            """INSERT INTO audit_events(
                timestamp_utc,epoch_ms,event_type,source,symbol,entity_id,payload_json
            ) VALUES(?,?,?,?,?,?,?)""",
            (timestamp, epoch_ms, EVENT_NEWS_RELEVANCE, "fx_news", "MACRO",
             f"{digest}:ingested", json.dumps(receipt, ensure_ascii=False)),
        )

    outcome, stored_id = store.register_webhook_news(
        news_id=news_id,
        source_id=payload["source_id"],
        external_id=payload["external_id"],
        payload_hash=digest,
        content_hash=content_hash_for(payload["text"]),
        source_title=payload["source_id"],
        published_at_utc=published,
        ingested_at_utc=normalized_now,
        headline=payload["title"],
        text=payload["text"],
        research_only=research_only,
        record_receipt=record_receipt,
    )
    if outcome == "CONFLICT":
        raise IngestError("NEWS_INGEST_CONFLICT", 409)
    return {"news_id": stored_id, "status": outcome}
