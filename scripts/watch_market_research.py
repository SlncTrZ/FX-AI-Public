#!/usr/bin/env python3
"""Continuous fair read-only D3 watch. Existing journal only; no migration/orders."""
from __future__ import annotations
import json
import os
import signal
import time
from datetime import datetime, timezone, timedelta
from pathlib import Path
from forex_ai.advisory.decision_provider import DecisionProvider, D3DecisionSafetyGate
from forex_ai.config import load_runtime_config
from forex_ai.integration.adapters import raw_tick_time_msc
from forex_ai.journal.db import session, log_audit_event
from forex_ai.market.intelligence import observe_symbol, MAX_TICK_AGE
from forex_ai.market.research_policy import ResearchPolicy
from forex_ai.market.strategy_conditions import review_conditions, SNAPSHOT_EVENT
from forex_ai.market.d3_market_evidence import load_market_evidence
from forex_ai.mt5.client import MT5Client
from forex_ai.mt5.symbols import resolve_symbol_strict
from forex_ai.runtime.market_schedule import new_entries_allowed
UTC=timezone.utc
DEFAULT_MONITORS = ("XAUUSD", "BTCUSD")

def pending_conditions(db_path:Path, now:datetime, ttl:float) -> list[dict]:
    latest={}
    with session(db_path) as con:
        rows=con.execute("SELECT symbol,payload_json FROM audit_events WHERE event_type=? ORDER BY id DESC LIMIT 48",(SNAPSHOT_EVENT,)).fetchall()
    for row in rows:
        if row["symbol"] in latest: continue
        try:
            data=json.loads(row["payload_json"])
            # Select the latest even when expired: never resurrect an older setup.
            latest[row["symbol"]]=data
        except (ValueError,TypeError): continue
    tasks=[]
    for symbol,snapshot in latest.items():
        try:
            age=(now-datetime.fromisoformat(snapshot["observed_at"])).total_seconds()
            if not 0<=age<=ttl: continue
            for row in snapshot["rows"]:
                if row.get("eligible_for_d3") and len(row.get("checks",[]))==5:
                    tasks.append({**row,"symbol":symbol,"policy_version":snapshot["policy_version"],
                                  "market_evidence_ref":snapshot.get("market_evidence_ref"),
                                  "observed_at":snapshot["observed_at"],"valid_until":(datetime.fromisoformat(snapshot["observed_at"])+timedelta(seconds=ttl)).isoformat(),"diagnostic_only":True})
        except (KeyError,ValueError,TypeError): continue
    return tasks

def main():
    cfg=load_runtime_config()
    if not cfg.db_path.is_file(): raise SystemExit("EXISTING_JOURNAL_REQUIRED")
    policy=ResearchPolicy.from_environment()
    provider=DecisionProvider.from_environment()
    client=MT5Client(cfg)
    stop=False
    def finish(*_):
        nonlocal stop
        stop=True
    signal.signal(signal.SIGTERM,finish);signal.signal(signal.SIGINT,finish)
    completed={};regime_due={};last_heartbeat=0;market_cache={};resolved_cache={}
    def get_actual_symbol(base_name: str) -> str | None:
        if base_name in resolved_cache:
            return resolved_cache[base_name]
        try:
            cand = client.symbol_candidates((base_name,))
            res = resolve_symbol_strict(base_name, cand)
            if res:
                resolved_cache[base_name] = res
            return res
        except Exception:
            return None
    try:
        if not client.connect(): return 1
        constants=client.constants()
        while not stop:
            now=datetime.now(UTC)
            tasks=[("condition",e["symbol"],e) for e in pending_conditions(cfg.db_path,now,policy.observation_ttl_seconds)]
            monitor_bases = tuple(
                s.strip() for s in os.getenv("FOREX_AI_MONITOR_SYMBOLS", ",".join(DEFAULT_MONITORS)).split(",") if s.strip()
            ) or DEFAULT_MONITORS
            tasks += [("regime",symbol,{}) for symbol in monitor_bases]
            def identity(task):
                kind,symbol,e=task
                return kind+":"+symbol+":"+str(e.get("evidence_fingerprint",""))
            # Least-recently served first; no cap of three and no enabled gate.
            tasks.sort(key=lambda task:completed.get(identity(task),0))
            served=False
            for kind,symbol,evidence in tasks:
                if stop: break
                now=datetime.now(UTC)
                target_symbol = symbol if kind == "condition" else (get_actual_symbol(symbol) or symbol)
                if kind=="regime" and time.monotonic()<regime_due.get(symbol,0): continue
                tick=client.ticks_bundle((target_symbol,)).get(target_symbol)
                now=datetime.now(UTC)
                tick_ms=raw_tick_time_msc(tick)
                age=(now.timestamp()*1000-tick_ms)/1000 if tick_ms else None
                if age is None or not -2<=age<=MAX_TICK_AGE or not new_entries_allowed(now,target_symbol):
                    completed[identity((kind,symbol,evidence))]=time.monotonic()
                    continue
                if kind=="condition":
                    # Re-read current source immediately before each inference.
                    current={x["evidence_fingerprint"]:x for x in pending_conditions(cfg.db_path,now,policy.observation_ttl_seconds)}
                    if evidence["evidence_fingerprint"] not in current:continue
                    active_evidence=current[evidence["evidence_fingerprint"]]
                    ref=active_evidence.get("market_evidence_ref")
                    if ref and ref not in market_cache:
                        market_cache[ref]=load_market_evidence(cfg.db_path,ref)
                    market=market_cache.get(ref)
                    # Use only the exact captured closed-bar evidence. No
                    # mutable bid/ask in the model input or inference identity.
                    review_conditions(cfg.db_path,evidence=active_evidence,provider=provider,
                        now_utc=now,retry_seconds=policy.retry_seconds,confidence_floor=policy.confidence_floor,
                        context={"market_evidence":market})
                else:
                    rows=client.bars_universe_bundle((target_symbol,),{"H1":constants["H1"]},271).get(target_symbol,{}).get("H1",[])
                    tick=client.ticks_bundle((target_symbol,)).get(target_symbol)
                    result=observe_symbol(target_symbol,rows=rows,tick=tick,provider=provider,db_path=cfg.db_path,
                        now_utc=datetime.now(UTC),retry_seconds=policy.retry_seconds,confidence_floor=policy.confidence_floor)
                    regime_due[symbol]=time.monotonic()+(policy.regime_refresh_seconds if result.get("cache_hit") else policy.retry_seconds)
                completed[identity((kind,symbol,evidence))]=time.monotonic()
                served=True
                # 0.5s AFTER completion; no concurrent calls or tight busy loop.
                time.sleep(policy.retry_seconds)
                break
            if not served: time.sleep(policy.retry_seconds)
            if time.monotonic()-last_heartbeat>=30:
                log_audit_event(cfg.db_path,event_type="D3_CONTINUOUS_HEARTBEAT",source="research_watch",
                    payload={"state":"RUNNING","execution_enabled":False,"retry_seconds":policy.retry_seconds,
                             "confidence_floor":policy.confidence_floor,"queued":len(tasks)})
                last_heartbeat=time.monotonic()
            active={identity(task) for task in tasks}
            completed={key:value for key,value in completed.items() if key in active}
            references={e.get("market_evidence_ref") for kind,_,e in tasks if kind=="condition"}
            market_cache={key:value for key,value in market_cache.items() if key in references}
    finally: client.close()
    return 0
if __name__=="__main__": raise SystemExit(main())
