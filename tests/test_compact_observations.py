import json
from datetime import datetime,timedelta,timezone
from forex_ai.journal.db import initialize,session,log_audit_event
from forex_ai.market.strategy_conditions import observe_snapshot
from forex_ai.dashboard.market_projection import read_research_events,read_condition_confluence
from scripts.watch_market_research import pending_conditions
from test_orbital_conditions import wall
UTC=timezone.utc
def test_unchanged_condition_evidence_has_a_live_heartbeat(tmp_path):
    db=tmp_path/"watch.db";initialize(db);now=datetime.now(UTC).replace(second=0,microsecond=0)
    evidence=wall({"ST":"BULL","RSI":"BULL"})
    first=observe_snapshot(db,evidence,enabled={},now_utc=now)
    second=observe_snapshot(db,evidence,enabled={},now_utc=now+timedelta(minutes=1))
    assert first["snapshot_fingerprint"]==second["snapshot_fingerprint"]
    assert pending_conditions(db,now+timedelta(seconds=170),120)
    with session(db) as con:
        assert con.execute("SELECT count(*) FROM audit_events WHERE event_type='STRATEGY_CONDITIONS_SNAPSHOT'").fetchone()[0]==2
def test_news_at_half_relevance_is_eligible_but_lower_is_not(tmp_path):
    db=tmp_path/"news.db";initialize(db)
    for relevance in [.499,.5,.6]:
        log_audit_event(db,event_type="NEWS_D3_RELEVANCE",source="fixture",payload={
            "status":"REVIEWED","relevance":{"xau":relevance,"btc":0},"headline":"Not projected"})
    result=read_research_events(db)
    assert [e["confidence"] for e in result["events"]]==[.5,.6]
    assert all(e["kind"]=="news" for e in result["events"])
    assert read_research_events(db,news_threshold=.7)["events"]==[]
def test_confluence_reports_measured_coverage_without_a_trade_candidate(tmp_path):
    db=tmp_path/"alignment.db";initialize(db);now=datetime.now(UTC)
    evidence=wall({"ST":"BULL","RSI":"BULL","EMA":"BULL","VOL":"BEAR","ADX":"BEAR"})
    observe_snapshot(db,evidence,enabled={},now_utc=now)
    result=read_condition_confluence(db,now=now)["observations"][0]
    assert result["score"]==60 and result["side"]=="BUY"
    assert result["kind"]=="OBSERVATION" and result["confirmed_for_trading"] is False
    assert read_condition_confluence(db,now=now+timedelta(seconds=121))["observations"]==[]
