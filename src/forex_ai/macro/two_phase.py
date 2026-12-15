"""Two-phase Telegram news ingestion without changing pinned two_pass.py.

Phase 1 records the received headline and PENDING per-asset rows so the UI can
show it immediately. Phase 2 replaces those PENDING rows with the normal
Pass 1 lifecycle after D3 completes. ``two_pass.py`` remains byte-identical to
its reviewed package dependency pin.
"""
from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable
from contextlib import closing
from datetime import UTC, datetime, timedelta

from forex_ai.macro.observation_symbols import MACRO_SYMBOLS, make_meteor_id, normalize_macro_asset
from forex_ai.macro.two_pass import (
    MacroFlowStore,
    make_macro_flow_id,
    sanitize_text,
)

_PENDING = "PENDING"
PASS1_ATTEMPT_LIMIT = 3
_PASS1_RETRY_DELAY = timedelta(minutes=2)
_PASS1_RETRY_WINDOW = timedelta(hours=2)


class TwoPhaseMacroFlowStore(MacroFlowStore):
    """MacroFlowStore with an explicit receipt phase and PENDING replacement."""

    def _ensure_schema(self) -> None:
        super()._ensure_schema()
        with closing(self._connect()) as con, con:
            columns = {row[1] for row in con.execute("PRAGMA table_info(macro_news_dedupe_v2)")}
            for name in ("source_id", "external_id", "payload_hash"):
                if name not in columns:
                    con.execute(f'ALTER TABLE macro_news_dedupe_v2 ADD COLUMN "{name}" TEXT')
            con.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS ux_macro_news_source_external "
                "ON macro_news_dedupe_v2(source_id, external_id) "
                "WHERE source_id IS NOT NULL AND external_id IS NOT NULL"
            )
            con.execute("""CREATE TABLE IF NOT EXISTS macro_pass1_pending_v1 (
                news_id TEXT PRIMARY KEY, chat_id INTEGER NOT NULL, msg_id INTEGER NOT NULL,
                text TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0,
                retry_at_utc TEXT NOT NULL, expires_at_utc TEXT NOT NULL
            )""")
            con.execute("""CREATE TABLE IF NOT EXISTS macro_pass1_pending_v2 (
                news_id TEXT PRIMARY KEY, text TEXT NOT NULL,
                attempts INTEGER NOT NULL DEFAULT 0,
                retry_at_utc TEXT NOT NULL, expires_at_utc TEXT NOT NULL,
                chat_id INTEGER NULL, msg_id INTEGER NULL,
                source_id TEXT NULL, external_id TEXT NULL
            )""")
            # Carry in-flight Telethon rows forward; the worker only reads v2.
            con.execute(
                """INSERT OR IGNORE INTO macro_pass1_pending_v2(
                    news_id,text,attempts,retry_at_utc,expires_at_utc,chat_id,msg_id)
                   SELECT news_id,text,attempts,retry_at_utc,expires_at_utc,chat_id,msg_id
                   FROM macro_pass1_pending_v1"""
            )

    def register_webhook_news(
        self,
        *,
        news_id: str,
        source_id: str,
        external_id: str,
        payload_hash: str,
        content_hash: str,
        source_title: str,
        published_at_utc: datetime,
        ingested_at_utc: datetime,
        headline: str,
        text: str,
        record_receipt: Callable[[sqlite3.Connection], None],
        research_only: bool = False,
    ) -> tuple[str, str]:
        """Insert a webhook news item; research never creates a Macro Pass 1 job.

        Returns ``("ACCEPTED"|"DUPLICATE"|"CONFLICT", news_id)``.
        """
        pub_iso = published_at_utc.astimezone(UTC).isoformat()
        ing_iso = ingested_at_utc.astimezone(UTC).isoformat()
        now_iso = datetime.now(UTC).isoformat()
        with closing(self._connect()) as con:
            con.execute("BEGIN IMMEDIATE")
            try:
                row = con.execute(
                    "SELECT news_id, payload_hash FROM macro_news_dedupe_v2 "
                    "WHERE source_id=? AND external_id=?",
                    (source_id, external_id),
                ).fetchone()
                if row is not None:
                    con.rollback()
                    if str(row["payload_hash"] or "") == payload_hash:
                        return "DUPLICATE", str(row["news_id"])
                    return "CONFLICT", str(row["news_id"])
                con.execute(
                    "INSERT INTO macro_news_dedupe_v2("
                    "news_id, content_hash, source_title, published_at_utc, first_ingested_at_utc, "
                    "source_id, external_id, payload_hash"
                    ") VALUES (?,?,?,?,?,?,?,?)",
                    (news_id, content_hash, source_title[:80], pub_iso, ing_iso,
                     source_id, external_id, payload_hash),
                )
                record_receipt(con)
                if research_only:
                    con.commit()
                    return "ACCEPTED", news_id
                for asset in MACRO_SYMBOLS.values():
                    con.execute(
                        """INSERT OR IGNORE INTO macro_flows_v2(
                            macro_flow_id, news_id, asset, meteor_id, published_at_utc, ingested_at_utc,
                            headline, source_title, pass1_direction, pass1_status, pass1_passed,
                            pass1_reason, stage, stage_reason, seq, updated_at_utc
                        ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                        (
                            make_macro_flow_id(news_id, asset), news_id, asset,
                            make_meteor_id(news_id, asset), pub_iso, ing_iso,
                            sanitize_text(headline)[:220], sanitize_text(source_title)[:80],
                            "NONE", _PENDING, 0, "AWAITING_D3", "NEWS_INGESTED",
                            "AWAITING_D3", 1, now_iso,
                        ),
                    )
                con.execute(
                    "INSERT INTO macro_pass1_pending_v2("
                    "news_id,text,retry_at_utc,expires_at_utc,source_id,external_id"
                    ") VALUES (?,?,?,?,?,?)",
                    (news_id, text, ing_iso,
                     (ingested_at_utc.astimezone(UTC) + _PASS1_RETRY_WINDOW).isoformat(),
                     source_id, external_id),
                )
                con.commit()
                return "ACCEPTED", news_id
            except Exception:
                if con.in_transaction:
                    con.rollback()
                raise

    def register_news_ingested(
        self,
        *,
        news_id: str,
        content_hash: str,
        source_title: str,
        published_at_utc: datetime,
        ingested_at_utc: datetime,
        headline: str,
        message: tuple[int, int, str] | None = None,
    ) -> bool:
        pub_iso = published_at_utc.astimezone(UTC).isoformat()
        ing_iso = ingested_at_utc.astimezone(UTC).isoformat()
        now_iso = datetime.now(UTC).isoformat()
        with closing(self._connect()) as con:
            con.execute("BEGIN IMMEDIATE")
            if con.execute("SELECT 1 FROM macro_news_dedupe_v2 WHERE content_hash=? LIMIT 1", (content_hash,)).fetchone():
                return False
            cur = con.execute(
                "INSERT OR IGNORE INTO macro_news_dedupe_v2("
                "news_id, content_hash, source_title, published_at_utc, first_ingested_at_utc"
                ") VALUES (?,?,?,?,?)",
                (news_id, content_hash, source_title[:80], pub_iso, ing_iso),
            )
            if cur.rowcount != 1:
                con.commit()
                return False
            for asset in MACRO_SYMBOLS.values():
                con.execute(
                    """INSERT OR IGNORE INTO macro_flows_v2(
                        macro_flow_id, news_id, asset, meteor_id, published_at_utc, ingested_at_utc,
                        headline, source_title, pass1_direction, pass1_status, pass1_passed,
                        pass1_reason, stage, stage_reason, seq, updated_at_utc
                    ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (
                        make_macro_flow_id(news_id, asset), news_id, asset,
                        make_meteor_id(news_id, asset), pub_iso, ing_iso,
                        sanitize_text(headline)[:220], sanitize_text(source_title)[:80],
                        "NONE", _PENDING, 0, "AWAITING_D3", "NEWS_INGESTED",
                        "AWAITING_D3", 1, now_iso,
                    ),
                )
            if message is not None:
                con.execute("INSERT INTO macro_pass1_pending_v2(news_id,text,retry_at_utc,expires_at_utc,chat_id,msg_id) VALUES (?,?,?,?,?,?)",
                            (news_id, message[2], ing_iso, (ingested_at_utc.astimezone(UTC) + _PASS1_RETRY_WINDOW).isoformat(), message[0], message[1]))
            con.commit()
            return True

    def due_pass1(self, now: datetime) -> list[str]:
        with closing(self._connect()) as con:
            return [row[0] for row in con.execute(
                "SELECT news_id FROM macro_pass1_pending_v2 WHERE retry_at_utc<=? ORDER BY retry_at_utc,news_id LIMIT 8",
                (now.astimezone(UTC).isoformat(),))]

    def claim_pass1(self, news_id: str, now: datetime) -> dict | None:
        now = now.astimezone(UTC)
        with closing(self._connect()) as con, con:
            con.execute("BEGIN IMMEDIATE")
            row = con.execute("""SELECT q.*, d.content_hash, d.source_title, d.published_at_utc,
                    d.first_ingested_at_utc, d.source_id, d.external_id
                FROM macro_pass1_pending_v2 q JOIN macro_news_dedupe_v2 d USING(news_id)
                WHERE q.news_id=? AND q.retry_at_utc<=?""", (news_id, now.isoformat())).fetchone()
            if row is None:
                return None
            if not con.execute("SELECT 1 FROM macro_flows_v2 WHERE news_id=? AND pass1_status='PENDING' LIMIT 1", (news_id,)).fetchone():
                con.execute("DELETE FROM macro_pass1_pending_v2 WHERE news_id=?", (news_id,))
                return None
            if row['attempts'] >= PASS1_ATTEMPT_LIMIT or row['expires_at_utc'] <= now.isoformat():
                con.execute("""UPDATE macro_flows_v2 SET pass1_status='D3_UNAVAILABLE',
                    pass1_reason='PASS1_RETRY_EXHAUSTED', stage='PASS1_REJECTED',
                    stage_reason='PASS1_RETRY_EXHAUSTED', updated_at_utc=?
                    WHERE news_id=? AND pass1_status='PENDING'""", (now.isoformat(), news_id))
                con.execute("DELETE FROM macro_pass1_pending_v2 WHERE news_id=?", (news_id,))
                return None
            con.execute("UPDATE macro_pass1_pending_v2 SET attempts=attempts+1,retry_at_utc=? WHERE news_id=?",
                        ((now + _PASS1_RETRY_DELAY).isoformat(), news_id))
            return dict(row)

    def finish_pass1(self, news_id: str) -> None:
        with closing(self._connect()) as con, con:
            con.execute("DELETE FROM macro_pass1_pending_v2 WHERE news_id=?", (news_id,))

    def record_pass1_asset(self, **kwargs) -> str:
        from forex_ai.journal.db import utc_now_parts
        from forex_ai.macro.two_pass import (
            EVENT_MACRO_FLOW_STAGE_CHANGED,
            EVENT_MACRO_PASS1_APPROVED,
            EVENT_MACRO_PASS1_DECISION,
            POLICY_VERSION_V2,
            normalize_direction,
            to_probability,
        )
        norm_asset = normalize_macro_asset(kwargs["asset"]) or kwargs["asset"].upper()
        flow_id = make_macro_flow_id(kwargs["news_id"], norm_asset)
        meteor_id = make_meteor_id(kwargs["news_id"], norm_asset)
        pub_iso = kwargs["published_at_utc"].astimezone(UTC).isoformat()
        ing_iso = kwargs["ingested_at_utc"].astimezone(UTC).isoformat()
        stage = "PASS1_APPROVED" if kwargs["passed"] else "PASS1_REJECTED"
        source = str(kwargs.get("source") or "telegram_news_daemon")
        now_iso = datetime.now(UTC).isoformat()
        imp_clean = to_probability(kwargs["impact_score"])
        conf_clean = to_probability(kwargs["direction_confidence"])
        payload = {
            "policy_version": POLICY_VERSION_V2,
            "news_id": kwargs["news_id"],
            "asset": norm_asset,
            "macro_flow_id": flow_id,
            "meteor_id": meteor_id,
            "headline": sanitize_text(kwargs["headline"])[:220],
            "source_title": sanitize_text(kwargs["source_title"])[:80],
            "published_at_utc": pub_iso,
            "ingested_at_utc": ing_iso,
            "direction": normalize_direction(kwargs["direction"]),
            "impact_score": imp_clean,
            "direction_confidence": conf_clean,
            "confidence_origin": kwargs.get("confidence_origin"),
            "status": kwargs["status"],
            "passed": bool(kwargs["passed"]),
            "reason": sanitize_text(kwargs["reason"])[:160],
            "model_fingerprint": kwargs["model_fingerprint"],
            "latency_ms": int(kwargs["latency_ms"]),
        }
        events = [(EVENT_MACRO_PASS1_DECISION, payload)]
        if kwargs["passed"]:
            events.append((EVENT_MACRO_PASS1_APPROVED, payload))
        events.append((EVENT_MACRO_FLOW_STAGE_CHANGED, {
            "macro_flow_id": flow_id, "news_id": kwargs["news_id"], "asset": norm_asset,
            "meteor_id": meteor_id, "candidate_id": None, "stage": stage,
            "reason": sanitize_text(kwargs["reason"])[:160], "seq": 1,
        }))
        with closing(self._connect()) as con:
            con.execute("BEGIN IMMEDIATE")
            try:
                row = con.execute(
                    "SELECT pass1_status FROM macro_flows_v2 WHERE macro_flow_id=?",
                    (flow_id,),
                ).fetchone()
                if row is not None and str(row["pass1_status"] or "") != _PENDING:
                    con.rollback()
                    return flow_id
                if row is not None:
                    con.execute(
                        "DELETE FROM macro_flows_v2 WHERE macro_flow_id=? AND pass1_status=?",
                        (flow_id, _PENDING),
                    )
                con.execute(
                    """INSERT INTO macro_flows_v2(
                        macro_flow_id, news_id, asset, meteor_id, published_at_utc, ingested_at_utc,
                        headline, source_title, pass1_direction, pass1_impact_score, pass1_direction_confidence,
                        pass1_status, pass1_passed, pass1_reason, pass1_model_fp, pass1_latency_ms,
                        stage, stage_reason, seq, updated_at_utc
                    ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,1,?)""",
                    (
                        flow_id, kwargs["news_id"], norm_asset, meteor_id, pub_iso, ing_iso,
                        sanitize_text(kwargs["headline"])[:220], sanitize_text(kwargs["source_title"])[:80],
                        normalize_direction(kwargs["direction"]), imp_clean, conf_clean,
                        kwargs["status"], int(bool(kwargs["passed"])), sanitize_text(kwargs["reason"])[:160],
                        kwargs["model_fingerprint"], int(kwargs["latency_ms"]),
                        stage, sanitize_text(kwargs["reason"])[:160], now_iso,
                    ),
                )
                # A failed audit insert leaves the original PENDING row retryable.
                timestamp_utc, epoch_ms = utc_now_parts()
                con.executemany(
                    """INSERT INTO audit_events(
                        timestamp_utc,epoch_ms,event_type,source,symbol,entity_id,payload_json
                    ) VALUES(?,?,?,?,?,?,?)""",
                    [(timestamp_utc, epoch_ms, event_type, source, norm_asset, flow_id,
                      json.dumps(body, ensure_ascii=False, default=str)) for event_type, body in events],
                )
                con.commit()
            except Exception:
                if con.in_transaction:
                    con.rollback()
                raise
        return flow_id

    def _restore_pending(self, flow_id: str, **kwargs) -> None:
        with closing(self._connect()) as con:
            con.execute(
                """INSERT OR IGNORE INTO macro_flows_v2(
                    macro_flow_id, news_id, asset, meteor_id, published_at_utc, ingested_at_utc,
                    headline, source_title, pass1_direction, pass1_status, pass1_passed,
                    pass1_reason, stage, stage_reason, seq, updated_at_utc
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    flow_id, kwargs["news_id"], kwargs["asset"],
                    make_meteor_id(kwargs["news_id"], kwargs["asset"]),
                    kwargs["published_at_utc"].astimezone(UTC).isoformat(),
                    kwargs["ingested_at_utc"].astimezone(UTC).isoformat(),
                    sanitize_text(kwargs["headline"])[:220],
                    sanitize_text(kwargs["source_title"])[:80],
                    "NONE", _PENDING, 0, "AWAITING_D3", "NEWS_INGESTED",
                    "AWAITING_D3", 1, datetime.now(UTC).isoformat(),
                ),
            )
            con.commit()
