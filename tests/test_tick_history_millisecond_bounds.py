"""Broker-inert reproduction of MT5 second-granularity range responses."""
import datetime
from types import SimpleNamespace

from forex_ai.dashboard.ticks import read_tick_history


def test_history_filters_boundary_seconds_before_counting_and_limiting():
    rows = [dict(time_msc=ms, bid=100., ask=101., flags=1)
            for ms in (2188, 2718, 2800, 3100, 3999)]
    broker = SimpleNamespace(COPY_TICKS_ALL=0, copy_ticks_range=lambda *args: rows)
    client = SimpleNamespace(_remote_eval=lambda code: eval(
        code, {"mt5": broker, "datetime": datetime}))
    result = read_tick_history(client, "XAUUSDc", 2718, 3100, limit=2)
    assert result == {"total": 3, "ticks": [(2800, 100., 101., 1), (3100, 100., 101., 1)]}
