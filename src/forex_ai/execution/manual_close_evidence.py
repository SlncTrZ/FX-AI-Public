"""Conservative readback classification for an attributed manual close ACK.
Wing: code | Topic: manual-watchdog | Updated: 2026-11-21 15:17
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime
from decimal import Decimal, InvalidOperation
from typing import Any


def assess_close_evidence(
    *, account_fingerprint: str, observed_account_fingerprint: str,
    ticket: int, symbol: str, volume: str, close_order_ticket: int | None,
    positions: Sequence[Mapping[str, Any]], deals: Sequence[Mapping[str, Any]],
    history_complete: bool, claim_time_utc: datetime,
    position_identifier: int | None = None,
) -> str:
    """Return CLOSED_VERIFIED only with complete, unique, order-linked exits.

    This never authorizes a retry. UNKNOWN sends lacking a trusted order ID stay
    UNVERIFIED even if the position disappears from a later broker snapshot.
    """
    if (not account_fingerprint or observed_account_fingerprint != account_fingerprint
            or ticket <= 0 or not symbol or not close_order_ticket
            or claim_time_utc.tzinfo is None or not history_complete):
        return "UNVERIFIED"
    try:
        expected = Decimal(volume)
        if not expected.is_finite() or expected <= 0:
            return "UNVERIFIED"
        for row in positions:
            if (int(row["ticket"]) == ticket or (position_identifier is not None
                    and int(row["identifier"]) == position_identifier)):
                return "PARTIAL_OR_OPEN"
        matched: dict[int, Decimal] = {}
        for row in deals:
            if int(row["position_id"]) != (position_identifier or ticket):
                continue
            # A broker's history window can include the opening ENTRY_IN
            # deal even though only EXIT_OUT deals may prove a close.
            entry = int(row["entry"])
            if entry == 0:
                continue
            if (entry != 1 or str(row["symbol"]) != symbol
                    or int(row["order"]) != close_order_ticket
                    or int(row["time_msc"]) < int(claim_time_utc.timestamp() * 1000)):
                return "UNVERIFIED"
            deal_id = int(row["ticket"])
            amount = Decimal(str(row["volume"]))
            if deal_id <= 0 or not amount.is_finite() or amount <= 0 or deal_id in matched:
                return "UNVERIFIED"
            matched[deal_id] = amount
        if matched and sum(matched.values(), Decimal(0)) == expected:
            return "CLOSED_VERIFIED"
    except (KeyError, TypeError, ValueError, OverflowError, InvalidOperation):
        pass
    return "UNVERIFIED"
