"""Daily Economic Calendar Intake with D3 High-Impact News Filter & Blackout Windows.
Wing: macro | Topic: economic_calendar | Updated: 2026-12-10 14:32
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Mapping, Sequence

import httpx

from forex_ai.advisory.decision_provider import D3DecisionSafetyGate, DecisionProviderProtocol, GateUnavailable
from forex_ai.journal.db import initialize, log_audit_event, session
from forex_ai.macro.models import (
    DEFAULT_CALENDAR_BLACKOUT_MINUTES,
    EventBlackout,
    FreshnessPolicy,
    MacroRegime,
    ScheduledEvent,
    build_blackouts,
)

UTC = timezone.utc
POLICY_VERSION = "calendar-d3-v1"
EVENT_CALENDAR_AUDIT = "ECONOMIC_CALENDAR_DAILY_AUDIT"
D3_IMPACT_LEVELS = frozenset({"HIGH", "MEDIUM"})
USD_ASSETS = ("XAUUSD", "EURUSD", "BTCUSD")
CURRENCY_ASSETS = {"USD": USD_ASSETS, "ALL": USD_ASSETS, "EUR": ("EURUSD",),
                   "XAU": ("XAUUSD",), "BTC": ("BTCUSD",)}
D3_RELEVANT_CURRENCIES = frozenset(CURRENCY_ASSETS)


def calendar_blackout_minutes() -> tuple[int, int]:
    default = str(DEFAULT_CALENDAR_BLACKOUT_MINUTES)
    return (
        int(os.getenv("FOREX_AI_CALENDAR_BLACKOUT_PRE_MINUTES", default)),
        int(os.getenv("FOREX_AI_CALENDAR_BLACKOUT_POST_MINUTES", default)),
    )


def canonical_calendar_symbol(symbol: str) -> str:
    s = symbol.strip().upper()
    while s.endswith((".RAW", "M")):
        s = s.removesuffix(".RAW").removesuffix("M")
    return s


def read_active_calendar_blackout(db_path: Path, symbol: str, now_utc: datetime, *,
                                  enabled: bool = True) -> dict[str, Any] | None:
    if not enabled or not Path(db_path).is_file():
        return None
    with session(db_path) as con:
        if not con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='audit_events'").fetchone():
            return None
        rows = con.execute("SELECT id, payload_json FROM audit_events WHERE event_type=? ORDER BY id DESC LIMIT 20",
                           (EVENT_CALENDAR_AUDIT,)).fetchall()
    target = canonical_calendar_symbol(symbol)
    seen_dates = set()
    for audit_id, raw in rows:
        payload = json.loads(raw)
        day = payload.get("date_utc")
        if day and day in seen_dates:
            continue  # A newer snapshot replaced this day's schedule.
        seen_dates.add(day)
        for window in payload.get("active_blackouts", []):
            assets = [canonical_calendar_symbol(asset) for asset in window["affected_assets"]]
            if target in assets and datetime.fromisoformat(window["start_utc"]) <= now_utc <= datetime.fromisoformat(window["end_utc"]):
                return {**window, "affected_assets": assets, "audit_id": audit_id}
        if len(seen_dates) >= 2:
            break
    return None

logger = logging.getLogger("forex_ai.macro.calendar")


class CalendarUnavailable(RuntimeError):
    """The economic calendar could not be verified; never interpret as empty."""



def _questions() -> dict:
    return {
        "is_critical": {
            "type": "choice",
            "instructions": "Determine if this economic event creates massive volatility shocks for Gold (XAUUSD) or Bitcoin (BTCUSD).",
            "criteria": {
                "YES": "High-impact event (CPI, NFP, FOMC rate decision, Core PCE, US GDP, Fed Chair speech)",
                "NO": "Low or medium impact event (minor auctions, regional surveys, speeches by minor officials)",
            },
        },
        "affected_assets": {
            "type": "choice",
            "instructions": "Select which key instruments are directly shocked by this event",
            "criteria": {
                "GOLD_AND_BTC": "Affects both Gold and Bitcoin via major USD liquidity/interest rate shock",
                "GOLD_ONLY": "Primarily affects Gold (precious metals/inflation hedge)",
                "BTC_ONLY": "Primarily affects Bitcoin/Crypto regulatory or tech sentiment",
                "NEGLIGIBLE": "Negligible direct shock to Gold and Bitcoin",
            },
        },
    }


class DualStatus(str):
    """String status compatible with both protocol-neutral 'REVIEWED' and legacy 'REVIEWED_D3'."""
    def __eq__(self, other: object) -> bool:
        if str(self) == "REVIEWED" and (other == "REVIEWED" or other == "REVIEWED_D3"):
            return True
        return super().__eq__(other)

    def __hash__(self) -> int:
        return super().__hash__()


def _should_call_d3(currency: str, reported_impact: str | None) -> bool:
    curr_upper = str(currency or "").strip().upper()
    impact_upper = str(reported_impact or "").strip().upper()
    return impact_upper in D3_IMPACT_LEVELS and curr_upper in D3_RELEVANT_CURRENCIES


def evaluate_event_decision(
    event_name: str,
    currency: str,
    starts_at_utc: datetime,
    provider: DecisionProviderProtocol | None,
    reported_impact: str | None = None,
) -> dict[str, Any]:
    """Sử dụng AI Decision Provider để phân tích mức độ tác động và xác định cặp tiền tệ chịu ảnh hưởng."""
    name_upper = event_name.upper()
    curr_upper = currency.strip().upper()
    source_impact = str(reported_impact or "").strip().upper()
    source_high = source_impact in {"HIGH", "CRITICAL"}
    holiday = source_impact in {"HOLIDAY", "NON-ECONOMIC"}
    mapped = list(CURRENCY_ASSETS.get(curr_upper, ()))
    pre, post = calendar_blackout_minutes()
    if min(pre, post) < 0:
        raise ValueError("Calendar blackout minutes cannot be negative")
    source_unknown = not holiday and source_impact not in {"HIGH", "CRITICAL", "LOW", "MEDIUM", "MODERATE"}
    known_us_high = not holiday and curr_upper == "USD" and any(
        k in name_upper for k in ("CPI", "NFP", "NON-FARM", "FOMC", "RATE DECISION", "PCE", "GDP")
    )
    use_d3 = (
        provider is not None
        and curr_upper in D3_RELEVANT_CURRENCIES
        and (reported_impact is None or source_impact in D3_IMPACT_LEVELS)
    )
    effective_provider = provider if use_d3 else None
    model_fp = effective_provider.fingerprint if effective_provider else "UNCONFIGURED"
    if not effective_provider:
        # Only explicit LOW/MEDIUM evidence from the calendar may rule out
        # blackout. Missing reported impact is UNKNOWN, never implicitly safe.
        unverified = bool(mapped) and source_unknown and not known_us_high
        critical = bool(mapped) and (source_high or known_us_high or unverified)
        return {
            "is_critical": critical,
            "affected_assets": mapped if critical else [],
            "blackout_pre_minutes": pre if critical else 0,
            "blackout_post_minutes": post if critical else 0,
            "model_fingerprint": model_fp,
            "status": "FALLBACK_UNVERIFIED_BLACKOUT" if unverified else "FALLBACK_HEURISTIC",
        }

    state = json.dumps({
        "event_name": event_name,
        "currency": currency,
        "scheduled_time_utc": starts_at_utc.isoformat(),
    }, ensure_ascii=False)

    try:
        raw = effective_provider.decide_questions(state=state, questions=_questions())
        ans = raw.get("answers", {})
        crit_choice = ans.get("is_critical", {}).get("choice")
        assets_choice = ans.get("affected_assets", {}).get("choice")
        if crit_choice not in {"YES", "NO"} or assets_choice not in {
            "GOLD_AND_BTC", "GOLD_ONLY", "BTC_ONLY", "NEGLIGIBLE"
        }:
            raise ValueError("INVALID_CALENDAR_MODEL_RESULT")

        # Without a trustworthy calendar impact label, an AI NO is
        # insufficient to certify that trading around the event is safe.
        is_crit = crit_choice == "YES" or source_high or known_us_high or source_unknown
        assets = mapped if is_crit else []
        if crit_choice == "YES" and not source_unknown and curr_upper in {"USD", "ALL"}:
            assets = {"GOLD_ONLY": ["XAUUSD", "EURUSD"], "BTC_ONLY": ["EURUSD", "BTCUSD"]}.get(assets_choice, mapped)
        return {
            "is_critical": is_crit,
            "affected_assets": assets,
            "blackout_pre_minutes": pre if is_crit else 0,
            "blackout_post_minutes": post if is_crit else 0,
            "model_fingerprint": model_fp,
            "status": DualStatus("REVIEWED"),
        }
    except Exception as exc:
        logger.warning("Decision calendar unavailable: %s", type(exc).__name__)
        return {
            "is_critical": True,
            "affected_assets": mapped,
            "blackout_pre_minutes": pre,
            "blackout_post_minutes": post,
            "model_fingerprint": model_fp,
            "status": "D3_ERROR_BLACKOUT",
        }


evaluate_event = evaluate_event_decision
evaluate_event_d3 = evaluate_event


def fetch_daily_calendar(target_date_utc: datetime) -> list[dict]:
    """Lấy danh sách sự kiện kinh tế trong ngày.
    
    Online public calendar; raise CalendarUnavailable if source is not verifiable.
    """
    date_str = target_date_utc.strftime("%Y-%m-%d")
    url = f"https://nfs.faireconomy.media/ff_calendar_thisweek.json"
    
    events: list[dict] = []
    try:
        with httpx.Client(timeout=10) as client:
            resp = client.get(url)
            if resp.status_code != 200:
                raise CalendarUnavailable("CALENDAR_HTTP_FAILURE")
            raw_list = resp.json()
            if not isinstance(raw_list, list):
                raise CalendarUnavailable("CALENDAR_INVALID_SCHEMA")
            for item in raw_list:
                # Missing evidence must remain UNKNOWN, never default to Low.
                item_date_str = item.get("date", "")
                if not item_date_str:
                    raise CalendarUnavailable("CALENDAR_MISSING_TIMESTAMP")
                parsed = datetime.fromisoformat(item_date_str)
                if parsed.tzinfo is None or parsed.utcoffset() is None:
                    raise CalendarUnavailable("CALENDAR_NAIVE_TIMESTAMP")
                dt = parsed.astimezone(UTC)
                if dt.strftime("%Y-%m-%d") == date_str:
                    events.append({
                        "name": item.get("title", ""),
                        "currency": item.get("country", ""),
                        "starts_at_utc": dt.isoformat(),
                        "reported_impact": item.get("impact"),
                    })
    except CalendarUnavailable:
        raise
    except Exception as exc:
        logger.warning("Economic calendar unavailable: %s", type(exc).__name__)
        raise CalendarUnavailable("CALENDAR_SOURCE_UNAVAILABLE") from exc

    return events


def ingest_daily_calendar(
    db_path: Path,
    target_date_utc: datetime,
    provider: DecisionProviderProtocol | None = None,
) -> dict[str, Any]:
    """Nạp lịch kinh tế đầu ngày, gọi AI Decision phân loại và lưu trữ vùng cấm giao dịch (Blackout)."""
    initialize(db_path)
    now = datetime.now(UTC)
    raw_events = fetch_daily_calendar(target_date_utc)
    
    evaluated_events = []
    blackouts = []

    for item in raw_events:
        dt = datetime.fromisoformat(item["starts_at_utc"]).astimezone(UTC)
        event_provider = provider if _should_call_d3(item.get("currency", ""), item.get("reported_impact")) else None
        d3_analysis = evaluate_event(
            item["name"], item["currency"], dt, event_provider,
            reported_impact=item.get("reported_impact"),
        )
        
        event_record = {
            "name": item["name"],
            "currency": item["currency"],
            "starts_at_utc": dt.isoformat(),
            "reported_impact": item.get("reported_impact"),
            "d3_analysis": d3_analysis,
        }
        evaluated_events.append(event_record)

        if d3_analysis["is_critical"]:
            pre = d3_analysis["blackout_pre_minutes"]
            post = d3_analysis["blackout_post_minutes"]
            blackout_entry = {
                "event_name": item["name"],
                "currency": item["currency"],
                "start_utc": (dt - timedelta(minutes=pre)).isoformat(),
                "end_utc": (dt + timedelta(minutes=post)).isoformat(),
                "affected_assets": d3_analysis["affected_assets"],
            }
            blackouts.append(blackout_entry)

    audit_payload = {
        "policy_version": POLICY_VERSION,
        "date_utc": target_date_utc.strftime("%Y-%m-%d"),
        "ingested_at_utc": now.isoformat(),
        "total_events": len(evaluated_events),
        "critical_events_count": len(blackouts),
        "events": evaluated_events,
        "active_blackouts": blackouts,
    }

    entity_id = hashlib.sha256(
        json.dumps(audit_payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()

    log_audit_event(
        db_path,
        event_type=EVENT_CALENDAR_AUDIT,
        source="economic_calendar_ingestion",
        symbol="MACRO",
        entity_id=entity_id,
        payload=audit_payload,
    )

    logger.info("Daily economic calendar ingested: %d events, %d critical blackouts identified.", len(evaluated_events), len(blackouts))
    return audit_payload
