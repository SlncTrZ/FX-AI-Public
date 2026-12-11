"""Read-only observation telemetry. No counts imply worker liveness."""
import sqlite3
from pathlib import Path
from datetime import datetime,timezone

def read_observation_health(db_path):
    result={"status":"UNAVAILABLE","worker_liveness":"UNKNOWN","missed":{},"d3":{},"decision":{},"jobs":{},"coverage":[]}
    path=Path(db_path)
    if not path.is_file():
        return result
    with sqlite3.connect(path.as_uri()+"?mode=ro",uri=True,timeout=2) as con:
        tables={r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        for key,table in (("missed","missed_setups_v1"),("d3","d3_requests_queue_v1"),("jobs","observation_jobs_v1")):
            if table in tables:
                counts={str(r[0]):int(r[1]) for r in con.execute(f"SELECT status,COUNT(*) FROM {table} GROUP BY status")}
                result[key]=counts
                result["coverage"].append(key)
        result["decision"]=dict(result["d3"])
        if "d3" in result["coverage"] and "decision" not in result["coverage"]:
            result["coverage"].append("decision")
        if "observation_worker_health_v1" in tables:
            now=datetime.now(timezone.utc)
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
        result["observed_at_utc"]=datetime.now(timezone.utc).isoformat()
    return result
