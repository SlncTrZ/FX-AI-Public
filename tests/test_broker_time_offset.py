"""Broker server-time offset: MT5 ticks/bars are server time, FX-AI evaluates UTC."""
from datetime import datetime, timedelta, timezone

from forex_ai.integration.adapters import (
    broker_utc_offset_seconds,
    tick_snapshot,
    timeframe_snapshot,
)

NOW = datetime(2026, 11, 28, 11, 0, tzinfo=timezone.utc)


def test_offset_parsing(monkeypatch):
    monkeypatch.delenv("FOREX_AI_BROKER_UTC_OFFSET_SECONDS", raising=False)
    assert broker_utc_offset_seconds() == 0
    monkeypatch.setenv("FOREX_AI_BROKER_UTC_OFFSET_SECONDS", "7200")
    assert broker_utc_offset_seconds() == 7200
    monkeypatch.setenv("FOREX_AI_BROKER_UTC_OFFSET_SECONDS", "not-a-number")
    assert broker_utc_offset_seconds() == 0
    monkeypatch.setenv("FOREX_AI_BROKER_UTC_OFFSET_SECONDS", "999999")
    assert broker_utc_offset_seconds() == 0


def test_tick_time_is_shifted_to_utc(monkeypatch):
    monkeypatch.setenv("FOREX_AI_BROKER_UTC_OFFSET_SECONDS", "7200")
    server_ms = int(NOW.timestamp() * 1000) + 7_200_000
    tick = tick_snapshot({"bid": 90000.0, "ask": 90010.0, "time_msc": server_ms},
                         symbol="BTCUSD", captured_at_utc=NOW)
    assert tick.time_msc == int(NOW.timestamp() * 1000)


def test_bars_are_shifted_to_utc(monkeypatch):
    monkeypatch.setenv("FOREX_AI_BROKER_UTC_OFFSET_SECONDS", "7200")
    offset = 7_200
    rows = [
        {"time": int((NOW - timedelta(minutes=15)).timestamp()) + offset,
         "open": 1, "high": 2, "low": 1, "close": 2, "tick_volume": 3},
        {"time": int(NOW.timestamp()) + offset,
         "open": 2, "high": 3, "low": 2, "close": 3, "tick_volume": 4},
    ]
    snap = timeframe_snapshot("M15", rows)
    assert len(snap.closed_bars) == 1
    assert snap.closed_bars[0].time_utc == NOW - timedelta(minutes=15)
    assert snap.current_bar is not None
    assert snap.current_bar.time_utc == NOW


def test_read_tick_history_and_bundle_shift_server_time_to_utc(monkeypatch):
    import datetime as dt_mod
    from types import SimpleNamespace
    from forex_ai.dashboard.ticks import read_tick_history, read_tick_history_bundle

    monkeypatch.setenv("FOREX_AI_BROKER_UTC_OFFSET_SECONDS", "7200")
    utc_start_ms = int(NOW.timestamp() * 1000) - 5000
    utc_end_ms = int(NOW.timestamp() * 1000)
    server_tick_ms = int(NOW.timestamp() * 1000) + 7_200_000 - 1000
    seen_ranges = []

    def copy_ticks_range(sym, start, end, flags):
        seen_ranges.append((sym, start, end))
        return [{"time_msc": server_tick_ms, "bid": 3700.0, "ask": 3700.5, "flags": 6}]

    broker = SimpleNamespace(COPY_TICKS_ALL=0, copy_ticks_range=copy_ticks_range)
    client = SimpleNamespace(
        _external_conn=object(),
        _remote_eval=lambda code: eval(code, {"mt5": broker, "datetime": dt_mod}),
    )
    single = read_tick_history(client, "XAUUSD", utc_start_ms, utc_end_ms, limit=10)
    assert single == {"total": 1, "ticks": [(int(NOW.timestamp() * 1000) - 1000, 3700.0, 3700.5, 6)]}
    assert seen_ranges[0][1] == NOW - timedelta(seconds=5) + timedelta(seconds=7200)

    bundle = read_tick_history_bundle(client, {"XAUUSD": (utc_start_ms, utc_end_ms)}, limit=10)
    assert bundle["XAUUSD"] == {"total": 1, "ticks": [(int(NOW.timestamp() * 1000) - 1000, 3700.0, 3700.5, 6)]}


def test_market_intelligence_observe_symbol_shifts_tick_to_utc(monkeypatch, tmp_path):
    from forex_ai.journal.db import initialize
    from forex_ai.market.intelligence import observe_symbol

    monkeypatch.setenv("FOREX_AI_BROKER_UTC_OFFSET_SECONDS", "7200")
    db = tmp_path / "intel.db"
    initialize(db)
    monday = datetime(2026, 11, 30, 8, 5, tzinfo=timezone.utc)
    offset = 7200
    rows = [
        {"time": int((monday - timedelta(hours=i)).timestamp()) + offset,
         "open": 3700.0, "high": 3705.0, "low": 3695.0, "close": 3702.0, "tick_volume": 100}
        for i in range(65, 0, -1)
    ]
    tick = {"bid": 3702.0, "ask": 3702.5, "time_msc": int(monday.timestamp() * 1000) + offset * 1000 - 500}
    res = observe_symbol("XAUUSD", rows=rows, tick=tick, provider=None, db_path=db, now_utc=monday)
    assert res["market_state"] == "ACTIVE"


def test_backoff_policy_saturates_large_attempt_without_overflow():
    from forex_ai.kernel.health import BackoffPolicy

    policy = BackoffPolicy(base_seconds=0.5, max_seconds=30.0, jitter_ratio=0.2, rng=lambda: 0.5)
    assert policy.delay(2048) == 30.0


def test_observer_fallback_persists_account_when_one_symbol_has_gap(monkeypatch, tmp_path):
    import sqlite3
    from forex_ai.config import RuntimeConfig
    from forex_ai.journal.db import initialize
    from forex_ai.runtime import observer as observer_mod

    db = tmp_path / "obs.db"
    initialize(db)
    cfg = RuntimeConfig(
        mode="OBSERVE", symbols=("XAUUSD", "BTCUSD"), db_path=db, log_dir=tmp_path,
        poll_seconds=1, mt5_host="127.0.0.1", mt5_port=18812,
        mt5_ui_host="127.0.0.1", mt5_ui_port=8080, mt5_engine="external",
    )

    class FakeCoordinator:
        def __init__(self, *, client, symbols, **kwargs):
            from forex_ai.kernel.health import BackoffPolicy
            self.symbols = tuple(symbols)
            self.backoff = BackoffPolicy()
            self.connected = True

        def sync_once(self, *, now_utc):
            from forex_ai.kernel.health import HealthState, SafetySnapshot
            from forex_ai.mt5.contracts import AccountSnapshot, BrokerState, TickSnapshot
            from forex_ai.runtime.resilience import SyncOutcome
            if "BTCUSD" in self.symbols:
                return SyncOutcome(HealthState.DEGRADED, None, None, {}, {}, reason="GAPPED_BARS:BTCUSD:H1")
            acct = {"login": 26978869, "server": "FivePercentOnline-Real", "currency": "USD",
                    "balance": 5000.0, "equity": 5000.0, "margin": 0.0, "margin_free": 5000.0, "leverage": 30}
            snap = AccountSnapshot(**acct, captured_at_utc=now_utc)
            tick = TickSnapshot(symbol="XAUUSD", bid=3700.0, ask=3700.5,
                                time_msc=int(now_utc.timestamp() * 1000), captured_at_utc=now_utc)
            broker = BrokerState(account=snap, contracts=(), ticks=(tick,),
                                 positions=(), pending_orders=(), recent_orders=(), recent_deals=(),
                                 reconciled_at_utc=now_utc)
            safety = SafetySnapshot(account_fingerprint=snap.identity_fingerprint, contracts_fingerprint="0" * 64,
                                    reconciled=True, blocking_reasons=(), captured_at_utc=now_utc)
            return SyncOutcome(HealthState.HEALTHY, safety, broker, {}, {"XAUUSD": "XAUUSD"},
                               raw_account=acct, raw_positions=(), raw_orders=(), raw_deals=(), reason="HEALTHY")

        def close(self):
            pass

    monkeypatch.setattr(observer_mod, "MT5Client", lambda _cfg: object())
    monkeypatch.setattr(observer_mod, "MT5ResyncCoordinator", FakeCoordinator)
    monkeypatch.setattr(observer_mod, "record_terminal_readiness", lambda *a, **kw: None)
    monkeypatch.setattr(observer_mod, "persist_safety_snapshot", lambda *a, **kw: None)
    monkeypatch.setattr(observer_mod, "insert_market_snapshot", lambda *a, **kw: None)
    monkeypatch.setattr(observer_mod, "insert_position_snapshots", lambda *a, **kw: None)
    monkeypatch.setattr(observer_mod, "trace_external_positions", lambda *a, **kw: None)
    monkeypatch.setattr(observer_mod, "record_equity_4h_sample", lambda *a, **kw: None)
    monkeypatch.setattr(observer_mod, "audit_mt5_deals", lambda *a, **kw: None)
    monkeypatch.setattr(observer_mod, "sync_trades_from_deals", lambda *a, **kw: None)
    monkeypatch.setattr(observer_mod, "ensure_disk_headroom", lambda *a, **kw: None)
    monkeypatch.setattr(observer_mod, "prune_database_records", lambda *a, **kw: None)

    class StopAfterOne:
        def __init__(self):
            self.calls = 0
        def __call__(self, secs):
            self.calls += 1
            raise SystemExit(0)

    monkeypatch.setattr(observer_mod.time, "sleep", StopAfterOne())
    try:
        observer_mod.run_observer(cfg)
    except SystemExit:
        pass
    with sqlite3.connect(db) as con:
        count = con.execute("SELECT COUNT(*) FROM accounts").fetchone()[0]
    assert count == 1


def test_mt5_client_history_and_positions_shift_server_time_to_utc(monkeypatch, tmp_path):
    from types import SimpleNamespace
    from forex_ai.config import RuntimeConfig
    from forex_ai.mt5.client import MT5Client

    monkeypatch.setenv("FOREX_AI_BROKER_UTC_OFFSET_SECONDS", "7200")
    utc_ts = 1_796_005_000
    server_ts = utc_ts + 7200

    class Row(SimpleNamespace):
        def _asdict(self):
            return dict(self.__dict__)

    class FakeMT5:
        def __init__(self):
            self.queries = []

        def history_deals_get(self, start, end):
            self.queries.append(("deals", start.timestamp(), end.timestamp()))
            row = Row(ticket=448383660, order=638489594, time=server_ts, time_msc=server_ts * 1000 + 250,
                      type=1, entry=1, magic=0, position_id=638478607, symbol="XAUUSD", volume=0.02,
                      price=3664.93, commission=-0.07, swap=0.0, profit=-22.32, fee=0.0, reason=3, comment="[sl]")
            return [row] if start.timestamp() <= row.time <= end.timestamp() else []

        def history_orders_get(self, start, end):
            self.queries.append(("orders", start.timestamp(), end.timestamp()))
            row = Row(ticket=638489594, time_setup=server_ts - 60, time_setup_msc=(server_ts - 60) * 1000,
                      time_done=server_ts, time_done_msc=server_ts * 1000, time_expiration=0,
                      symbol="XAUUSD", volume_initial=0.02, state=4, comment="[sl]")
            return [row] if start.timestamp() <= row.time_done <= end.timestamp() else []

        def positions_get(self):
            return [Row(ticket=638478607, time=server_ts, time_msc=server_ts * 1000,
                        time_update=server_ts + 5, time_update_msc=(server_ts + 5) * 1000,
                        symbol="XAUUSD", type=0, volume=0.02, price_open=3676.09, price_current=3675.0,
                        sl=3664.95, tp=3700.0, profit=-2.18, magic=0, comment="")]

    class FakeConn:
        def __init__(self, mt5):
            self.mt5 = mt5
        def eval(self, expr):
            return eval(expr, {"mt5": self.mt5, "datetime": __import__("datetime")})

    cfg = RuntimeConfig(
        mode="OBSERVE", symbols=("XAUUSD",), db_path=tmp_path / "t.db", log_dir=tmp_path,
        poll_seconds=1, mt5_host="127.0.0.1", mt5_port=18812,
        mt5_ui_host="127.0.0.1", mt5_ui_port=8080, mt5_engine="external",
    )
    client = MT5Client(cfg)
    mt5 = FakeMT5()
    client._external_conn = FakeConn(mt5)

    deals = client.history_deals(utc_ts - 3600, utc_ts)
    assert len(deals) == 1
    assert deals[0]["time"] == utc_ts
    assert deals[0]["time_msc"] == utc_ts * 1000 + 250

    orders = client.history_orders(utc_ts - 3600, utc_ts)
    assert len(orders) == 1
    assert orders[0]["time_setup"] == utc_ts - 60
    assert orders[0]["time_done"] == utc_ts
    assert orders[0]["time_done_msc"] == utc_ts * 1000
    assert orders[0]["time_expiration"] == 0

    positions = client.positions()
    assert len(positions) == 1
    assert positions[0]["time"] == utc_ts
    assert positions[0]["time_update"] == utc_ts + 5
