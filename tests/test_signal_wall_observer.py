"""Regression: an XAU research delay must never make the BTC wall stale."""
import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
import sys
import types

import pytest

# Observer tests use a fake client; the production MT5 transport is never opened.
# CI environments without optional rpyc may still import the script under test.
try:
    import rpyc  # noqa: F401
except ImportError:
    sys.modules.setdefault("rpyc", types.ModuleType("rpyc"))

from forex_ai.journal.db import initialize, session
from forex_ai.market.signal_wall import EVENT
from scripts import observe_signal_wall as observer

UTC = timezone.utc
START = datetime(2026, 11, 2, 1, 10, 0, tzinfo=UTC)
SYMBOLS = ("XAUUSDm", "BTCUSDm")
FRAMES = {"M1":1,"M5":5,"M15":15,"H1":60,"M30":30}


class Clock:
    def __init__(self):
        self.current = START

    def __call__(self):
        return self.current

    def forward(self, seconds: int):
        self.current += timedelta(seconds=seconds)


def candles(minutes: int, now: datetime):
    # Current, forming bar is deliberately present: closed-bar logic must exclude it.
    aligned = int(now.timestamp()) // (60 * minutes) * (60 * minutes)
    return [
        {"time": aligned-(269-i)*minutes*60, "open": 100+i*.12,
         "high": 100+i*.12+.3, "low": 100+i*.12-.3,
         "close": 100+i*.12+.08, "tick_volume": 100+i%9}
        for i in range(270)
    ]


class Client:
    def __init__(self, clock, *, btc_age=0):
        self.clock = clock
        self.btc_age = btc_age
        self.calls = []

    def symbol_candidates(self, symbols):
        self.calls.append(("candidates", tuple(symbols)))
        return [{"name": symbol} for symbol in SYMBOLS]

    def constants(self):
        return FRAMES

    def bars_universe_bundle(self, symbols, timeframes, count):
        self.calls.append(("bars_bundle", tuple(symbols), tuple(timeframes), count))
        self.clock.forward(65)  # Simulate a slow MT5/RPyC bars fetch.
        return {symbol: {tf: candles(FRAMES[tf], self.clock()) for tf in timeframes}
                for symbol in symbols}

    def ticks_bundle(self, symbols):
        self.calls.append(("ticks_bundle", tuple(symbols)))
        return {symbol: {"time_msc": int((self.clock()-timedelta(seconds=self.btc_age if symbol=="BTCUSDm" else 0)).timestamp()*1000),
                         "bid": 100, "ask": 101} for symbol in symbols}

    def tick(self, *_args):
        raise AssertionError("Observer must not use per-symbol tick requests")

    def bars(self, *_args):
        raise AssertionError("Observer must not use per-timeframe MT5 calls")


def audit_by_symbol(path):
    with session(path) as con:
        rows = con.execute("SELECT symbol,payload_json FROM audit_events WHERE event_type=? ORDER BY id", (EVENT,)).fetchall()
    return {row["symbol"]: json.loads(row["payload_json"]) for row in rows}


def prepare(monkeypatch):
    clock = Clock()
    monkeypatch.setattr(observer, "load_strategy_snapshot",
                        lambda allow_last_good: SimpleNamespace(strategies={}))
    monkeypatch.setattr(observer, "observe_snapshot", lambda *args, **kwargs: None)
    monkeypatch.setattr(observer, "observe_all", lambda *args, **kwargs: None)
    return clock


def test_account_map_selects_between_gold_variants(tmp_path, monkeypatch):
    clock = prepare(monkeypatch)
    client = Client(clock)
    account = {"login": 123, "currency": "USD", "server": "Demo"}
    client.account_info = lambda: account
    client.symbol_candidates = lambda _: [{"name": n} for n in (*SYMBOLS, "XAUUSD247m")]
    monkeypatch.setenv("FOREX_AI_SYMBOL_MAP", json.dumps([{**account, "symbols": {"XAUUSD": "XAUUSD247m"}}]))
    monkeypatch.setenv("FOREX_AI_ACCOUNT_SYMBOL_MAP_PATH", str(tmp_path / "missing.json"))
    db = tmp_path / "wall.db"
    initialize(db)
    observer.run(client=client, db_path=db, provider=None, clock=clock, include_research=False)
    assert set(audit_by_symbol(db)) == {"XAUUSD247m", "BTCUSDm"}


@pytest.mark.parametrize("provider_fails", [False, True])
def test_both_walls_written_before_slow_xau_d3_research(tmp_path, monkeypatch, provider_fails):
    db=tmp_path/"observations.db"
    initialize(db)
    clock=prepare(monkeypatch)
    client=Client(clock)
    reviewed=[]
    snapshots=[]
    monkeypatch.setattr(observer, "observe_snapshot",
                        lambda path, wall, **kwargs: snapshots.append(wall["symbol"]))

    def delayed_review(path, *, wall, provider, now_utc, timeout_override):
        snapshot=audit_by_symbol(path)
        assert set(snapshot)==set(SYMBOLS), "Both independent walls must be committed before any D3 call"
        assert set(snapshots)==set(SYMBOLS), "Both local condition snapshots must precede D3 latency"
        reviewed.append((wall["symbol"], now_utc))
        if wall["symbol"]=="XAUUSDm":
            clock.forward(90)
            if provider_fails:
                raise TimeoutError("fixture research provider timed out")
        return {"status":"REVIEWED"}

    monkeypatch.setattr(observer, "observe_review", delayed_review)
    states=observer.run(client=client, db_path=db, provider=object(), clock=clock)
    assert {row["symbol"]:row["state"] for row in states}=={sym:"ACTIVE" for sym in SYMBOLS}
    assert [call[0] for call in client.calls].count("bars_bundle")==1
    assert [call[0] for call in client.calls].count("ticks_bundle")==1
    assert len(reviewed)==2
    audits=audit_by_symbol(db)
    assert all(audits[sym]["tick_age_seconds"] <= 2 for sym in SYMBOLS)
    assert all(audits[sym]["fetch_latency_ms"] >= 0 for sym in SYMBOLS)
    assert all(audits[sym]["observed_at"] == (START+timedelta(seconds=65)).isoformat() for sym in SYMBOLS)
    assert all(sum(c["state"] in ("BULL","BEAR","NEUTRAL")
                   for row in audits[sym]["timeframes"] for c in row["cells"])>0 for sym in SYMBOLS)


def test_old_btc_tick_stays_stale_even_when_xau_is_active(tmp_path, monkeypatch):
    db=tmp_path/"observations.db"
    initialize(db)
    clock=prepare(monkeypatch)
    client=Client(clock,btc_age=45)
    monkeypatch.setattr(observer, "observe_review", lambda *args, **kwargs: None)
    states=observer.run(client=client,db_path=db,provider=None,clock=clock)
    assert {row["symbol"]:row["state"] for row in states}=={"XAUUSDm":"ACTIVE","BTCUSDm":"STALE_TICK"}
    data=audit_by_symbol(db)
    assert data["BTCUSDm"]["tick_age_seconds"]>=45
    assert all(c["state"]=="STALE" for f in data["BTCUSDm"]["timeframes"] for c in f["cells"])
    assert data["XAUUSDm"]["market_state"]=="ACTIVE"


def test_future_btc_tick_remains_stale(tmp_path, monkeypatch):
    db=tmp_path/"observations.db"
    initialize(db)
    clock=prepare(monkeypatch)
    client=Client(clock,btc_age=-5)
    monkeypatch.setattr(observer, "observe_review", lambda *args, **kwargs: None)
    states=observer.run(client=client,db_path=db,provider=None,clock=clock)
    assert {row["symbol"]:row["state"] for row in states}=={"XAUUSDm":"ACTIVE","BTCUSDm":"STALE_TICK"}
    assert audit_by_symbol(db)["BTCUSDm"]["tick_age_seconds"]==-5


def test_failed_mt5_bundle_does_not_create_fake_signals(tmp_path, monkeypatch):
    db=tmp_path/"observations.db"
    initialize(db)
    clock=prepare(monkeypatch)
    client=Client(clock)
    def unavailable(*args, **kwargs):
        raise ConnectionError("fixture bundle unavailable")
    client.bars_universe_bundle=unavailable
    states=observer.run(client=client,db_path=db,provider=None,clock=clock)
    assert all(row["state"]=="OBSERVATION_FAILED" for row in states)
    assert all(row.get("reason")=="MT5_BUNDLE_UNAVAILABLE" for row in states)
    assert audit_by_symbol(db)=={}


def test_fast_observer_persists_both_walls_without_any_d3(tmp_path, monkeypatch):
    db=tmp_path/"observations.db"
    initialize(db)
    clock=prepare(monkeypatch)
    def forbidden(*args, **kwargs):
        raise AssertionError("Fast observer must not invoke research")
    # Raising alone would be swallowed by research isolation; record calls.
    calls=[]
    monkeypatch.setattr(observer, "observe_review", lambda *a,**k:calls.append("review"))
    monkeypatch.setattr(observer, "observe_all", lambda *a,**k:calls.append("conditions"))
    states=observer.run(client=Client(clock), db_path=db, provider=None, clock=clock, include_research=False)
    assert calls == []
    assert all(state["state"]=="ACTIVE" for state in states)
    assert set(audit_by_symbol(db))==set(SYMBOLS)
