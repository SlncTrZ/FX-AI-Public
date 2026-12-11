"""Read-only regime projection shared by the core and isolated Owner portal."""
from __future__ import annotations
import json
import math
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
UTC = timezone.utc

def _age(value, now):
    try:
        stamp = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if stamp.tzinfo is None:
            return None
        delta = (now - stamp.astimezone(UTC)).total_seconds()
        return max(0, int(delta)) if delta >= -60 else None
    except (ValueError, TypeError, OverflowError):
        return None

def read_regimes(db_path: Path, *, now: datetime | None = None) -> dict:
    """Prefer monitor evidence; a scanner decision cannot replace its heartbeat."""
    now = now or datetime.now(UTC)
    latest = {}
    with sqlite3.connect(Path(db_path).resolve().as_uri() + "?mode=ro", uri=True, timeout=3) as con:
        con.row_factory = sqlite3.Row
        con.execute("PRAGMA query_only=ON")
        rows = con.execute(
            "SELECT event_type,timestamp_utc,symbol,payload_json FROM audit_events "
            "WHERE event_type IN ('MARKET_INTELLIGENCE_OBSERVATION','MARKET_INTELLIGENCE_DECISION','DECISION_REGIME','D3_REGIME_DECISION') "
            "ORDER BY CASE WHEN event_type IN ('DECISION_REGIME','D3_REGIME_DECISION') THEN 1 ELSE 0 END,id DESC LIMIT 640"
        ).fetchall()
    for row in rows:
        symbol = str(row["symbol"] or "")
        if not symbol or len(symbol) > 32 or symbol in latest:
            continue
        try:
            payload = json.loads(row["payload_json"])
            if not isinstance(payload, dict) or payload.get("regime") not in (
                    "UPTREND", "DOWNTREND", "SIDEWAY", "UNCERTAIN"):
                continue
            fields = ("regime", "quant_regime", "model_regime", "confidence",
                      "choice_probability", "reason_code", "closed_h1_utc",
                      "model_fingerprint", "feature_fingerprint", "latency_ms",
                      "policy_version", "market_state", "tick_age_seconds", "cache_hit",
                      "d3_state", "d3_observation_only")
            record = {name: payload.get(name) for name in fields}
            for field in ("regime", "quant_regime", "model_regime"):
                if record[field] not in ("UPTREND", "DOWNTREND", "SIDEWAY", "UNCERTAIN"):
                    record[field] = None
            for field in ("confidence", "choice_probability"):
                value = record[field]
                if type(value) not in (float, int) or not math.isfinite(value) or not 0 <= value <= 1:
                    record[field] = None
            for field in ("reason_code", "closed_h1_utc", "model_fingerprint",
                          "feature_fingerprint", "policy_version"):
                value = record[field]
                record[field] = value[:128] if isinstance(value, str) else None
            if record["market_state"] not in ("ACTIVE", "STALE_TICK", "OFF_SESSION", "UNAVAILABLE"):
                record["market_state"] = "UNKNOWN"
            if record["d3_state"] not in ("REVIEWED", "UNAVAILABLE", "NOT_CONFIGURED", "NOT_EVALUATED"):
                record["d3_state"] = None
            observed = payload.get("observed_at") or row["timestamp_utc"]
            age = _age(observed, now)
            if age is None:
                continue
            record.update(symbol=symbol, observed_at=str(observed), age_seconds=age,
                          h1_age_seconds=_age(record["closed_h1_utc"], now),
                          confirmed_for_trading=False,
                          market_state=record["market_state"] or "UNKNOWN",
                          observation_source=row["event_type"])
            # Missing legacy fields remain unknown; never infer a fresh market
            # or reviewed model solely from a historical trading decision.
            latest[symbol] = record
        except (ValueError, TypeError):
            continue
    return {"source": "forex_ai_regime_audit", "generated_at": now.isoformat(),
            "regimes": list(latest.values())}


def read_research_events(db_path: Path, *, since: int = 0, news_threshold: float = .5) -> dict:
    """Bounded sanitized D3 completions; no raw prompts or credentials."""
    if not math.isfinite(news_threshold) or not 0<=news_threshold<=1:raise ValueError("INVALID_NEWS_THRESHOLD")
    kinds = (
        "STRATEGY_CONDITION_REVIEW",
        "MARKET_INTELLIGENCE_DECISION",
        "NEWS_DECISION_RELEVANCE",
        "NEWS_D3_RELEVANCE",
        "MACRO_PASS1_APPROVED",
        "MACRO_FLOW_STAGE_CHANGED",
    )
    placeholders = ",".join("?" for _ in kinds)
    with sqlite3.connect(Path(db_path).resolve().as_uri()+"?mode=ro",uri=True,timeout=3) as con:
        con.row_factory=sqlite3.Row
        if since:
            rows=con.execute(f"SELECT id,event_type,timestamp_utc,symbol,payload_json FROM audit_events "
                             f"WHERE id>? AND event_type IN ({placeholders}) ORDER BY id LIMIT 128",(since,*kinds)).fetchall()
        else:
            rows=list(reversed(con.execute(f"SELECT id,event_type,timestamp_utc,symbol,payload_json FROM audit_events "
                             f"WHERE event_type IN ({placeholders}) ORDER BY id DESC LIMIT 128",kinds).fetchall()))
    events=[]
    for row in rows:
        try:
            data=json.loads(row["payload_json"])
            if not isinstance(data,dict):continue
            kind=row["event_type"]
            confidence=data.get("confidence")
            if type(confidence) not in (float,int) or not math.isfinite(confidence):confidence=None
            if kind=="MACRO_PASS1_APPROVED":
                direction=str(data.get("direction") or "").upper()
                impact=data.get("impact_score")
                dir_conf=data.get("direction_confidence")
                if (
                    data.get("passed") is not True
                    or direction not in ("BUY","SELL")
                    or not isinstance(impact,(float,int)) or isinstance(impact,bool) or not math.isfinite(impact) or impact<=0.60
                    or not isinstance(dir_conf,(float,int)) or isinstance(dir_conf,bool) or not math.isfinite(dir_conf) or dir_conf<=0.70
                ):
                    continue
                asset=str(data.get("asset") or row["symbol"] or "XAUUSD")[:32]
                news_id=str(data.get("news_id") or "")[:64]
                flow_id=str(data.get("macro_flow_id") or f"{news_id}:{asset}")[:96]
                meteor_id=str(data.get("meteor_id") or f"macro:{news_id}:{'xau' if 'XAU' in asset else 'btc'}")[:96]
                events.append({
                    "id":str(row["id"]),
                    "kind":"news",
                    "symbol":asset,
                    "side":direction,
                    "label":f"MACRO #1 {direction}",
                    "verdict":direction,
                    "confidence":round(float(dir_conf),4),
                    "impact_score":round(float(impact),4),
                    "direction_confidence":round(float(dir_conf),4),
                    "news_id":news_id,
                    "macro_flow_id":flow_id,
                    "meteor_id":meteor_id,
                    "stage":"PASS1_APPROVED",
                    "headline":str(data.get("headline") or "")[:180],
                    "passed":None,
                    "total":None,
                    "occurred_at":str(data.get("published_at_utc") or row["timestamp_utc"])[:40],
                })
                continue
            if kind=="MACRO_FLOW_STAGE_CHANGED":
                stage=str(data.get("stage") or "")
                if not stage or stage in ("PASS1_REJECTED","PASS1_APPROVED"):
                    continue
                asset=str(data.get("asset") or row["symbol"] or "")[:32]
                news_id=str(data.get("news_id") or "")[:64]
                flow_id=str(data.get("macro_flow_id") or f"{news_id}:{asset}")[:96]
                meteor_id=str(data.get("meteor_id") or f"macro:{news_id}:{'xau' if 'XAU' in asset else 'btc'}")[:96]
                events.append({
                    "id":str(row["id"]),
                    "kind":"macro_stage",
                    "symbol":asset,
                    "label":stage.replace("_"," ")[:32],
                    "verdict":stage,
                    "confidence":None,
                    "news_id":news_id,
                    "macro_flow_id":flow_id,
                    "meteor_id":meteor_id,
                    "candidate_id":data.get("candidate_id"),
                    "stage":stage,
                    "reason":str(data.get("reason") or "")[:80],
                    "seq":data.get("seq"),
                    "passed":None,
                    "total":None,
                    "occurred_at":str(row["timestamp_utc"])[:40],
                })
                continue
            if kind in ("NEWS_DECISION_RELEVANCE", "NEWS_D3_RELEVANCE"):
                if data.get("policy_version") == "news-relevance-v2":
                    # V2 canonical meteors are emitted strictly from MACRO_PASS1_APPROVED per-asset.
                    continue
                scores=data.get("relevance") or {}
                relevance=max(v for v in (scores.get("xau"),scores.get("btc"),0) if type(v) in (float,int))
                if data.get("status") not in ("REVIEWED", "DECISION_REVIEWED") or relevance<news_threshold:continue
                verdict="HOT NEWS";label="NEWS";confidence=relevance
                symbol="XAUUSD" if (scores.get("xau") or 0)>=(scores.get("btc") or 0) else "BTCUSD"
            elif kind=="STRATEGY_CONDITION_REVIEW":
                if data.get("status") not in ("REVIEWED", "DECISION_REVIEWED"):continue
                verdict=str(data.get("choice") or "REVIEWED")[:24]
                label=str(data.get("passed",0))+"/5 "+str(data.get("side") or "")[:4]
                symbol=str(row["symbol"] or "")[:32]
            else:
                if data.get("d3_state")!="REVIEWED" and data.get("decision_state")!="REVIEWED":continue
                verdict=str(data.get("model_regime") or "REVIEWED")[:24];label="REGIME";symbol=str(row["symbol"] or "")[:32]
            events.append({"id":str(row["id"]),"kind":"news" if kind in ("NEWS_DECISION_RELEVANCE", "NEWS_D3_RELEVANCE") else "signal" if kind=="STRATEGY_CONDITION_REVIEW" else "regime","symbol":symbol,"label":label,
                           "verdict":verdict,"confidence":confidence,
                           "passed":data.get("passed") if kind=="STRATEGY_CONDITION_REVIEW" else None,
                           "total":data.get("total") if kind=="STRATEGY_CONDITION_REVIEW" else None,
                           "occurred_at":str(data.get("completed_at") or row["timestamp_utc"])[:40]})
        except (ValueError,TypeError,KeyError):continue
    return {"source":"forex_ai_research_events","cursor":int(rows[-1]["id"]) if rows else since,"events":events}

def read_condition_confluence(db_path: Path, *, now: datetime | None = None, ttl: int = 120) -> dict:
    """Measured directional condition coverage; never a candidate approval score."""
    now=now or datetime.now(UTC)
    with sqlite3.connect(Path(db_path).resolve().as_uri()+"?mode=ro",uri=True,timeout=3) as con:
        con.row_factory=sqlite3.Row
        rows=con.execute("SELECT symbol,payload_json FROM audit_events WHERE event_type='STRATEGY_CONDITIONS_SNAPSHOT' ORDER BY id DESC LIMIT 64").fetchall()
    seen=set();observations=[]
    for row in rows:
        symbol=str(row["symbol"] or "")
        if not symbol or symbol in seen:continue
        seen.add(symbol)
        try:
            data=json.loads(row["payload_json"]);age=_age(data.get("observed_at"),now)
            if data.get("symbol")!=symbol or age is None or age>ttl or data.get("market_state","ACTIVE")!="ACTIVE":continue
            sides={"BUY":[0,0,0],"SELL":[0,0,0]};pairs=set()
            for item in data["rows"]:
                side=item.get("side");key=(item.get("strategy_id"),side)
                if side not in sides or key in pairs:continue
                passed,available,total=(item.get(k) for k in ("passed","available","total"))
                if any(type(v) is not int for v in (passed,available,total)) or total!=5 or not 0<=passed<=available<=total or available<4:continue
                pairs.add(key)
                sides[side][0]+=passed;sides[side][1]+=total;sides[side][2]+=1
            choices=[(100*p/t,side,n) for side,(p,t,n) in sides.items() if t]
            if not choices:continue
            score,side,n=max(choices)
            observations.append({"symbol":symbol,"score":round(score,1),"side":side if score else "NEUTRAL",
                                 "strategy_count":n,"observed_at":data["observed_at"],"age_seconds":age,
                                 "kind":"OBSERVATION","confirmed_for_trading":False})
        except (ValueError,TypeError,KeyError,AttributeError):continue
    return {"source":"forex_ai_condition_confluence","observations":observations,"generated_at":now.isoformat()}
