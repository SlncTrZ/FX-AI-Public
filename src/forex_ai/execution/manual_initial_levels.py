"""Pure Decimal planner for manual initial SL/TP attachment.

Wing: code | Topic: manual-initial-levels | Updated: 2026-12-17 14:25

The planner has no broker side effects. ``loss_at(stop_price)`` is supplied by
the caller and must return the positive all-in account-money loss (actual lot,
fees, slippage) for that stop. Existing levels are validated and preserved
exactly; only a zero side is planned. Missing SL uses a bounded binary search
over broker-aligned grid stops whose loss is <= 0.5 * risk_per_trade. Missing
TP is always 2R of the original entry-to-stop distance.
"""
from __future__ import annotations

from collections.abc import Callable
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal, localcontext

_PRECISION = 80
_MAX_EXPANSION_STEPS = 64


def _finite(name: str, value: Decimal) -> Decimal:
    if not isinstance(value, Decimal) or not value.is_finite():
        raise ValueError(f"{name} must be a finite Decimal")
    return value


def _positive(name: str, value: Decimal) -> Decimal:
    value = _finite(name, value)
    if value <= 0:
        raise ValueError(f"{name} must be positive")
    return value


def _non_negative(name: str, value: Decimal) -> Decimal:
    value = _finite(name, value)
    if value < 0:
        raise ValueError(f"{name} must be non-negative")
    return value


def _units(value: Decimal, step: Decimal, rounding: str) -> int:
    """Convert a finite positive price to an exact grid index."""
    with localcontext() as ctx:
        ctx.prec = _PRECISION
        quotient = value / step
        return int(quotient.to_integral_value(rounding=rounding))


def _grid_price(units: int, step: Decimal) -> Decimal:
    if units <= 0:
        raise ValueError("grid stop must stay positive")
    with localcontext() as ctx:
        ctx.prec = max(_PRECISION, len(str(units)) + len(step.as_tuple().digits) + 8)
        price = step * units
    if not price.is_finite() or price <= 0:
        raise ValueError("grid stop is not finite positive")
    return price


def _aligned(name: str, price: Decimal, step: Decimal) -> None:
    with localcontext() as ctx:
        ctx.prec = _PRECISION
        quotient = price / step
        if quotient != quotient.to_integral_value():
            raise ValueError(f"{name} is not aligned to broker step")


def _check_existing_sl(*, buy: bool, entry: Decimal, sl: Decimal, bid: Decimal,
                       ask: Decimal, step: Decimal, min_distance: Decimal) -> None:
    _aligned("sl", sl, step)
    current = bid if buy else ask
    if buy:
        if not sl < entry:
            raise ValueError("buy SL must be below original entry")
        if not (sl < current and current - sl >= min_distance):
            raise ValueError("buy SL is overrun or too close to market")
    else:
        if not sl > entry:
            raise ValueError("sell SL must be above original entry")
        if not (sl > current and sl - current >= min_distance):
            raise ValueError("sell SL is overrun or too close to market")


def _check_tp(*, buy: bool, entry: Decimal, tp: Decimal, bid: Decimal,
              ask: Decimal, step: Decimal, min_distance: Decimal) -> None:
    _aligned("tp", tp, step)
    current = bid if buy else ask
    if buy:
        if not tp > entry:
            raise ValueError("buy TP must be above original entry")
        if not (tp > current and tp - current >= min_distance):
            raise ValueError("buy TP is overrun or too close to market")
    else:
        if not tp < entry:
            raise ValueError("sell TP must be below original entry")
        if not (tp < current and current - tp >= min_distance):
            raise ValueError("sell TP is overrun or too close to market")


def _search_sl(*, buy: bool, entry: Decimal, bid: Decimal, ask: Decimal,
               step: Decimal, min_distance: Decimal,
               risk_per_trade: Decimal, loss_at: Callable[[Decimal], Decimal]) -> Decimal:
    if not callable(loss_at):
        raise TypeError("loss_at must be callable")
    risk_per_trade = _positive("risk_per_trade", risk_per_trade)
    with localcontext() as ctx:
        ctx.prec = _PRECISION
        max_loss = risk_per_trade / Decimal(2)

    cache: dict[Decimal, Decimal] = {}

    def loss(price: Decimal) -> Decimal:
        if price in cache:
            return cache[price]
        try:
            result = loss_at(price)
        except Exception as exc:
            raise ValueError("loss_at unavailable") from exc
        if not isinstance(result, Decimal) or not result.is_finite() or result <= 0:
            raise ValueError("loss_at must return a finite positive Decimal")
        cache[price] = result
        return result

    if buy:
        # SL grid must be below entry, below bid, and at least min_distance
        # below the executable bid price.
        upper = bid - min_distance
        if upper <= 0:
            raise ValueError("no valid buy stop grid")
        hi = min(
            _units(upper, step, ROUND_FLOOR),
            _units(bid, step, ROUND_CEILING) - 1,
            _units(entry, step, ROUND_CEILING) - 1,
        )
        if hi < 1:
            raise ValueError("no valid buy stop grid")
        if loss(_grid_price(hi, step)) > max_loss:
            raise ValueError("risk budget cannot fund a valid buy stop")
        # Bounded binary search for the furthest (lowest) valid grid stop.
        # Index 0 is a sentinel; hi is the known-valid nearest bound. Do not
        # probe extreme low grid prices eagerly: loss_at may reject an exit
        # at/below zero even though the risk budget makes it irrelevant.
        low, high = 0, hi
        while high - low > 1:
            mid = (low + high) // 2
            if loss(_grid_price(mid, step)) <= max_loss:
                high = mid
            else:
                low = mid
        return _grid_price(high, step)

    # SELL: SL grid must be above entry, above ask, and at least min_distance
    # above the executable ask price.
    lower = ask + min_distance
    lo = max(
        1,
        _units(lower, step, ROUND_CEILING),
        _units(ask, step, ROUND_FLOOR) + 1,
        _units(entry, step, ROUND_FLOOR) + 1,
    )
    if loss(_grid_price(lo, step)) > max_loss:
        raise ValueError("risk budget cannot fund a valid sell stop")
    # Exponential bracketing followed by binary search keeps broker calls
    # logarithmic even though the profitable side of a sell stop is unbounded.
    good = lo
    delta = 1
    bad: int | None = None
    for _ in range(_MAX_EXPANSION_STEPS):
        probe = lo + delta
        if loss(_grid_price(probe, step)) > max_loss:
            bad = probe
            break
        good = probe
        delta *= 2
    if bad is None:
        raise ValueError("unable to bound sell stop within risk budget")
    while bad - good > 1:
        mid = (good + bad) // 2
        if loss(_grid_price(mid, step)) <= max_loss:
            good = mid
        else:
            bad = mid
    return _grid_price(good, step)


def _two_r_tp(*, buy: bool, entry: Decimal, sl: Decimal) -> Decimal:
    with localcontext() as ctx:
        ctx.prec = _PRECISION
        risk = entry - sl if buy else sl - entry
        if risk <= 0:
            raise ValueError("stop does not define protective original risk")
        tp = entry + Decimal(2) * risk if buy else entry - Decimal(2) * risk
    if not tp.is_finite() or tp <= 0:
        raise ValueError("2R target is not finite positive")
    return tp


def _plan(*, buy: bool, entry: Decimal, sl: Decimal, tp: Decimal,
          bid: Decimal, ask: Decimal, step: Decimal, min_distance: Decimal,
          risk_per_trade: Decimal, loss_at: Callable[[Decimal], Decimal],
          ) -> tuple[Decimal, Decimal]:
    if not isinstance(buy, bool):
        raise TypeError("buy must be a bool")
    entry = _positive("entry", entry)
    sl = _non_negative("sl", sl)
    tp = _non_negative("tp", tp)
    bid = _positive("bid", bid)
    ask = _positive("ask", ask)
    if bid > ask:
        raise ValueError("bid must not exceed ask")
    step = _positive("step", step)
    min_distance = _non_negative("min_distance", min_distance)
    risk_per_trade = _non_negative("risk_per_trade", risk_per_trade)

    if sl == 0:
        if tp > 0:
            _check_tp(buy=buy, entry=entry, tp=tp, bid=bid, ask=ask,
                      step=step, min_distance=min_distance)
        new_sl = _search_sl(
            buy=buy, entry=entry, bid=bid, ask=ask, step=step,
            min_distance=min_distance, risk_per_trade=risk_per_trade,
            loss_at=loss_at,
        )
        if tp > 0:
            return new_sl, tp
        new_tp = _two_r_tp(buy=buy, entry=entry, sl=new_sl)
        _check_tp(buy=buy, entry=entry, tp=new_tp, bid=bid, ask=ask,
                  step=step, min_distance=min_distance)
        return new_sl, new_tp

    _check_existing_sl(buy=buy, entry=entry, sl=sl, bid=bid, ask=ask,
                       step=step, min_distance=min_distance)
    if tp > 0:
        _check_tp(buy=buy, entry=entry, tp=tp, bid=bid, ask=ask,
                  step=step, min_distance=min_distance)
        return sl, tp
    new_tp = _two_r_tp(buy=buy, entry=entry, sl=sl)
    _check_tp(buy=buy, entry=entry, tp=new_tp, bid=bid, ask=ask,
              step=step, min_distance=min_distance)
    return sl, new_tp


def plan_levels(
    *,
    buy: bool,
    entry: Decimal,
    sl: Decimal,
    tp: Decimal,
    bid: Decimal,
    ask: Decimal,
    step: Decimal,
    min_distance: Decimal,
    risk_per_trade: Decimal,
    loss_at: Callable[[Decimal], Decimal],
) -> tuple[Decimal, Decimal]:
    """Return broker-valid ``(sl, tp)`` preserving any existing side exactly.

    ``sl=0`` / ``tp=0`` are missing-level sentinels. ``loss_at`` is called only
    while searching a missing SL and receives grid-aligned prices. Any invalid,
    wrong-side, overrun, too-close, unaligned, over-budget or unknown input
    raises ``ValueError``; no partial plan is returned.
    """
    try:
        return _plan(
            buy=buy, entry=entry, sl=sl, tp=tp, bid=bid, ask=ask, step=step,
            min_distance=min_distance, risk_per_trade=risk_per_trade,
            loss_at=loss_at,
        )
    except ValueError:
        raise
    except (ArithmeticError, TypeError) as exc:
        raise ValueError("invalid manual initial levels plan") from exc
