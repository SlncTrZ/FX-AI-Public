"""Manual trade watchdog — immediate protection for unowned positions (F10).

Owner policy V2 (2026-12-17):
  * After the group grace, the dedicated coordinator attempts missing SL/TP
    before using the fallback close. This legacy planner has no risk calculator.
  * A manual position that carries SL/TP is managed:
      - no breakeven move at +0.5R,
      - from +0.8R of the immutable original risk R, trail to 0.15R behind
        the executable side price for supported XAU/BTC symbols, BUY and SELL,
      - the original entry-to-SL distance R is reused unchanged after the stop
        has moved; an already-trailed stop is never mistaken for original R.
  * Stops only ever tighten; the watchdog never loosens protection or moves TP.

The module is pure: it plans an action from broker state. Order submission
stays with the execution layer and its existing guards.

Updated: 2026-12-17 14:21.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR
from math import isfinite

GRACE_SECONDS = 0.1
# Owner-approved 2026-11-21: detection-to-close-dispatch SLA, independent
# of the new 100 ms manual SL/TP grace period.
CLOSE_DISPATCH_SLA_SECONDS = 1.0
TRAIL_TRIGGER_R = 0.8
TRAIL_OFFSET_R = 0.15
SUPPORTED_MANUAL_SYMBOLS = frozenset(
    {"XAUUSD", "XAUUSDM", "XAUUSDC", "BTCUSD", "BTCUSDM", "BTCUSDC"}
)
_TRAIL_TRIGGER_DECIMAL = Decimal(str(TRAIL_TRIGGER_R))
_TRAIL_OFFSET_DECIMAL = Decimal(str(TRAIL_OFFSET_R))
_WATCHDOG_PRICE_STEP = Decimal("0.001")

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
    # Immutable original entry-to-SL distance R, persisted by the caller.
    # None is accepted only when the current stop has not moved to the
    # protective side, so original R can still be proven from the readback.
    original_r: float | None = None
    # Optional broker price step used to round the trailing target.
    price_step: float | None = None


@dataclass(frozen=True)
class ManualTradeAction:
    action: str
    reason: str
    stop_loss: float | None = None


def trailing_stop_target(
    *,
    symbol: str,
    side: int,
    entry: Decimal,
    original_r: Decimal,
    executable_price: Decimal,
    current_sl: Decimal,
    price_step: Decimal | None = None,
) -> Decimal | None:
    """Pure V2 trailing target shared by the planner and protected manager.

    ``side`` is MT5 style (0 BUY, 1 SELL). Returns None when the symbol/side
    is unsupported, inputs are invalid, progress is below +0.8R of the
    immutable original R, or the candidate fails to tighten ``current_sl``.
    """
    if side not in (0, 1):
        return None
    if str(symbol).strip().upper() not in SUPPORTED_MANUAL_SYMBOLS:
        return None
    numbers = (entry, original_r, executable_price, current_sl)
    if any(not isinstance(value, Decimal) or not value.is_finite() for value in numbers):
        return None
    if original_r <= 0:
        return None
    if price_step is not None and (
        not isinstance(price_step, Decimal)
        or not price_step.is_finite()
        or price_step <= 0
    ):
        return None

    progress = (
        executable_price - entry if side == 0 else entry - executable_price
    )
    if progress < original_r * _TRAIL_TRIGGER_DECIMAL:
        return None
    offset = original_r * _TRAIL_OFFSET_DECIMAL
    candidate = (
        executable_price - offset if side == 0 else executable_price + offset
    )
    candidate = max(entry, candidate) if side == 0 else min(entry, candidate)
    if price_step is not None:
        rounding = ROUND_FLOOR if side == 0 else ROUND_CEILING
        candidate = (
            (candidate / price_step).to_integral_value(rounding=rounding) * price_step
        )
        if side == 0 and candidate < current_sl + price_step:
            return None
        if side == 1 and candidate > current_sl - price_step:
            return None
    else:
        if side == 0 and candidate <= current_sl:
            return None
        if side == 1 and candidate >= current_sl:
            return None
    return candidate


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
    if not all(isfinite(value) for value in (entry, stop, price)):
        return ManualTradeAction(ACTION_HOLD, "MANUAL_PRICE_INVALID")

    if position.side == "BUY":
        side = 0
    elif position.side == "SELL":
        side = 1
    else:
        return ManualTradeAction(ACTION_HOLD, "MANUAL_SIDE_INVALID")

    symbol = str(position.symbol).strip().upper()
    if symbol not in SUPPORTED_MANUAL_SYMBOLS:
        return ManualTradeAction(ACTION_HOLD, "MANUAL_UNSUPPORTED_SYMBOL")

    if position.original_r is not None:
        try:
            original_r = float(position.original_r)
        except (TypeError, ValueError):
            return ManualTradeAction(ACTION_HOLD, "MANUAL_RISK_INVALID")
        if not isfinite(original_r) or original_r <= 0:
            return ManualTradeAction(ACTION_HOLD, "MANUAL_RISK_INVALID")
    else:
        if entry == stop:
            return ManualTradeAction(ACTION_HOLD, "MANUAL_RISK_INVALID")
        if side == 0:
            if stop > entry:
                return ManualTradeAction(ACTION_HOLD, "MANUAL_ORIGINAL_R_UNVERIFIED")
            original_r = entry - stop
        else:
            if stop < entry:
                return ManualTradeAction(ACTION_HOLD, "MANUAL_ORIGINAL_R_UNVERIFIED")
            original_r = stop - entry
        if not isfinite(original_r) or original_r <= 0:
            return ManualTradeAction(ACTION_HOLD, "MANUAL_RISK_INVALID")

    price_step = _WATCHDOG_PRICE_STEP
    if position.price_step is not None:
        try:
            raw_step = float(position.price_step)
        except (TypeError, ValueError):
            return ManualTradeAction(ACTION_HOLD, "MANUAL_PRICE_INVALID")
        if not isfinite(raw_step) or raw_step <= 0:
            return ManualTradeAction(ACTION_HOLD, "MANUAL_PRICE_INVALID")
        price_step = Decimal(str(raw_step))
    target = trailing_stop_target(
        symbol=symbol,
        side=side,
        entry=Decimal(str(entry)),
        original_r=Decimal(str(original_r)),
        executable_price=Decimal(str(price)),
        current_sl=Decimal(str(stop)),
        price_step=price_step,
    )
    if target is not None:
        return ManualTradeAction(
            ACTION_MOVE_STOP, "MANUAL_TRAIL_0_15R", float(target)
        )

    progress = round(price - entry if side == 0 else entry - price, 3)
    trigger = round(TRAIL_TRIGGER_R * original_r, 3)
    if progress < trigger:
        return ManualTradeAction(ACTION_HOLD, "MANUAL_BELOW_TRIGGERS")
    return ManualTradeAction(ACTION_HOLD, "MANUAL_TRAIL_ALREADY_TIGHT")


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
        "trail_trigger_r": TRAIL_TRIGGER_R,
        "trail_offset_r": TRAIL_OFFSET_R,
    }
