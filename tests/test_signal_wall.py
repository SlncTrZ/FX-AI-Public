"""Closed-candle 8x14 Signal Wall, D3 evidence gating and API sanitization."""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from forex_ai.dashboard import server
from forex_ai.journal.db import initialize, session
from forex_ai.market.signal_wall import (
    COLUMNS, EVENT, TIMEFRAMES, build_wall, metrics, observe_wall,
)
from forex_ai.market.signal_wall_d3 import EVENT as D3_EVENT, observe_review, evidence_packet

NOW = datetime.now(timezone.utc).replace(second=0, microsecond=0)


def _bars(minutes: int, *, current_spike=False, direction=1):
    rows=[]
    count=270
    first=NOW-timedelta(minutes=minutes*(count-1))
    for i in range(count):
        value=1000+direction*i*.7
        if current_spike and i==count-1:
            value=9000
        op=value-direction*.25
        rows.append({"time":int((first+timedelta(minutes=i*minutes)).timestamp()),
                     "open":op,"high":max(value,op)+.15,
                     "low":min(value,op)-.15,"close":value,
                     "tick_volume":150+(i%7)})
    return rows


def _wall(*, state="ACTIVE", spike=False, now=NOW):
    return build_wall("BTCUSDm",
                      bars_by_tf={tf:_bars(m,current_spike=spike)
                                  for tf,m in (("M1",1),("M5",5),("M15",15),("H1",60))},
                      market_state=state,now_utc=now)


def test_wall_four_timeframes_14_real_closed_bar_indicators():
    wall=_wall()
    assert len(COLUMNS)==14
    assert len(wall["timeframes"])==4
    assert [x["timeframe"] for x in wall["timeframes"]]==list(TIMEFRAMES)
    assert all(len(row["cells"])==14 for row in wall["timeframes"])
    for row in wall["timeframes"]:
        states={c["indicator"]:c["state"] for c in row["cells"]}
        assert states["RSI"]=="BULL"
        assert states["EMA"]=="BULL"
        assert states["DOJ"] in ("NEUTRAL","UNKNOWN")
    assert wall["diagnostic_only"] is True


def test_forming_candle_cannot_change_patterns_or_fingerprint():
    original=_wall()
    tainted=_wall(spike=True)
    assert original["timeframes"]==tainted["timeframes"]
    assert original["evidence_fingerprint"]==tainted["evidence_fingerprint"]


def test_closed_data_off_session_and_expiry_fail_gray():
    for kw in ({"state":"OFF_SESSION"},{"now":NOW+timedelta(hours=4)}):
        x=_wall(**kw)
        assert all(c["state"] in ("STALE","UNKNOWN") for row in x["timeframes"] for c in row["cells"])
    missing=build_wall("BTCUSDm",bars_by_tf={},market_state="ACTIVE",now_utc=NOW)
    assert all(c["state"]=="UNKNOWN" for row in missing["timeframes"] for c in row["cells"])


def test_wall_journal_idempotent_per_bucket(tmp_path):
    db=tmp_path/"wall.db"
    initialize(db)
    wall=_wall()
    observe_wall(db,wall)
    observe_wall(db,wall)
    with session(db) as con:
        assert con.execute("SELECT count(*) FROM audit_events WHERE event_type=?",(EVENT,)).fetchone()[0]==1


def test_dashboard_sanitizes_raw_audit_and_stale(tmp_path,monkeypatch):
    db=tmp_path/"wall.db"
    initialize(db)
    monkeypatch.setattr(server,"load_runtime_config",lambda:SimpleNamespace(db_path=db))
    assert server.read_signal_wall()["walls"]==[]
    wall=_wall()
    wall["SECRET"]="NEVER_EXPOSE"
    observe_wall(db,wall)
    view=server.read_signal_wall()
    assert len(view["columns"])==14
    assert len(view["walls"])==1
    assert len(view["walls"][0]["timeframes"])==4
    assert "NEVER_EXPOSE" not in str(view)
    with session(db) as con:
        con.execute("UPDATE audit_events SET payload_json='{\"symbol\":\"BTCUSDm\",\"policy_version\":\"WRONG\"}' WHERE event_type=?",(EVENT,))
    assert server.read_signal_wall()["walls"]==[]


def test_review_not_called_without_directional_events(tmp_path):
    db=tmp_path/"wall.db"
    initialize(db)
    wall=_wall(state="OFF_SESSION")
    class Fake:
        fingerprint="fake-model"
        def decide_questions(self,**kwargs):
            raise AssertionError("D3 SHOULD NOT RUN")
    result=observe_review(db,wall=wall,provider=Fake(),now_utc=NOW)
    assert result["status"]=="MARKET_INACTIVE"
    assert result["choice"] is None


def test_review_called_once_for_fresh_directional_event(tmp_path):
    db=tmp_path/"wall.db"
    initialize(db)
    wall=_wall()
    wall["timeframes"][1]["cells"][6]["state"]="BULL"
    wall["evidence_fingerprint"]="closed-bars-1"
    class Fake:
        fingerprint="fake-model"
        calls=0
        def decide_questions(self,**kwargs):
            self.calls+=1
            assert "BULL" in kwargs["state"]
            assert kwargs["questions"]["signal"]["type"]=="choice"
            return {"answers":{"signal":{
                "choice":"BULLISH","confidence":.89,
                "probabilities":{"BULLISH":.75,"BEARISH":.08,"MIXED":.11,"NO_SIGNAL":.06}
            }}}
    provider=Fake()
    a=observe_review(db,wall=wall,provider=provider,now_utc=NOW)
    b=observe_review(db,wall=wall,provider=provider,now_utc=NOW+timedelta(minutes=5))
    assert a["status"]=="REVIEWED" and b["choice"]=="BULLISH"
    assert provider.calls==1
    with session(db) as con:
        assert con.execute("SELECT count(*) FROM audit_events WHERE event_type=?",(D3_EVENT,)).fetchone()[0]==1


def test_invalid_d3_response_cannot_be_confirmed(tmp_path):
    db=tmp_path/"wall.db"
    initialize(db)
    wall=_wall()
    wall["timeframes"][0]["cells"][11]["state"]="BEAR"
    class Fake:
        fingerprint="bad-model"
        def decide_questions(self,**kwargs):
            return {"signal":{"choice":"BULLISH","confidence":1.0,
                "probabilities":{"BULLISH":0,"BEARISH":1,"MIXED":0,"NO_SIGNAL":0}}}
    result=observe_review(db,wall=wall,provider=Fake(),now_utc=NOW)
    assert result["status"]=="D3_UNAVAILABLE"
    assert result["choice"] is None


def test_doji_is_an_event_not_a_directional_signal():
    from forex_ai.strategy.contracts import Candle
    candles=[]
    for i in range(70):
        op=100.0+i*.1
        close=op if i==69 else op+.04
        candles.append(Candle(
            time_utc=NOW-timedelta(minutes=(70-i)),
            open=op,high=max(op,close)+.2,low=min(op,close)-.2,
            close=close,volume=130,
        ))
    values=metrics(tuple(candles),"M1",NOW)
    doji=values[[x[0] for x in COLUMNS].index("DOJ")]
    assert doji["state"]=="NEUTRAL"
    assert doji["pattern_present"] is True


def test_new_m1_heartbeat_without_new_pattern_does_not_recall_d3(tmp_path, monkeypatch):
    # Use the wall clock at execution time, not module import: a long suite can
    # push a module-level NOW beyond the review freshness window (960 s).
    now=datetime.now(timezone.utc).replace(second=0, microsecond=0)
    db=tmp_path/"wall.db"
    initialize(db)
    monkeypatch.setattr(server,"load_runtime_config",lambda:SimpleNamespace(db_path=db))
    class Fake:
        fingerprint="review-model"
        calls=0
        def decide_questions(self,**kwargs):
            self.calls+=1
            return {"answers":{"signal":{"choice":"BULLISH","confidence":.92,
                "probabilities":{"BULLISH":.81,"BEARISH":.04,"MIXED":.09,"NO_SIGNAL":.06}}}}
    p=Fake()
    wall=_wall(now=now)
    wall["timeframes"][1]["cells"][6]["state"]="BULL"
    review=observe_review(db,wall=wall,provider=p,now_utc=now)
    assert review["status"]=="REVIEWED"
    next_wall=_wall(now=now)
    next_wall["timeframes"][1]["cells"][6]["state"]="BULL"
    next_wall["timeframes"][0]["cells"][0]["state"]="BEAR"  # RSI changed, event didn't.
    next_wall["evidence_fingerprint"]="new-quant-snapshot"
    observe_wall(db,next_wall)
    reused=observe_review(db,wall=next_wall,provider=p,now_utc=now+timedelta(minutes=1))
    assert p.calls==1
    assert reused["evidence_fingerprint"]==review["evidence_fingerprint"]
    view=server.read_signal_wall()
    assert view["walls"][0]["review"]["choice"]=="BULLISH"
