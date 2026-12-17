"""Bound a shadow lot proposal by observed fills in one reviewed execution scope."""

from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal


@dataclass(frozen=True, slots=True)
class FillSample:
    scope: str  # account fingerprint, broker symbol, contract revision and session
    fill_id: str
    known_at: datetime
    lots: Decimal
    shortfall_bps: Decimal


def proven_volume(
    samples: Iterable[FillSample],
    *,
    scope: str,
    as_of: datetime,
    window: timedelta,
    max_shortfall_bps: Decimal,
    min_fills: int,
) -> Decimal:
    """Conservative observed bound, not a liquidity guarantee or permission to trade.

    Assess exact observed sizes from smallest to largest, stopping at the first
    insufficient or costly bucket. No interpolation, extrapolation or assumed fills.
    """
    if (
        not scope.strip()
        or as_of.utcoffset() is None
        or window <= timedelta(0)
        or type(min_fills) is not int
        or min_fills < 1
        or not max_shortfall_bps.is_finite()
        or max_shortfall_bps < 0
    ):
        raise ValueError("INVALID_CAPACITY_POLICY")
    seen: dict[str, FillSample] = {}
    grouped: dict[Decimal, list[Decimal]] = defaultdict(list)
    for sample in samples:
        if sample.scope != scope:
            continue
        if sample.known_at.utcoffset() is None:
            raise ValueError("INVALID_FILL_CLOCK")
        if not as_of - window <= sample.known_at <= as_of:
            continue
        if (
            not sample.fill_id.strip()
            or not sample.lots.is_finite()
            or sample.lots <= 0
            or not sample.shortfall_bps.is_finite()
            or sample.shortfall_bps < 0
        ):
            raise ValueError("INVALID_FILL_SAMPLE")
        if sample.fill_id in seen:
            if seen[sample.fill_id] != sample:
                raise ValueError("CONFLICTING_FILL")
            continue
        seen[sample.fill_id] = sample
        grouped[sample.lots].append(sample.shortfall_bps)
    limit = Decimal(0)
    for lots, costs in sorted(grouped.items()):
        if len(costs) < min_fills or max(costs) > max_shortfall_bps:
            break
        limit = lots
    return limit
