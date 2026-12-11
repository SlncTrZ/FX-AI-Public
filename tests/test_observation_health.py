from forex_ai.dashboard.observation_health import read_observation_health
from forex_ai.journal.db import initialize

def test_health_does_not_invent_worker_liveness(tmp_path):
    db=tmp_path/"db"
    assert read_observation_health(db)["status"]=="UNAVAILABLE"
    assert not db.exists()
    initialize(db)
    h=read_observation_health(db)
    assert h["worker_liveness"]=="UNKNOWN"
    assert h["missed"]=={}

def test_replay_persists_broker_cursor_across_process_hubs(tmp_path,monkeypatch):
    from forex_ai.runtime import quote_replay
    db=tmp_path/"db";initialize(db)
    class Tracker:
        db_path=db
        calls=[]
        def on_tick(self,*args,**kwargs):self.calls.append(kwargs["quote_id"])
        def on_gap(self,**kw):raise AssertionError()
    tracker=Tracker();starts=[]
    def history(client,symbol,start,end):
        starts.append(start)
        return {"total":2,"ticks":[[1000,100,101,1],[1000,100.5,101.5,1]]}
    monkeypatch.setattr(quote_replay,"read_tick_history",history)
    assert quote_replay.replay_symbol(None,tracker,"XAUUSDm",2000)==2
    assert quote_replay.replay_symbol(None,tracker,"XAUUSDm",3000)==0
    assert starts[-1]==1000

def test_broker_replay_retries_failed_initial_window(tmp_path):
    import datetime
    from types import SimpleNamespace

    import pytest

    from forex_ai.runtime.quote_replay import replay_symbol

    class Broker:
        rows = None

        def _remote_eval(self, code):
            mt5 = SimpleNamespace(COPY_TICKS_ALL=0, copy_ticks_range=self.copy_ticks_range)
            return eval(code, {"datetime": datetime, "mt5": mt5})

        def copy_ticks_range(self, symbol, start, end, mode):
            assert start.timestamp() == 8
            return self.rows

    broker = Broker()
    quotes = []
    tracker = SimpleNamespace(
        db_path=tmp_path / "db",
        on_tick=lambda symbol, **tick: quotes.append(tick),
    )
    with pytest.raises(RuntimeError, match="BROKER_TICK_HISTORY_UNAVAILABLE"):
        replay_symbol(broker, tracker, "XAUUSDm", 10000)
    broker.rows = []
    assert replay_symbol(broker, tracker, "XAUUSDm", 15000) == 0
    broker.rows = [{"time_msc": 9000, "bid": 100, "ask": 101, "flags": 1}]
    assert replay_symbol(broker, tracker, "XAUUSDm", 16000) == 1
    assert quotes[0]["time_utc"].timestamp() == 9


def test_missed_uses_fill_sizing_and_exit_valuation(tmp_path):
    from datetime import datetime,timedelta,timezone
    from forex_ai.strategy.contracts import CandidateEnvelope
    from forex_ai.journal.missed_tracker import MissedSetupTracker,load_missed_setup
    db=tmp_path/"db";initialize(db)
    t=datetime.now(timezone.utc)
    c=CandidateEnvelope("c","c","supertrend_volume_m5","2","XAUUSDm","BUY",100,90,110,t,int(t.timestamp()*1000),t+timedelta(hours=1),"e","m")
    tracker=MissedSetupTracker(db);tracker.register_missed_candidate(c,"observe")
    tracker.fill_sizing_provider=lambda setup,entry,now:{"feasible":True,"stop_exposure":"20","fee_exposure":"1","initial_risk":"21","final_volume":"0.02"}
    tracker.exit_profit_provider=lambda setup,entry,exit,now:30.
    tracker.on_tick("XAUUSDm",bid=100,ask=100,time_utc=t)
    tracker.on_tick("XAUUSDm",bid=110,ask=110,time_utc=t+timedelta(seconds=1))
    result=load_missed_setup(db,"c",tracker.policy_hash)
    assert result.pnl_gross==30 and result.pnl_net==29
    assert result.payload["sizing_basis"]=="BROKER_FILL_EQUITY"
    assert result.payload["exit_conversion_basis"]=="BROKER_AT_EXIT"

def test_heartbeat_is_required_for_recent_worker_status(tmp_path):
    from forex_ai.runtime.worker_heartbeat import heartbeat
    db=tmp_path/"db";initialize(db)
    heartbeat(db,"d3")
    assert read_observation_health(db)["worker_liveness"]=="PARTIAL_OR_STALE"
    heartbeat(db,"missed")
    assert read_observation_health(db)["worker_liveness"]=="RECENT"

def test_nullable_measured_cost_migration_is_idempotent(tmp_path):
    from forex_ai.journal.db import session
    db=tmp_path/"db";initialize(db);initialize(db)
    with session(db) as con:
        for table in ("d3_requests_queue_v1","d3_cache_v1"):
            row=next(r for r in con.execute("PRAGMA table_info("+table+")") if r["name"]=="measured_cost_usd")
            assert row["notnull"]==0
