"""Durable browser-reported supernova history, separate from broker evidence."""
from datetime import datetime, timezone
import json
from pathlib import Path
import re
import sqlite3
import uuid

from forex_ai.config import load_runtime_config
from forex_ai.dashboard.control import ControlDenied
from forex_ai.dashboard.market_projection import read_research_events

UTC = timezone.utc


def record_visual_receipt(payload: dict, db_path: Path | None = None) -> dict:
    if (not isinstance(payload, dict) or set(payload) != {"view_id", "event", "stage"}
            or payload.get("stage") not in ("displayed", "evicted")
            or not isinstance(payload.get("event"), dict)):
        raise ControlDenied("INVALID_VISUAL_RECEIPT", 400)
    try:
        view = str(uuid.UUID(payload["view_id"]))
    except (ValueError, TypeError, AttributeError):
        raise ControlDenied("INVALID_VISUAL_VIEW", 400)
    event_id = payload["event"].get("id")
    if not isinstance(event_id, str) or len(event_id) > 128:
        raise ControlDenied("INVALID_VISUAL_EVENT", 400)
    db = db_path or load_runtime_config().db_path
    event = None
    if re.fullmatch(r"[0-9]{1,18}", event_id):
        # Server evidence, never client-supplied model text or score.
        event = next((e for e in read_research_events(db, since=max(0, int(event_id)-1),
                         news_threshold=0)["events"] if e["id"] == event_id), None)
    elif match := re.fullmatch(r"macro:([A-Za-z0-9_.:-]{1,64}):(xau|btc)", event_id):
        news_id, asset = match.groups()
        symbol = {"xau": "XAUUSD", "btc": "BTCUSD"}[asset]
        flow_id = f"{news_id}:{symbol}"
        with sqlite3.connect(db.as_uri() + "?mode=ro", uri=True, timeout=3) as con:
            row = con.execute(
                "SELECT id FROM audit_events WHERE event_type='MACRO_PASS1_APPROVED' "
                "AND entity_id=? AND symbol=? ORDER BY id DESC LIMIT 1", (flow_id, symbol),
            ).fetchone()
        if row:
            projected = read_research_events(db, since=row[0] - 1)["events"]
            event = next(({**e, "id": event_id} for e in projected if e["id"] == str(row[0])
                          and e.get("meteor_id") == event_id and e.get("macro_flow_id") == flow_id
                          and e.get("news_id") == news_id and e.get("symbol") == symbol), None)
    elif event_id.startswith("broker:"):
        from forex_ai.dashboard.orbital import read_orbital
        with sqlite3.connect(db, timeout=3) as con:
            con.row_factory = sqlite3.Row
            nodes = read_orbital(con, now_utc=datetime.now(UTC))["nodes"]
        node = next((n for n in nodes if "broker:"+str(n["id"])+":"+n["kind"] == event_id
                     and n.get("provenance") == "BROKER_CONFIRMED_FILL"), None)
        if node:
            event = {"id":event_id,"kind":"signal","symbol":node["symbol"],
                     "label":node.get("side") or "POSITION","verdict":"FILLED",
                     "confidence":None,"occurred_at":node["occurred_at"]}
    if event is None:
        raise ControlDenied("VISUAL_EVENT_EVIDENCE_MISSING", 409)
    now = datetime.now(UTC)
    try:
        age = (now-datetime.fromisoformat(event["occurred_at"].replace("Z","+00:00"))).total_seconds()
        if not -15 <= age <= 900:
            raise ValueError()
    except (ValueError, TypeError):
        raise ControlDenied("VISUAL_EVENT_EXPIRED", 409)
    key = view+":"+event_id+":"+payload["stage"]
    data = {"view_id":view,"stage":payload["stage"],"event":event,
            "evidence_kind":"BROWSER_DISPLAY_REPORT"}
    with sqlite3.connect(db, timeout=5, isolation_level=None) as con:
        con.execute("BEGIN IMMEDIATE")
        existing = con.execute("SELECT id FROM audit_events WHERE event_type='ORBITAL_DISPLAY_EVENT' "
                               "AND entity_id=? ORDER BY id DESC LIMIT 1",(key,)).fetchone()
        if existing:
            con.commit()
            return {"receipt_id":existing[0],"duplicate":True}
        cur = con.execute("INSERT INTO audit_events(timestamp_utc,epoch_ms,event_type,source,entity_id,payload_json) "
            "VALUES(?,?,?,?,?,?)",(now.isoformat(),int(now.timestamp()*1000),"ORBITAL_DISPLAY_EVENT",
                                 "owner_browser",key,json.dumps(data)))
        con.commit()
    return {"receipt_id":cur.lastrowid,"duplicate":False}


def read_visual_history(db_path: Path | None = None, limit: int = 100) -> dict:
    db = db_path or load_runtime_config().db_path
    with sqlite3.connect(Path(db).resolve().as_uri()+"?mode=ro", uri=True, timeout=3) as con:
        con.row_factory = sqlite3.Row
        rows = con.execute("SELECT id,timestamp_utc,payload_json FROM audit_events "
            "WHERE event_type='ORBITAL_DISPLAY_EVENT' ORDER BY id DESC LIMIT ?",(min(2000,max(100,limit*3)),)).fetchall()
    records = {}
    for row in rows:
        try:
            data = json.loads(row["payload_json"])
            event = data["event"]
            key = data["view_id"]+":"+event["id"]
            if key not in records:
                records[key] = {**event,"receipt_id":row["id"],"view_id":data["view_id"],
                    "stage":data["stage"],"reported_at":row["timestamp_utc"],
                    "displayed_at":None,"evidence_kind":"BROWSER_DISPLAY_REPORT"}
            if data["stage"] == "displayed":
                records[key]["displayed_at"] = row["timestamp_utc"]
        except (ValueError, TypeError, KeyError):
            continue
    return {"source":"forex_ai_visual_history","events":list(records.values())[:max(1,min(300,limit))],
            "generated_at":datetime.now(UTC).isoformat()}
