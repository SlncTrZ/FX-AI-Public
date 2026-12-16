from typing import ClassVar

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
        calls: ClassVar[list] = []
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
        rows: list[dict[str, int]] | None = None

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
    from datetime import UTC, datetime, timedelta

    from forex_ai.journal.missed_tracker import MissedSetupTracker, load_missed_setup
    from forex_ai.strategy.contracts import CandidateEnvelope
    db=tmp_path/"db";initialize(db)
    t=datetime.now(UTC)
    c=CandidateEnvelope("c","c","supertrend_volume_m5","2","XAUUSDm","BUY",100,90,110,t,int(t.timestamp()*1000),t+timedelta(hours=1),"e","m")
    tracker=MissedSetupTracker(db);tracker.register_missed_candidate(c,"observe")
    tracker.fill_sizing_provider=lambda setup,entry,now:{"feasible":True,"stop_exposure":"20","fee_exposure":"1","initial_risk":"21","final_volume":"0.02"}
    tracker.exit_profit_provider=lambda setup,entry,exit,now:30.
    tracker.on_tick("XAUUSDm",bid=100,ask=100,time_utc=t)
    tracker.on_tick("XAUUSDm",bid=110,ask=110,time_utc=t+timedelta(seconds=1))
    result=load_missed_setup(db,"c",tracker.policy_hash)
    assert result is not None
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

def test_d3_queue_metrics_are_per_model_and_separate_from_heartbeat(tmp_path):
    from datetime import UTC, datetime, timedelta

    from forex_ai.journal.db import session
    from forex_ai.runtime.worker_heartbeat import heartbeat
    db=tmp_path/"db";initialize(db)
    heartbeat(db,"d3");heartbeat(db,"missed")
    now=datetime.now(UTC)
    old=(now-timedelta(hours=30)).isoformat()
    recent=(now-timedelta(minutes=5)).isoformat()
    with session(db) as con:
        con.executemany("""INSERT INTO candidate_decisions(
            candidate_id,correlation_id,strategy_id,strategy_version,symbol,side,
            generated_at_utc,expires_at_utc,evidence_hash,market_snapshot_fingerprint,
            payload_json) VALUES(?,?,?,?,?,?,?,?,?,?,?)""", [
            (cid,"corr","example_package","1.0.0","XAUUSDm","BUY",old,recent,"e","m","{}")
            for cid in ("c1","c2","c3","c4")
        ])
        con.executemany("""INSERT INTO d3_requests_queue_v1(
            request_id,candidate_id,dedup_key,evaluation_window,policy_hash,status,
            model_id,prompt_hash,input_hash,enqueued_at_utc,payload_json)
            VALUES(?,?,?,?,?,?,?,?,?,?,?)""", [
            ("r1","c1","d1","initial","p","QUEUED","d3:4b","","",old,"{}"),
            ("r2","c2","d2","initial","p","QUEUED","d3:4b","","",recent,"{}"),
            ("r3","c3","d3","initial","p","COMPLETED","d3:4b","","",old,"{}"),
            ("r4","c4","d4","initial","p","COMPLETED","d3:2b","","",recent,"{}"),
        ])
    h=read_observation_health(db)
    assert h["worker_liveness"]=="RECENT"
    legacy=h["d3_queue_by_model"]["d3:4b"]
    assert legacy["statuses"]=={"QUEUED":2,"COMPLETED":1}
    assert legacy["pending"]==2
    assert legacy["oldest_pending_enqueued_at_utc"]==old
    assert legacy["oldest_pending_age_seconds"]>=30*3600-5
    current=h["d3_queue_by_model"]["d3:2b"]
    assert current["statuses"]=={"COMPLETED":1}
    assert current["pending"]==0
    assert current["oldest_pending_age_seconds"] is None
    assert h["d3"]=={"QUEUED":2,"COMPLETED":2}
    # Read-only: no file created for an absent DB and queue metrics stay empty.
    missing=tmp_path/"absent"
    empty=read_observation_health(missing)
    assert empty["status"]=="UNAVAILABLE" and empty["d3_queue_by_model"]=={}
    assert not missing.exists()


def test_d3_queue_completed_fallback_unavailable_not_pending_and_terminal_counts_preserved(tmp_path):
    from datetime import UTC, datetime, timedelta

    from forex_ai.journal.db import session
    db = tmp_path / "db"
    initialize(db)
    now = datetime.now(UTC)
    old = (now - timedelta(hours=30)).isoformat()
    recent = (now - timedelta(minutes=5)).isoformat()
    with session(db) as con:
        con.executemany("""INSERT INTO candidate_decisions(
            candidate_id,correlation_id,strategy_id,strategy_version,symbol,side,
            generated_at_utc,expires_at_utc,evidence_hash,market_snapshot_fingerprint,
            payload_json) VALUES(?,?,?,?,?,?,?,?,?,?,?)""", [
            (cid, "corr", "example_package", "1.0.0", "XAUUSDm", "BUY", old, recent, "e", "m", "{}")
            for cid in ("c1", "c2", "c3", "c4", "c5", "c6")
        ])
        con.executemany("""INSERT INTO d3_requests_queue_v1(
            request_id,candidate_id,dedup_key,evaluation_window,policy_hash,status,
            model_id,prompt_hash,input_hash,enqueued_at_utc,completed_at_utc,payload_json)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""", [
            ("r1", "c1", "d1", "initial", "p", "QUEUED", "d3:4b", "", "", old, None, "{}"),
            ("r2", "c2", "d2", "initial", "p", "QUEUED", "d3:4b", "", "", recent, None, "{}"),
            ("r3", "c3", "d3", "initial", "p", "COMPLETED", "d3:4b", "", "", old, old, "{}"),
            ("r4", "c4", "d4", "initial", "p", "FALLBACK", "d3:4b", "", "", old, old, "{}"),
            ("r5", "c5", "d5", "initial", "p", "UNAVAILABLE", "d3:4b", "", "", recent, recent, "{}"),
            ("r6", "c6", "d6", "initial", "p", "FALLBACK", "d3:legacy", "", "", old, None, "{}"),
        ])
    h = read_observation_health(db)
    model = h["d3_queue_by_model"]["d3:4b"]
    assert model["statuses"] == {
        "QUEUED": 2, "COMPLETED": 1, "FALLBACK": 1, "UNAVAILABLE": 1,
    }
    assert model["pending"] == 2
    assert model["terminal"] == {"COMPLETED": 1, "FALLBACK": 1, "UNAVAILABLE": 1}
    assert model["terminal_total"] == 3
    assert model["oldest_pending_enqueued_at_utc"] == old
    assert model["oldest_pending_age_seconds"] >= 30 * 3600 - 5
    legacy = h["d3_queue_by_model"]["d3:legacy"]
    assert legacy["pending"] == 0
    assert legacy["terminal"] == {"FALLBACK": 1}
    assert legacy["terminal_total"] == 1
    assert legacy["oldest_pending_age_seconds"] is None


def test_nullable_measured_cost_migration_is_idempotent(tmp_path):
    from forex_ai.journal.db import session
    db=tmp_path/"db";initialize(db);initialize(db)
    with session(db) as con:
        for table in ("d3_requests_queue_v1","d3_cache_v1"):
            row=next(r for r in con.execute("PRAGMA table_info("+table+")") if r["name"]=="measured_cost_usd")
            assert row["notnull"]==0
