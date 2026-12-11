"""Public monitor evidence must remain separate from execution decisions."""
import json
import sqlite3
from datetime import datetime, timezone
from forex_ai.dashboard.market_projection import read_regimes
NOW=datetime(2026,11,3,3,30,tzinfo=timezone.utc)

def test_observation_age_and_h1_age_are_independent_and_monitor_wins(tmp_path):
    db=tmp_path/"audit.db"
    with sqlite3.connect(db) as con:
        con.execute("CREATE TABLE audit_events(id INTEGER PRIMARY KEY,event_type TEXT,timestamp_utc TEXT,symbol TEXT,payload_json TEXT)")
        base={"regime":"UNCERTAIN","quant_regime":"UNCERTAIN","model_regime":"SIDEWAY",
              "market_state":"ACTIVE","d3_state":"REVIEWED","confidence":0.42,
              "closed_h1_utc":"2026-11-03T03:00:00+00:00",
              "observed_at":"2026-11-03T03:29:55+00:00","confirmed_for_trading":True,
              "api_key":"never-projected"}
        for event,payload in [("MARKET_INTELLIGENCE_OBSERVATION",base),
                              ("D3_REGIME_DECISION",{**base,"quant_regime":"UPTREND"})]:
            con.execute("INSERT INTO audit_events(event_type,timestamp_utc,symbol,payload_json) VALUES(?,?,?,?)",
                        (event,NOW.isoformat(),"BTCUSDm",json.dumps(payload)))
    result=read_regimes(db,now=NOW)["regimes"][0]
    assert result["age_seconds"]==5
    assert result["h1_age_seconds"]==1800
    assert result["quant_regime"]=="UNCERTAIN"
    assert result["confidence"]==0.42
    assert result["d3_state"]=="REVIEWED"
    assert result["confirmed_for_trading"] is False
    assert "api_key" not in result

def test_legacy_data_does_not_invent_market_or_d3_state(tmp_path):
    db=tmp_path/"audit.db"
    with sqlite3.connect(db) as con:
        con.execute("CREATE TABLE audit_events(id INTEGER PRIMARY KEY,event_type TEXT,timestamp_utc TEXT,symbol TEXT,payload_json TEXT)")
        con.execute("INSERT INTO audit_events VALUES(1,?,?,?,?)",
                    ("D3_REGIME_DECISION",NOW.isoformat(),"XAUUSDm",json.dumps({"regime":"UNCERTAIN"})))
    result=read_regimes(db,now=NOW)["regimes"][0]
    assert result["market_state"]=="UNKNOWN"
    assert result["d3_state"] is None
    assert result["h1_age_seconds"] is None
    assert result["confirmed_for_trading"] is False
