"""SHADOW comparison: all-candidate baseline vs managed admission simulation (WP5.8).

Tracks independent signal geometry even when financial admission rejects a
candidate. Strictly separates simulated cohorts from live broker PnL and
fails closed if any live-send or broker-live record is passed in.
"""
from __future__ import annotations

from contextlib import closing
from decimal import Decimal
import hashlib
import json
from pathlib import Path
import sqlite3
from typing import Any, Iterable, Mapping

D = Decimal


def read_shadow_comparison_from_journal(
    db_path: Path,
    *,
    scope_id: str,
    instance_id: str | None = None,
    strategy_id: str | None = None,
) -> dict[str, Any]:
    """Compare net outcomes within one simulator account/instance/revision/TF scope."""
    if not isinstance(scope_id, str) or not scope_id.strip():
        raise ValueError("SHADOW_SCOPE_REQUIRED")
    if not Path(db_path).is_file():
        return compare_shadow_cohorts(())
    with closing(sqlite3.connect(Path(db_path).resolve().as_uri() + "?mode=ro", uri=True, timeout=3)) as con:
        con.row_factory = sqlite3.Row
        tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        if "shadow_simulated_trades_v1" not in tables:
            return compare_shadow_cohorts(())
        clauses = ["s.scope_id = ?"]
        params: list[Any] = [scope_id]
        if instance_id is not None:
            clauses.append("s.instance_id = ?")
            params.append(instance_id)
        if strategy_id is not None:
            clauses.append("s.strategy_id = ?")
            params.append(strategy_id)
        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        # Use the same four-part scope identity as ShadowSimulator. A candidate
        # ID or current run mode alone cannot attribute a historical admission.
        def scope_hash(account, instance, revision, timeframe):
            return hashlib.sha256(json.dumps((account, instance, revision, timeframe)).encode()).hexdigest() if all((account, instance, revision, timeframe)) else None

        has_admiss = {"admissibility_decisions_v1", "candidate_decisions"} <= tables
        con.create_function("shadow_scope_hash", 4, scope_hash, deterministic=True)
        if has_admiss:
            rows = con.execute(
                f"""SELECT s.candidate_id, s.instance_id, s.strategy_id, s.status,
                           s.pnl_net AS sim_pnl,
                           COALESCE((
                               SELECT a.admissible FROM admissibility_decisions_v1 a
                               JOIN candidate_decisions c ON c.candidate_id = a.candidate_id
                               WHERE a.candidate_id = s.candidate_id AND a.run_mode = 'trade'
                                   AND shadow_scope_hash(
                                       json_extract(a.payload_json, '$.account_fingerprint'), s.instance_id,
                                       json_extract(a.payload_json, '$.config_fingerprint'),
                                       json_extract(c.payload_json, '$.decision_timeframe')
                                   ) = s.scope_id
                               ORDER BY a.decision_time_utc DESC, a.rowid DESC LIMIT 1
                           ), -1) AS managed_admitted
                    FROM shadow_simulated_trades_v1 s
                    {where}""",
                tuple(params),
            ).fetchall()
        else:
            rows = con.execute(
                f"""SELECT s.candidate_id, s.instance_id, s.strategy_id, s.status,
                           s.pnl_net AS sim_pnl,
                           -1 AS managed_admitted
                    FROM shadow_simulated_trades_v1 s
                    {where}""",
                tuple(params),
            ).fetchall()
    records = []
    for row in rows:
        raw_status = str(row["status"] or "").upper()
        mapped_status = "CLOSED" if raw_status in ("CLOSED_TP", "CLOSED_SL", "CLOSED_BE", "CLOSED_TIME",
                                                   "CLOSED_GAP", "CLOSED_PIN_CHANGED", "EXPIRED", "CLOSED") else raw_status
        admitted = row["managed_admitted"]
        records.append({
            "candidate_id": row["candidate_id"],
            "instance_id": row["instance_id"],
            "strategy_id": row["strategy_id"],
            "status": mapped_status,
            "simulated_pnl": row["sim_pnl"],
            "managed_admitted": bool(admitted) if admitted in (0, 1) else None,
            "real_send": False,
            "source": "shadow_simulation",
        })
    return compare_shadow_cohorts(records)


def _summarize(rows: list[Mapping[str, Any]]) -> dict[str, Any]:
    closed = [r for r in rows if str(r.get("status") or "").upper() in ("CLOSED", "WIN", "LOSS")]
    priced = [D(str(r["simulated_pnl"])) for r in closed if r.get("simulated_pnl") is not None]
    priced = [p for p in priced if p.is_finite()]
    wins = sum(p > 0 for p in priced)
    losses = sum(p < 0 for p in priced)
    net_pnl = sum(priced, D(0)) if priced else None
    win_rate = round((wins / len(priced)) * 100.0, 2) if priced else None
    return {
        "candidate_count": len(rows),
        "closed_count": len(closed),
        "wins": wins,
        "losses": losses,
        "net_pnl_count": len(priced),
        "net_simulated_pnl": float(net_pnl) if net_pnl is not None else None,
        "win_rate_pct": win_rate,
        "simulated_only": True,
        "execution_scope": "VIRTUAL_SHADOW_ONLY",
        "broker_outcomes_included": False,
    }


def compare_shadow_cohorts(records: Iterable[Mapping[str, Any]]) -> dict[str, Any]:
    """Compare all-candidate baseline vs managed-admitted vs capital-rejected SHADOW cohorts."""
    all_rows: list[Mapping[str, Any]] = []
    admitted_rows: list[Mapping[str, Any]] = []
    rejected_rows: list[Mapping[str, Any]] = []
    unknown_rows: list[Mapping[str, Any]] = []

    for rec in records:
        if rec.get("real_send") is True or str(rec.get("source") or "").lower() == "broker_live":
            raise ValueError("SHADOW_CANNOT_MIX_LIVE_PNL")
        all_rows.append(rec)
        if rec.get("managed_admitted") is True:
            admitted_rows.append(rec)
        elif rec.get("managed_admitted") is False:
            rejected_rows.append(rec)
        else:
            unknown_rows.append(rec)

    return {
        "baseline_all": _summarize(all_rows),
        "managed_admitted": _summarize(admitted_rows),
        "capital_rejected": _summarize(rejected_rows),
        "admission_unverified": _summarize(unknown_rows),
        "cohort_isolation_verified": True,
        "real_send_count": 0,
        "execution_scope": "VIRTUAL_SHADOW_ONLY",
        "broker_outcomes_included": False,
        "label": "SHADOW_VIRTUAL_ONLY_BROKER_SEPARATED",
    }
