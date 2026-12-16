"""Persisted 15-minute SHADOW leaderboard. Never mixes broker and simulated PnL."""
from contextlib import closing
from datetime import datetime,timedelta,timezone
import hashlib
from itertools import islice
import json
import math
from pathlib import Path
import sqlite3
from typing import Literal

from pydantic import BaseModel,ConfigDict,Field
from forex_ai.config import resolve_config_path
from forex_ai.journal.missed_tracker import SimulationPolicy

UTC=timezone.utc


def _strategy_universe() -> tuple[str, ...]:
    """Strategy types of the reviewed package catalog (no ID table).

    Ranking rows aggregate by strategy type, so the visible universe is the
    catalog's own identity set. An unreadable catalog yields an empty universe
    rather than a guessed one.
    """
    from forex_ai.config import PROJECT_ROOT
    from forex_ai.strategy.v3.registry import REGISTRY, StrategyRegistryError

    try:
        REGISTRY.ensure_loaded(PROJECT_ROOT)
    except StrategyRegistryError:
        return ()
    return tuple(package.descriptor.strategy_id for package in REGISTRY.release_catalog())

class RankingPolicy(BaseModel):
    model_config=ConfigDict(extra="forbid",frozen=True)
    schema_version: int=Field(default=1,ge=1,le=1)
    refresh_seconds: int=Field(default=900,ge=60,le=86400)
    window_seconds: int=Field(default=86400,ge=900,le=31536000)
    minimum_closed_samples: int=Field(default=1,ge=1,le=100000)
    history_scope: Literal["SESSION","ALL_RETAINED","WINDOW"]="SESSION"


def load_ranking_policy(path=None):
    return RankingPolicy.model_validate_json(resolve_config_path("strategy-ranking.json",path=path,
        env_var="FOREX_AI_STRATEGY_RANKING_CONFIG").read_text())


def _timestamp(value):
    """Require an explicit timezone and a finite instant; never assume local time."""
    try:
        value=datetime.fromisoformat(value)
        if value.tzinfo is None or not math.isfinite(value.timestamp()):return None
        return value.astimezone(UTC)
    except (ValueError,TypeError,OverflowError,OSError):return None


def _session_boundary(con,cohort,now):
    if cohort is None:return None
    latest=None
    for row in con.execute("SELECT id,timestamp_utc,epoch_ms,payload_json FROM audit_events WHERE event_type='SESSION_RESET'"):
        try:
            payload=json.loads(row['payload_json'])
            if not isinstance(payload,dict) or cohort!=(payload.get('account_currency'),payload.get('account_identity_fingerprint')):continue
            at=_timestamp(row['timestamp_utc'])
            if at is None or at>now or not math.isfinite(row['epoch_ms']):continue
            boundary=(at,row['id'])
            if latest is None or boundary>latest:latest=boundary
        except (ValueError,TypeError):continue
    return latest


def _cohort(payload):
    if not isinstance(payload,dict):return None
    values=(payload.get('account_currency'),payload.get('account_identity_fingerprint'))
    return values if all(isinstance(v,str) and v.strip() for v in values) else None


def read_bound_strategy_ranking(cfg,*,now=None):
    """Dashboard boundary: read current MT5 identity and verify owner binding."""
    from forex_ai.mt5.client import MT5Client
    from forex_ai.risk.account_guard import AccountBindingError,assert_account_matches

    account=None
    reason='MT5_CONNECT_EXCEPTION'
    client=MT5Client(cfg)
    try:
        if client.connect():
            reason='MT5_ACCOUNT_EXCEPTION'
            current=client.account_info()
            if current is None:
                reason='MT5_ACCOUNT_MISSING'
            elif not (isinstance(current,dict) and type(current.get('login')) is int
                and current['login']>0 and all(isinstance(current.get(k),str)
                and current[k].strip() for k in ('server','currency'))):
                reason='MT5_ACCOUNT_MALFORMED'
            else:
                reason='ACCOUNT_BINDING_EXCEPTION'
                try:
                    assert_account_matches(current,require_binding=True)
                except AccountBindingError as exc:
                    # Only known codes are safe; never expose arbitrary exception text.
                    reason=exc.reason if exc.reason in (
                        'ACCOUNT_BINDING_MISSING','ACCOUNT_BINDING_INVALID',
                        'ACCOUNT_IDENTITY_MISMATCH','ACCOUNT_IDENTITY_UNAVAILABLE') else 'ACCOUNT_BINDING_ERROR'
                else:
                    account=current
                    reason=None
        else:
            err = getattr(client, 'last_connect_error', None)
            reason = f'MT5_CONNECT_FALSE:{err}' if err else 'MT5_CONNECT_FALSE'
    except Exception:
        # Connection/binding failures must not fall back to historical accounts.
        account=None
    finally:
        close_reason=None
        try:
            client.close()
        except Exception:
            account=None
            close_reason='MT5_CLOSE_EXCEPTION'
            reason=reason or close_reason
    result=read_strategy_ranking(cfg.db_path,now=now,account=account)
    # Live diagnostics must not be taken from a cached ranking snapshot.
    return dict(result,identity_reason=reason,identity_close_reason=close_reason)


def read_strategy_ranking(db_path,*,now=None,policy=None,account=None):
    """Rank only the exact current account supplied by a trusted caller.

    The caller must obtain this identity from bound/current MT5 state, never
    from journal evidence. Missing or incomplete identity fails closed.
    SESSION scope shows the whole current session (ALL_RETAINED when no reset
    boundary exists); WINDOW keeps the configured rolling window.
    """
    now=(now or datetime.now(UTC)).astimezone(UTC);policy=policy or load_ranking_policy()
    as_of=datetime.fromtimestamp(int(now.timestamp())//policy.refresh_seconds*policy.refresh_seconds,UTC)
    policy_hash=hashlib.sha256(policy.model_dump_json().encode()).hexdigest()
    def blank():
        return {"closed":0,"wins":0,"losses":0,"net_pnl":None,"pending":0,"excluded":0,"rank":None,
                "shadow_net_unavailable":0,
                "shadow_orders":0,"shadow_wins":0,"shadow_closed":0,"shadow_wr":None,"shadow_signals":0,
                "shadow_tp":0,"shadow_sl":0,"shadow_be":0,"shadow_time":0,
                "shadow_gap":0,"shadow_expired":0,"shadow_pin_changed":0}

    base={"source":"forex_ai_strategy_ranking","basis":"SHADOW_NET_V1","aggregation_scope":"STRATEGY_TYPE",
          "as_of":as_of.isoformat(),"next_update_at":(as_of+timedelta(seconds=policy.refresh_seconds)).isoformat(),
          "window_seconds":policy.window_seconds,"history_scope":policy.history_scope,"policy_fingerprint":policy_hash,
          "broker_pnl_included":False,"execution_scope":"VIRTUAL_SHADOW_ONLY",
          "broker_outcomes_included":False,"label":"SIMULATION_ONLY_VIRTUAL_SHADOW"}
    simulation=SimulationPolicy().policy_hash()
    from forex_ai.mt5.contracts import canonical_fingerprint
    cohort=None
    if (isinstance(account,dict) and type(account.get('login')) is int and account['login']>0
        and all(isinstance(account.get(k),str) and account[k].strip() for k in ('server','currency'))):
        identity={k:account[k] for k in ('login','server','currency')}
        cohort=(identity['currency'],canonical_fingerprint(identity))
    if cohort is None:
        start=as_of-timedelta(seconds=policy.window_seconds) if policy.history_scope=="WINDOW" else None
        return {**base,"status":"ACCOUNT_IDENTITY_UNAVAILABLE","currency":None,"cohort_fingerprint":None,
                "effective_start_at":start.isoformat() if start else None,"session_started_at":None,"session_reset_event_id":None,
                "strategies":[{"strategy_id":sid,**blank()} for sid in _strategy_universe()],
                "instances":[],"instance_statistics_available":False}
    if not Path(db_path).is_file():raise FileNotFoundError("RANKING_JOURNAL_MISSING")

    def _lookup_cached(con):
        boundary=_session_boundary(con,cohort,now)
        session_start=boundary[0] if boundary else None
        if policy.history_scope=="WINDOW":
            start=as_of-timedelta(seconds=policy.window_seconds)
        elif policy.history_scope=="SESSION" and session_start is not None:
            start=session_start
        else:
            start=None
        key=hashlib.sha256(json.dumps(["authoritative_account_session_type_v9",as_of.isoformat(),policy_hash,cohort,simulation,
            [boundary[0].isoformat(),boundary[1]] if boundary else None]).encode()).hexdigest()
        cached=con.execute("SELECT payload_json FROM audit_events WHERE event_type='STRATEGY_RANKING_SNAPSHOT' AND entity_id=? ORDER BY id DESC LIMIT 1",(key,)).fetchone()
        return boundary,session_start,start,key,(json.loads(cached[0]) if cached else None)

    ro_uri=f"{Path(db_path).resolve().as_uri()}?mode=ro"
    with closing(sqlite3.connect(ro_uri,uri=True,timeout=5)) as con:
        con.row_factory=sqlite3.Row
        con.execute("BEGIN")  # One consistent evidence snapshot without reserving the writer.
        # Journal ordering is evidence, never authority for the active account.
        boundary,session_start,start,key,cached_result=_lookup_cached(con)
        if cached_result is not None:
            return cached_result
        stats={sid:{"strategy_id":sid,**blank()} for sid in _strategy_universe()}
        instances: dict[str,dict]={}
        signals_by: dict[str,int]={}
        eligible_candidates: dict[str, tuple[str, datetime, dict, str]] = {}
        counted_candidates: set[str]=set()
        def instance_row(payload,strategy_id):
            iid=payload.get("instance_id")
            if not isinstance(iid,str) or not iid.strip():return None
            row=instances.get(iid)
            if row is None:
                row={"instance_id":iid,"strategy_id":strategy_id,**blank()}
                instances[iid]=row
            return row
        # Only the standard simulation policy; ablations are separate experiments.
        if start is None:
            rows=con.execute("SELECT candidate_id,strategy_id,status,pnl_net,generated_at_utc,closed_at_utc,outcome_known_at_utc,payload_json FROM missed_setups_v1 WHERE simulation_policy_hash=? AND generated_at_utc<=? ORDER BY generated_at_utc",(simulation,as_of.isoformat())).fetchall()
        else:
            rows=con.execute("SELECT candidate_id,strategy_id,status,pnl_net,generated_at_utc,closed_at_utc,outcome_known_at_utc,payload_json FROM missed_setups_v1 WHERE simulation_policy_hash=? AND generated_at_utc<=? AND (closed_at_utc>=? OR closed_at_utc IS NULL) ORDER BY generated_at_utc",(simulation,as_of.isoformat(),start.isoformat())).fetchall()
        for row in rows:
            strategy_id=row["strategy_id"]
            st=stats.get(strategy_id)
            if st is None:continue
            try:
                p=json.loads(row["payload_json"])
                if cohort is None or _cohort(p)!=cohort or p.get("ranking_eligible") is not True:continue
                generated=_timestamp(row['generated_at_utc'])
                if generated is None or generated>as_of:continue
                if policy.history_scope!="ALL_RETAINED" and session_start and generated<session_start:continue
                # Every emitted signal is one shadow entry, regardless of whether
                # risk, broker or the entry price blocked the fill.
                signals_by[strategy_id]=signals_by.get(strategy_id,0)+1
                inst=instance_row(p,strategy_id)
                if inst is not None:inst["shadow_signals"]+=1
                if row["status"] in {"WAITING_ENTRY","DETECTED","OPEN_SIMULATED","DATA_PENDING"}:
                    eligible_candidates[str(row["candidate_id"])] = (strategy_id, generated, p, row["status"])
                    st["pending"]+=1
                    if inst is not None:inst["pending"]+=1
                    continue
                value=row["pnl_net"]
                known=_timestamp(row['outcome_known_at_utc'])
                closed=_timestamp(row['closed_at_utc'])
                lower=start if start is not None else generated
                if (row["status"] not in {"TP_HIT","SL_HIT","TIME_EXIT"} or value is None or
                    not math.isfinite(value) or known is None or known>as_of or
                    closed is None or not max(lower,generated)<=closed<=known or
                    not (p.get("sizing") or {}).get("feasible")):
                    st["excluded"]+=1
                    if inst is not None:inst["excluded"]+=1
                    continue
                st["closed"]+=1;st["wins"]+=value>0;st["losses"]+=value<0
                st["net_pnl"]=(st["net_pnl"] or 0)+value
                counted_candidates.add(str(row["candidate_id"]))
                if inst is not None:
                    inst["closed"]+=1;inst["wins"]+=value>0;inst["losses"]+=value<0
                    inst["net_pnl"]=(inst["net_pnl"] or 0)+value
            except (ValueError,TypeError):
                st["excluded"]+=1
        # Lifetime shadow entries are distinct from the ranking window.
        # A DETECTED / WAITING_ENTRY setup is not an order. Never blend broker fills.
        lifetime_sql=("SELECT strategy_id,status,pnl_net,generated_at_utc,entered_at_utc,closed_at_utc,outcome_known_at_utc,payload_json "
            "FROM missed_setups_v1 WHERE simulation_policy_hash=? AND generated_at_utc<=?")
        if policy.history_scope!="ALL_RETAINED" and session_start is not None:
            lifetime=con.execute(lifetime_sql+" AND generated_at_utc>=?",(simulation,as_of.isoformat(),session_start.isoformat())).fetchall()
        else:
            lifetime=con.execute(lifetime_sql,(simulation,as_of.isoformat())).fetchall()
        for row in lifetime:
            strategy_id=row["strategy_id"]
            st=stats.get(strategy_id)
            if st is None or not row["entered_at_utc"]:
                continue
            try:
                payload=json.loads(row["payload_json"])
                if cohort is None or _cohort(payload)!=cohort or payload.get("ranking_eligible") is not True:
                    continue
                generated=_timestamp(row['generated_at_utc'])
                if generated is None or generated>as_of:continue
                if policy.history_scope!="ALL_RETAINED" and session_start and generated<session_start:continue
                inst=instance_row(payload,strategy_id)
                entered=_timestamp(row['entered_at_utc'])
                known=_timestamp(row['outcome_known_at_utc'])
                closed=_timestamp(row['closed_at_utc'])
                if entered is None or not generated<=entered<=as_of:
                    continue
                st["shadow_orders"]+=1
                if inst is not None:inst["shadow_orders"]+=1
                if (row["status"] in {"TP_HIT","SL_HIT","TIME_EXIT"}
                    and known is not None and closed is not None
                    and entered<=closed<=known<=as_of
                    and row["pnl_net"] is not None and math.isfinite(row["pnl_net"])):
                    st["shadow_closed"]+=1
                    st["shadow_wins"]+=int(row["pnl_net"]>0)
                    if inst is not None:
                        inst["shadow_closed"]+=1
                        inst["shadow_wins"]+=int(row["pnl_net"]>0)
            except (ValueError,TypeError):
                continue
        # A candidate that already produced a simulated position records its own
        # virtual outcome even when the missed-setup row never reached a terminal
        # state. Never count the same candidate twice.
        shadow_table = con.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='shadow_simulated_trades_v1'"
        ).fetchone() is not None
        shadow_buckets = {
            "CLOSED_TP": "shadow_tp", "CLOSED_SL": "shadow_sl", "CLOSED_BE": "shadow_be",
            "CLOSED_TIME": "shadow_time", "CLOSED_GAP": "shadow_gap",
            "EXPIRED": "shadow_expired", "CLOSED_PIN_CHANGED": "shadow_pin_changed",
        }
        directional_statuses = {"CLOSED_TP", "CLOSED_SL", "CLOSED_GAP"}
        def shadow_rows():
            candidates=iter(eligible_candidates)
            while batch:=tuple(islice(candidates,500)):
                placeholders=','.join('?' for _ in batch)
                yield from con.execute(
                    "SELECT candidate_id,strategy_id,instance_id,config_fingerprint,scope_id,status,pnl_net,opened_at_utc,closed_at_utc "
                    "FROM shadow_simulated_trades_v1 WHERE status IN ('CLOSED_TP','CLOSED_SL','CLOSED_BE','CLOSED_TIME','CLOSED_GAP','EXPIRED','CLOSED_PIN_CHANGED') "
                    f"AND candidate_id IN ({placeholders})",batch)
        for row in shadow_rows() if shadow_table else ():
            candidate=str(row["candidate_id"])
            if candidate not in eligible_candidates or candidate in counted_candidates:
                continue
            strategy_id, generated, evidence, previous_status = eligible_candidates[candidate]
            instance_id = evidence.get("instance_id")
            scope_values = (cohort[1] if cohort else None, instance_id,
                            evidence.get("strategy_config_fingerprint"), evidence.get("decision_timeframe"))
            if not all(isinstance(part, str) and part for part in scope_values):
                continue
            scope_id = hashlib.sha256(json.dumps(scope_values).encode()).hexdigest()
            if (row["strategy_id"], row["instance_id"], row["config_fingerprint"], row["scope_id"]) != (
                    strategy_id, instance_id, scope_values[2], scope_id):
                continue
            if previous_status not in {"WAITING_ENTRY", "DETECTED", "OPEN_SIMULATED", "DATA_PENDING"}:
                continue
            opened, closed = _timestamp(row["opened_at_utc"]), _timestamp(row["closed_at_utc"])
            if opened is None or closed is None or not generated.replace(microsecond=0) <= opened <= closed <= as_of:
                continue
            if start is not None and closed < start:
                continue
            status = row["status"]
            bucket = shadow_buckets.get(status)
            if bucket is None:
                continue
            value = row["pnl_net"]
            inst = instance_row(evidence, strategy_id)
            if inst is None:
                continue
            net_value = None
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                candidate_net = float(value)
                if math.isfinite(candidate_net):
                    net_value = candidate_net
            for st in (stats[strategy_id], inst):
                st["pending"] -= 1
                st[bucket] += 1
                if status in directional_statuses:
                    # Win rate denominator excludes BE/TIME/EXPIRED/PIN_CHANGED.
                    st["shadow_closed"] += 1
                    st["shadow_wins"] += int(status == "CLOSED_TP")
                if net_value is None:
                    st["excluded"] += 1
                    st["shadow_net_unavailable"] += 1
                    continue
                st["closed"] += 1
                st["wins"] += net_value > 0
                st["losses"] += net_value < 0
                st["net_pnl"] = float(st["net_pnl"] or 0) + net_value
            counted_candidates.add(candidate)
        for sid,count in signals_by.items():
            if sid in stats:
                stats[sid]["shadow_signals"]=count
        for st in stats.values():
            if st["shadow_closed"]:
                st["shadow_wr"]=round(st["shadow_wins"]*100/st["shadow_closed"],1)
        for inst in instances.values():
            if inst["shadow_closed"]:
                inst["shadow_wr"]=round(inst["shadow_wins"]*100/inst["shadow_closed"],1)
        ranked=sorted((s for s in stats.values() if s["closed"]>=policy.minimum_closed_samples),key=lambda s:(-s["net_pnl"],s["strategy_id"]))
        previous=None;rank=0
        for s in ranked:
            if previous is None or s["net_pnl"]!=previous:rank+=1
            s["rank"]=rank;previous=s["net_pnl"]
        ranked_inst=sorted((i for i in instances.values() if i["closed"]>=policy.minimum_closed_samples),key=lambda i:(-i["net_pnl"],i["instance_id"]))
        previous=None;rank=0
        for i in ranked_inst:
            if previous is None or i["net_pnl"]!=previous:rank+=1
            i["rank"]=rank;previous=i["net_pnl"]
        result={**base,"instance_statistics_available":bool(instances),
            "effective_start_at":start.isoformat() if start else None,
            "currency":cohort[0] if cohort else None,"cohort_fingerprint":cohort[1] if cohort else None,
            "session_started_at":session_start.isoformat() if session_start else None,
            "session_reset_event_id":boundary[1] if boundary else None,
            "status":"ACCOUNT_IDENTITY_UNAVAILABLE" if cohort is None else "RANKED" if ranked else "INSUFFICIENT_COMPLETED_OUTCOMES",
            "strategies":list(stats.values()),"instances":list(instances.values())}
    payload=json.dumps(result,allow_nan=False)
    with closing(sqlite3.connect(db_path,timeout=5,isolation_level=None)) as con:
        con.execute("BEGIN IMMEDIATE")
        # Concurrent cache misses must agree on the first published snapshot.
        cached=con.execute("SELECT payload_json FROM audit_events WHERE event_type='STRATEGY_RANKING_SNAPSHOT' AND entity_id=? ORDER BY id DESC LIMIT 1",(key,)).fetchone()
        if cached:return json.loads(cached[0])
        con.execute("INSERT INTO audit_events(timestamp_utc,epoch_ms,event_type,source,entity_id,payload_json) VALUES(?,?,?,?,?,?)",
            (now.isoformat(),int(now.timestamp()*1000),"STRATEGY_RANKING_SNAPSHOT","strategy_ranking",key,payload))
        con.commit()
    return result
