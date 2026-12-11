"""Audited Level-0 baseline; never rewrites historical equity or trading controls."""
from __future__ import annotations

import argparse
import hashlib
from contextlib import closing
from datetime import datetime, timezone
from decimal import Decimal
import json
from pathlib import Path
import sqlite3
from typing import Any

UTC = timezone.utc
D = Decimal
EVENT = "LEVEL_BASELINE_RESET"
MONITOR_EVENT = "LEVEL_CASHFLOW_MONITOR_STARTED"


def _cohorts(con, now, *, login=None):
    return [tuple(row) for row in con.execute(
        "SELECT DISTINCT login,server,currency FROM accounts "
        "WHERE login IS NOT NULL AND timestamp<=? AND (? IS NULL OR login=?) LIMIT 2",
        (now.isoformat(), login, login),
    )]


def _entity(identity):
    digest = hashlib.sha256(json.dumps(identity, separators=(",", ":")).encode()).hexdigest()
    return "account:" + digest


def _entity_keys(con, identity, now):
    # A legacy login-only event is attributable only when that login has
    # exactly one known server/currency cohort as of the requested timestamp.
    legacy = str(identity[0]) if _cohorts(con, now, login=identity[0]) == [identity] else None
    return _entity(identity), legacy


def _latest(con, identity, now):
    row = con.execute(
        "SELECT payload_json FROM audit_events WHERE event_type=? AND entity_id IN (?,?) "
        "AND timestamp_utc<=? ORDER BY epoch_ms DESC,id DESC LIMIT 1",
        (EVENT, *_entity_keys(con, identity, now), now.isoformat()),
    ).fetchone()
    return json.loads(row[0]) if row else None


def recorded_baseline(con, *, login, as_of, server=None, currency=None):
    """Read the audited baseline for the account as it was known at as_of."""
    now = as_of.astimezone(UTC)
    identity = _identity(con, login, server, currency, now)
    row = _latest(con, identity, now) if identity else None
    return D(row["v0"]) if row else None


def record_initial_baseline_if_absent(
    con: sqlite3.Connection,
    *,
    login: int | None,
    server: str | None,
    currency: str | None,
    now: datetime,
) -> dict[str, Any] | None:
    """Explicit public API to anchor initial positive equity baseline once-only."""
    if not login or not server or not currency:
        return None
    now = now.astimezone(UTC)
    identity = _identity(con, login, server, currency, now)
    if not identity or not all(identity):
        return None
    if _latest(con, identity, now) is not None:
        return None

    first = con.execute(
        "SELECT snapshot_id,equity FROM accounts WHERE login=? AND server IS ? AND currency IS ? "
        "AND equity>0 AND timestamp<=? ORDER BY timestamp,snapshot_id LIMIT 1",
        (*identity, now.isoformat()),
    ).fetchone()
    if first:
        equity = D(str(first[1]))
        if equity.is_finite() and equity > 0:
            return _record(con, identity, equity, "INITIAL_ACCOUNT_EQUITY", "bootstrap:" + str(first[0]), now)
    return None


def _identity(con, login, server, currency, now):
    if not login:
        return None
    if server is not None and currency is not None:
        return int(login), server, currency
    cohorts = _cohorts(con, now, login=login)
    return cohorts[0] if len(cohorts) == 1 else None


def _record(con, identity, baseline, reason, marker, now):
    if not baseline.is_finite() or baseline <= 0:
        raise ValueError("INVALID_BASELINE_EQUITY")
    payload = {"v0": str(baseline), "reason": reason,
               "marker": str(marker), "at": now.isoformat()}
    con.execute(
        "INSERT INTO audit_events(timestamp_utc,epoch_ms,event_type,source,entity_id,payload_json) "
        "VALUES(?,?,?,?,?,?)",
        (payload["at"], int(now.timestamp()*1000), EVENT, "level_reset",
         _entity(identity), json.dumps(payload, sort_keys=True)),
    )
    return payload


def reset_manual(db_path, *, login, now=None, max_snapshot_age_seconds=120, server=None, currency=None):
    """Explicit CLI reset uses recent account equity and is idempotent per snapshot."""
    now = (now or datetime.now(UTC)).astimezone(UTC)
    with closing(sqlite3.connect(db_path, timeout=5, isolation_level=None)) as con:
        con.execute("BEGIN IMMEDIATE")
        identity = _identity(con, login, server, currency, now)
        row = con.execute(
            "SELECT snapshot_id,timestamp,equity FROM accounts WHERE login=? AND server IS ? AND currency IS ? "
            "AND equity>0 AND timestamp<=? ORDER BY timestamp DESC,snapshot_id DESC LIMIT 1",
            (*identity, now.isoformat())).fetchone() if identity else None
        if not row:
            raise ValueError("FRESH_ACCOUNT_SNAPSHOT_REQUIRED")
        snapshot_id, timestamp, equity = row
        age = (now-datetime.fromisoformat(timestamp).astimezone(UTC)).total_seconds()
        if not 0<=age<=max_snapshot_age_seconds:
            raise ValueError("FRESH_ACCOUNT_SNAPSHOT_REQUIRED")
        latest = _latest(con, identity, now)
        marker = "manual:"+str(snapshot_id)
        result = latest if latest and latest["marker"] == marker else _record(
            con, identity, D(str(equity)), "MANUAL_CLI", marker, now,
        )
        con.commit()
        return result


def _monitor_cutoff(con, identity, now):
    row = con.execute(
        "SELECT timestamp_utc FROM audit_events WHERE event_type=? AND entity_id IN (?,?) "
        "AND timestamp_utc<=? ORDER BY epoch_ms ASC,id ASC LIMIT 1",
        (MONITOR_EVENT, *_entity_keys(con, identity, now), now.isoformat()),
    ).fetchone()
    if row:
        return datetime.fromisoformat(row[0]).astimezone(UTC)
    con.execute(
        "INSERT INTO audit_events(timestamp_utc,epoch_ms,event_type,source,entity_id,payload_json) "
        "VALUES(?,?,?,?,?,?)",
        (now.isoformat(), int(now.timestamp()*1000), MONITOR_EVENT, "level_reset",
         _entity(identity), json.dumps({"event": MONITOR_EVENT, "at": now.isoformat()})),
    )
    return now


def active_baseline(con, *, login, now, current_equity, server=None, currency=None, deal_scope=None):
    """Record a funding reset once the deal and the matching snapshot are known."""
    from forex_ai.runtime.cashflow_drawdown import deal_source

    if not login or current_equity <= 0:
        return None
    now = now.astimezone(UTC)
    if not con.in_transaction:
        con.execute("BEGIN IMMEDIATE")
    identity = _identity(con, login, server, currency, now)
    if identity is None:
        return None
    last = _latest(con, identity, now)
    if deal_scope != identity and (deal_scope is not None or _cohorts(con, now) != [identity]):
        return D(last["v0"]) if last else None

    cutoff = _monitor_cutoff(con, identity, now)
    source, params = deal_source(deal_scope)
    deal = con.execute(
        f"SELECT ticket,time FROM {source} WHERE type=2 AND profit!=0 AND time<=? "
        "ORDER BY time DESC,ticket DESC LIMIT 1",
        (*params, int(now.timestamp())),
    ).fetchone()
    if deal:
        ticket, t = deal
        marker = "cash:"+str(ticket)
        if t > cutoff.timestamp() and (
            not last or (last["marker"] != marker
                         and datetime.fromisoformat(last["at"]).timestamp() < t)
        ):
            snapshot = con.execute(
                "SELECT timestamp,equity FROM accounts WHERE login=? AND server IS ? AND currency IS ? "
                "AND equity>0 AND timestamp>? AND timestamp<=? ORDER BY timestamp,snapshot_id LIMIT 1",
                (*identity, datetime.fromtimestamp(t,UTC).isoformat(), now.isoformat()),
            ).fetchone()
            if snapshot:
                equity = D(str(snapshot[1]))
                at = datetime.fromisoformat(snapshot[0]).astimezone(UTC)
                if 0 <= (now-at).total_seconds() <= 86400:
                    last = _record(con, identity, equity, "MT5_BALANCE_DEAL", marker, now)
    return D(last["v0"]) if last else None


def main():
    parser = argparse.ArgumentParser(description="Reset tiered Level to 0 using latest broker account snapshot")
    parser.add_argument("action", choices=["reset"])
    parser.add_argument("--db", type=Path, required=True)
    parser.add_argument("--login", type=int, required=True)
    parser.add_argument("--server")
    parser.add_argument("--currency")
    parser.add_argument("--confirm", action="store_true")
    args = parser.parse_args()
    if not args.confirm:
        parser.error("explicit --confirm required")
    if bool(args.server) != bool(args.currency):
        parser.error("--server and --currency must be provided together")
    result = reset_manual(args.db, login=args.login, server=args.server, currency=args.currency)
    print(json.dumps({key: value for key, value in result.items() if key != "login"}))


if __name__ == "__main__":
    main()
