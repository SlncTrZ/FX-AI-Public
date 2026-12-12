"""Tests for Nợ 1: Account-scoped automatic broker UTC offset verification and sync."""
from __future__ import annotations

import os
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

from forex_ai.integration.adapters import broker_utc_offset_seconds, raw_tick_time_msc, tick_snapshot
from forex_ai.mt5.broker_clock import (
    TickClockSample,
    load_broker_clock_state,
    probe_and_sync_broker_clock,
    save_broker_clock_state,
    verify_broker_clock_samples,
)


def test_verify_broker_clock_live_advancing_ticks_gmt2_and_gmt0():
    base_utc_ms = 1_764_864_000_000  # 2025-12-04T16:00:00Z
    # GMT+2 (+7200s) with slight realistic network latency (~250ms)
    samples_gmt2 = [
        TickClockSample("XAUUSDm", base_utc_ms + 7200_000 - 200, base_utc_ms),
        TickClockSample("XAUUSDm", base_utc_ms + 7200_000 + 300, base_utc_ms + 500),
        TickClockSample("BTCUSDm", base_utc_ms + 7200_000 + 750, base_utc_ms + 1000),
    ]
    st2 = verify_broker_clock_samples(samples_gmt2, account_fingerprint="fp-a", server="The5ers-Real")
    assert st2.status == "VERIFIED"
    assert st2.offset_seconds == 7200
    assert st2.reason == "VERIFIED_LIVE_TICKS"

    # GMT+0 (0s)
    samples_gmt0 = [
        TickClockSample("XAUUSDm", base_utc_ms - 150, base_utc_ms),
        TickClockSample("BTCUSDm", base_utc_ms + 350, base_utc_ms + 500),
        TickClockSample("EURUSDm", base_utc_ms + 850, base_utc_ms + 1000),
    ]
    st0 = verify_broker_clock_samples(samples_gmt0, account_fingerprint="fp-b", server="Exness-Demo")
    assert st0.status == "VERIFIED"
    assert st0.offset_seconds == 0


def test_negative_closed_market_static_ticks_and_insufficient_samples_do_not_guess():
    base_utc_ms = 1_764_864_000_000
    # Market closed: broker_time_ms is static across all polls
    static_samples = [
        TickClockSample("XAUUSDm", base_utc_ms + 7200_000, base_utc_ms),
        TickClockSample("XAUUSDm", base_utc_ms + 7200_000, base_utc_ms + 1000),
        TickClockSample("XAUUSDm", base_utc_ms + 7200_000, base_utc_ms + 2000),
    ]
    st_closed = verify_broker_clock_samples(static_samples, account_fingerprint="fp-a", server="Srv")
    assert st_closed.status == "UNVERIFIED"
    assert st_closed.offset_seconds is None
    assert st_closed.reason == "MARKET_CLOSED_OR_STATIC_TICKS"

    # Too few samples
    few = [TickClockSample("XAUUSDm", base_utc_ms, base_utc_ms)]
    st_few = verify_broker_clock_samples(few, account_fingerprint="fp-a", server="Srv")
    assert st_few.status == "UNVERIFIED"
    assert st_few.offset_seconds is None
    assert st_few.reason == "INSUFFICIENT_UPDATING_TICKS"

    # Genuinely stale ticks (180s old) fail residual check and never verify
    stale = [
        TickClockSample("XAUUSDm", base_utc_ms - 180_000, base_utc_ms),
        TickClockSample("XAUUSDm", base_utc_ms - 179_000, base_utc_ms + 1000),
        TickClockSample("XAUUSDm", base_utc_ms - 178_000, base_utc_ms + 2000),
    ]
    st_stale = verify_broker_clock_samples(stale, account_fingerprint="fp-a", server="Srv")
    assert st_stale.status == "UNVERIFIED"
    assert st_stale.reason == "TICKS_STALE_OR_CLOCK_RESIDUAL_EXCEEDED"


def test_account_switch_and_cross_worker_propagation(tmp_path: Path, monkeypatch):
    monkeypatch.delenv("FOREX_AI_BROKER_UTC_OFFSET_SECONDS", raising=False)
    monkeypatch.setenv("FOREX_AI_CONFIG_DIR", str(tmp_path))

    base_utc_ms = 1_764_864_000_000
    fp_a = "a" * 64
    fp_b = "b" * 64

    # Bind account A (GMT+2)
    (tmp_path / "account_fingerprint").write_text(fp_a + "\n", encoding="utf-8")
    tick_seq = iter([
        {"time_msc": base_utc_ms + 7200_000 - 100, "bid": 3000.0, "ask": 3000.5},
        {"time_msc": base_utc_ms + 7200_000 + 300, "bid": 3000.1, "ask": 3000.6},
        {"time_msc": base_utc_ms + 7200_000 + 700, "bid": 3000.2, "ask": 3000.7},
    ])
    now_seq = iter([base_utc_ms, base_utc_ms + 400, base_utc_ms + 800, base_utc_ms + 900])
    synced_a = probe_and_sync_broker_clock(
        lambda sym: next(tick_seq),
        symbols=("XAUUSDm",),
        account_fingerprint=fp_a,
        server="BrokerA-GMT2",
        rounds=3,
        interval_seconds=0.0,
        now_ms_fn=lambda: next(now_seq),
    )
    assert synced_a.status == "VERIFIED" and synced_a.offset_seconds == 7200
    assert broker_utc_offset_seconds() == 7200

    # Fresh tick from GMT+2 broker normalizes to ~100ms age (not falsely stale/future)
    fresh_raw = {"bid": 3001.0, "ask": 3001.5, "time_msc": base_utc_ms + 7200_000 + 900}
    snap = tick_snapshot(fresh_raw, symbol="XAUUSDm", captured_at_utc=datetime.fromtimestamp((base_utc_ms + 1000) / 1000.0, timezone.utc))
    assert (base_utc_ms + 1000) - snap.time_msc == 100

    # Genuinely stale tick (12s old) remains 12s old -> still blocked by freshness guard
    stale_raw = {"bid": 3001.0, "ask": 3001.5, "time_msc": base_utc_ms + 7200_000 - 11_000}
    assert (base_utc_ms + 1000) - raw_tick_time_msc(stale_raw) == 12_000

    # New worker / timer subprocess sees the exact same verified offset without env override
    env = dict(os.environ)
    env.pop("FOREX_AI_BROKER_UTC_OFFSET_SECONDS", None)
    env["FOREX_AI_CONFIG_DIR"] = str(tmp_path)
    src_dir = str(Path(__file__).resolve().parents[1] / "src")
    out = subprocess.check_output(
        [
            sys.executable,
            "-I",
            "-B",
            "-c",
            f"import sys; sys.path.insert(0, {src_dir!r}); "
            "from forex_ai.integration.adapters import broker_utc_offset_seconds; "
            "print(broker_utc_offset_seconds())",
        ],
        env=env,
        text=True,
    ).strip()
    assert out == "7200"

    # Switch to account B (never verified yet): must NOT inherit account A's +7200 offset!
    (tmp_path / "account_fingerprint").write_text(fp_b + "\n", encoding="utf-8")
    assert load_broker_clock_state(account_fingerprint=fp_b) is None
    assert broker_utc_offset_seconds() == 0

    # Verify account B at GMT+0 -> active running worker sees 0 immediately
    st_b = verify_broker_clock_samples(
        [
            TickClockSample("BTCUSDm", base_utc_ms - 100, base_utc_ms),
            TickClockSample("BTCUSDm", base_utc_ms + 300, base_utc_ms + 400),
            TickClockSample("BTCUSDm", base_utc_ms + 700, base_utc_ms + 800),
        ],
        account_fingerprint=fp_b,
        server="BrokerB-GMT0",
    )
    save_broker_clock_state(st_b)
    assert broker_utc_offset_seconds() == 0


def test_weekend_clock_probe_ignores_static_symbol_without_ignoring_active_conflict(tmp_path):
    start = 1_764_864_000_000
    for conflict, expected in ((False, "VERIFIED"), (True, "UNVERIFIED")):
        symbols = ("XAUUSDc", "BTCUSDc", "EURUSDc")
        now = iter([start + i * 10 for i in range(10)])
        ticks = {
            "XAUUSDc": iter([start - 26_000_000] * 3),
            "BTCUSDc": iter([start, start + 30, start + 60]),
            "EURUSDc": iter([start + 3_600_000 + i * 30 if conflict else start - 25_000_000
                            for i in range(3)]),
        }
        state = probe_and_sync_broker_clock(
            lambda symbol: {"time_msc": next(ticks[symbol])}, symbols=symbols,
            account_fingerprint="fixture", server="Broker", interval_seconds=0,
            now_ms_fn=lambda: next(now), path=tmp_path / "broker-clock.json",
        )
        assert state.status == expected
        if conflict:
            assert state.reason == "INCONSISTENT_OFFSET_SAMPLES"
        else:
            assert state.offset_seconds == 0 and state.sample_count == 3

def test_sync_coordinator_preserves_account_for_gmt2_auto_calibration(tmp_path: Path, monkeypatch):
    """Regression: GMT+2 first sync fails with CLOCK_DRIFT_FUTURE_TICK before broker-clock.json exists.

    SyncCoordinator must preserve raw_account and symbol_mapping on error so observer
    can reconnect, probe_and_sync_broker_clock(+7200s), and recover to HEALTHY on next cycle.
    """
    from datetime import timedelta
    from forex_ai.journal.db import initialize
    from forex_ai.kernel.health import HealthState
    from forex_ai.risk.account_guard import account_fingerprint
    from forex_ai.runtime.resilience import MT5ResyncCoordinator

    monkeypatch.delenv("FOREX_AI_BROKER_UTC_OFFSET_SECONDS", raising=False)
    monkeypatch.setenv("FOREX_AI_CONFIG_DIR", str(tmp_path))
    monkeypatch.setattr("forex_ai.runtime.resilience.assert_account_matches", lambda acc, require_binding=False: None)

    now = datetime(2026, 12, 8, 1, 45, 0, tzinfo=timezone.utc)
    offset_sec = 7200

    class _FakeGMT2MT5:
        def __init__(self):
            self.tick_calls = 0

        def connect(self):
            return True

        def close(self):
            return None

        def account_info(self):
            return {
                "login": 27011711,
                "server": "FivePercentOnline-Real",
                "currency": "USD",
                "balance": 5000.0,
                "equity": 5000.0,
                "margin": 0.0,
                "margin_free": 5000.0,
                "leverage": 100,
            }

        def symbols(self):
            return [{"name": "XAUUSD"}]

        def symbol_info(self, symbol):
            return {
                "name": symbol, "digits": 2, "point": 0.01, "trade_contract_size": 100,
                "volume_min": 0.01, "volume_max": 100.0, "volume_step": 0.01,
                "trade_stops_level": 10, "trade_freeze_level": 0,
                "trade_mode": 1, "order_mode": 1, "filling_mode": 1,
                "currency_base": "XAU", "currency_profit": "USD", "currency_margin": "USD",
            }

        def tick(self, symbol):
            self.tick_calls += 1
            # Advancing live ticks stamped in GMT+2 server time
            srv_ms = int((now.timestamp() + offset_sec) * 1000) + self.tick_calls * 400
            return {"bid": 3775.0, "ask": 3775.5, "time": srv_ms // 1000, "time_msc": srv_ms}

        def bars(self, symbol, timeframe, count=100):
            sec = {5: 300, 15: 900, 30: 1800, 60: 3600, 240: 14400}[timeframe]
            start = now + timedelta(seconds=offset_sec) - timedelta(seconds=sec * 60)
            return [
                {"time": int((start + timedelta(seconds=sec * i)).timestamp()),
                 "open": 3770.0, "high": 3776.0, "low": 3769.0, "close": 3775.0, "tick_volume": 100}
                for i in range(60)
            ]

        def positions(self):
            return []

        def active_orders(self):
            return []

        def history_orders(self, start_ts, end_ts):
            return []

        def history_deals(self, start_ts, end_ts):
            return []

        def constants(self):
            return {
                "M5": 5, "M15": 15, "M30": 30, "H1": 60, "H4": 240,
                "POSITION_TYPE_BUY": 0, "POSITION_TYPE_SELL": 1,
                "SYMBOL_TRADE_MODE_DISABLED": 0, "SYMBOL_ORDER_MARKET": 1,
            }

    db = tmp_path / "runtime.db"
    initialize(db)
    client = _FakeGMT2MT5()
    coord = MT5ResyncCoordinator(client=client, symbols=("XAUUSD",), db_path=db, bars_count=60, clock=lambda: now)

    first = coord.sync_once(now_utc=now)
    assert first.state == HealthState.DEGRADED
    assert first.reason == "CLOCK_DRIFT_FUTURE_TICK:XAUUSD"
    assert first.raw_account is not None and first.raw_account["server"] == "FivePercentOnline-Real"
    assert first.symbol_mapping == {"XAUUSD": "XAUUSD"}

    fp = account_fingerprint(first.raw_account)
    (tmp_path / "account_fingerprint").write_text(fp + "\n", encoding="utf-8")
    now_ms = int(now.timestamp() * 1000)
    tick_idx = {"i": 0}

    def _now_ms():
        tick_idx["i"] += 1
        return now_ms + tick_idx["i"] * 400

    synced = probe_and_sync_broker_clock(
        client.tick,
        symbols=tuple(first.symbol_mapping.values()),
        account_fingerprint=fp,
        server=first.raw_account["server"],
        rounds=3,
        interval_seconds=0.0,
        now_ms_fn=_now_ms,
    )
    assert synced.status == "VERIFIED" and synced.offset_seconds == 7200

    second = coord.sync_once(now_utc=now + timedelta(seconds=5))
    assert second.state == HealthState.HEALTHY
    assert second.reason == "HEALTHY"
