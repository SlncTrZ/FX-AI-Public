"""Positive, account-bound proof of net PnL for one closed strategy position."""
from __future__ import annotations

import json
import math
import sqlite3
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, InvalidOperation

from forex_ai.mt5.contracts import BrokerState
from forex_ai.risk.account_hwm import _interval_covers


@dataclass(frozen=True)
class ClosedPositionPnl:
    instance_id: str
    position_id: int
    closed_at_msc: int
    net_pnl_account_currency: Decimal
    deal_tickets: tuple[int, ...]


@dataclass(frozen=True)
class InstanceClosedHistory:
    instance_id: str
    status: str  # "AVAILABLE" | "UNAVAILABLE"
    reason: str | None
    consecutive_losses: int | None
    realized_net_pnl: Decimal | None
    closed_positions: tuple[ClosedPositionPnl, ...] = ()


_TERMINAL_ORDER_STATES = frozenset({2, 5, 6})


def _order_remainder_terminated(con: sqlite3.Connection, broker: BrokerState, *, order_ticket: int,
                                symbol: str, dispatched_at: datetime | None = None) -> bool:
    """Require an account-scoped terminal observation effective by capture."""
    if not con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='mt5_account_orders_v1'").fetchone():
        return False
    account = broker.account
    row = con.execute(
        "SELECT state,time_done FROM mt5_account_orders_v1 "
        "WHERE login=? AND server=? AND currency=? AND ticket=? AND symbol=?",
        (account.login, account.server, account.currency, order_ticket, symbol),
    ).fetchone()
    # The source is second-resolution. A terminal event in capture's own
    # second is ambiguous, so wait for the next capture rather than release.
    return bool(row and row[0] in _TERMINAL_ORDER_STATES
                and row[1] < int(account.captured_at_utc.timestamp())
                and (dispatched_at is None or row[1] >= math.floor(dispatched_at.timestamp())))


def prove_closed_position_pnl(
    con: sqlite3.Connection, broker: BrokerState, *, intent_id: str,
) -> ClosedPositionPnl | None:
    """Return one proved closure, never a statement about ledger completeness.

    Supports full approved lots, changed position tickets (when opening deals
    verify the exact order->position transition), and partial fills whose
    remainder is proven terminated in order history.
    """
    account = broker.account
    identity = (account.login, account.server, account.currency)
    receipt = con.execute(
        """SELECT d.timestamp_utc, d.risk_result_json, r.payload_json,
                  i.candidate_id, i.symbol, i.side, i.volume, i.filled_volume,
                  i.broker_order_ticket, i.broker_position_ticket, r.volume AS reserved_volume,
                  r.broker_order_ticket AS reserved_order, r.broker_position_ticket AS reserved_position
           FROM execution_fill_risk_dispatch_v1 d
           JOIN order_intents_v1 i ON i.intent_id=d.intent_id
           JOIN risk_reservations_v1 r ON r.reservation_id=d.reservation_id
             AND r.account_fingerprint=d.account_fingerprint AND r.account_currency=?
             AND r.candidate_id=i.candidate_id AND r.broker_symbol=i.symbol AND r.side=i.side
           WHERE d.account_fingerprint=? AND d.intent_id=?""",
        (account.currency, account.identity_fingerprint, intent_id),
    ).fetchone()
    if receipt is None:
        return None
    order = receipt['broker_order_ticket']
    position = receipt['broker_position_ticket']
    if (not order or not position
            or receipt['reserved_order'] not in (None, order)
            or receipt['reserved_position'] not in (None, position)
            or any(p.ticket in (position, order) or p.identifier in (position, order) for p in broker.positions)
            or any(o.ticket == order for o in broker.pending_orders)):
        return None
    competing = con.execute(
        """SELECT 1 FROM execution_fill_risk_dispatch_v1 d
           JOIN order_intents_v1 i ON i.intent_id=d.intent_id
           JOIN risk_reservations_v1 r ON r.reservation_id=d.reservation_id
           WHERE d.account_fingerprint=? AND d.intent_id<>?
             AND (i.broker_order_ticket=? OR i.broker_position_ticket=?
                  OR r.broker_order_ticket=? OR r.broker_position_ticket=?) LIMIT 1""",
        (account.identity_fingerprint, intent_id, order, position, order, position),
    ).fetchone()
    if competing:
        return None
    try:
        payload = json.loads(receipt['payload_json'])
        approval = json.loads(receipt['risk_result_json'])
        instance = payload['resolved_instance_id']
        metadata_instance = payload.get('metadata', {}).get('instance_id')
        approved = Decimal(str(approval['normalized_volume']))
        filled_vol = Decimal(str(receipt['filled_volume']))
        dispatched = datetime.fromisoformat(receipt['timestamp_utc'])
        captured = account.captured_at_utc
        if (not isinstance(instance, str) or not instance.strip() or instance != instance.strip()
                or metadata_instance not in (None, instance) or dispatched.tzinfo is None
                or dispatched >= captured or not approved.is_finite() or approved <= 0
                or not filled_vol.is_finite() or filled_vol <= 0 or filled_vol > approved
                or approved != Decimal(receipt['volume']) or approved != Decimal(receipt['reserved_volume'])
                or approval['candidate_id'] != receipt['candidate_id']
                or approval['side'] != receipt['side'] or approval['normalized_symbol'] != receipt['symbol']):
            return None
        if filled_vol < approved and not _order_remainder_terminated(
            con, broker, order_ticket=order, symbol=receipt['symbol'], dispatched_at=dispatched
        ):
            return None
        start = dispatched.timestamp()
        end = captured.timestamp()
        # Intervals store whole seconds; the end must cover the capture's
        # fractional second, not just its floor.
        if not _interval_covers(con, identity, math.floor(start), math.ceil(end)):
            return None
        rows = con.execute(
            """SELECT ticket, order_ticket, position_id, symbol, type, entry, volume,
                      profit, commission, swap, fee, COALESCE(NULLIF(time_msc, 0), time*1000) AS at_msc
               FROM mt5_account_deals WHERE login=? AND server=? AND currency=? AND time<=?
                 AND (position_id=? OR order_ticket=?) ORDER BY at_msc, ticket""",
            (*identity, int(end), position, order),
        )
        entered = remaining = net = Decimal(0)
        tickets = []
        closed_at = None
        entry_type = 0 if receipt['side'] == 'BUY' else 1
        for row in rows:
            at = row['at_msc']
            if at > int(end * 1000):
                continue
            if (at < start * 1000 or row['position_id'] != position
                    or row['symbol'] != receipt['symbol'] or closed_at is not None):
                return None
            volume = Decimal(str(row['volume']))
            amounts = tuple(Decimal(str(row[key])) for key in ('profit', 'commission', 'swap', 'fee'))
            if not volume.is_finite() or volume <= 0 or not all(v.is_finite() for v in amounts):
                return None
            if row['entry'] == 0 and row['order_ticket'] == order and row['type'] == entry_type:
                entered += volume
                remaining += volume
            elif (row['entry'] == 1 and row['type'] == 1 - entry_type
                    and row['order_ticket'] and row['order_ticket'] != order and volume <= remaining):
                remaining -= volume
                if remaining == 0:
                    closed_at = at
            else:
                return None
            tickets.append(row['ticket'])
            net += sum(amounts, Decimal(0))
        if closed_at is None or entered != filled_vol or remaining != 0:
            return None
        return ClosedPositionPnl(instance, position, closed_at, net, tuple(tickets))
    except (AttributeError, InvalidOperation, KeyError, TypeError, ValueError):
        return None


def prove_instance_closed_history(
    con: sqlite3.Connection, broker: BrokerState, *, instance_id: str,
) -> InstanceClosedHistory:
    """Verify instance-wide closed-position completeness and derive trailing loss streak.

    Fails closed (status='UNAVAILABLE', consecutive_losses=None) if any
    dispatched or active intent for this instance is unresolved (UNKNOWN /
    SEND_STARTED) or cannot be positively proved closed through exact capture.
    """
    clean_id = str(instance_id or "").strip()
    if not clean_id or broker is None or broker.account is None:
        return InstanceClosedHistory(clean_id, "UNAVAILABLE", "INSTANCE_HISTORY_IDENTITY_MISSING", None, None)

    account_fp = broker.account.identity_fingerprint
    required_tables = {"execution_fill_risk_dispatch_v1", "order_intents_v1", "risk_reservations_v1"}
    present = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
    if not required_tables <= present:
        return InstanceClosedHistory(clean_id, "UNAVAILABLE", "INSTANCE_HISTORY_TABLES_MISSING", None, None)

    unresolved_rows = con.execute(
        """SELECT i.intent_id, i.state, r.payload_json
           FROM order_intents_v1 i
           JOIN risk_reservations_v1 r ON r.candidate_id=i.candidate_id AND r.account_fingerprint=?
           WHERE i.state IN ('SEND_STARTED', 'UNKNOWN')""",
        (account_fp,),
    ).fetchall()
    for row in unresolved_rows:
        try:
            p = json.loads(row["payload_json"] or "{}")
        except (TypeError, ValueError):
            return InstanceClosedHistory(clean_id, "UNAVAILABLE", "INSTANCE_PAYLOAD_INVALID", None, None)
        if p.get("resolved_instance_id") == clean_id or p.get("metadata", {}).get("instance_id") == clean_id:
            return InstanceClosedHistory(clean_id, "UNAVAILABLE", "UNRESOLVED_INSTANCE_INTENT", None, None)

    dispatched_rows = con.execute(
        """SELECT d.intent_id, i.state, i.broker_order_ticket, i.broker_position_ticket,
                  r.payload_json
           FROM execution_fill_risk_dispatch_v1 d
           JOIN order_intents_v1 i ON i.intent_id=d.intent_id
           JOIN risk_reservations_v1 r ON r.reservation_id=d.reservation_id
             AND r.account_fingerprint=d.account_fingerprint
           WHERE d.account_fingerprint=?
           ORDER BY d.timestamp_utc, d.intent_id""",
        (account_fp,),
    ).fetchall()

    live_orders = {o.ticket for o in (broker.pending_orders or ())}
    live_positions = set()
    for pos in (broker.positions or ()):
        live_positions.add(pos.ticket)
        if pos.identifier is not None:
            live_positions.add(pos.identifier)

    proved: list[ClosedPositionPnl] = []
    for row in dispatched_rows:
        try:
            p = json.loads(row["payload_json"] or "{}")
        except (TypeError, ValueError):
            return InstanceClosedHistory(clean_id, "UNAVAILABLE", "INSTANCE_PAYLOAD_INVALID", None, None)
        resolved = p.get("resolved_instance_id")
        meta_inst = p.get("metadata", {}).get("instance_id")
        if resolved != clean_id and meta_inst != clean_id:
            continue
        if row["state"] in ("REJECTED", "CANCELLED"):
            continue
        order_tk = row["broker_order_ticket"]
        pos_tk = row["broker_position_ticket"]
        if (order_tk and order_tk in live_orders) or (pos_tk and pos_tk in live_positions):
            continue
        proof = prove_closed_position_pnl(con, broker, intent_id=str(row["intent_id"]))
        if proof is None:
            return InstanceClosedHistory(clean_id, "UNAVAILABLE", "CLOSED_POSITION_PROOF_INCOMPLETE", None, None)
        proved.append(proof)

    proved.sort(key=lambda item: (item.closed_at_msc, item.position_id))
    streak = 0
    for item in reversed(proved):
        if item.net_pnl_account_currency < 0:
            streak += 1
        else:
            break
    total_net = sum((item.net_pnl_account_currency for item in proved), Decimal("0"))
    return InstanceClosedHistory(
        instance_id=clean_id,
        status="AVAILABLE",
        reason=None,
        consecutive_losses=streak,
        realized_net_pnl=total_net,
        closed_positions=tuple(proved),
    )
