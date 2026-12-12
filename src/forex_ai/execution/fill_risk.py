"""Account-attributed broker-currency proof for the guarded entry readback path.

Wing: execution | Topic: fill_risk | Updated: 2026-12-12 15:22
"""
from __future__ import annotations

import json
import math
from datetime import datetime
from decimal import Decimal as D

from forex_ai.journal.db import session
from forex_ai.risk.reservations import derive_account_fingerprint

# MT5 order states that end an order without leaving any live remainder.
_TERMINAL_ORDER_STATES = frozenset({2, 5, 6})


def _remainder_termination_proven(db_path, *, account_fingerprint, order_ticket, symbol,
                                  dispatched_at, observed_at_utc):
    """Prove the unfilled remainder was terminated inside this account's dispatch window.

    A terminal order observation only counts when its persisted login/server/currency
    fingerprints to the same trusted account, and its broker time_done falls between
    dispatch and the readback capture. Neither generic intent state nor ``last_reason``
    can substitute for this proof. The source is second-resolution: a terminal event in
    the capture's own second is ambiguous and is deferred to the next capture.
    """
    if order_ticket is None:
        return False
    dispatch_epoch = math.floor(dispatched_at.timestamp())
    capture_epoch = math.floor(observed_at_utc.timestamp())
    with session(db_path) as con:
        if not con.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='mt5_account_orders_v1'"
        ).fetchone():
            return False
        rows = con.execute(
            "SELECT login,server,currency,state,time_done FROM mt5_account_orders_v1 "
            "WHERE ticket=? AND symbol=?",
            (order_ticket, symbol),
        ).fetchall()
    for login, server, currency, state, time_done in rows:
        try:
            if derive_account_fingerprint(login, server, currency) != account_fingerprint:
                continue
            terminal_at = int(time_done)
        except (TypeError, ValueError):
            continue
        if state in _TERMINAL_ORDER_STATES and dispatch_epoch <= terminal_at < capture_epoch:
            return True
    return False


def calculate_fill_risk(db_path, *, intent, account_fingerprint, observed_account_fingerprint,
                        observed_at_utc, now_utc, positions, deals, pending_orders,
                        calc_profit):
    """Return loss plus evidence; absence/ambiguity is never zero exposure.

    Prove unnetted entry fills, complete closed/partial exits and ACTIVE pending
    remainder. Exit costs must be explicit; ambiguous netting remains unavailable.
    Five seconds is the existing execution readback freshness envelope.
    """
    evidence = {"state": intent.state.value, "risk_evidence": "BROKER_MONETARY_PROOF_REQUIRED"}
    try:
        if observed_account_fingerprint != account_fingerprint:
            raise ValueError("BROKER_ACCOUNT_MISMATCH")
        if (observed_at_utc is None or observed_at_utc.tzinfo is None or now_utc.tzinfo is None
                or not 0 <= (now_utc-observed_at_utc).total_seconds() <= 5):
            raise ValueError("BROKER_OBSERVATION_TIME_INVALID")
        if positions is None or deals is None or pending_orders is None or not callable(calc_profit):
            raise ValueError("BROKER_EVIDENCE_INCOMPLETE")
        with session(db_path) as con:
            receipt = con.execute("SELECT * FROM execution_fill_risk_dispatch_v1 WHERE "
                "account_fingerprint=? AND intent_id=?", (account_fingerprint,intent.intent_id)).fetchone()
        if receipt is None or observed_at_utc < datetime.fromisoformat(receipt['timestamp_utc']):
            raise ValueError("DISPATCH_RECEIPT_UNAVAILABLE_OR_NEWER")
        policy=json.loads(receipt['risk_result_json'])
        fee=D(str(policy['conservative_fee_per_lot']))
        if not fee.is_finite() or fee < 0:
            raise ValueError("DISPATCH_FEE_INVALID")
        matched=[p for p in positions if p.ticket == intent.broker_position_ticket]
        entries = {}
        exits = {}
        for deal in deals:
            if deal.order != intent.broker_order_ticket and not (
                intent.broker_position_ticket and deal.position_id == intent.broker_position_ticket
            ):
                continue
            previous = entries.get(deal.ticket) or exits.get(deal.ticket)
            if previous is not None and previous != deal:
                raise ValueError("DEAL_EVIDENCE_CONFLICT")
            if deal.entry == 1 and deal.order != intent.broker_order_ticket:
                exits[deal.ticket] = deal
                continue
            if deal.entry != 0 or deal.order != intent.broker_order_ticket:
                raise ValueError("NETTED_OR_EXIT_DEAL_PROOF_UNSUPPORTED")
            entries[deal.ticket] = deal
        realized_loss=D(0)
        exited_volume=sum((D(str(d.volume)) for d in exits.values()),D(0))
        if exits:
            if not entries or len(matched)>1:
                raise ValueError("EXIT_ENTRY_PROOF_REQUIRED")
            for deal in (*entries.values(), *exits.values()):
                if (deal.symbol != intent.symbol or deal.position_id != intent.broker_position_ticket
                        or not datetime.fromisoformat(receipt['timestamp_utc']).timestamp()*1000 <= deal.time_msc <= observed_at_utc.timestamp()*1000):
                    raise ValueError("DEAL_ATTRIBUTION_INVALID")
                costs=(deal.commission,deal.swap,deal.fee)
                if any(value is None for value in costs):
                    raise ValueError("DEAL_COST_EVIDENCE_REQUIRED")
                values=[D(str(value)) for value in (deal.profit,*costs)]
                if not all(value.is_finite() for value in values):
                    raise ValueError("DEAL_COST_EVIDENCE_REQUIRED")
                realized_loss -= sum(values,D(0))
            realized_loss=max(D(0),realized_loss)
        legs=[]
        p=None
        if matched or (entries and not exits):
            if len(matched) != 1 or not entries:
                raise ValueError("OPEN_FILL_PROOF_REQUIRED")
            p=matched[0]
            if p.symbol != intent.symbol or p.side != intent.side:
                raise ValueError("POSITION_ATTRIBUTION_INVALID")
            if any(d.symbol != intent.symbol or d.position_id != p.ticket
                   or not datetime.fromisoformat(receipt['timestamp_utc']).timestamp()*1000 <= d.time_msc <= observed_at_utc.timestamp()*1000
                   for d in entries.values()):
                raise ValueError("DEAL_ATTRIBUTION_INVALID")
            volume=D(str(p.volume))
            if sum((D(str(d.volume)) for d in entries.values()),D(0)) != volume+exited_volume:
                raise ValueError("NETTED_OR_INCOMPLETE_FILL_PROOF")
            entry_volume=sum((D(str(d.volume)) for d in entries.values()),D(0))
            weighted_entry=sum((D(str(d.volume))*D(str(d.price)) for d in entries.values()),D(0))/entry_volume
            if weighted_entry != D(str(p.price_open)):
                raise ValueError("POSITION_DEAL_ENTRY_MISMATCH")
            legs.append((volume,D(str(p.price_open)),D(str(p.sl))))
        pending=[o for o in pending_orders if o.ticket == intent.broker_order_ticket]
        if len(pending)>1:
            raise ValueError("PENDING_REMAINDER_AMBIGUOUS")
        for order in pending:
            if (order.symbol != intent.symbol or order.side != intent.side
                    or order.state not in {0,1,3,7,8,9}):
                raise ValueError("PENDING_ATTRIBUTION_INVALID")
            legs.append((D(str(order.volume_current)),D(str(order.price_open)),D(str(order.sl))))
        if intent.state.value in {"REJECTED", "CANCELLED"} and not matched and not entries and not pending and not exits:
            evidence.update(
                risk_evidence="BROKER_TERMINAL_ZERO_FILL",
                account_fingerprint=account_fingerprint,
                observed_at_utc=observed_at_utc.isoformat(),
                position_ticket=None,
                deal_tickets=[],
                exit_deal_tickets=[],
                realized_loss="0",
                pending_tickets=[],
                conservative_fee_per_lot=str(fee),
            )
            return D(0), evidence
        if exits and sum((D(str(d.volume)) for d in entries.values()),D(0)) != (D(str(p.volume)) if p else D(0))+exited_volume:
            raise ValueError("EXIT_VOLUME_PROOF_INCOMPLETE")
        remainder_ok = sum((leg[0] for leg in legs), D(0)) + exited_volume == intent.volume
        if (not remainder_ok and not pending and entries
                and _remainder_termination_proven(
                    db_path,
                    account_fingerprint=account_fingerprint,
                    order_ticket=intent.broker_order_ticket,
                    symbol=intent.symbol,
                    dispatched_at=datetime.fromisoformat(receipt['timestamp_utc']),
                    observed_at_utc=observed_at_utc)):
            # Partial fill followed by remainder cancellation: entries must account
            # for all filled volume. Only scoped, in-window broker proof releases it.
            entry_total = sum((D(str(d.volume)) for d in entries.values()), D(0))
            remainder_ok = entry_total > 0 and entry_total == (D(str(p.volume)) if p else D(0)) + exited_volume
        if not remainder_ok:
            raise ValueError("REMAINDER_PROOF_INCOMPLETE")
        loss=realized_loss
        for vol,entry,stop in legs:
            if not all(v.is_finite() and v>0 for v in (vol,entry,stop)):
                raise ValueError("BROKER_RISK_INPUT_INVALID")
            raw=calc_profit(intent.side,intent.symbol,vol,entry,stop)
            if raw is None or isinstance(raw,bool):
                raise ValueError("BROKER_PROFIT_UNAVAILABLE")
            pnl=D(str(raw))
            if not pnl.is_finite():
                raise ValueError("BROKER_PROFIT_INVALID")
            loss += max(D(0),-pnl)+fee*vol
        evidence.update(risk_evidence="BROKER_CURRENCY_PROOF", account_fingerprint=account_fingerprint,
                        observed_at_utc=observed_at_utc.isoformat(), position_ticket=p.ticket if p else None,
                        deal_tickets=sorted(entries), exit_deal_tickets=sorted(exits),
                        realized_loss=str(realized_loss), pending_tickets=[o.ticket for o in pending],
                        conservative_fee_per_lot=str(fee))
        return loss,evidence
    except Exception as exc:
        evidence['risk_evidence']=str(exc) if isinstance(exc,(ValueError,KeyError)) else "BROKER_PROFIT_UNAVAILABLE"
        return None,evidence
