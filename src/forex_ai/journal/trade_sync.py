"""Reconstruct closed trades from mt5_deals and sync into trades table."""

from __future__ import annotations

import json
import hashlib
import math
from datetime import datetime, timezone
from decimal import Decimal
from itertools import groupby

from forex_ai.journal.db import connect


def _position_volumes(deals):
    """Split each INOUT deal across the old and new legs of the position."""
    open_volume = Decimal(0)
    open_side = None
    entries, exits = [], []
    for deal in deals:
        if deal["volume"] is None:
            return None
        volume = Decimal(str(deal["volume"]))
        entry, side = deal["entry"], deal["type"]
        if not volume.is_finite() or volume <= 0:
            return None
        if entry == 0 and (not open_volume or side == open_side):
            open_side = side
            entries.append((deal, volume))
            open_volume += volume
        elif entry in (1, 3) and side != open_side and 0 < volume <= open_volume:
            exits.append((deal, volume))
            open_volume -= volume
        elif entry == 2 and side != open_side and 0 < open_volume < volume:
            exits.append((deal, open_volume))
            open_volume = volume - open_volume
            open_side = side
            entries.append((deal, open_volume))
        else:
            return None
    return (entries, exits, open_volume) if entries else None


def _initial_risks(con):
    # Reconciliation can attach another intent after settlement. Use one
    # snapshot query, rather than rescanning the full intent/risk history per position.
    rows = con.execute("""
        WITH unique_intents AS (
            SELECT broker_position_ticket AS position_id,
                   MIN(candidate_id) AS candidate_id,
                   MIN(created_at_utc) AS intent_created_at
            FROM order_intents_v1
            WHERE broker_position_ticket > 0
            GROUP BY broker_position_ticket
            HAVING COUNT(*) = 1
        )
        SELECT i.position_id, i.intent_created_at, r.created_at_utc, r.payload_json
        FROM unique_intents i JOIN risk_decisions_v1 r
          ON r.candidate_id = i.candidate_id AND r.approved = 1
        ORDER BY i.position_id
    """)
    amounts = {}
    for pos_id, evidence_rows in groupby(rows, key=lambda row: row["position_id"]):
        try:
            evidence = list(evidence_rows)
            intent_at = datetime.fromisoformat(evidence[0]["intent_created_at"])
            if intent_at.tzinfo is None:
                continue
            # SQLite julianday rounds to milliseconds; retain full timestamp precision.
            parsed = [(datetime.fromisoformat(row["created_at_utc"]), row["payload_json"]) for row in evidence]
            latest = max((at for at, _ in parsed if at <= intent_at), default=None)
            eligible = [raw for at, raw in parsed if at == latest]
            if len(eligible) != 1:
                continue
            amount = json.loads(eligible[0])["projected_loss_account_currency"]
            if not isinstance(amount, bool) and math.isfinite(float(amount)) and float(amount) > 0:
                amounts[pos_id] = str(amount)
        except (KeyError, TypeError, ValueError, OverflowError):
            continue
    return amounts


def _position_source(deals, existing, *, reversal):
    """Magic is a routing hint, not proof of the human or broker action reason."""
    magics = {deal["magic"] for deal in deals}
    if reversal or {0, 260904} <= magics:
        observed = "mixed"
    elif magics == {260904}:
        observed = "system"
    elif magics == {0}:
        observed = "manual"
    else:
        # A missing magic or another EA is not evidence of manual execution.
        observed = "unknown"
    if existing is not None:
        prior = existing["source_mode"]
        # A late fee, corrected deal or reopened position cannot promote an
        # operator/external/unresolved attribution to bot performance.
        if prior not in ("system", "manual") or (prior == "manual" and observed == "system"):
            return prior
    return observed


def _audit_source_correction(con, existing, source_mode, pos_id, evidence_hash):
    """Use the same SQLite transaction so a failed receipt rolls the update back."""
    if existing is None or existing["source_mode"] == source_mode:
        return
    now = datetime.now(timezone.utc)
    payload = {"previous": existing["source_mode"], "current": source_mode,
               "deals_sha256": evidence_hash, "basis": "ALL_DEAL_MAGIC_AND_REVERSAL"}
    con.execute(
        """INSERT INTO audit_events(timestamp_utc,epoch_ms,event_type,source,entity_id,payload_json)
           VALUES(?,?,'TRADE_SOURCE_CORRECTED','trade_sync',?,?)""",
        (now.isoformat(), int(now.timestamp() * 1000), str(pos_id), json.dumps(payload, sort_keys=True)),
    )


def sync_trades_from_deals(db_path) -> int:
    """Aggregate entry and exit deals into completed trades.

    One row represents the complete MT5 position lifecycle, including reversals.
    A position with residual volume has no settled outcome.
    """
    with connect(db_path) as con:
        # Revisit settled positions if a history correction removed their exits.
        closed_pos_rows = con.execute(
            """SELECT position_id, symbol
               FROM mt5_deals
               WHERE position_id IS NOT NULL AND position_id > 0 AND type IN (0, 1) AND entry IN (1, 2, 3)
               UNION
               SELECT mt5_position_id, symbol FROM trades
               WHERE mt5_position_id > 0 AND close_time IS NOT NULL"""
        ).fetchall()

        if not closed_pos_rows:
            return 0

        tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        can_link = {"order_intents_v1", "risk_decisions_v1"} <= tables
        risks = _initial_risks(con) if can_link else {}
        synced = 0
        for pos_id, symbol in closed_pos_rows:
            # Check if trade already exists
            existing = con.execute(
                "SELECT id,source_mode,payload_json FROM trades WHERE mt5_position_id=?", (pos_id,)
            ).fetchone()

            # Fetch all deals for this position sorted by time
            deals = con.execute(
                """SELECT ticket, time, time_msc, type, entry, volume, price, profit, commission, swap, fee, magic, comment
                   FROM mt5_deals
                   WHERE position_id=? AND type IN (0, 1)
                   ORDER BY COALESCE(NULLIF(time_msc, 0), time * 1000), ticket""",
                (pos_id,),
            ).fetchall()

            evidence_hash = hashlib.sha256(json.dumps([dict(d) for d in deals],sort_keys=True).encode()).hexdigest()
            previous = json.loads(existing["payload_json"]) if existing is not None else {}
            lifecycle = _position_volumes(deals)
            if lifecycle is None or lifecycle[2] != 0:
                status = "INCOMPLETE_DEAL_HISTORY" if lifecycle is None else "OPEN"
                if existing is not None and (
                    previous.get("deals_sha256") != evidence_hash
                    or previous.get("position_lifecycle") != status
                ):
                    previous.pop("outcome_known_at_utc", None)
                    previous.pop("initial_risk_amount", None)
                    previous.update(deals_sha256=evidence_hash, position_lifecycle=status,
                                    risk_evidence_status="UNAVAILABLE")
                    con.execute(
                        """UPDATE trades SET close_time=NULL, exit_price=NULL, exit_reason=NULL,
                           gross_pnl=NULL, commission=NULL, swap=NULL, net_pnl=NULL, payload_json=?
                           WHERE mt5_position_id=?""",
                        (json.dumps(previous), pos_id),
                    )
                continue
            has_reversal = any(d["entry"] == 2 for d in deals)
            source_mode = _position_source(deals, existing, reversal=has_reversal)
            if previous.get("deals_sha256") == evidence_hash and previous.get("position_lifecycle") == "CLOSED":
                # Deal bytes alone cannot prove that the previously attributed risk is
                # still unique: reconciliation can attach another intent after settlement.
                amount = risks.get(pos_id) if not has_reversal else None
                status = "LINKED" if amount is not None else "UNAVAILABLE"
                stale_amount = "initial_risk_amount" in previous if amount is None else previous.get("initial_risk_amount") != amount
                # Legacy rows used entry magic alone. Recheck even if deal
                # bytes did not change, without rebooking settled economics.
                if (source_mode != existing["source_mode"] or stale_amount
                        or previous.get("risk_evidence_status") != status):
                    # Advance only the evidence clock; leave raw deal P&L and close_time intact.
                    previous.setdefault("deals_known_at_utc", previous.get("outcome_known_at_utc"))
                    previous.update(
                        risk_evidence_status=status,
                        outcome_known_at_utc=datetime.now(timezone.utc).isoformat(),
                    )
                    if amount is None:
                        previous.pop("initial_risk_amount", None)
                    else:
                        previous["initial_risk_amount"] = amount
                    updated = con.execute(
                        """UPDATE trades SET payload_json=?,source_mode=?
                           WHERE id=? AND source_mode IS ? AND payload_json=?""",
                        (json.dumps(previous, ensure_ascii=False), source_mode, existing["id"],
                         existing["source_mode"], existing["payload_json"]),
                    )
                    if updated.rowcount:
                        _audit_source_correction(con, existing, source_mode, pos_id, evidence_hash)
                        synced += 1
                continue

            entries, exits, _ = lifecycle
            first_entry = entries[0][0]
            last_exit = exits[-1][0]
            open_time = datetime.fromtimestamp(first_entry["time"], timezone.utc).isoformat()
            close_time = datetime.fromtimestamp(last_exit["time"], timezone.utc).isoformat()
            volume = float(sum(size for _, size in entries))
            entry_price = sum(float(d["price"]) * float(size) for d, size in entries) / volume
            exit_price = sum(float(d["price"]) * float(size) for d, size in exits) / volume

            gross_pnl = sum(Decimal(str(d["profit"] or 0)) for d in deals)
            commission = sum(Decimal(str(d[key] or 0)) for d in deals for key in ("commission", "fee"))
            swap = sum(Decimal(str(d["swap"] or 0)) for d in deals)
            net_pnl = gross_pnl + commission + swap

            magic = first_entry["magic"]
            payload = {
                "deals_sha256": evidence_hash,
                "outcome_known_at_utc": (
                    previous.get("outcome_known_at_utc")
                    if previous.get("deals_sha256") == evidence_hash else None
                ) or datetime.now(timezone.utc).isoformat(),
                "magic": magic,
                "position_lifecycle": "CLOSED",
                "entry_tickets": [d["ticket"] for d, _ in entries],
                "exit_tickets": [d["ticket"] for d, _ in exits],
                "comment": last_exit["comment"] or first_entry["comment"],
            }

            amount = risks.get(pos_id) if not has_reversal else None
            payload["risk_evidence_status"] = "UNAVAILABLE"
            if amount is not None:
                payload["initial_risk_amount"] = amount
                payload["risk_evidence_status"] = "LINKED"
            updated = con.execute(
                """INSERT INTO trades(
                    symbol, source_mode, open_time, close_time, entry_price, exit_price,
                    volume, gross_pnl, commission, swap, net_pnl, mt5_position_id, payload_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(mt5_position_id) DO UPDATE SET
                    source_mode=excluded.source_mode,open_time=excluded.open_time,close_time=excluded.close_time,
                    entry_price=excluded.entry_price,exit_price=excluded.exit_price,
                    volume=excluded.volume,gross_pnl=excluded.gross_pnl,
                    commission=excluded.commission,swap=excluded.swap,net_pnl=excluded.net_pnl,
                    payload_json=excluded.payload_json
                WHERE trades.id=? AND trades.source_mode IS ? AND trades.payload_json=?""",
                (
                    symbol,
                    source_mode,
                    open_time,
                    close_time,
                    entry_price,
                    exit_price,
                    volume,
                    float(gross_pnl),
                    float(commission),
                    float(swap),
                    float(net_pnl),
                    pos_id,
                    json.dumps(payload, ensure_ascii=False),
                    existing["id"] if existing is not None else None,
                    existing["source_mode"] if existing is not None else None,
                    existing["payload_json"] if existing is not None else None,
                ),
            )
            if updated.rowcount:
                _audit_source_correction(con, existing, source_mode, pos_id, evidence_hash)
                synced += 1

    return synced
