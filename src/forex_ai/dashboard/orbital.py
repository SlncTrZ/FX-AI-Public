"""Read-only, strictly projected Orbital Graph from research and broker records.

A position node can upgrade a signal node only when *candidate_id* matches.
No matching by symbol/time guess. Empty activity is not invented.
"""
from __future__ import annotations

import hashlib
import json
import math
from datetime import datetime, timedelta, timezone

UTC=timezone.utc
LIMIT=350
POLICY="orbital-graph-v1"
ENTRY_EVENT="STRATEGY_CONDITION_REVIEW"
NEWS_EVENTS=("NEWS_DECISION_RELEVANCE", "NEWS_D3_RELEVANCE")
NEWS_EVENT="NEWS_D3_RELEVANCE"
CONFIRMED_STATES={"PARTIALLY_FILLED","FILLED","PROTECTION_VERIFIED","RECONCILED","CLOSED"}
POSITION_STATES={"PARTIALLY_FILLED","FILLED","PROTECTION_VERIFIED","RECONCILED"}


def _datetime(value):
    if not isinstance(value,str):
        raise ValueError("INVALID_TIME")
    dt=datetime.fromisoformat(value.replace("Z","+00:00"))
    if dt.tzinfo is None:
        raise ValueError("NAIVE_TIME")
    return dt.astimezone(UTC)


def _identity(value:str)->str:
    return hashlib.sha256(value.encode()).hexdigest()[:28]


def read_orbital(con, *, now_utc:datetime, limit:int=LIMIT) -> dict:
    if not isinstance(limit,int) or not 1<=limit<=LIMIT:
        raise ValueError("INVALID_ORBITAL_LIMIT")
    now=now_utc.astimezone(UTC)
    signals=[]
    history=con.execute(
        "SELECT payload_json FROM audit_events WHERE event_type=? "
        "ORDER BY id DESC LIMIT 400", (ENTRY_EVENT,)
    ).fetchall()
    seen=set()
    for row in history:
        try:
            e=json.loads(row["payload_json"])
            if (e.get("policy_version")!="strategy-conditions-observe-v1" or
                e.get("confirmed") is not True or
                e.get("status") not in ("REVIEWED", "DECISION_REVIEWED") or
                (e.get("eligible_for_d3") is not True and e.get("eligible_for_decision") is not True) or
                e.get("diagnostic_only") is not True or
                e.get("side") not in ("BUY","SELL") or
                e.get("total")!=5 or not 0.4<=float(e.get("match_ratio",-1))<=1):
                continue
            when=_datetime(e["observed_at"])
            if not timedelta(0)<=now-when<timedelta(days=2):
                continue
            symbol=e["symbol"];side=e["side"];sid=e["strategy_id"]
            if not all(isinstance(s,str) and 1<=len(s)<=100 for s in (symbol,side,sid)):
                continue
            candidate=e.get("candidate_id")
            if candidate is not None and (not isinstance(candidate,str) or not 1<=len(candidate)<=128):
                continue
            fp=e["evidence_fingerprint"]
            if not isinstance(fp,str) or len(fp)!=64:
                continue
            key="candidate:"+candidate if candidate else "evidence:"+fp
            if key in seen:
                continue
            seen.add(key)
            prov = e.get("provenance")
            if prov not in ("DECISION_REVIEWED", "D3_REVIEWED"):
                prov = "D3_REVIEWED"
            signals.append({
                "id":"signal:"+_identity(key),"kind":"signal","symbol":symbol,
                "side":side,"strength":float(e["match_ratio"]),"state":"CONFIRMED",
                "occurred_at":when.isoformat(),"candidate_id":candidate,
                "strategy_id":sid,"label":sid,"provenance":prov,
            })
        except (ValueError,KeyError,TypeError,OverflowError,AttributeError):
            continue
    signal_by_candidate={n["candidate_id"]:n for n in signals if n["candidate_id"]}
    # An order is a visible position only with *broker-backed* fill facts.
    # A queued/accepted/rejected intent can NEVER animate as a fill.
    rows=con.execute("""
        SELECT oi.intent_id,oi.candidate_id,oi.symbol,oi.side,
               oi.state,oi.filled_volume,oi.broker_position_ticket,
               oi.updated_at_utc,cd.strategy_id,ps.active AS position_active
        FROM order_intents_v1 oi
        LEFT JOIN candidate_decisions cd ON cd.candidate_id=oi.candidate_id
        LEFT JOIN external_position_state_v1 ps
          ON ps.ticket=oi.broker_position_ticket AND ps.symbol=oi.symbol
        WHERE oi.state IN ('PARTIALLY_FILLED','FILLED','PROTECTION_VERIFIED',
                           'RECONCILED','CLOSED')
        ORDER BY oi.updated_at_utc DESC LIMIT 160
    """).fetchall()
    positions=[]
    for r in rows:
        try:
            if r["state"] not in CONFIRMED_STATES or not r["broker_position_ticket"]:
                continue
            volume=float(r["filled_volume"])
            if not math.isfinite(volume) or volume<=0:
                continue
            stamp=_datetime(r["updated_at_utc"])
            if not timedelta(0)<=now-stamp<timedelta(days=30):
                continue
            candidate=r["candidate_id"]
            source=signal_by_candidate.get(candidate)
            is_open=r["position_active"] == 1 and r["state"] in POSITION_STATES
            positions.append({
                "id":source["id"] if source else "position:"+_identity(r["intent_id"]),
                "kind":"position","symbol":str(r["symbol"])[:32],
                "side":r["side"] if r["side"] in ("BUY","SELL") else None,
                "strength":1.0,"state":"LIVE" if is_open else
                "CLOSED" if r["state"]=="CLOSED" or r["position_active"]==0
                else "BROKER_FILLED_POSITION_UNVERIFIED",
                "occurred_at":stamp.isoformat(),"candidate_id":candidate,
                "strategy_id":str(r["strategy_id"] or "")[:100],
                "label":str(r["strategy_id"] or "BROKER POSITION")[:100],
                "provenance":"BROKER_CONFIRMED_FILL",
                "linked_signal_id":source["id"] if source else None,
            })
        except (ValueError,TypeError,OverflowError,KeyError):
            continue
    # Replacing nodes by ID enforces 1 entity for candidate-linked signal/order.
    nodes={n["id"]:n for n in signals}
    for n in positions:nodes[n["id"]]=n
    news_rows=con.execute(
        "SELECT payload_json FROM audit_events "
        "WHERE event_type IN ('NEWS_DECISION_RELEVANCE', 'NEWS_D3_RELEVANCE') "
        "ORDER BY id DESC LIMIT 160"
    ).fetchall()
    for r in news_rows:
        try:
            e=json.loads(r["payload_json"])
            if e.get("status") not in ("REVIEWED", "DECISION_REVIEWED") or e.get("diagnostic_only") is not True:
                continue
            when=_datetime(e["reviewed_at"])
            if not timedelta(0)<=now-when<timedelta(hours=24):
                continue
            for asset,sym in (("xau","XAUUSD"),("btc","BTCUSD")):
                score=e.get("relevance",{}).get(asset)
                if type(score) not in (int,float) or not math.isfinite(score) or score<.7 or score>1:
                    continue
                fp=e["fingerprint"]
                if not isinstance(fp,str) or len(fp)!=64:
                    continue
                nid="news:"+_identity(fp+asset)
                news_prov = e.get("provenance")
                if news_prov not in ("DECISION_REVIEWED", "D3_REVIEWED", "DECISION_NEWS_RELEVANCE", "D3_NEWS_RELEVANCE"):
                    news_prov = "D3_NEWS_RELEVANCE"
                nodes[nid]={"id":nid,"kind":"news","symbol":sym,"side":None,
                            "strength":round(score,3),"state":"REVIEWED",
                            "occurred_at":when.isoformat(),"candidate_id":None,
                            "strategy_id":None,"label":str(e.get("headline") or "NEWS")[:180],
                            "provenance":news_prov}
        except (KeyError,ValueError,TypeError,OverflowError,AttributeError):
            continue
    priorities={"position":3,"signal":2,"news":1}
    selected=sorted(nodes.values(),key=lambda x:(
        x["kind"]=="position" and x["state"]=="LIVE",
        priorities[x["kind"]],x["occurred_at"]),reverse=True)[:limit]
    return {"source":"forex_ai_orbital_audit","policy_version":POLICY,
            "generated_at":now.isoformat(),"min_stars":80,"max_stars":350,
            "nodes":selected,"evidence_count":len(selected),
            "diagnostic_only":True}
