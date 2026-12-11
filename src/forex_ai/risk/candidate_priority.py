"""Comparable decision-time scores for portfolio admission and dispatch."""

from decimal import Decimal, InvalidOperation

from forex_ai.market.data_clock import TIMEFRAME_MINUTES

D = Decimal
NEUTRAL_SCORE = D(50)
MAX_STEWARD_DELTA = D(15)
AGREEMENT_BONUS = D(3)
CONFLICT_MARGIN = D(5)
SCORE_RESOLUTION = D('0.000001')


def normalized_score(value: object, *, maximum: int) -> Decimal | None:
    try:
        score = D(str(value))
    except InvalidOperation:
        return None
    if not score.is_finite() or not 0 <= score <= maximum:
        return None
    return score * 100 / maximum


def composite_score(strategy_score: object, confluence_score: object, delta: Decimal) -> Decimal:
    quality = normalized_score(strategy_score, maximum=1)
    if quality is None:
        quality = normalized_score(confluence_score, maximum=100)
    if quality is None:
        quality = NEUTRAL_SCORE
    adjustment = max(-MAX_STEWARD_DELTA, min(MAX_STEWARD_DELTA, delta)) if delta.is_finite() else D(0)
    return (NEUTRAL_SCORE + (quality - NEUTRAL_SCORE) / 5 + adjustment).quantize(SCORE_RESOLUTION)


def timeframe_priority(timeframe: str) -> int:
    return TIMEFRAME_MINUTES.get(timeframe, 0)


def arbitration_score(score: Decimal, timeframe: str) -> Decimal:
    # The arbiter's pinned scalar score contract is unchanged. This offset is
    # strictly smaller than one score increment, so it only breaks exact ties.
    return score + SCORE_RESOLUTION * timeframe_priority(timeframe) / (max(TIMEFRAME_MINUTES.values()) + 1)
