from datetime import datetime, timedelta, timezone
import json

from forex_ai.journal.db import initialize, session
from forex_ai.market.d3_market_evidence import (
    EVENT, build_market_evidence, load_market_evidence, observe_market_evidence,
)

UTC = timezone.utc
NOW = datetime(2026, 11, 6, 14, 15, tzinfo=UTC)
MINUTES = {"M5": 5, "M15": 15, "H1": 60}


def _candles(tf, *, trending=True):
    minutes = MINUTES[tf]
    aligned = (int(NOW.timestamp()) // (minutes * 60)) * (minutes * 60)
    rows = []
    for i in range(270):
        close = 100 + (i * 0.2 if trending else 0)
        rows.append({
            "time": aligned - (269 - i) * minutes * 60,
            "open": close - 0.05, "high": close + 0.1,
            "low": close - 0.1, "close": close,
            "tick_volume": 100 + (i % 3),
        })
    rows[-1].update(open=9999, high=9999, low=9999, close=9999)
    return rows


def test_evidence_contains_closed_ohlc_ma_and_range_width():
    context = build_market_evidence("XAUUSDm", {
        tf: _candles(tf) for tf in MINUTES
    }, as_of_utc=NOW)
    assert context["schema_version"] == "d3-market-evidence-v1"
    assert set(context["timeframes"]) == {"M5", "M15", "H1"}
    for tf, frame in context["timeframes"].items():
        assert frame["status"] == "FRESH"
        assert len(frame["bars"]) >= 12
        assert frame["bars"][-1]["close"] != 9999
        assert frame["bars"][-1]["closed_utc"] <= NOW.isoformat()
        assert all({"open", "high", "low", "close", "ema20", "ema50", "ema200", "closed_utc"} <= row.keys() for row in frame["bars"])
        assert frame["range_width_price"] > 0
        assert frame["range_width_atr"] > 0
        assert frame["range_class"] == "DIRECTIONAL_OR_TRANSITION"
    assert len(json.dumps(context)) < 20000
    assert "account" not in json.dumps(context).lower()


def test_range_class_observations_are_research_only():
    flat = build_market_evidence("BTCUSDm", {
        tf: _candles(tf, trending=False) for tf in MINUTES
    }, as_of_utc=NOW)
    assert flat["timeframes"]["H1"]["range_class"] == "SIDEWAY_NARROW"
    assert flat["diagnostic_only"] is True
    incomplete = build_market_evidence("BTCUSDm", {
        tf: _candles(tf)[-55:] for tf in MINUTES
    }, as_of_utc=NOW)
    assert all(frame["status"] == "INSUFFICIENT_HISTORY" for frame in incomplete["timeframes"].values())
    assert all(not frame["bars"] for frame in incomplete["timeframes"].values())


def test_unchanged_closed_bars_dedup_market_evidence(tmp_path):
    db = tmp_path / "evidence.db"
    initialize(db)
    packet = build_market_evidence("XAUUSDm", {
        tf: _candles(tf) for tf in MINUTES
    }, as_of_utc=NOW)
    a = observe_market_evidence(db, packet)
    b = observe_market_evidence(db, packet)
    assert a == b
    with session(db) as con:
        assert con.execute("SELECT COUNT(*) FROM audit_events WHERE event_type=?", (EVENT,)).fetchone()[0] == 1
    assert load_market_evidence(db, a) == packet
    assert load_market_evidence(db, "absent") is None


def test_real_observer_links_closed_market_evidence_without_extra_broker_roundtrips(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from scripts import observe_signal_wall as observer
    from test_signal_wall_observer import Clock, Client
    from forex_ai.market.strategy_conditions import observe_snapshot as real_snapshot
    from scripts.watch_market_research import pending_conditions

    clock = Clock()
    db = tmp_path / "observer.db"
    initialize(db)
    monkeypatch.setattr(observer, "load_strategy_snapshot",
                        lambda allow_last_good: SimpleNamespace(strategies={}))
    monkeypatch.setattr(observer, "observe_snapshot", real_snapshot)
    monkeypatch.setattr(observer, "observe_review", lambda *args, **kwargs: None)
    monkeypatch.setattr(observer, "observe_all", lambda *args, **kwargs: None)
    client = Client(clock)
    observer.run(client=client, db_path=db, provider=None, clock=clock)
    observer.run(client=client, db_path=db, provider=None, clock=clock)

    assert [entry[0] for entry in client.calls].count("bars_bundle") == 2
    assert [entry[0] for entry in client.calls].count("ticks_bundle") == 2
    with session(db) as con:
        assert con.execute("SELECT COUNT(*) FROM audit_events WHERE event_type=?", (EVENT,)).fetchone()[0] == 2
        rows = con.execute("SELECT symbol,payload_json FROM audit_events "
                           "WHERE event_type='STRATEGY_CONDITIONS_SNAPSHOT' ORDER BY id DESC LIMIT 2").fetchall()
    for symbol, raw in rows:
        snapshot = json.loads(raw)
        ref = snapshot.get("market_evidence_ref")
        packet = load_market_evidence(db, ref)
        assert packet is not None and packet["symbol"] == symbol
        assert len(packet["timeframes"]["H1"]["bars"]) >= 12
    assert all(row.get("market_evidence_ref") for row in
               pending_conditions(db, clock(), ttl=120))
