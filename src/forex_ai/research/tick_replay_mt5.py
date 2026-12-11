"""Bounded read-only MT5 historical-tick adapter with no silent truncation.

Source is the existing dashboard/ticks.py:read_tick_history (copy_ticks_range).
No order calls, no import-side connection. Calling this DOES read broker history
and requires separately authorized data acquisition/coverage checks.
"""
from __future__ import annotations

from decimal import Decimal, ROUND_HALF_UP
from typing import Any, Iterator

from forex_ai.dashboard.ticks import read_tick_history
from forex_ai.research.tick_replay import HistoricalTick, TickReplayBlocked, SCALE


def _u6(price: object) -> int:
    try:
        decimal = Decimal(str(price))
    except Exception as exc:
        raise TickReplayBlocked("MT5_NONNUMERIC_QUOTE") from exc
    if not decimal.is_finite() or decimal <= 0:
        raise TickReplayBlocked("MT5_INVALID_QUOTE")
    return int((decimal * SCALE).to_integral_value(rounding=ROUND_HALF_UP))


def stream_broker_mt5_ticks(
    client: Any,
    symbol: str,
    start_msc: int,
    end_msc: int,
    *,
    query_window_ms: int = 60_000,
    max_ticks_per_query: int = 4000,
) -> Iterator[HistoricalTick]:
    """Yield [start_msc,end_msc) in native MT5-returned order without truncation.

    Exact-limit results are treated as saturated too. Bisection reaches 1 ms. If even a one-ms
    query is saturated, no API offset is available: fail closed, never drop
    early ticks or dedupe same-ms quotes.
    """
    if (not symbol or type(start_msc) is not int or type(end_msc) is not int or
            end_msc <= start_msc or query_window_ms < 1 or
            max_ticks_per_query < 1):
        raise TickReplayBlocked("INVALID_MT5_RANGE_OR_CHUNK_POLICY")

    def split(lo: int, hi: int) -> Iterator[tuple[int, int, int, int]]:
        """Return source tuple (time_msc,bid_u6,ask_u6,flags)."""
        # Existing helper returns only the last limit rows; total reveals clipping.
        document = read_tick_history(
            client, symbol, lo, hi, limit=max_ticks_per_query,
        )
        if not isinstance(document, dict):
            raise TickReplayBlocked("MT5_TICK_RESPONSE_INVALID")
        total, raw = document.get("total"), document.get("ticks")
        if type(total) is not int or total < 0 or not isinstance(raw, (list, tuple)):
            raise TickReplayBlocked("MT5_TICK_RESPONSE_INVALID")
        if total >= max_ticks_per_query:
            if lo == hi:
                raise TickReplayBlocked("MT5_ONE_MILLISECOND_SATURATED")
            mid = (lo + hi) // 2
            yield from split(lo, mid)
            yield from split(mid + 1, hi)
            return
        if len(raw) != total:
            raise TickReplayBlocked("MT5_TICK_COUNT_RESPONSE_MISMATCH")
        for item in raw:
            if not isinstance(item, (tuple, list)) or len(item) != 4:
                raise TickReplayBlocked("MT5_TICK_SCHEMA_INVALID")
            t, bid, ask, flags = item
            if type(t) is not int or type(flags) is not int:
                raise TickReplayBlocked("MT5_TICK_SCHEMA_INVALID")
            if t < lo or t > hi:
                raise TickReplayBlocked("MT5_RETURNED_TICK_OUTSIDE_REQUEST")
            yield t, _u6(bid), _u6(ask), flags

    sequence = 0
    prior_msc: int | None = None
    for left in range(start_msc, end_msc, query_window_ms):
        right = min(end_msc - 1, left + query_window_ms - 1)
        for t, bid, ask, flags in split(left, right):
            if prior_msc is not None and t < prior_msc:
                raise TickReplayBlocked("MT5_TICK_ORDER_REVERSED")
            yield HistoricalTick(symbol, t, bid, ask, sequence, flags)
            prior_msc = t
            sequence += 1
