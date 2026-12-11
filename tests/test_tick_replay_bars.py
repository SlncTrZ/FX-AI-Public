"""Causal multiframe bar generation: synthetic engineering fixtures only."""
from datetime import datetime, timedelta, timezone

import pytest

from forex_ai.research.tick_replay import HistoricalTick, TickReplayBlocked
from forex_ai.research.tick_replay_bars import CausalTickBarBuilder, iter_causal_replay_events

UTC = timezone.utc
ZERO = datetime(2026, 1, 1, tzinfo=UTC)
START = int(ZERO.timestamp() * 1000)
M = 60_000


def t(minute: int, bid: int, *, source_sequence: int | None = None, at_ms: int = 0):
    return HistoricalTick(
        "XAUUSDm", START + minute * M + at_ms,
        bid * 1_000_000, (bid + 1) * 1_000_000,
        minute if source_sequence is None else source_sequence,
    )


def make(decision="M5", frames=("M5",), *, ready=None, hist=None, gap=600_000, closed=None):
    return CausalTickBarBuilder(
        symbol="XAUUSDm", decision_timeframe=decision, timeframes=frames,
        required_closed_bars=ready, history_bars=hist,
        max_tick_gap_ms=gap,
        source_provenance="SYNTHETIC_TEST_NO_BROKER",
        verified_closed_market=closed,
    )


def test_first_post_close_tick_produces_snapshot_from_prior_bar_only():
    b = make()
    assert b.ingest(t(0, 100)) is None
    assert b.ingest(t(1, 110)) is None
    assert b.ingest(t(4, 102)) is None
    event = b.ingest(t(5, 200))
    assert event is not None
    c = event.snapshot.timeframes["M5"].closed_bars
    assert len(c) == 1
    assert (c[0].open, c[0].high, c[0].low, c[0].close, c[0].volume) == (100, 110, 100, 102, 3.0)
    assert c[0].time_utc == ZERO
    assert event.clock_utc == ZERO + timedelta(minutes=5)
    assert event.snapshot.bid == 200
    assert event.snapshot.ask == 201
    assert event.snapshot.market_time_msc == START + 5*M


def test_multiframe_all_close_at_60_minutes_and_no_future_high():
    b = make(frames=("M5", "M15", "H1"), decision="M15", ready={"H1":1})
    event = None
    for minute in range(0, 61, 5):
        new = b.ingest(t(minute, 100+minute))
        if minute < 60:
            assert new is None
        if new is not None:
            event = new
    assert event is not None
    snap = event.snapshot
    assert len(snap.timeframes["M5"].closed_bars) == 12
    assert len(snap.timeframes["M15"].closed_bars) == 4
    assert len(snap.timeframes["H1"].closed_bars) == 1
    assert snap.timeframes["H1"].closed_bars[0].close == 155
    assert snap.bid == 160
    for tf, step in (("M5", 5), ("M15", 15), ("H1", 60)):
        assert all(
            bar.time_utc + timedelta(minutes=step) <= event.clock_utc
            for bar in snap.timeframes[tf].closed_bars
        )


def test_warmup_is_true_closed_bar_count_not_number_of_ticks():
    b = make(ready={"M5":3})
    events = [b.ingest(t(minute, 100)) for minute in (0,5,10,15)]
    assert events[:3] == [None,None,None]
    assert events[3] is not None
    assert len(events[3].snapshot.timeframes["M5"].closed_bars) == 3


def test_warmup_above_buffer_rejected_before_data_reads():
    with pytest.raises(TickReplayBlocked, match="INSUFFICIENT_CONFIGURED_WARMUP_BUFFER"):
        make(ready={"M5":201}, hist={"M5":200})


def test_missing_ticks_cannot_be_stitched_into_false_contiguous_bar():
    b=make(gap=120_000)
    b.ingest(t(0,100))
    with pytest.raises(TickReplayBlocked, match="CAUSAL_BUILDER_UNVERIFIED_TICK_GAP"):
        b.ingest(t(5,105))


def test_unverified_missing_bar_bucket_is_blocked_even_with_loose_gap_policy():
    b=make(gap=30*M)
    b.ingest(t(0,100))
    with pytest.raises(TickReplayBlocked, match="CAUSAL_BUILDER_MISSING_BAR_BUCKET"):
        b.ingest(t(11,111))


def test_verified_market_closed_interval_does_not_create_synthetic_bars():
    gaps = []
    def verified(sym, left, right):
        gaps.append((sym,left,right))
        return True
    b = make(gap=120_000, closed=verified)
    b.ingest(t(0,100))
    evt=b.ingest(t(25,200))
    assert evt is not None
    assert evt.snapshot.timeframes["M5"].closed_bars[0].close==100
    assert evt.snapshot.timeframes["M5"].closed_bars[0].volume==1
    assert len(evt.snapshot.timeframes["M5"].closed_bars)==1
    assert gaps


def test_same_millisecond_different_ticks_preserve_last_quote_and_count():
    b=make()
    b.ingest(t(0,100,source_sequence=10))
    b.ingest(t(0,105,source_sequence=11))
    evt=b.ingest(t(5,110,source_sequence=12))
    assert evt.snapshot.timeframes["M5"].closed_bars[0].close==105
    assert evt.snapshot.timeframes["M5"].closed_bars[0].volume==2


def test_same_millisecond_ambiguous_source_order_rejected():
    b=make()
    b.ingest(t(0,100,source_sequence=10))
    with pytest.raises(TickReplayBlocked,match="CAUSAL_BUILDER_TICK_ORDER_INVALID"):
        b.ingest(t(0,105,source_sequence=9))


def test_mixed_symbol_rejected():
    b=make()
    with pytest.raises(TickReplayBlocked,match="CAUSAL_BUILDER_MIXED_SYMBOL"):
        b.ingest(HistoricalTick("BTCUSDm",START,100000000,101000000,0))


def test_bar_buffer_is_bounded_even_under_many_events():
    b=make(hist={"M5":3})
    for minute in range(0,300,5):
        b.ingest(t(minute,100))
    assert len(b.closed["M5"])==3


def test_iterable_api_is_lazy_and_does_not_materialize_tick_stream():
    def items():
        for minute in (0,1,5,6,10):
            yield t(minute,100+minute)
    events=list(iter_causal_replay_events(
        items(),symbol="XAUUSDm",decision_timeframe="M5",
        timeframes=("M5",),source_provenance="SYNTHETIC_TEST",
        max_tick_gap_ms=5*M,
    ))
    assert [e.snapshot.bid for e in events]==[105,110]
    assert [e.clock_utc.minute for e in events]==[5,10]
