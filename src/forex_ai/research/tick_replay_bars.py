"""Causal, bounded, multi-timeframe tick-to-closed-bar event construction.

Research-only. No broker calls, synthetic quotes, historical-data downloads,
portfolio orders or production hooks. As-of features use Bid OHLC and *tick
count* as proxy volume, never exchange trade volume.
"""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Callable, Iterable, Iterator, Mapping

from forex_ai.research.replay import ReplayEvent, _BAR_MINUTES
from forex_ai.research.tick_replay import HistoricalTick, TickReplayBlocked
from forex_ai.strategy.contracts import Candle, MarketSnapshot, TimeframeSnapshot

UTC = timezone.utc
EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
DEFAULT_TIMEFRAMES = ("M5", "M15", "M30", "H1", "H4")
# Supplying a verified historical broker calendar is the ONLY exception.
ClosedMarketProof = Callable[[str, int, int], bool]


def _utc_ms(time_msc: int) -> datetime:
    return EPOCH + timedelta(milliseconds=time_msc)


@dataclass
class _BidBar:
    bucket_msc: int
    open_u6: int
    high_u6: int
    low_u6: int
    close_u6: int
    tick_count: int = 1

    @classmethod
    def new(cls, tick: HistoricalTick, bucket: int) -> "_BidBar":
        return cls(bucket, tick.bid_u6, tick.bid_u6, tick.bid_u6, tick.bid_u6)

    def update(self, tick: HistoricalTick) -> None:
        self.high_u6 = max(self.high_u6, tick.bid_u6)
        self.low_u6 = min(self.low_u6, tick.bid_u6)
        self.close_u6 = tick.bid_u6
        self.tick_count += 1

    def close(self) -> Candle:
        return Candle(
            time_utc=_utc_ms(self.bucket_msc),
            open=self.open_u6 / 1_000_000,
            high=self.high_u6 / 1_000_000,
            low=self.low_u6 / 1_000_000,
            close=self.close_u6 / 1_000_000,
            volume=float(self.tick_count),
        )


class CausalTickBarBuilder:
    """One-symbol bounded OHLCV buffers and first-post-close evaluation clock.

    Tick gaps need a source-specific verified calendar. No weekend heuristic
    and no filling empty buckets from prior prices. The builder's output
    is a causal INPUT to existing evaluators, never a trading simulator.
    """

    def __init__(
        self,
        *,
        symbol: str,
        decision_timeframe: str,
        timeframes: tuple[str, ...] = DEFAULT_TIMEFRAMES,
        history_bars: Mapping[str, int] | None = None,
        required_closed_bars: Mapping[str, int] | None = None,
        max_tick_gap_ms: int = 120_000,
        source_provenance: str,
        verified_closed_market: ClosedMarketProof | None = None,
    ) -> None:
        if (not symbol or not source_provenance or
                decision_timeframe not in timeframes or
                len(set(timeframes)) != len(timeframes) or
                any(tf not in _BAR_MINUTES for tf in timeframes) or
                type(max_tick_gap_ms) is not int or max_tick_gap_ms <= 0):
            raise TickReplayBlocked("INVALID_CAUSAL_BAR_BUILDER_CONFIGURATION")
        limit = dict(history_bars or {})
        minimum = dict(required_closed_bars or {})
        if any(tf not in timeframes for tf in (*limit, *minimum)):
            raise TickReplayBlocked("UNRECOGNIZED_TIMEFRAME_WARMUP")
        self.history_size = {tf: limit.get(tf, 256) for tf in timeframes}
        self.required = {tf: minimum.get(tf, 1) for tf in timeframes}
        if any(type(n) is not int or n < 1 or n > 5000 for n in self.history_size.values()):
            raise TickReplayBlocked("INVALID_BAR_HISTORY_SIZE")
        if any(type(n) is not int or n < 1 or n > self.history_size[tf]
               for tf, n in self.required.items()):
            raise TickReplayBlocked("INSUFFICIENT_CONFIGURED_WARMUP_BUFFER")
        self.symbol = symbol
        self.decision_timeframe = decision_timeframe
        self.timeframes = timeframes
        self.max_tick_gap_ms = max_tick_gap_ms
        self.verified_closed_market = verified_closed_market
        self.source_provenance = source_provenance
        self.active: dict[str, _BidBar] = {}
        self.closed: dict[str, deque[Candle]] = {
            tf: deque(maxlen=self.history_size[tf]) for tf in timeframes
        }
        self.previous: HistoricalTick | None = None
        self.emitted = 0
        self.seen_ticks = 0

    def ingest(self, tick: HistoricalTick) -> ReplayEvent | None:
        if tick.symbol != self.symbol:
            raise TickReplayBlocked("CAUSAL_BUILDER_MIXED_SYMBOL")
        if self.previous is not None:
            before = self.previous
            if (tick.time_msc < before.time_msc or
                    (tick.time_msc == before.time_msc and
                     tick.source_sequence <= before.source_sequence)):
                raise TickReplayBlocked("CAUSAL_BUILDER_TICK_ORDER_INVALID")
            if tick.time_msc - before.time_msc > self.max_tick_gap_ms:
                if (self.verified_closed_market is None or
                        not self.verified_closed_market(self.symbol, before.time_msc, tick.time_msc)):
                    raise TickReplayBlocked("CAUSAL_BUILDER_UNVERIFIED_TICK_GAP")
        self.previous = tick
        self.seen_ticks += 1
        closed_decision_bucket = False
        for tf in self.timeframes:
            step_ms = _BAR_MINUTES[tf] * 60_000
            bucket = (tick.time_msc // step_ms) * step_ms
            bar = self.active.get(tf)
            if bar is None:
                self.active[tf] = _BidBar.new(tick, bucket)
                continue
            if bucket == bar.bucket_msc:
                bar.update(tick)
                continue
            if bucket < bar.bucket_msc:
                raise TickReplayBlocked("CAUSAL_BUILDER_BUCKET_REVERSAL")
            if bucket > bar.bucket_msc + step_ms:
                # May be an approved broker market closure, never manufacture
                # OHLCV for absent intermediate periods.
                if (self.verified_closed_market is None or self.previous is None or
                        not self.verified_closed_market(
                            self.symbol, bar.bucket_msc + step_ms, bucket
                        )):
                    raise TickReplayBlocked("CAUSAL_BUILDER_MISSING_BAR_BUCKET")
            self.closed[tf].append(bar.close())
            self.active[tf] = _BidBar.new(tick, bucket)
            if tf == self.decision_timeframe:
                closed_decision_bucket = True

        if not closed_decision_bucket:
            return None
        if any(len(self.closed[tf]) < self.required[tf] for tf in self.timeframes):
            return None
        clock = _utc_ms(tick.time_msc)
        self.emitted += 1
        spread = (tick.ask_u6 - tick.bid_u6) / 1_000_000
        snapshot = MarketSnapshot(
            symbol=self.symbol,
            captured_at_utc=clock,
            market_time_msc=tick.time_msc,
            bid=tick.bid_u6 / 1_000_000,
            ask=tick.ask_u6 / 1_000_000,
            spread_cost=spread,
            timeframes={
                tf: TimeframeSnapshot(tf, tuple(self.closed[tf]))
                for tf in self.timeframes
            },
            metadata={
                "source": self.source_provenance,
                "indicator_ohlc_price_side": "BID",
                "volume_source": "OBSERVED_TICK_COUNT_PROXY_NOT_EXCHANGE_VOLUME",
                "bar_alignment": "UTC_EPOCH",
                "decision_timeframe": self.decision_timeframe,
            },
        )
        return ReplayEvent(clock_utc=clock, snapshot=snapshot)


def iter_causal_replay_events(
    ticks: Iterable[HistoricalTick],
    *,
    symbol: str,
    decision_timeframe: str,
    timeframes: tuple[str, ...] = DEFAULT_TIMEFRAMES,
    history_bars: Mapping[str, int] | None = None,
    required_closed_bars: Mapping[str, int] | None = None,
    max_tick_gap_ms: int = 120_000,
    source_provenance: str,
    verified_closed_market: ClosedMarketProof | None = None,
) -> Iterator[ReplayEvent]:
    builder = CausalTickBarBuilder(
        symbol=symbol, decision_timeframe=decision_timeframe,
        timeframes=timeframes, history_bars=history_bars,
        required_closed_bars=required_closed_bars,
        max_tick_gap_ms=max_tick_gap_ms, source_provenance=source_provenance,
        verified_closed_market=verified_closed_market,
    )
    for tick in ticks:
        event = builder.ingest(tick)
        if event is not None:
            yield event
