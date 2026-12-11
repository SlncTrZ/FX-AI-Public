"""MT5 copy-ticks saturation, boundary, order and schema negative tests."""
from __future__ import annotations

import pytest

import forex_ai.research.tick_replay_mt5 as adapter
from forex_ai.research.tick_replay import TickReplayBlocked


def test_mt5_adapter_splits_saturated_intervals_without_losing_ticks(monkeypatch):
    rows = [
        (1000, 99.0, 99.1, 1),
        (1001, 99.2, 99.3, 2),
        (1002, 99.4, 99.5, 3),
        (1003, 99.6, 99.7, 4),
        (1004, 99.8, 99.9, 5),
    ]
    calls = []
    def fake(_client, _sym, start, end, *, limit):
        calls.append((start, end, limit))
        found = [r for r in rows if start <= r[0] <= end]
        return {"total": len(found), "ticks": found[-limit:]}
    monkeypatch.setattr(adapter, "read_tick_history", fake)
    out = list(adapter.stream_broker_mt5_ticks(
        object(), "XAUUSDm", 1000, 1005, query_window_ms=5,
        max_ticks_per_query=2,
    ))
    assert [x.time_msc for x in out] == [1000, 1001, 1002, 1003, 1004]
    assert [x.source_sequence for x in out] == list(range(5))
    assert [x.flags for x in out] == [1, 2, 3, 4, 5]
    assert len(calls) > 1


def test_mt5_adapter_same_millisecond_overflow_is_a_hard_failure(monkeypatch):
    def fake(*args, **kwargs):
        return {"total": 3, "ticks": [(1000, 99.0, 100.0, 1)] * 2}
    monkeypatch.setattr(adapter, "read_tick_history", fake)
    with pytest.raises(TickReplayBlocked, match="MT5_ONE_MILLISECOND_SATURATED"):
        list(adapter.stream_broker_mt5_ticks(
            object(), "XAUUSDm", 1000, 1001, max_ticks_per_query=2
        ))


def test_mt5_adapter_equal_timestamp_preserves_native_return_order(monkeypatch):
    rows = [(1000, 99.0, 100.0, 1), (1000, 99.1, 100.1, 2)]
    monkeypatch.setattr(adapter, "read_tick_history",
                        lambda *a, **k: {"total": 2, "ticks": rows})
    out = list(adapter.stream_broker_mt5_ticks(object(), "XAUUSDm", 1000, 1001))
    assert len(out) == 2
    assert out[0].bid_u6 == 99_000_000
    assert out[1].bid_u6 == 99_100_000
    assert out[0].source_sequence < out[1].source_sequence


def test_mt5_adapter_out_of_request_range_fails_not_clip(monkeypatch):
    monkeypatch.setattr(adapter, "read_tick_history",
                        lambda *a, **k: {
                            "total": 1,
                            "ticks": [(999, 99.0, 100.0, 1)],
                        })
    with pytest.raises(TickReplayBlocked, match="MT5_RETURNED_TICK_OUTSIDE_REQUEST"):
        list(adapter.stream_broker_mt5_ticks(object(), "XAUUSDm", 1000, 1005))


def test_mt5_adapter_count_mismatch_fails(monkeypatch):
    monkeypatch.setattr(adapter, "read_tick_history",
                        lambda *a, **k: {"total": 2, "ticks": [(1000, 99, 100, 1)]})
    with pytest.raises(TickReplayBlocked, match="MT5_TICK_COUNT_RESPONSE_MISMATCH"):
        list(adapter.stream_broker_mt5_ticks(object(), "XAUUSDm", 1000, 1003))


def test_mt5_adapter_reversed_native_order_fails(monkeypatch):
    monkeypatch.setattr(adapter, "read_tick_history",
                        lambda *a, **k: {
                            "total": 2,
                            "ticks": [(1001, 99, 100, 1), (1000, 99, 100, 2)],
                        })
    with pytest.raises(TickReplayBlocked, match="MT5_TICK_ORDER_REVERSED"):
        list(adapter.stream_broker_mt5_ticks(object(), "XAUUSDm", 1000, 1005))


def test_mt5_adapter_no_broker_order_functions(monkeypatch):
    class Guard:
        def order_send(self, *args, **kwargs):
            raise AssertionError("READ_ONLY_ADAPTER_MUST_NEVER_TRADE")
    monkeypatch.setattr(adapter, "read_tick_history",
                        lambda *a, **k: {"total": 1, "ticks": [(1000, 99, 100, 0)]})
    out = list(adapter.stream_broker_mt5_ticks(Guard(), "XAUUSDm", 1000, 1001))
    assert len(out) == 1

def test_mt5_adapter_exact_limit_is_treated_as_saturation(monkeypatch):
    rows = [(1000, 99, 100, 1), (1001, 99.1, 100.1, 2)]
    def fake(_client, _sym, start, end, *, limit):
        matched = [r for r in rows if start <= r[0] <= end]
        return {"total":len(matched),"ticks":matched[-limit:]}
    monkeypatch.setattr(adapter,"read_tick_history",fake)
    out = list(adapter.stream_broker_mt5_ticks(
        object(), "XAUUSDm", 1000, 1002, max_ticks_per_query=2
    ))
    assert [x.time_msc for x in out] == [1000,1001]
