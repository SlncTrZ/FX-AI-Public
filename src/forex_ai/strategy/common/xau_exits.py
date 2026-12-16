"""Gold package exit geometry, evaluated on closed decision bars only."""
from collections.abc import Mapping
from dataclasses import replace
from datetime import timedelta
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal
from itertools import pairwise

from forex_ai.strategy.contracts import DecisionEvidence, MarketSnapshot, StrategyResult

LIMIT = Decimal(12)  # exclusive, USD per ounce, not account PnL
ATR_PERIOD = 14
SWING_BUFFER = Decimal('0.1')


def _grid(price: Decimal, step: Decimal, up: bool) -> Decimal:
    if not step:
        return price
    return (price / step).to_integral_value(rounding=ROUND_CEILING if up else ROUND_FLOOR) * step


def plan_gold_exit(snapshot: MarketSnapshot, raw: StrategyResult, *, swing_bars: int) -> StrategyResult:
    """Keep valid native geometry. Zero swing_bars means a non-substitutable stop."""
    c = raw.candidate
    if c is None:
        return raw
    buy = c.side == 'BUY'
    sign = Decimal(1 if buy else -1)
    entry, stop, target = (Decimal(str(v)) for v in (c.reference_entry, c.stop_loss, c.take_profit))
    if not all(x.is_finite() and x > 0 for x in (entry, stop, target)):
        return StrategyResult.no_setup('INVALID_EXECUTION_GEOMETRY')
    risk = sign * (entry - stop)
    reward = sign * (target - entry)
    if min(risk, reward) <= 0:
        return StrategyResult.no_setup('INVALID_EXECUTION_GEOMETRY')
    contract = snapshot.context.get('contract')
    get = contract.get if isinstance(contract, Mapping) else lambda k: getattr(contract, k, None)
    point = Decimal(str(get('point') or 0))
    step = Decimal(str(get('trade_tick_size') or point))
    levels = [Decimal(str(get(k) or 0)) for k in ('trade_stops_level', 'trade_freeze_level')]
    if any(not x.is_finite() or x < 0 for x in (step, point, *levels)) or (max(levels) and not point):
        return StrategyResult.no_setup('INVALID_SYMBOL_SPEC')
    spread = Decimal(str(snapshot.ask)) - Decimal(str(snapshot.bid))
    floor = max(levels) * point + spread
    if risk < floor:
        return StrategyResult.no_setup('XAU_STOP_BELOW_BROKER_FLOOR')
    grid_entry = _grid(entry, step, buy)
    if sign * (grid_entry - _grid(stop, step, not buy)) < LIMIT:
        return raw
    frame = snapshot.timeframes.get(c.decision_timeframe or 'M15')
    if not swing_bars or frame is None or len(frame.closed_bars) < max(swing_bars, ATR_PERIOD + 1):
        return StrategyResult.no_setup('XAU_STOP_STRUCTURE_TOO_WIDE', {'original_distance': float(risk)})
    bars = frame.closed_bars
    if bars[-1].time_utc + timedelta(minutes=15) > min(snapshot.captured_at_utc, c.generated_at_utc):
        return StrategyResult.no_setup('XAU_EXIT_BAR_NOT_CLOSED')
    # True range includes gaps. The buffer must clear both spread and local noise.
    history = bars[-ATR_PERIOD-1:]
    ranges = [max(bar.high, prev.close) - min(bar.low, prev.close) for prev, bar in pairwise(history)]
    atr = Decimal(str(sum(ranges) / ATR_PERIOD))
    swing = bars[-swing_bars:]
    anchor = Decimal(str(min(b.low for b in swing) if buy else max(b.high for b in swing)))
    buffer = max(step, spread, atr * SWING_BUFFER)
    new_stop = _grid(anchor - sign * buffer, step, not buy)
    distance = sign * (entry - new_stop)
    if (new_stop <= 0 or distance <= buffer or sign * (grid_entry - new_stop) >= LIMIT
            or distance < floor):
        return StrategyResult.no_setup('XAU_STOP_STRUCTURE_TOO_WIDE', {
            'original_distance': float(risk), 'swing_distance': float(distance), 'atr': float(atr)})
    # Do not extrapolate an old, wide risk multiple into an unrealistic target.
    # Bound the revised target by the recent range, retaining at least one R.
    span = Decimal(str(max(b.high for b in history) - min(b.low for b in history)))
    move = min(distance * reward / risk, max(distance, span))
    new_target = _grid(entry + sign * move, step, not buy)
    if new_target <= 0 or sign * (new_target - grid_entry) <= 0:
        return StrategyResult.no_setup('INVALID_EXECUTION_GEOMETRY')
    values = dict(raw.evidence.values)
    values.update(stop=float(new_stop), target=float(new_target), risk=float(distance),
                  target_r=float(abs(new_target - entry) / distance), exit_anchor=float(anchor),
                  exit_atr=float(atr), exit_swing_bars=swing_bars,
                  original_stop=float(stop), original_target=float(target))
    for key, amount in [('stop_gap', distance), ('target_rr', values['target_r'])]:
        if key in values:
            values[key] = float(amount)
    evidence = DecisionEvidence((*raw.evidence.reason_codes, 'XAU_SWING_EXIT'), values)
    invalidation = raw.invalidation
    if invalidation is not None and invalidation.price == c.stop_loss:
        invalidation = replace(invalidation, price=float(new_stop))
    candidate = replace(c, stop_loss=float(new_stop), take_profit=float(new_target),
                        evidence_hash=evidence.evidence_hash)
    return StrategyResult.from_candidate(candidate, evidence, invalidation)
