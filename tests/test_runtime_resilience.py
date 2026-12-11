from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

from forex_ai.journal.db import initialize, session
from forex_ai.kernel.health import HealthState
from forex_ai.market.context_config import load_market_context_snapshot
from forex_ai.runtime.resilience import (
    MT5ResyncCoordinator,
    SyncError,
    _expected_crypto_sunday_maintenance_gap,
    _expected_daily_rollover_gap,
    validate_bar_gaps,
)
from forex_ai.strategy.contracts import Candle, MarketSnapshot, TimeframeSnapshot
import pytest

@pytest.fixture(autouse=True)
def isolate_account_fingerprint(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("forex_ai.runtime.resilience.assert_account_matches", lambda acc, require_binding=False: None)


UTC = timezone.utc
NOW = datetime(2026, 9, 3, 8, 0, tzinfo=UTC)


@pytest.mark.parametrize("age_minutes, should_raise", [(245, False), (240, True), (235, True)])
def test_isolated_m5_gap_recency(age_minutes, should_raise):
    right = NOW - timedelta(minutes=age_minutes)
    bars = (Candle(right - timedelta(minutes=10), 1, 2, 1, 1.5), Candle(right, 1, 2, 1, 1.5))
    market = MarketSnapshot("BTCUSDm", NOW, 1, 1.5, 1.6, {"M5": TimeframeSnapshot("M5", bars)})
    if should_raise:
        with pytest.raises(SyncError, match="^GAPPED_BARS:BTCUSDm:M5:"):
            validate_bar_gaps(market, {"M5": 300})
    else:
        assert validate_bar_gaps(market, {"M5": 300}) == ()


class FakeMT5:
    def __init__(self):
        self.connect_results = [True]
        self.login = 123
        self.ambiguous = False
        self.stale_tick = False
        self.gap_bars = False
        self.unprotected = False
        self.closed = 0
        self.close_raises = False
        self.symbol_calls = 0
        self.bar_calls = 0
        self.history_order_calls = 0
        self.history_deal_calls = 0

    def connect(self):
        return self.connect_results.pop(0) if self.connect_results else True

    def close(self):
        self.closed += 1
        if self.close_raises:
            raise EOFError("stream has been closed")

    def account_info(self):
        return {
            "login": self.login, "server": "Broker-Demo", "currency": "USD", "balance": 1000.0,
            "equity": 1000.0, "margin": 0.0, "margin_free": 1000.0, "leverage": 100,
        }

    def symbols(self):
        self.symbol_calls += 1
        rows = [{"name": "EURUSD.a"}]
        if self.ambiguous:
            rows.append({"name": "EURUSD.b"})
        return rows

    def symbol_info(self, symbol):
        assert symbol == "EURUSD.a"
        return {
            "name": symbol, "digits": 5, "point": 0.00001, "trade_contract_size": 100000,
            "volume_min": 0.01, "volume_max": 100.0, "volume_step": 0.01,
            "trade_stops_level": 10, "trade_freeze_level": 0,
            "trade_mode": 1, "order_mode": 1, "filling_mode": 1,
            "currency_base": "EUR", "currency_profit": "USD", "currency_margin": "EUR",
        }

    def tick(self, symbol):
        seconds = 60 if self.stale_tick else 0
        when = NOW - timedelta(seconds=seconds)
        return {"bid": 1.0999, "ask": 1.1000, "time": int(when.timestamp()), "time_msc": int(when.timestamp() * 1000)}

    def bars(self, symbol, timeframe, count=100):
        self.bar_calls += 1
        seconds = {5: 300, 15: 900, 30: 1800, 60: 3600, 240: 14400}[timeframe]
        start = NOW - timedelta(seconds=seconds * 60)
        rows = []
        for i in range(60):
            index = i + (2 if self.gap_bars and i >= 30 else 0)
            ts = start + timedelta(seconds=seconds * index)
            rows.append({"time": int(ts.timestamp()), "open": 1.1, "high": 1.11, "low": 1.09, "close": 1.1, "tick_volume": 100})
        return rows

    def positions(self):
        if not self.unprotected:
            return []
        return [{
            "ticket": 10, "symbol": "EURUSD.a", "type": 0, "volume": 0.01,
            "price_open": 1.1, "price_current": 1.1, "sl": 0.0, "tp": 1.12,
            "profit": 0.0, "magic": 7, "comment": "test",
        }]

    def active_orders(self):
        return []

    def history_orders(self, start_ts, end_ts):
        self.history_order_calls += 1
        return []

    def history_deals(self, start_ts, end_ts):
        self.history_deal_calls += 1
        return [{"ticket": 99, "order": 0, "position_id": 0, "symbol": "", "volume": 0.0, "price": 0.0, "profit": 100.0, "time_msc": int(NOW.timestamp()*1000)}]

    def constants(self):
        return {
            "M5": 5, "M15": 15, "M30": 30, "H1": 60, "H4": 240,
            "POSITION_TYPE_BUY": 0, "POSITION_TYPE_SELL": 1,
            "SYMBOL_TRADE_MODE_DISABLED": 0, "SYMBOL_ORDER_MARKET": 1,
        }


def coordinator(tmp_path, fake):
    db = tmp_path / "runtime.db"
    initialize(db)
    return MT5ResyncCoordinator(client=fake, symbols=("EURUSD",), db_path=db, bars_count=60, clock=lambda: NOW), db


def test_startup_connection_failure_is_fail_closed_and_heartbeat_persisted(tmp_path):
    fake = FakeMT5(); fake.connect_results = [False]
    coord, db = coordinator(tmp_path, fake)
    out = coord.sync_once(now_utc=NOW)
    assert out.state is HealthState.DISCONNECTED and not out.ready
    with session(db) as con:
        states = [row[0] for row in con.execute("select health_state from runtime_heartbeats order by id")]
    assert states == ["CONNECTING", "DISCONNECTED"]


def test_full_sync_is_healthy_and_can_repeat_from_healthy_state(tmp_path):
    fake = FakeMT5(); coord, db = coordinator(tmp_path, fake)
    first = coord.sync_once(now_utc=NOW)
    second = coord.sync_once(now_utc=NOW + timedelta(seconds=1))
    assert first.ready and second.ready
    assert first.symbol_mapping == {"EURUSD": "EURUSD.a"}
    assert len(first.markets["EURUSD"].timeframes["M15"].closed_bars) == 59
    assert len(first.markets["EURUSD"].timeframes["M30"].closed_bars) >= 40
    assert fake.symbol_calls == 1
    assert fake.bar_calls == 5
    assert fake.history_order_calls == 1
    assert fake.history_deal_calls == 1
    with session(db) as con:
        assert con.execute("select count(*) from runtime_heartbeats").fetchone()[0] >= 5


@pytest.mark.parametrize("bundle_type", ["universe", "symbol"])
def test_batched_mt5_scan_includes_m30_keylevel_bars(tmp_path, bundle_type):
    """Bundled broker API must provide actual closed M30 bars, not synthetic M15."""
    class UniverseMT5(FakeMT5):
        def __init__(self):
            super().__init__()
            self.requested = []

        def scan_universe_bundle(self, symbols, timeframes, count):
            self.requested.append(tuple(timeframes))
            return {
                symbol: {
                    "info": self.symbol_info(symbol),
                    "tick": self.tick(symbol),
                    "bars": {name: self.bars(symbol, tf, count) for name, tf in timeframes.items()},
                }
                for symbol in symbols
            }

    class SymbolMT5(FakeMT5):
        def __init__(self):
            super().__init__()
            self.requested = []

        def scan_bundle(self, symbol, timeframes, count):
            self.requested.append(tuple(timeframes))
            return {
                "tick": self.tick(symbol),
                "bars": {name: self.bars(symbol, tf, count) for name, tf in timeframes.items()},
            }

    fake = UniverseMT5() if bundle_type == "universe" else SymbolMT5()
    coord, _ = coordinator(tmp_path, fake)
    result = coord.sync_once(now_utc=NOW)
    assert result.ready
    assert fake.requested and "M30" in fake.requested[0]
    assert len(result.markets["EURUSD"].timeframes["M30"].closed_bars) >= 40


def test_cleanup_failure_does_not_escape_resync_loop(tmp_path):
    fake = FakeMT5(); fake.stale_tick = True; fake.close_raises = True
    coord, _ = coordinator(tmp_path, fake)
    out = coord.sync_once(now_utc=NOW)
    assert out.state is HealthState.DEGRADED
    assert not out.ready
    assert not coord.connected
    assert fake.closed == 1


def test_stale_tick_degrades_and_forces_reconnect(tmp_path):
    fake = FakeMT5(); fake.stale_tick = True
    coord, _ = coordinator(tmp_path, fake)
    out = coord.sync_once(now_utc=NOW)
    assert out.state is HealthState.DEGRADED and not out.ready
    assert "STALE_TICK" in out.reason
    assert not coord.connected and fake.closed == 1


def test_ambiguous_symbol_mapping_fails_closed(tmp_path):
    fake = FakeMT5(); fake.ambiguous = True
    coord, _ = coordinator(tmp_path, fake)
    out = coord.sync_once(now_utc=NOW)
    assert out.state is HealthState.DEGRADED
    assert "SYMBOL_MAPPING_UNRESOLVED" in out.reason


def test_daily_rollover_gap_classifier_is_narrow():
    left = datetime(2026, 9, 3, 20, 45, tzinfo=UTC)
    assert _expected_daily_rollover_gap(left, datetime(2026, 9, 3, 22, 0, tzinfo=UTC))
    assert not _expected_daily_rollover_gap(
        datetime(2026, 9, 3, 12, 0, tzinfo=UTC),
        datetime(2026, 9, 3, 13, 15, tzinfo=UTC),
    )
    assert not _expected_daily_rollover_gap(left, datetime(2026, 9, 3, 23, 15, tzinfo=UTC))


def test_daily_rollover_crosses_midnight_and_crypto_weekend():
    # Observed broker behaviour: a 15-minute break at 23:50 -> 00:05 UTC, daily.
    cross = datetime(2026, 12, 1, 23, 50, tzinfo=UTC)
    assert _expected_daily_rollover_gap(cross, datetime(2026, 12, 2, 0, 5, tzinfo=UTC))
    # Still bounded: a long midnight gap and an arbitrary intraday gap stay failures.
    assert not _expected_daily_rollover_gap(
        datetime(2026, 12, 1, 23, 0, tzinfo=UTC), datetime(2026, 12, 2, 2, 0, tzinfo=UTC)
    )
    assert not _expected_daily_rollover_gap(
        datetime(2026, 12, 1, 10, 0, tzinfo=UTC), datetime(2026, 12, 1, 10, 5, tzinfo=UTC)
    )
    # 2026-12-05 is a Saturday: FX keeps the weekday guard, crypto (24/7) does not.
    saturday = datetime(2026, 12, 5, 23, 50, tzinfo=UTC)
    sunday = datetime(2026, 12, 6, 0, 5, tzinfo=UTC)
    assert not _expected_daily_rollover_gap(saturday, sunday)
    assert _expected_daily_rollover_gap(saturday, sunday, allow_weekend=True)


def test_crypto_sunday_maintenance_gap_is_narrow():
    assert _expected_crypto_sunday_maintenance_gap(
        datetime(2026, 12, 6, 7, 15, tzinfo=UTC),
        datetime(2026, 12, 6, 7, 30, tzinfo=UTC),
    )
    assert not _expected_crypto_sunday_maintenance_gap(
        datetime(2026, 12, 6, 7, 15, tzinfo=UTC),
        datetime(2026, 12, 6, 7, 50, tzinfo=UTC),
    )
    assert not _expected_crypto_sunday_maintenance_gap(
        datetime(2026, 12, 7, 7, 15, tzinfo=UTC),
        datetime(2026, 12, 7, 7, 30, tzinfo=UTC),
    )
    assert not _expected_crypto_sunday_maintenance_gap(
        datetime(2026, 12, 6, 10, 15, tzinfo=UTC),
        datetime(2026, 12, 6, 10, 30, tzinfo=UTC),
    )


def test_gap_in_closed_bars_fails_closed(tmp_path):
    fake = FakeMT5(); fake.gap_bars = True
    coord, _ = coordinator(tmp_path, fake)
    out = coord.sync_once(now_utc=NOW)
    assert out.state is HealthState.DEGRADED
    assert "GAPPED_BARS" in out.reason


def test_account_identity_drift_blocks_after_reconciliation(tmp_path):
    fake = FakeMT5(); coord, _ = coordinator(tmp_path, fake)
    assert coord.sync_once(now_utc=NOW).ready
    fake.login = 999
    out = coord.sync_once(now_utc=NOW + timedelta(seconds=1))
    assert out.state is HealthState.BLOCKED and not out.ready
    assert out.safety is not None and "ACCOUNT_IDENTITY_DRIFT" in out.safety.blocking_reasons


def test_unprotected_position_blocks_sync_safety(tmp_path):
    fake = FakeMT5(); fake.unprotected = True
    coord, _ = coordinator(tmp_path, fake)
    out = coord.sync_once(now_utc=NOW)
    assert out.state is HealthState.BLOCKED and not out.ready
    assert out.safety is not None and "UNPROTECTED_POSITION" in out.safety.blocking_reasons


class ContextFailureMT5(FakeMT5):
    def constants(self):
        values = super().constants()
        values["D1"] = 1440
        return values

    def bars_universe_bundle(self, symbols, timeframes, count):
        raise RuntimeError("context feed unavailable")


def test_higher_timeframe_context_failure_never_blocks_core_sync(tmp_path):
    fake = ContextFailureMT5()
    db = tmp_path / "runtime-context.db"
    initialize(db)
    context = load_market_context_snapshot(Path("config/market-context.yaml"), allow_last_good=False)
    coord = MT5ResyncCoordinator(
        client=fake,
        symbols=("EURUSD",),
        db_path=db,
        bars_count=60,
        clock=lambda: NOW,
        market_context=context,
    )
    out = coord.sync_once(now_utc=NOW)
    assert out.ready
    payload = out.markets["EURUSD"].context["higher_timeframe_structure"]
    assert payload["status"] == "UNAVAILABLE"
    assert "context feed unavailable" in payload["error"]


class WeekendFakeMT5(FakeMT5):
    def __init__(self, current_now: datetime):
        super().__init__()
        self.current_now = current_now

    def symbols(self):
        self.symbol_calls += 1
        return [{"name": "XAUUSD.a"}, {"name": "BTCUSD.a"}]

    def symbol_info(self, symbol):
        return {
            "name": symbol, "digits": 2, "point": 0.01, "trade_contract_size": 100,
            "volume_min": 0.01, "volume_max": 100.0, "volume_step": 0.01,
            "trade_stops_level": 10, "trade_freeze_level": 0,
            "trade_mode": 1, "order_mode": 1, "filling_mode": 1,
            "currency_base": symbol[:3], "currency_profit": "USD", "currency_margin": "USD",
        }

    def tick(self, symbol):
        seconds = 60 if self.stale_tick else 0
        when = self.current_now - timedelta(seconds=seconds)
        return {"bid": 100.0, "ask": 100.1, "time": int(when.timestamp()), "time_msc": int(when.timestamp() * 1000)}

    def bars(self, symbol, timeframe, count=100):
        self.bar_calls += 1
        seconds = {5: 300, 15: 900, 30: 1800, 60: 3600, 240: 14400}[timeframe]
        start = self.current_now - timedelta(seconds=seconds * 60)
        return [
            {
                "time": int((start + timedelta(seconds=seconds * i)).timestamp()),
                "open": 100.0, "high": 101.0, "low": 99.0, "close": 100.0, "tick_volume": 100,
            }
            for i in range(60)
        ]


def test_weekend_closed_fx_does_not_degrade_and_preserves_contract_fingerprint(tmp_path):
    sunday = datetime(2026, 12, 6, 16, 0, tzinfo=UTC)
    monday = datetime(2026, 12, 7, 8, 0, tzinfo=UTC)
    fake = WeekendFakeMT5(sunday)
    fake.stale_tick = True
    db = tmp_path / "weekend.db"
    initialize(db)
    coord = MT5ResyncCoordinator(
        client=fake, symbols=("XAUUSD",), db_path=db, bars_count=60, clock=lambda: fake.current_now
    )

    out_sun = coord.sync_once(now_utc=sunday)
    assert out_sun.state is HealthState.HEALTHY and out_sun.ready
    assert "XAUUSD" not in out_sun.markets
    assert len(out_sun.broker_state.contracts) == 1
    c_sun = out_sun.broker_state.contracts[0]
    assert c_sun.symbol == "XAUUSD.a"
    assert not c_sun.session_open and not c_sun.trade_allowed and not c_sun.market_orders_allowed

    fake.current_now = monday
    fake.stale_tick = False
    out_mon = coord.sync_once(now_utc=monday)
    assert out_mon.state is HealthState.HEALTHY and out_mon.ready
    assert "XAUUSD" in out_mon.markets


def test_weekend_stale_tick_still_fails_closed_for_crypto(tmp_path):
    sunday = datetime(2026, 12, 6, 16, 0, tzinfo=UTC)
    fake = WeekendFakeMT5(sunday)
    fake.stale_tick = True
    db = tmp_path / "weekend-btc.db"
    initialize(db)
    coord = MT5ResyncCoordinator(
        client=fake, symbols=("BTCUSD",), db_path=db, bars_count=60, clock=lambda: fake.current_now
    )
    out = coord.sync_once(now_utc=sunday)
    assert out.state is HealthState.DEGRADED and not out.ready
    assert "STALE_TICK" in out.reason


def test_coordinator_reads_max_tick_age_seconds_from_risk_profile(tmp_path, monkeypatch):
    (tmp_path / "risk.yaml").write_text(
        "profile:\n"
        "  max_risk_per_trade_pct: '0.5'\n"
        "  max_total_open_risk_pct: '2.0'\n"
        "  daily_loss_limit_pct: '3.0'\n"
        "  weekly_loss_limit_pct: '5.0'\n"
        "  max_active_orders: 3\n"
        "  max_tick_age_seconds: 15\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("FOREX_AI_CONFIG_DIR", str(tmp_path))

    class _AgedTickFakeMT5(FakeMT5):
        def __init__(self, age_seconds: int):
            super().__init__()
            self.age_seconds = age_seconds

        def tick(self, symbol):
            when = NOW - timedelta(seconds=self.age_seconds)
            return {"bid": 1.0999, "ask": 1.1000, "time": int(when.timestamp()), "time_msc": int(when.timestamp() * 1000)}

    # 10s old tick is accepted when risk.yaml sets max_tick_age_seconds=15
    db_ok = tmp_path / "ok.db"
    initialize(db_ok)
    coord_ok = MT5ResyncCoordinator(client=_AgedTickFakeMT5(10), symbols=("EURUSD",), db_path=db_ok, bars_count=60, clock=lambda: NOW)
    assert coord_ok.max_tick_age_seconds == 15
    out_ok = coord_ok.sync_once(now_utc=NOW)
    assert out_ok.state is HealthState.HEALTHY and out_ok.ready

    # 20s old tick still fails with STALE_TICK
    db_stale = tmp_path / "stale.db"
    initialize(db_stale)
    coord_stale = MT5ResyncCoordinator(client=_AgedTickFakeMT5(20), symbols=("EURUSD",), db_path=db_stale, bars_count=60, clock=lambda: NOW)
    out_stale = coord_stale.sync_once(now_utc=NOW)
    assert out_stale.state is HealthState.DEGRADED and out_stale.reason == "STALE_TICK:EURUSD.a"

    # Explicit override wins over risk.yaml
    coord_override = MT5ResyncCoordinator(
        client=_AgedTickFakeMT5(10), symbols=("EURUSD",), db_path=tmp_path / "ovr.db",
        max_tick_age_seconds=5, bars_count=60, clock=lambda: NOW,
    )
    assert coord_override.max_tick_age_seconds == 5
