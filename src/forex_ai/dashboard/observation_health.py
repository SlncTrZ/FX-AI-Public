"""Read-only observation telemetry. No counts imply worker liveness.

Updated: 2026-12-16 21:54. Adds per-model D3 queue counts and oldest pending
queue age so a legacy-model backlog cannot hide behind a healthy heartbeat.
Queue metrics are journal facts only; they never infer worker liveness.
Pending means a QUEUED row without a completion receipt. Completed
FALLBACK/UNAVAILABLE/COMPLETED/NO_HISTORY/EXPIRED rows carry their own
terminal counts and are never counted as pending.
"""
import sqlite3
from datetime import UTC, datetime
from pathlib import Path

# Only a queued row without a completion receipt is actually pending.
_D3_PENDING_STATUSES = ("QUEUED",)


def _iso_age_seconds(raw, now):
    if not isinstance(raw, str) or not raw:
        return None
    try:
        stamp = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if stamp.tzinfo is None:
        return None
    return round((now - stamp.astimezone(UTC)).total_seconds(), 3)


def _d3_queue_by_model(con, tables, now):
    if "d3_requests_queue_v1" not in tables:
        return {}
    columns = {row[1] for row in con.execute("PRAGMA table_info(d3_requests_queue_v1)")}
    has_model = "model_id" in columns
    has_enqueued = "enqueued_at_utc" in columns
    has_completed = "completed_at_utc" in columns
    oldest_expr = "MIN(enqueued_at_utc)" if has_enqueued else "NULL"
    model_expr = "model_id" if has_model else "'UNKNOWN'"
    completed_expr = (
        "CASE WHEN completed_at_utc IS NOT NULL AND TRIM(completed_at_utc) <> '' "
        "THEN 1 ELSE 0 END"
        if has_completed else "0"
    )
    group_expr = (
        f"model_id,status,{completed_expr}" if has_model
        else f"status,{completed_expr}"
    )
    rows = con.execute(
        f"SELECT {model_expr},status,{completed_expr},COUNT(*),{oldest_expr} "
        f"FROM d3_requests_queue_v1 GROUP BY {group_expr}"
    ).fetchall()
    models = {}
    for model_id, status, completed_flag, count, oldest_enqueued in rows:
        key = str(model_id or "UNKNOWN")
        item = models.setdefault(key, {
            "statuses": {},
            "pending": 0,
            "terminal": {},
            "terminal_total": 0,
            "oldest_pending_enqueued_at_utc": None,
            "oldest_pending_age_seconds": None,
        })
        status_key = str(status)
        count_int = int(count)
        item["statuses"][status_key] = item["statuses"].get(status_key, 0) + count_int
        terminal = not (status_key in _D3_PENDING_STATUSES and not completed_flag)
        if terminal:
            item["terminal"][status_key] = item["terminal"].get(status_key, 0) + count_int
            item["terminal_total"] += count_int
        else:
            item["pending"] += count_int
            if has_enqueued and oldest_enqueued is not None:
                age = _iso_age_seconds(oldest_enqueued, now)
                previous_age = item["oldest_pending_age_seconds"]
                if age is not None and (previous_age is None or age > previous_age):
                    item["oldest_pending_enqueued_at_utc"] = oldest_enqueued
                    item["oldest_pending_age_seconds"] = age
    return dict(sorted(models.items()))


def read_observation_health(db_path):
    result={"status":"UNAVAILABLE","worker_liveness":"UNKNOWN","missed":{},"d3":{},"d3_queue_by_model":{},"decision":{},"jobs":{},"coverage":[]}
    path=Path(db_path)
    if not path.is_file():
        return result
    now = datetime.now(UTC)
    with sqlite3.connect(path.as_uri()+"?mode=ro",uri=True,timeout=2) as con:
        tables={r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        for key,table in (("missed","missed_setups_v1"),("d3","d3_requests_queue_v1"),("jobs","observation_jobs_v1")):
            if table in tables:
                counts={str(r[0]):int(r[1]) for r in con.execute(f"SELECT status,COUNT(*) FROM {table} GROUP BY status")}
                result[key]=counts
                result["coverage"].append(key)
        if "d3_requests_queue_v1" in tables:
            result["d3_queue_by_model"]=_d3_queue_by_model(con, tables, now)
        result["decision"]=dict(result["d3"])
        if "d3" in result["coverage"] and "decision" not in result["coverage"]:
            result["coverage"].append("decision")
        if "observation_worker_health_v1" in tables:
            result["workers"]={row[0]:{"last_seen_utc":row[1],
                "state":"RECENT" if 0 <= (now-datetime.fromisoformat(row[1])).total_seconds() <= 30 else "STALE"}
                for row in con.execute("SELECT worker,updated_at_utc FROM observation_worker_health_v1")}
            if "d3" in result["workers"] and "decision" not in result["workers"]:
                result["workers"]["decision"]=result["workers"]["d3"]
            if not result["workers"]:
                result["worker_liveness"]="UNKNOWN"
            else:
                decision_ok = (result["workers"].get("d3",{}).get("state")=="RECENT" or
                               result["workers"].get("decision",{}).get("state")=="RECENT")
                missed_ok = result["workers"].get("missed",{}).get("state")=="RECENT"
                result["worker_liveness"]="RECENT" if (decision_ok and missed_ok) else "PARTIAL_OR_STALE"
        result["status"]="OBSERVED" if result["coverage"] else "UNAVAILABLE"
        result["observed_at_utc"]=now.isoformat()
    return result
