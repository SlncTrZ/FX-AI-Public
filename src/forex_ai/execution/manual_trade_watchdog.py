"""Manual trade watchdog — immediate protection for unowned positions (F10).

Owner policy (2026-11-20):
  * A manual position with no SL/TP is close-eligible 0.1s after detection
    (spread/slippage cost is accepted to protect the account).
  * A manual position that carries SL/TP is managed:
      - +0.5R -> stop to breakeven,
      - +0.8R -> trail 1 USD of gold when the original stop was within 4 USD
        of entry, otherwise 2 USD.
  * Stops only ever tighten; the watchdog never loosens protection.

The module is pure: it plans an action from broker state. Order submission
stays with the execution layer and its existing guards.

Updated: 2026-11-20.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

GRACE_SECONDS = 0.1
# Owner-approved 2026-11-21: detection-to-close-dispatch SLA, independent
# of the new 100 ms manual SL/TP grace period.
CLOSE_DISPATCH_SLA_SECONDS = 1.0
BREAKEVEN_TRIGGER_R = 0.5
TRAIL_TRIGGER_R = 0.8
TRAIL_NEAR_DISTANCE_USD = 4.0
TRAIL_NEAR_OFFSET_USD = 1.0
TRAIL_FAR_OFFSET_USD = 2.0

ACTION_HOLD = "HOLD"
ACTION_CLOSE_MARKET = "CLOSE_MARKET"
ACTION_MOVE_STOP = "MOVE_STOP"
ACTION_NOT_APPLICABLE = "NOT_APPLICABLE"


@dataclass(frozen=True)
class WatchdogPosition:
    """Broker-readback position as the execution layer sees it."""

    ticket: str
    symbol: str
    side: str
    entry: float
    stop_loss: float | None
    take_profit: float | None
    opened_at_utc: datetime
    price: float
    strategy_owned: bool = False


@dataclass(frozen=True)
class ManualTradeAction:
    action: str
    reason: str
    stop_loss: float | None = None


def _age_seconds(position: WatchdogPosition, now_utc: datetime) -> float | None:
    opened = position.opened_at_utc
    if opened is None or opened.tzinfo is None or now_utc.tzinfo is None:
        return None
    return (now_utc - opened).total_seconds()


def plan_manual_trade_action(
    position: WatchdogPosition,
    *,
    now_utc: datetime,
) -> ManualTradeAction:
    """Plan the watchdog action for one manual position."""
    if position.strategy_owned:
        return ManualTradeAction(ACTION_NOT_APPLICABLE, "MANUAL_STRATEGY_OWNED")

    if position.stop_loss is None or position.take_profit is None:
        age = _age_seconds(position, now_utc)
        if age is None:
            return ManualTradeAction(ACTION_CLOSE_MARKET, "MANUAL_PROTECTION_UNVERIFIED")
        if age < GRACE_SECONDS:
            return ManualTradeAction(ACTION_HOLD, "MANUAL_GRACE_PERIOD")
        return ManualTradeAction(ACTION_CLOSE_MARKET, "MANUAL_NO_PROTECTION")

    try:
        entry = float(position.entry)
        stop = float(position.stop_loss)
        price = float(position.price)
    except (TypeError, ValueError):
        return ManualTradeAction(ACTION_HOLD, "MANUAL_PRICE_INVALID")

    risk = abs(entry - stop)
    if risk <= 0:
        return ManualTradeAction(ACTION_HOLD, "MANUAL_RISK_INVALID")

    if position.side == "BUY":
        progress = price - entry
    elif position.side == "SELL":
        progress = entry - price
    else:
        return ManualTradeAction(ACTION_HOLD, "MANUAL_SIDE_INVALID")

    # Gold prices carry 3 decimals; round both sides so a float residue
    # (0.8 * 4 == 3.2000000000000006) cannot swallow the trigger.
    progress = round(progress, 3)
    trail_trigger = round(TRAIL_TRIGGER_R * risk, 3)
    breakeven_trigger = round(BREAKEVEN_TRIGGER_R * risk, 3)

    if progress >= trail_trigger:
        offset = (
            TRAIL_NEAR_OFFSET_USD if risk <= TRAIL_NEAR_DISTANCE_USD else TRAIL_FAR_OFFSET_USD
        )
        candidate = price - offset if position.side == "BUY" else price + offset
        candidate = round(candidate, 3)
        improved = candidate > stop if position.side == "BUY" else candidate < stop
        if improved:
            reason = "MANUAL_TRAIL_1USD" if offset == TRAIL_NEAR_OFFSET_USD else "MANUAL_TRAIL_2USD"
            return ManualTradeAction(ACTION_MOVE_STOP, reason, candidate)
        return ManualTradeAction(ACTION_HOLD, "MANUAL_TRAIL_ALREADY_TIGHT")

    if progress >= breakeven_trigger:
        improved = entry > stop if position.side == "BUY" else entry < stop
        if improved:
            return ManualTradeAction(ACTION_MOVE_STOP, "MANUAL_BREAKEVEN", round(entry, 3))
        return ManualTradeAction(ACTION_HOLD, "MANUAL_BREAKEVEN_ALREADY_SET")

    return ManualTradeAction(ACTION_HOLD, "MANUAL_BELOW_TRIGGERS")


def collect_watchdog_actions(
    positions,
    *,
    now_utc: datetime,
) -> tuple[tuple[WatchdogPosition, ManualTradeAction], ...]:
    """Plan actions for every position the watchdog governs.

    Strategy-owned positions are skipped, so the caller may pass the full
    broker position list without pre-filtering.
    """
    planned = []
    for position in positions or ():
        action = plan_manual_trade_action(position, now_utc=now_utc)
        if action.action == ACTION_NOT_APPLICABLE:
            continue
        planned.append((position, action))
    return tuple(planned)


def watchdog_policy() -> dict[str, float]:
    """Machine-readable policy snapshot for docs/dashboards/evidence."""
    return {
        "grace_seconds": GRACE_SECONDS,
        "close_dispatch_sla_seconds": CLOSE_DISPATCH_SLA_SECONDS,
        "breakeven_trigger_r": BREAKEVEN_TRIGGER_R,
        "trail_trigger_r": TRAIL_TRIGGER_R,
        "trail_near_distance_usd": TRAIL_NEAR_DISTANCE_USD,
        "trail_near_offset_usd": TRAIL_NEAR_OFFSET_USD,
        "trail_far_offset_usd": TRAIL_FAR_OFFSET_USD,
    }
