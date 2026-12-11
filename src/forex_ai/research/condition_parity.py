"""Read-only, candle-aligned comparison of legacy scanner vs research conditions.

Never used by scanner, risk, D3 admission or execution. Missing research
snapshots are counted as UNCOMPARABLE, never inferred as failing conditions.
"""
from __future__ import annotations

import json
from collections import Counter
from datetime import datetime, timedelta, timezone

from forex_ai.market.strategy_conditions import catalog_conditions, SNAPSHOT_EVENT, POLICY

UTC = timezone.utc
SCAN_EVENTS = ("V1_CANDIDATE_ACCEPTED", "V1_STRATEGY_REJECTED")


def _utc(value: str) -> datetime:
    dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        raise ValueError("NAIVE_TIMESTAMP")
    return dt.astimezone(UTC)


def parity_report(con, *, max_scans: int = 30000) -> dict:
    if type(max_scans) is not int or not 1 <= max_scans <= 100000:
        raise ValueError("INVALID_SAMPLE_LIMIT")
    conditions = catalog_conditions()
    snapshots = {}
    research = con.execute(
        "SELECT payload_json FROM audit_events WHERE event_type=? "
        "ORDER BY id DESC LIMIT 12000", (SNAPSHOT_EVENT,)
    ).fetchall()
    for record in research:
        try:
            doc = json.loads(record["payload_json"])
            if (doc["policy_version"] != POLICY or doc["diagnostic_only"] is not True
                    or not isinstance(doc["rows"], list)):
                continue
            closed = _utc(doc["closed_m15_utc"]).isoformat()
            key = (doc["symbol"], closed)
            if key not in snapshots:
                index = {}
                for row in doc["rows"]:
                    if (row["strategy_id"] not in conditions or
                            row["side"] not in ("BUY", "SELL") or
                            type(row["eligible_for_d3"]) is not bool):
                        raise ValueError("INVALID_SNAPSHOT")
                    index[(row["strategy_id"], row["side"])] = bool(row["eligible_for_d3"])
                snapshots[key] = index
        except (KeyError, ValueError, TypeError, OverflowError, AttributeError):
            continue

    results = {sid:{"scanner_total":0, "accepted":0, "rejected":0,
                    "paired":0, "accepted_paired":0,"rejected_paired":0,
                    "accepted_proxy_trigger":0,"rejected_proxy_trigger":0,
                    "proxy_disagreements":0,"missing_pair":0,
                    "common_reasons":Counter()} for sid in conditions}
    scanner = con.execute(
        "SELECT event_type,payload_json FROM audit_events "
        "WHERE event_type IN (?,?) ORDER BY id DESC LIMIT ?",
        (*SCAN_EVENTS, max_scans),
    ).fetchall()
    for row in scanner:
        try:
            payload = json.loads(row["payload_json"])
            sid = payload["strategy_id"]
            if sid not in results:
                continue
            info = results[sid]
            accepted = row["event_type"] == "V1_CANDIDATE_ACCEPTED"
            side = payload.get("candidate", {}).get("side") if accepted else None
            if accepted and side not in ("BUY", "SELL"):
                continue
            if not accepted and payload.get("candidate") is not None:
                continue
            sym = payload["symbol"]
            scanner_closed = (_utc(payload["closed_m15_time_utc"])+timedelta(minutes=15)).isoformat()
            info["scanner_total"] += 1
            info["accepted" if accepted else "rejected"] += 1
            if not accepted:
                for reason in (payload.get("reason_codes") or [])[:1]:
                    if isinstance(reason,str) and len(reason)<=96:
                        info["common_reasons"][reason] += 1
            snapshot = snapshots.get((sym, scanner_closed))
            if snapshot is None or (sid,"BUY") not in snapshot or (sid,"SELL") not in snapshot:
                info["missing_pair"] += 1
                continue
            info["paired"] += 1
            info["accepted_paired" if accepted else "rejected_paired"] += 1
            triggered = (snapshot[(sid,side)] if accepted else
                         snapshot[(sid,"BUY")] or snapshot[(sid,"SELL")])
            info["accepted_proxy_trigger" if accepted else "rejected_proxy_trigger"] += int(triggered)
            if bool(triggered) != bool(accepted):
                info["proxy_disagreements"] += 1
        except (ValueError, KeyError, TypeError, OverflowError, AttributeError):
            continue
    summary = {}
    for sid, row in results.items():
        paired = row["paired"]
        summary[sid] = {
            **{k:v for k,v in row.items() if k!="common_reasons"},
            "disagreement_rate":round(row["proxy_disagreements"]/paired,4) if paired else None,
            "top_rejection_reasons":row["common_reasons"].most_common(3),
            "status":"COMPARABLE" if paired else "NO_COMPARABLE_OBSERVATIONS",
        }
    return {"source":"forex_ai_condition_parity_audit","policy_version":"condition-parity-v1",
            "matched_snapshot_keys":len(snapshots),
            "scanner_events_sampled":sum(r["scanner_total"] for r in summary.values()),
            "strategy_count":len(conditions),"strategies":summary,
            "diagnostic_only":True,"entry_gates_unchanged":True}
