"""Steward Attribution — Outcome classification with regime and scheduled calendar drag.
Wing: learning | Topic: steward_attribution | Updated: 2026-12-10 15:06
"""
import json
import math
import sqlite3
from bisect import bisect_right
from collections import defaultdict
from contextlib import closing
from datetime import UTC, datetime
from operator import itemgetter
from pathlib import Path

from forex_ai.journal.missed_tracker import SimulationPolicy
from forex_ai.macro.calendar_snapshot import read_blackout_windows
from forex_ai.macro.economic_calendar import canonical_calendar_symbol


def instant(value):
    try:
        dt = datetime.fromisoformat(str(value))
        return (dt if dt.tzinfo else dt.replace(tzinfo=UTC)).astimezone(UTC)
    except ValueError:
        return None


def session_name(dt):
    if dt is None:
        return "UNKNOWN"
    return (
        "ASIA"
        if dt.hour < 7
        else "LONDON"
        if dt.hour < 13
        else "NEW_YORK"
        if dt.hour < 21
        else "ROLLOVER"
    )


def number(value):
    try:
        n = float(value)
        return n if math.isfinite(n) else None
    except (ValueError, TypeError, OverflowError):
        return None


def payload(row):
    try:
        data = json.loads(row.get("payload_json") or "{}")
        return data if isinstance(data, dict) else {}
    except ValueError:
        return {}


def read_outcomes(db_path: Path, *, calendar_path: Path | None = None, now_utc: datetime | None = None):
    resolved_db = Path(db_path)
    if not resolved_db.is_file():
        return []
    cal_file = Path(calendar_path) if calendar_path is not None else resolved_db.resolve().parent / "market-calendar.json"
    with closing(
        sqlite3.connect(resolved_db.resolve().as_uri() + "?mode=ro", uri=True)
    ) as con:
        con.row_factory = sqlite3.Row
        con.execute("BEGIN")
        tables = {
            r[0]
            for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }

        def rows(table, predicate="1"):
            return (
                (dict(r) for r in con.execute(f"SELECT * FROM {table} WHERE {predicate} ORDER BY rowid"))
                if table in tables
                else []
            )

        candidates = {r.get("candidate_id"): r for r in rows("candidate_decisions")}
        intents = {
            r["broker_position_ticket"]: r
            for r in rows("order_intents_v1")
            if r.get("broker_position_ticket")
        }
        closures = {r.get("intent_id"): r for r in rows("trade_closures_v1")}
        risks = {
            r.get("candidate_id"): payload(r)
            for r in sorted(
                rows("risk_decisions_v1"), key=lambda r: r.get("created_at_utc") or ""
            )
        }
        shadow_rows = list(rows("missed_setups_v1", "status IN ('TP_HIT','SL_HIT','TIME_EXIT')"))
        standard_policy = SimulationPolicy().policy_hash()
        standard_shadows = {r.get("candidate_id"): r for r in shadow_rows if r.get("simulation_policy_hash") == standard_policy}
        shadows = {
            r.get("candidate_id"): r
            for r in shadow_rows
        } | standard_shadows
        regimes = defaultdict(list)
        windows = {}
        if "audit_events" in tables and {"event_type", "payload_json"} <= {
            r[1] for r in con.execute("pragma table_info(audit_events)")
        }:
            for raw in con.execute(
                "SELECT * FROM audit_events WHERE event_type IN ('D3_REGIME_DECISION','ECONOMIC_CALENDAR_DAILY_AUDIT') ORDER BY rowid"
            ):
                row = dict(raw)
                p = payload(row)
                at = instant(row.get("timestamp_utc"))
                if row["event_type"] == "ECONOMIC_CALENDAR_DAILY_AUDIT":
                    windows[p.get("date_utc")] = p.get("active_blackouts", [])
                elif at:
                    regimes[canonical_calendar_symbol(row.get("symbol") or "")].append(
                        (at, p.get("regime") or "UNKNOWN")
                    )
        for entries in regimes.values():
            entries.sort(key=itemgetter(0))
        blackouts = defaultdict(list)
        for day in windows.values():
            for w in day:
                if str(w.get("impact", w.get("reported_impact", "HIGH"))).upper() != "HIGH":
                    continue
                start, end = instant(w.get("start_utc")), instant(w.get("end_utc"))
                if start and end:
                    for asset in w.get("affected_assets", []):
                        blackouts[canonical_calendar_symbol(asset)].append((start, end))
        for asset, spans in read_blackout_windows(cal_file).items():
            existing = set(blackouts[asset])
            for span in spans:
                if span not in existing:
                    blackouts[asset].append(span)
                    existing.add(span)
        output = []

        def add(stream, cid, row, r, pnl, drag=False, *, scope=None, known_at=None, stop_loss=False):
            c = candidates.get(cid, {})
            symbol = canonical_calendar_symbol(
                row.get("symbol") or c.get("symbol") or ""
            )
            at = instant(
                c.get("generated_at_utc")
                or row.get("generated_at_utc")
                or row.get("open_time")
            )
            entries = regimes[symbol]
            idx = bisect_right(entries, at, key=itemgetter(0)) if at else 0
            regime = entries[idx - 1][1] if idx else "UNKNOWN"
            opened = instant(row.get("open_time") or row.get("entered_at_utc")) or at
            if opened and any(start <= opened <= end for start, end in blackouts[symbol]):
                drag = True
            sign = r if r is not None else pnl or 0
            output.append(
                {
                    "stream": stream,
                    "candidate_id": cid,
                    "scope": scope,
                    "known_at": known_at,
                    "generated_at": at,
                    "stop_loss": stop_loss,
                    "strategy_id": c.get("strategy_id")
                    or row.get("strategy_id")
                    or "UNKNOWN",
                    "symbol": symbol,
                    "regime": regime,
                    "session": session_name(at),
                    "realized_r": r,
                    "classification": "EXECUTION_OR_NEWS_DRAG"
                    if drag
                    else "CLEAN_WIN"
                    if sign > 0
                    else "STRUCTURAL_LOSS"
                    if sign < 0
                    else "FLAT",
                }
            )

        for cid, row in shadows.items():
            metadata = payload(row)
            known_at = instant(row.get("outcome_known_at_utc"))
            if now_utc is not None and known_at is not None and known_at > now_utc:
                continue
            scope = None
            if cid in standard_shadows and metadata.get("ranking_eligible") is True:
                scope = (metadata.get("account_identity_fingerprint"), metadata.get("instance_id"),
                         metadata.get("strategy_config_fingerprint"))
            add(
                "shadow",
                cid,
                row,
                number(row.get("realized_r")),
                number(row.get("pnl_net")),
                scope=scope,
                known_at=known_at,
                stop_loss=row.get("status") == "SL_HIT",
            )
        # For applied decisions, broker outcomes must be scoped by the immutable
        # dispatch receipt. Never infer account ownership from a position ticket.
        if {"execution_fill_risk_dispatch_v1", "order_intents_v1", "trade_closures_v1"} <= tables:
            for raw in con.execute("""
                SELECT i.candidate_id, i.symbol, d.account_fingerprint, d.approved_loss,
                       c.closed_at_utc, c.final_pnl, c.exit_reason
                FROM execution_fill_risk_dispatch_v1 d JOIN order_intents_v1 i USING(intent_id)
                JOIN trade_closures_v1 c USING(intent_id)
                WHERE i.state='CLOSED' AND c.outcome_class='CLOSED_BROKER_RECONCILED'
                  AND c.closed_at_utc IS NOT NULL AND c.final_pnl IS NOT NULL
            """):
                row = dict(raw)
                cid = row["candidate_id"]
                candidate = candidates.get(cid, {})
                risk, pnl = number(row["approved_loss"]), number(row["final_pnl"])
                if not risk or risk <= 0 or pnl is None:
                    continue
                shadow = standard_shadows.get(cid, {})
                known_at = instant(row["closed_at_utc"])
                shadow_known = instant(shadow.get("outcome_known_at_utc"))
                add("real", cid, row, number(pnl / risk), pnl,
                    pnl < 0 and shadow_known is not None and known_at is not None and shadow_known <= known_at
                    and payload(shadow).get("account_identity_fingerprint") == row["account_fingerprint"]
                    and (number(shadow.get("realized_r")) or 0) > 0,
                    scope=(row["account_fingerprint"], payload(candidate).get("instance_id") or candidate.get("strategy_id"),
                           candidate.get("strategy_config_fingerprint")),
                    known_at=known_at, stop_loss=row["exit_reason"] == "STOP_LOSS")
        closed = "NULLIF(close_time,'') IS NOT NULL"
        if {"order_intents_v1", "trade_closures_v1"} <= tables:
            closed += """ OR mt5_position_id IN (SELECT i.broker_position_ticket FROM order_intents_v1 i
                JOIN trade_closures_v1 c USING(intent_id) WHERE NULLIF(c.closed_at_utc,'') IS NOT NULL)"""
        for row in rows("trades", closed):
            known_at = instant(payload(row).get("outcome_known_at_utc"))
            if now_utc is not None and known_at is not None and known_at > now_utc:
                continue
            intent = intents.get(row.get("mt5_position_id"), {})
            cid = intent.get("candidate_id")
            closure = closures.get(intent.get("intent_id"), {})
            if not (row.get("close_time") or closure.get("closed_at_utc")):
                continue
            pnl = number(row.get("net_pnl"))
            if pnl is None:
                pnl = number(closure.get("final_pnl"))
            risk = next(
                (
                    n
                    for p in (payload(row), risks.get(cid, {}))
                    if (n := number(p.get("initial_risk_amount"))) and n > 0
                ),
                None,
            )
            add(
                "real",
                cid,
                row,
                pnl / risk if pnl is not None and risk else None,
                pnl,
                (pnl or 0) < 0
                and (number(shadows.get(cid, {}).get("realized_r")) or 0) > 0,
                known_at=known_at,
            )
        return output


def aggregate(outcomes):
    groups = defaultdict(list)
    for o in outcomes:
        if o["stream"] == "real" and o.get("scope") is not None:
            continue  # The existing lessons use the historical reporting stream.
        for regime, session in ((o["regime"], o["session"]), ("*", "*")):
            groups[o["symbol"], o["strategy_id"], regime, session].append(o)
    result = []
    for (symbol, sid, regime, session), samples in sorted(groups.items()):
        item = {
            "symbol": symbol,
            "strategy_id": sid,
            "regime": regime,
            "session": session,
            "total_samples": len(samples),
        }
        clean = weight = rs = rw = 0.0
        for stream, w in [("real", 1.5), ("shadow", 1.0)]:
            subset = [o for o in samples if o["stream"] == stream]
            valid = [
                o for o in subset if o["classification"] != "EXECUTION_OR_NEWS_DRAG"
            ]
            wins = sum(o["classification"] == "CLEAN_WIN" for o in valid)
            values = [o["realized_r"] for o in valid if o["realized_r"] is not None]
            item.update(
                {
                    stream + "_count": len(subset),
                    stream + "_win_rate": wins / len(valid) if valid else None,
                    stream + "_avg_r": sum(values) / len(values) if values else None,
                }
            )
            clean += wins * w
            weight += len(valid) * w
            rs += sum(values) * w
            rw += len(values) * w
        item["expectancy"] = rs / rw if rw else 0
        item["clean_win_score"] = (clean / weight if weight else 0) + item["expectancy"]
        result.append(item)
    return result
