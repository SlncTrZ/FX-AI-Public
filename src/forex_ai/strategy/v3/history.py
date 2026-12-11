"""History planner, aggregation, and composite caching for Strategy V3."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable, Dict, Mapping, Sequence, Tuple

from forex_ai.strategy.contracts import Candle, fingerprint


@dataclass(frozen=True)
class HistoryRequirement:
    """Declared history requirement for one strategy instance."""

    instance_id: str
    symbol: str
    timeframe: str
    count: int


def aggregate_history_requirements(
    requirements: Sequence[HistoryRequirement],
) -> Dict[Tuple[str, str], int]:
    """Group history requests by (symbol, timeframe) and calculate the maximum required bar count.

    Example:
      Instances A, B, C need XAUUSD M15 counts [100, 200, 500].
      Output: {('XAUUSD', 'M15'): 500}
    """
    aggregated: Dict[Tuple[str, str], int] = {}
    for req in requirements:
        key = (req.symbol.strip(), req.timeframe.strip())
        current_max = aggregated.get(key, 0)
        if req.count > current_max:
            aggregated[key] = req.count
    return aggregated


def slice_closed_bars(
    bars: Sequence[Candle],
    required_count: int,
) -> Tuple[Candle, ...]:
    """Provide exact immutable slice for an evaluator.

    Raises ValueError if available bars are fewer than required_count.
    """
    if len(bars) < required_count:
        raise ValueError(
            f"INSUFFICIENT_HISTORY_BARS: available {len(bars)} < required {required_count}"
        )
    return tuple(bars[-required_count:])


class CompositeIndicatorCache:
    """Scoped in-process cache for expensive indicator calculations within an evaluation cycle.

    Key: (data_fingerprint, indicator_name, version, kwargs_hash)
    Prevents duplicate calculations across instances sharing timeframe/bars.
    """

    def __init__(self, max_items: int = 1000) -> None:
        self._cache: Dict[Tuple[str, str, str, str], Any] = {}
        self._max_items = max_items

    def get_or_compute(
        self,
        bars: Sequence[Candle],
        indicator_name: str,
        version: str,
        compute_fn: Callable[[], Any],
        **kwargs: Any,
    ) -> Any:
        """Fetch cached indicator value or compute and store it."""
        # Calculate fast fingerprint of closed bar timestamps and closes
        sample_ids = tuple((b.time_utc.isoformat(), b.close) for b in bars)
        data_hash = fingerprint(sample_ids)
        kwargs_hash = fingerprint(kwargs)
        cache_key = (data_hash, indicator_name, version, kwargs_hash)

        if cache_key in self._cache:
            return self._cache[cache_key]

        result = compute_fn()
        if len(self._cache) >= self._max_items:
            self._cache.clear()  # Bounded simple batch invalidation
        self._cache[cache_key] = result
        return result

    def clear(self) -> None:
        """Clear cache at end of evaluation cycle."""
        self._cache.clear()
