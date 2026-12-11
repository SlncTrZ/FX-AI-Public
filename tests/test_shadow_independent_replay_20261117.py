"""Regression: a strategy signal survives Risk rejection and quote-worker restart.

Synthetic broker only. Nothing here attaches to MT5 or a production journal.
"""
from __future__ import annotations
from datetime import datetime, timedelta, timezone
import json
from types import SimpleNamespace

import pytest

from forex_ai.journal.db import initialize, session
from forex_ai.journal.missed_tracker import MissedSetupTracker, load_missed_setup
from forex_ai.runtime import quote_replay
from forex_ai.strategy.contracts import CandidateEnvelope

UTC = timezone.utc
T = datetime(2026, 11, 17, 15, 0, tzinfo=UTC)


def candidate(cid="blocked", *, generated=T):
    return CandidateEnvelope(
        candidate_id=cid, correlation_id=cid, strategy_id="range_liquidity_trap",
        strategy_version="3.0", symbol="XAUUSDc", side="SELL",
        reference_entry=100., stop_loss=110.123456, take_profit=90.123456,
        generated_at_utc=generated, market_time_msc=int(generated.timestamp()*1000),
        expires_at_utc=generated+timedelta(hours=1),
        evidence_hash="e", market_snapshot_fingerprint="m",
    )


def ms(ts):
    return int(ts.timestamp()*1000)


def test_first_cursor_recovers_preexisting_risk_blocked_candidate(tmp_path, monkeypatch):
    db=tmp_path/"shadow.db";initialize(db)
    tracker=MissedSetupTracker(db)
    cand=candidate()
    tracker.register_missed_candidate(cand,"PRICE_TICK_ALIGNMENT",metadata={
        "account_identity_fingerprint":"a"*64,"ranking_eligible":True,
    })
    calls=[]
    # Backfill before/after signal, with later bearish TP.
    quotes=[
        (ms(T-timedelta(seconds=1)),99,100,1),
        (ms(T+timedelta(seconds=2)),100,100.1,1),
        (ms(T+timedelta(seconds=3)),90,90.1,1),
    ]
    def history(client,symbol,start,end):
        calls.append((start,end))
        selected=[x for x in quotes if start<=x[0]<=end]
        return {"total":len(selected),"ticks":selected}
    monkeypatch.setattr(quote_replay,"read_tick_history",history)
    # Simulate a once-dead worker restarting hours after the Candidate.
    for _ in range(5):
        quote_replay.replay_symbol(None,tracker,"XAUUSDc",ms(T+timedelta(hours=2)),
                                   max_windows=32)
        if load_missed_setup(db,cand.candidate_id,tracker.policy_hash).status.value=="TP_HIT":
            break
    row=load_missed_setup(db,cand.candidate_id,tracker.policy_hash)
    assert calls[0][0]<=ms(T), "First replay must not start from only the last 2 seconds"
    assert row.status.value=="TP_HIT"
    assert row.realized_r is not None and row.realized_r>0
    assert row.payload["sizing_basis"] == "LEGACY_FIXED_LOT_NOT_COMPOUND"
    # Legacy estimated PnL must not be displayed as broker-verified.
    with session(db) as con:
        assert con.execute("SELECT COUNT(*) FROM order_intents_v1").fetchone()[0]==0
        assert con.execute("SELECT COUNT(*) FROM mt5_deals").fetchone()[0]==0


def test_adaptive_replay_does_not_drop_earliest_ticks_when_broker_saturates(tmp_path,monkeypatch):
    db=tmp_path/"shadow.db";initialize(db)
    tracker=SimpleNamespace(db_path=db, calls=[], on_tick=lambda *a,**kw:tracker.calls.append(kw["quote_id"]),
                            on_gap=lambda **kw:pytest.fail("complete history may not be marked as a gap"))
    start=1000
    with session(db) as con:
        con.execute("INSERT INTO missed_broker_cursors_v1 VALUES ('XAUUSDc',1000,'[]')")
    ticks=[(start+i,100+i/10000,101+i/10000,1) for i in range(4500)]
    probes=[]
    def history(client,symbol,lo,hi):
        selected=[x for x in ticks if lo<=x[0]<=hi]
        probes.append((lo,hi,len(selected)))
        return {"total":len(selected),"ticks":selected[-quote_replay.MAX_BATCH:]}
    monkeypatch.setattr(quote_replay,"read_tick_history",history)
    assert quote_replay.replay_symbol(None,tracker,"XAUUSDc",5500)==4500
    assert len(tracker.calls)==4500
    assert len(set(tracker.calls))==4500
    assert any(n>quote_replay.MAX_BATCH for _,_,n in probes)
    assert quote_replay.replay_symbol(None,tracker,"XAUUSDc",5500)==0


def test_unresolved_same_millisecond_overflow_does_not_award_win(tmp_path,monkeypatch):
    db=tmp_path/"shadow.db";initialize(db)
    gaps=[]
    tracker=SimpleNamespace(db_path=db,calls=[],on_tick=lambda *a,**kw:tracker.calls.append(kw),
                            on_gap=lambda **kw:gaps.append(kw))
    def history(client,symbol,lo,hi):
        selected=[(2000,99,100,i) for i in range(quote_replay.MAX_BATCH+1) if lo<=2000<=hi]
        return {"total":len(selected),"ticks":selected[-quote_replay.MAX_BATCH:]}
    monkeypatch.setattr(quote_replay,"read_tick_history",history)
    assert quote_replay.replay_symbol(None,tracker,"XAUUSDc",3000)==0
    assert gaps and gaps[0]["reason"]=="BROKER_HISTORY_UNRESOLVED_SATURATION"
    assert not tracker.calls, "Never process truncated last-N rows as complete evidence"
    # An ambiguous millisecond cannot keep blocking later, unrelated signals.
    assert quote_replay.replay_symbol(None,tracker,"XAUUSDc",3001)==0
    assert len(gaps)==1
    with session(db) as con:
        assert con.execute("SELECT last_ms FROM missed_broker_cursors_v1 WHERE symbol='XAUUSDc'").fetchone()[0]>2000


def test_initial_history_failure_is_retryable_without_changing_a_candidate(tmp_path,monkeypatch):
    db=tmp_path/"shadow.db";initialize(db)
    tracker=MissedSetupTracker(db)
    cand=candidate()
    tracker.register_missed_candidate(cand,"PRICE_TICK_ALIGNMENT")
    def history(*args):
        raise RuntimeError("BROKER_TICK_HISTORY_UNAVAILABLE")
    monkeypatch.setattr(quote_replay,"read_tick_history",history)
    with pytest.raises(RuntimeError,match="BROKER_TICK_HISTORY_UNAVAILABLE"):
        quote_replay.replay_symbol(None,tracker,"XAUUSDc",ms(T+timedelta(hours=2)))
    row=load_missed_setup(db,cand.candidate_id,tracker.policy_hash)
    assert row.status.value=="WAITING_ENTRY"
    with session(db) as con:
        cursor=con.execute("SELECT last_ms FROM missed_broker_cursors_v1 WHERE symbol='XAUUSDc'").fetchone()[0]
        assert cursor<=ms(T)



def test_replay_worker_rejects_wrong_bound_account_without_accessing_orders(tmp_path):
    from forex_ai.risk.account_guard import bind_account, AccountBindingError
    from scripts.run_missed_quote_worker import verify_bound_replay_account
    bound=tmp_path/"binding"
    expected={"login":1001,"server":"demo","currency":"USD"}
    bind_account(expected,path=bound)
    fake=SimpleNamespace(account_info=lambda:dict(expected))
    assert verify_bound_replay_account(fake,binding_path=bound)
    switched=SimpleNamespace(account_info=lambda:{"login":2002,"server":"demo","currency":"USD"})
    with pytest.raises(AccountBindingError,match="ACCOUNT_IDENTITY_MISMATCH"):
        verify_bound_replay_account(switched,binding_path=bound)
    with pytest.raises(RuntimeError,match="BROKER_ACCOUNT_UNAVAILABLE"):
        verify_bound_replay_account(SimpleNamespace(account_info=lambda:None),binding_path=bound)



def test_late_persisted_candidate_rewinds_once_without_missing_signal(tmp_path,monkeypatch):
    """Scanner can persist a 15:00:00 candidate after replay cursor reached 15:00:20."""
    db=tmp_path/"shadow.db";initialize(db)
    tracker=MissedSetupTracker(db)
    with session(db) as con:
        con.execute("INSERT INTO missed_broker_cursors_v1 VALUES (?,?,?)",
                    ("XAUUSDc",ms(T+timedelta(seconds=20)),"[]"))
    cand=candidate("late")
    tracker.register_missed_candidate(cand,"PRICE_TICK_ALIGNMENT")
    records=[
        (ms(T+timedelta(seconds=2)),100,100.1,1),
        (ms(T+timedelta(seconds=3)),90,90.1,1),
    ]
    starts=[]
    def history(client,symbol,start,end):
        starts.append(start)
        rows=[x for x in records if start<=x[0]<=end]
        return {"total":len(rows),"ticks":rows}
    monkeypatch.setattr(quote_replay,"read_tick_history",history)
    assert quote_replay.replay_symbol(None,tracker,"XAUUSDc",ms(T+timedelta(seconds=30)))==2
    assert starts[0]<=ms(T)
    assert load_missed_setup(db,"late",tracker.policy_hash).status.value=="TP_HIT"
    with session(db) as con:
        assert con.execute("SELECT COUNT(*) FROM missed_replay_seeds_v1 WHERE candidate_id='late'").fetchone()[0]==1
    starts.clear()
    quote_replay.replay_symbol(None,tracker,"XAUUSDc",ms(T+timedelta(seconds=31)))
    assert starts[0]>ms(T), "Already-seeded candidate must not rewind again"


def test_real_history_reader_replays_boundary_seconds_through_shadow(tmp_path):
    import datetime as datetime_module

    db = tmp_path / "shadow.db"
    initialize(db)
    tracker = MissedSetupTracker(db)
    cand = candidate("boundary-seconds")
    tracker.register_missed_candidate(cand, "CANDIDATE_GENERATED")
    rows = [dict(time_msc=ms(when), bid=bid, ask=ask, flags=1)
            for when, bid, ask in (
                (T - timedelta(seconds=1), 99, 100),
                (T + timedelta(seconds=2), 100, 100.1),
                (T + timedelta(seconds=3), 90, 90.1),
            )]
    def broker_range(symbol, start, end, flags):
        lo = int(start.timestamp()) * 1000
        hi = int(end.timestamp()) * 1000 + 999
        return [row for row in rows if lo <= row["time_msc"] <= hi]
    broker = SimpleNamespace(COPY_TICKS_ALL=0, copy_ticks_range=broker_range)
    client = SimpleNamespace(_remote_eval=lambda code: eval(
        code, {"mt5": broker, "datetime": datetime_module}))
    end = ms(T + timedelta(seconds=4)) + 718
    assert quote_replay.replay_symbol(client, tracker, "XAUUSDc", end) >= 2
    outcome = load_missed_setup(db, cand.candidate_id, tracker.policy_hash)
    assert outcome is not None
    assert outcome.status.value == "TP_HIT"
    assert quote_replay.replay_symbol(client, tracker, "XAUUSDc", end) == 0
    with session(db) as con:
        assert con.execute("SELECT COUNT(*) FROM order_intents_v1").fetchone()[0] == 0
