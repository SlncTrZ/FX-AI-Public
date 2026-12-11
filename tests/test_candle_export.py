import json
from datetime import UTC, datetime, timedelta
from unittest.mock import Mock

import pytest

from forex_ai.runtime.candle_export import (
    _series,
    candle_export_path,
    capture_candles,
    publish_candles,
    seed_candle_export,
)

NOW = datetime(2026, 12, 3, 12, 0, tzinfo=UTC)
PERIODS = {"M1": 1, "M5": 5, "M15": 15, "M30": 30, "H1": 60, "H4": 240}


def test_exports_only_fifty_closed_bars_per_timeframe(tmp_path):
    periods = PERIODS
    client = Mock()
    client.constants.return_value = periods
    client.account_info.return_value = {"login": 1, "server": "test", "currency": "USD"}
    client.symbol_candidates.return_value = [{"name": "XAUUSD"}]
    client.bars_universe_bundle.return_value = {"XAUUSD": {
        tf: [{"time": int((NOW - timedelta(minutes=period * i)).timestamp()),
              "open": 2000, "high": 2001, "low": 1999, "close": 2000.5}
             for i in range(50, -1, -1)]
        for tf, period in periods.items()
    }}
    snapshot = capture_candles(client, ("XAUUSD",), now=NOW)
    assert snapshot["status"] == "OK"
    client.bars_universe_bundle.assert_called_once_with(("XAUUSD",), periods, 51)
    assert tuple(snapshot["symbols"]["XAUUSD"]["timeframes"]) == tuple(periods)
    for timeframe, minutes in periods.items():
        bars = snapshot["symbols"]["XAUUSD"]["timeframes"][timeframe]["bars"]
        assert len(bars) == 50
        assert datetime.fromisoformat(bars[-1]["open_time_utc"]) == NOW - timedelta(minutes=minutes)
        assert set(bars[-1]) == {"open_time_utc", "open", "high", "low", "close"}
    assert all(call[0] in {"account_info", "symbol_candidates", "constants", "bars_universe_bundle"}
               for call in client.mock_calls)

    target = candle_export_path(tmp_path)
    assert seed_candle_export(tmp_path)
    assert json.loads(target.read_text(encoding="utf-8"))["status"] == "UNAVAILABLE"
    publish_candles(target, snapshot)
    assert not seed_candle_export(tmp_path)
    assert json.loads(target.read_text(encoding="utf-8")) == snapshot


def test_fifty_fresh_bars_with_a_hole_do_not_publish_as_ok():
    client = Mock()
    client.account_info.return_value = {"login": 1, "server": "test", "currency": "USD"}
    client.symbol_candidates.return_value = [{"name": "XAUUSD"}]
    client.constants.return_value = PERIODS
    client.bars_universe_bundle.return_value = {"XAUUSD": {
        tf: [{"time": int((NOW - timedelta(minutes=period * i)).timestamp()),
              "open": 2000, "high": 2001, "low": 1999, "close": 2000.5}
             for i in range(51 if tf == "M1" else 50, 0, -1) if tf != "M1" or i != 2]
        for tf, period in client.constants.return_value.items()
    }}
    snapshot = capture_candles(client, ("XAUUSD",), now=NOW)
    series = snapshot["symbols"]["XAUUSD"]["timeframes"]["M1"]
    assert snapshot["status"] == "DEGRADED"
    assert series["status"] == "GAPPED_BARS"
    assert len(series["bars"]) == 50 and series["age_seconds"] == 0


def test_failed_or_short_capture_does_not_publish_as_fresh():
    client = Mock()
    client.account_info.return_value = None
    snapshot = capture_candles(client, ("XAUUSD",), now=NOW)
    assert snapshot["status"] == "UNAVAILABLE"
    assert snapshot["symbols"] == {}

    client.account_info.return_value = {"login": 1, "server": "test", "currency": "USD"}
    client.symbol_candidates.return_value = [{"name": "XAUUSD"}]
    client.constants.return_value = PERIODS
    client.bars_universe_bundle.return_value = {"XAUUSD": {"M1": [{
        "time": int((NOW - timedelta(days=1)).timestamp()),
        "open": 2000, "high": 2001, "low": 1999, "close": 2000.5,
    }]}}
    snapshot = capture_candles(client, ("XAUUSD",), now=NOW)
    assert snapshot["status"] == "DEGRADED"
    series = snapshot["symbols"]["XAUUSD"]["timeframes"]["M1"]
    assert series["status"] == "STALE"
    assert series["last_closed_at_utc"] < snapshot["captured_at_utc"]


def test_expected_daily_rollover_gap_publishes_as_ok():
    # XAUUSD M15 has a 60m broker rollover break (21:45 -> 23:00 UTC)
    capture_now = datetime(2026, 12, 8, 2, 30, tzinfo=UTC)
    times = [
        datetime(2026, 12, 7, 13, tzinfo=UTC) + timedelta(minutes=15 * i) for i in range(36)
    ] + [
        datetime(2026, 12, 7, 23, 0, tzinfo=UTC) + timedelta(minutes=15 * i) for i in range(14)
    ]
    # Add the current (still-open) bar after 50 closed bars.
    times.append(capture_now)
    rows = [{"time": int(t.timestamp()), "open": 3770, "high": 3775, "low": 3769, "close": 3772} for t in times]

    client = Mock()
    client.account_info.return_value = {"login": 1, "server": "test", "currency": "USD"}
    client.symbol_candidates.return_value = [{"name": "XAUUSD"}]
    client.constants.return_value = {"M15": 15}
    client.bars_universe_bundle.return_value = {"XAUUSD": {"M15": rows}}

    snapshot = capture_candles(client, ("XAUUSD",), now=capture_now)
    series = snapshot["symbols"]["XAUUSD"]["timeframes"]["M15"]
    assert series["status"] == "OK"
    assert len(series["bars"]) == 50


@pytest.mark.parametrize("tf,friday_hour,reopen_hours", [
    ("M30", 21, 71), ("H1", 21, 71), ("H4", 16, 68), ("H4", 20, 72),
])
@pytest.mark.parametrize("missing", [False, True])
def test_weekend_and_weekday_rollover(tf, friday_hour, reopen_hours, missing):
    step = timedelta(minutes=PERIODS[tf])
    friday = datetime(2026, 12, 4, tzinfo=UTC)
    # Resume at 23:00 (midnight for H4), after a short Thursday break.
    rollover = friday if tf == "H4" else friday - timedelta(hours=1)
    times = [rollover - timedelta(hours=1) - step * i for i in range(4, 0, -1)]
    t = rollover
    while t < friday + timedelta(hours=friday_hour):
        times.append(t)
        t += step
    times.append(friday + timedelta(hours=friday_hour))
    t = friday + timedelta(hours=reopen_hours)
    while len(times) < 51 + missing:
        times.append(t)
        t += step
    if missing:
        times.remove(next(t for t in times if t.weekday() == 4 and t.hour == 12))
    rows = [{"time": int(t.timestamp()), "open": 2, "high": 3, "low": 1, "close": 2} for t in times]
    series = _series("XAUUSD", tf, rows, times[-1])
    assert len(series["bars"]) == 50
    assert series["status"] == ("GAPPED_BARS" if missing else "OK")
