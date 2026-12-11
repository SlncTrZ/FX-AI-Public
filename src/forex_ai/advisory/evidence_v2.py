"""Local-First Evidence v2 — TTL Cache, UNKNOWN Flow Guards, Provider Outage Fallback & Offline Telethon Integration.
Updated: 2026-11-10 14:55.
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
from contextlib import closing
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from forex_ai.advisory.cvd_continuity import CvdCheckpoint, TradeTick, compute_cvd_checkpoint
from forex_ai.advisory.registry import AUTHORITY_MODE
from forex_ai.intelligence.sanitization import sanitize_context, sanitize_error_text
from forex_ai.market.d3_market_evidence import build_market_evidence

UTC = timezone.utc
EVIDENCE_V2_SCHEMA = "local-first-evidence-v2"
UNKNOWN_STATUS = "UNKNOWN"
UNAVAILABLE_STATUS = "UNAVAILABLE"


@dataclass
class _EvidenceCacheItem:
    expires_at_utc: datetime
    payload: dict[str, Any]


@dataclass
class EvidenceCache:
    default_ttl_seconds: int = 120
    entries: dict[tuple[str, str], _EvidenceCacheItem] = field(default_factory=dict)

    def get(self, symbol: str, kind: str, *, now_utc: datetime) -> dict[str, Any] | None:
        item = self.entries.get((symbol, kind))
        if item is None or now_utc >= item.expires_at_utc:
            return None
        return dict(item.payload)

    def put(
        self,
        symbol: str,
        kind: str,
        payload: Mapping[str, Any],
        *,
        now_utc: datetime,
        ttl_seconds: int | None = None,
    ) -> None:
        ttl = self.default_ttl_seconds if ttl_seconds is None else max(1, int(ttl_seconds))
        self.entries[(symbol, kind)] = _EvidenceCacheItem(
            expires_at_utc=now_utc + timedelta(seconds=ttl),
            payload=dict(payload),
        )


def _parse_iso_utc(raw: Any) -> datetime | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        dt = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        return dt.astimezone(UTC)
    except ValueError:
        return None


def collect_exchange_flow_snapshot(
    symbol: str,
    *,
    now_utc: datetime,
    fetch_flow: Callable[[str], Mapping[str, Any]] | None = None,
    cache: EvidenceCache | None = None,
    cache_ttl_seconds: int = 120,
) -> dict[str, Any]:
    """Fetch exchange flow with TTL cache and fail-safe UNKNOWN state on missing/failed provider."""
    if cache is not None:
        cached = cache.get(symbol, "exchange_flow", now_utc=now_utc)
        if cached is not None:
            cached["cache_hit"] = True
            return cached

    if fetch_flow is None:
        return {
            "status": UNKNOWN_STATUS,
            "availability": UNKNOWN_STATUS,
            "net_flow": None,
            "inflow": None,
            "outflow": None,
            "source": "NONE_CONFIGURED",
            "cache_hit": False,
            "error_code": "FLOW_PROVIDER_UNCONFIGURED",
        }

    try:
        raw = dict(fetch_flow(symbol) or {})
        net_val = raw.get("net_flow")
        inflow_val = raw.get("inflow")
        outflow_val = raw.get("outflow")
        if net_val is None:
            return {
                "status": UNKNOWN_STATUS,
                "availability": UNKNOWN_STATUS,
                "net_flow": None,
                "inflow": inflow_val,
                "outflow": outflow_val,
                "source": str(raw.get("source") or "provider"),
                "cache_hit": False,
                "error_code": "FLOW_VALUE_MISSING",
            }
        snap = sanitize_context({
            "status": "AVAILABLE",
            "availability": "AVAILABLE",
            "net_flow": float(net_val),
            "inflow": float(inflow_val) if inflow_val is not None else None,
            "outflow": float(outflow_val) if outflow_val is not None else None,
            "source": str(raw.get("source") or "provider"),
            "captured_at_utc": now_utc.astimezone(UTC).isoformat(),
            "cache_hit": False,
            "error_code": "",
        })
        if cache is not None:
            cache.put(symbol, "exchange_flow", snap, now_utc=now_utc, ttl_seconds=cache_ttl_seconds)
        return snap
    except Exception as exc:
        return {
            "status": UNKNOWN_STATUS,
            "availability": UNKNOWN_STATUS,
            "net_flow": None,
            "inflow": None,
            "outflow": None,
            "source": "OUTAGE_FALLBACK",
            "cache_hit": False,
            "error_code": f"FLOW_PROVIDER_ERROR:{type(exc).__name__}",
            "error_detail": sanitize_error_text(str(exc)),
        }


def load_offline_telethon_macro_events(
    db_path: Path | str | None,
    *,
    symbol: str,
    since_utc: datetime,
    now_utc: datetime,
    max_items: int = 10,
) -> dict[str, Any]:
    """Read local-first Telethon offline macro/news events within [since_utc, now_utc] (causal cutoff)."""
    if db_path is None or not Path(db_path).exists():
        return {
            "status": UNKNOWN_STATUS,
            "source": "telethon_offline_journal",
            "events": [],
            "count": 0,
            "error_code": "JOURNAL_DB_MISSING",
        }

    since_norm = since_utc.astimezone(UTC)
    now_norm = now_utc.astimezone(UTC)
    events_out: list[dict[str, Any]] = []
    seen_hashes: set[str] = set()

    with closing(sqlite3.connect(Path(db_path))) as con:
        rows = con.execute(
            "SELECT event_type, entity_id, payload_json FROM audit_events "
            "WHERE event_type IN ('MACRO_NEWS_SIGNAL', 'NEWS_D3_RELEVANCE') "
            "ORDER BY id DESC LIMIT 200"
        ).fetchall()

    base_upper = symbol.upper()
    is_xau = "XAU" in base_upper
    is_btc = "BTC" in base_upper

    for ev_type, entity_id, payload_raw in rows:
        try:
            payload = json.loads(payload_raw)
        except (TypeError, json.JSONDecodeError):
            continue
        if not isinstance(payload, Mapping):
            continue
        pub_dt = _parse_iso_utc(payload.get("published_at_utc") or payload.get("published_at"))
        if pub_dt is None or pub_dt < since_norm or pub_dt > now_norm:
            continue  # Causal cutoff: never admit un-timestamped or future events

        content_key = str(payload.get("content_hash") or payload.get("fingerprint") or entity_id or "")
        if content_key and content_key in seen_hashes:
            continue
        if content_key:
            seen_hashes.add(content_key)

        if ev_type == "MACRO_NEWS_SIGNAL":
            analysis = payload.get("analysis") or {}
            rel = (
                analysis.get("xau_relevance")
                if is_xau
                else (analysis.get("btc_relevance") if is_btc else analysis.get("impact_score"))
            )
            bias = (
                analysis.get("xau_bias")
                if is_xau
                else (analysis.get("btc_bias") if is_btc else "NEUTRAL")
            )
            events_out.append({
                "event_type": ev_type,
                "published_at_utc": pub_dt.isoformat(),
                "source_channel": str(payload.get("chat_title") or "telegram"),
                "headline": str(payload.get("text") or "")[:220],
                "relevance": rel,
                "bias": bias,
                "impact_level": analysis.get("impact_level"),
                "impact_score": analysis.get("impact_score"),
            })
        else:
            rel_map = payload.get("relevance") or {}
            rel = rel_map.get("xau") if is_xau else (rel_map.get("btc") if is_btc else None)
            events_out.append({
                "event_type": ev_type,
                "published_at_utc": pub_dt.isoformat(),
                "source_channel": str(payload.get("source") or "telegram"),
                "headline": str(payload.get("headline") or "")[:220],
                "relevance": rel,
                "bias": "NEUTRAL",
                "impact_level": None,
                "impact_score": rel,
            })

        if len(events_out) >= max_items:
            break

    return sanitize_context({
        "status": "AVAILABLE" if events_out else UNKNOWN_STATUS,
        "source": "telethon_offline_journal",
        "events": events_out,
        "count": len(events_out),
        "error_code": "" if events_out else "NO_CAUSAL_TELETHON_EVENTS",
    })


def build_local_evidence_v2(
    symbol: str,
    *,
    now_utc: datetime,
    bars_by_tf: Mapping[str, Sequence[Mapping[str, Any]]] | None = None,
    trades: Sequence[TradeTick | Mapping[str, Any]] | None = None,
    prior_cvd: CvdCheckpoint | None = None,
    fetch_flow: Callable[[str], Mapping[str, Any]] | None = None,
    fetch_macro: Callable[[str], Mapping[str, Any]] | None = None,
    db_path: Path | str | None = None,
    cache: EvidenceCache | None = None,
    cache_ttl_seconds: int = 120,
    macro_lookback_hours: int = 24,
) -> dict[str, Any]:
    """Assemble a sanitized, local-first Evidence v2 packet with explicit UNKNOWN flags."""
    now_norm = now_utc.astimezone(UTC)
    unknown_flags: list[str] = []

    # 1. Local closed-bar market evidence
    if bars_by_tf:
        normalized_bars = {tf: [dict(bar) for bar in rows] for tf, rows in bars_by_tf.items()}
        raw_market = build_market_evidence(symbol, normalized_bars, as_of_utc=now_norm)
        market_section = {"status": "AVAILABLE", **raw_market}
    else:
        market_section = {"status": UNKNOWN_STATUS, "timeframes": {}}
        unknown_flags.append("MARKET_OHLCV_UNKNOWN")

    # 2. Local CVD continuity & SHA-256 checkpoint
    cvd_cp = compute_cvd_checkpoint(symbol, trades or (), prior_checkpoint=prior_cvd)
    cvd_section = cvd_cp.to_dict()
    if cvd_cp.continuity_status == "UNKNOWN":
        unknown_flags.append("CVD_UNKNOWN")
    elif cvd_cp.continuity_status == "GAP_DETECTED":
        unknown_flags.append("CVD_GAP_DETECTED")

    # 3. Exchange flow (TTL cached + explicit UNKNOWN on missing/outage)
    flow_section = collect_exchange_flow_snapshot(
        symbol,
        now_utc=now_norm,
        fetch_flow=fetch_flow,
        cache=cache,
        cache_ttl_seconds=cache_ttl_seconds,
    )
    if flow_section.get("status") != "AVAILABLE":
        unknown_flags.append("EXCHANGE_FLOW_UNKNOWN")

    # 4. Local-first offline Telethon macro events + optional upstream macro provider fallback
    macro_offline = load_offline_telethon_macro_events(
        db_path,
        symbol=symbol,
        since_utc=now_norm - timedelta(hours=max(1, macro_lookback_hours)),
        now_utc=now_norm,
    )
    provider_fallback_status = "LOCAL_ONLY"
    if fetch_macro is not None:
        try:
            remote_macro = sanitize_context(dict(fetch_macro(symbol) or {}))
            macro_offline["upstream_macro"] = remote_macro
            provider_fallback_status = "UPSTREAM_AND_LOCAL"
        except Exception:
            provider_fallback_status = "OUTAGE_LOCAL_FALLBACK"
    macro_offline["provider_fallback_status"] = provider_fallback_status
    if macro_offline.get("status") != "AVAILABLE" and "upstream_macro" not in macro_offline:
        unknown_flags.append("MACRO_NEWS_UNKNOWN")

    packet_core = sanitize_context({
        "schema_version": EVIDENCE_V2_SCHEMA,
        "authority": AUTHORITY_MODE,
        "diagnostic_only": True,
        "symbol": symbol,
        "as_of_utc": now_norm.isoformat(),
        "market": market_section,
        "cvd": cvd_section,
        "exchange_flow": flow_section,
        "macro_offline": macro_offline,
        "unknown_flags": sorted(set(unknown_flags)),
    })
    digest = hashlib.sha256(
        json.dumps(packet_core, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str).encode("utf-8")
    ).hexdigest()
    packet_core["evidence_digest"] = digest
    return packet_core
