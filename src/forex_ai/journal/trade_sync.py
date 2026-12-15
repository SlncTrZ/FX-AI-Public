"""Reconstruct closed trades from mt5_deals and sync into trades table."""

from __future__ import annotations

import json
import hashlib
import math
from datetime import datetime, timezone
from decimal import Decimal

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


def _initial_risk(con, pos_id):
    # A broker ticket can be attached by reconciliation after the deals settle.
    # Never assign one intent's risk to an ambiguous multi-intent position.
    rows = con.execute("""
        SELECT candidate_id, created_at_utc FROM order_intents_v1
        WHERE broker_position_ticket=? LIMIT 2
    """, (pos_id,)).fetchall()
    if len(rows) != 1:
        return None
    try:
        intent_at = datetime.fromisoformat(rows[0]["created_at_utc"])
        if intent_at.tzinfo is None:
            return None
        # SQLite julianday rounds to milliseconds; keep full timestamp precision.
        evidence = [
            (datetime.fromisoformat(row["created_at_utc"]), row["payload_json"])
            for row in con.execute("""
                SELECT created_at_utc, payload_json FROM risk_decisions_v1
                WHERE candidate_id=? AND approved=1
            """, (rows[0]["candidate_id"],))
        ]
        latest = max((at for at, _ in evidence if at <= intent_at), default=None)
        eligible = [raw for at, raw in evidence if at == latest]
        if len(eligible) != 1:
            return None
        amount = json.loads(eligible[0])["projected_loss_account_currency"]
        if not isinstance(amount, bool) and math.isfinite(float(amount)) and float(amount) > 0:
            return str(amount)
    except (KeyError, TypeError, ValueError, OverflowError):
        pass
    return None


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
        synced = 0
        for pos_id, symbol in closed_pos_rows:
            # Check if trade already exists
            existing = con.execute(
                "SELECT id,payload_json FROM trades WHERE mt5_position_id=?", (pos_id,)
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
            if previous.get("deals_sha256") == evidence_hash and previous.get("position_lifecycle") == "CLOSED":
                if can_link and "initial_risk_amount" not in previous and not any(d["entry"] == 2 for d in deals):
                    amount = _initial_risk(con, pos_id)
                    if amount is not None:
                        # The R outcome is not knowable until the link is observed.
                        # Preserve the original deals timestamp for audit, without
                        # backdating evidence for as-of consumers.
                        previous["deals_known_at_utc"] = previous.get("outcome_known_at_utc")
                        previous.update(
                            initial_risk_amount=amount,
                            risk_evidence_status="LINKED",
                            outcome_known_at_utc=datetime.now(timezone.utc).isoformat(),
                        )
                        con.execute("UPDATE trades SET payload_json=? WHERE id=?",
                                    (json.dumps(previous, ensure_ascii=False), existing["id"]))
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
            has_reversal = any(d["entry"] == 2 for d in deals)
            source_mode = "mixed" if has_reversal else ("system" if magic == 260904 else "manual")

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

            amount = _initial_risk(con, pos_id) if can_link and not has_reversal else None
            payload["risk_evidence_status"] = "UNAVAILABLE"
            if amount is not None:
                payload["initial_risk_amount"] = amount
                payload["risk_evidence_status"] = "LINKED"
            con.execute(
                """INSERT INTO trades(
                    symbol, source_mode, open_time, close_time, entry_price, exit_price,
                    volume, gross_pnl, commission, swap, net_pnl, mt5_position_id, payload_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(mt5_position_id) DO UPDATE SET
                    source_mode=excluded.source_mode,open_time=excluded.open_time,close_time=excluded.close_time,
                    entry_price=excluded.entry_price,exit_price=excluded.exit_price,
                    volume=excluded.volume,gross_pnl=excluded.gross_pnl,
                    commission=excluded.commission,swap=excluded.swap,net_pnl=excluded.net_pnl,
                    payload_json=excluded.payload_json""",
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
                ),
            )
            synced += 1

    return synced
