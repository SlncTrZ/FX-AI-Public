"""Account-native context, replay-safe persistent HWM and cashflow evidence."""
from datetime import datetime, timedelta, timezone
from decimal import Decimal as D

import pytest

from forex_ai.journal.db import initialize, session
from forex_ai.mt5.contracts import AccountSnapshot, BrokerState
from forex_ai.runtime.cashflow_drawdown import CashflowReconciliationPending
from forex_ai.runtime.risk_context import build_risk_context

UTC=timezone.utc
SUN=datetime(2026,11,22,23,50,tzinfo=UTC)
IDENTITY=(701,"Offline-Demo","USD")


def account(at, equity, balance=None):
    return AccountSnapshot(login=IDENTITY[0],server=IDENTITY[1],currency=IDENTITY[2],
        balance=float(equity if balance is None else balance),equity=float(equity),
        margin_free=float(equity),leverage=100,captured_at_utc=at)


def capture(db, at, equity, balance=None):
    a=account(at,equity,balance)
    with session(db) as con:
        con.execute("INSERT INTO accounts(timestamp,login,server,currency,balance,equity,raw_json) VALUES(?,?,?,?,?,?,?)",
            ((at-timedelta(seconds=1)).isoformat(),*IDENTITY,a.balance,a.equity,"{}"))
        start=int((SUN-timedelta(days=7)).timestamp())
        end=int(at.timestamp())
        con.execute("INSERT OR REPLACE INTO mt5_account_deal_coverage VALUES(?,?,?,?,?)",(*IDENTITY,start,end))
        con.execute("INSERT OR IGNORE INTO mt5_account_deal_intervals_v1 VALUES(?,?,?,?,?)",(*IDENTITY,start,end))
    return BrokerState(account=a,contracts=(),ticks=(),reconciled_at_utc=at)


def deal(db,at,ticket,kind,pnl,identity=IDENTITY):
    with session(db) as con:
        con.execute("""INSERT INTO mt5_account_deals(login,server,currency,ticket,time,time_msc,type,profit,commission,swap,fee)
            VALUES(?,?,?,?,?,?,?,?,0,0,0)""",(*identity,ticket,int(at.timestamp()),int(at.timestamp()*1000),kind,float(pnl)))


def test_actual_account_snapshot_age_and_no_fabricated_loss_streak(tmp_path):
    db=tmp_path/"risk.db"
    initialize(db)
    b=capture(db,SUN,D("10000"))
    ctx=build_risk_context(db,b,now_utc=SUN+timedelta(seconds=45))
    assert ctx.equity_age_seconds==D("45")
    assert ctx.consecutive_losses is None


def test_hwm_survives_week_rollover_and_cashflow_replay(tmp_path):
    db=tmp_path/"risk.db"
    initialize(db)
    first=capture(db,SUN,D("10000"))
    c1=build_risk_context(db,first,now_utc=SUN)
    assert c1.high_water_mark==D("10000")
    high_at=SUN+timedelta(minutes=5)
    deal(db,high_at-timedelta(seconds=5),1,0,D("2000"))
    high=capture(db,high_at,D("12000"))
    assert build_risk_context(db,high,now_utc=high_at).high_water_mark==D("12000")
    monday=SUN+timedelta(minutes=11)
    deal(db,monday-timedelta(seconds=5),2,1,D("-800"))
    capture(db,monday,D("11200"))
    final_at=monday+timedelta(minutes=2)
    deal(db,monday+timedelta(minutes=1),3,2,D("-2000"))
    # A different account's funding must never adjust this HWM.
    deal(db,monday+timedelta(minutes=1),3,2,D("999999"),identity=(702,"Offline-Demo","USD"))
    final=capture(db,final_at,D("9200"))
    ctx=build_risk_context(db,final,now_utc=final_at)
    assert ctx.high_water_mark==D("10000")
    assert ctx.drawdown_amount==D("800")
    assert ctx.lifetime_hwm_status=="VERIFIED_SINCE_CHECKPOINT"
    retry=build_risk_context(db,final,now_utc=final_at)
    assert retry.high_water_mark==D("10000")
    with session(db) as con:
        record=con.execute("SELECT hwm_equity,total_net_cashflow FROM account_hwm_state_v1 WHERE account_fingerprint=? AND program_id='lifetime'",(final.account.identity_fingerprint,)).fetchone()
        assert tuple(map(D,record))==(D("10000"),D("-2000"))
    with pytest.raises(CashflowReconciliationPending,match="HWM_SNAPSHOT_OUT_OF_ORDER"):
        build_risk_context(db,high,now_utc=final_at)


def test_lagged_history_never_advances_persistent_checkpoint(tmp_path):
    db=tmp_path/"risk.db"
    initialize(db)
    first=capture(db,SUN,D("10000"))
    build_risk_context(db,first,now_utc=SUN)
    later=SUN+timedelta(seconds=60)
    b=BrokerState(account=account(later,D("9900"),D("10000")),contracts=(),ticks=(),reconciled_at_utc=later)
    ctx=build_risk_context(db,b,now_utc=later)
    assert ctx.high_water_mark==D("10000")
    assert ctx.drawdown_amount==D("100")
    assert ctx.lifetime_hwm_status=="RECONCILED_NOT_CHECKPOINTED"
    with session(db) as con:
        ts=con.execute("SELECT updated_at_utc FROM account_hwm_state_v1 WHERE account_fingerprint=? AND program_id='lifetime'",(b.account.identity_fingerprint,)).fetchone()[0]
        assert datetime.fromisoformat(ts)==SUN


def test_risk_context_rejects_unknown_hwm_provenance():
    from forex_ai.risk.broker_engine import RiskContext
    with pytest.raises(ValueError,match="lifetime_hwm_status"):
        RiskContext(lifetime_hwm_status="TRUST_ME")


def test_config_rollback_keeps_persistent_hwm_and_drawdown(tmp_path):
    """Rollback plus a later loss must not reset the account HWM or its provenance."""
    from forex_ai.integration.engine import clamp_bindings_for_last_good
    from forex_ai.strategy.config import RunMode
    from types import SimpleNamespace
    from forex_ai.integration.engine import StrategyBinding

    db=tmp_path/"risk.db"
    initialize(db)
    first=capture(db,SUN,D("10000"))
    assert build_risk_context(db,first,now_utc=SUN).high_water_mark==D("10000")
    clamped=clamp_bindings_for_last_good(
        (StrategyBinding(lambda *a: None,SimpleNamespace(),RunMode.TRADE),),
        loaded_from_last_good=True)
    assert clamped[0].run_mode is RunMode.SHADOW
    later=SUN+timedelta(minutes=30)
    deal(db,later-timedelta(seconds=5),41,0,D("-1000"))
    b=capture(db,later,D("9000"))
    ctx=build_risk_context(db,b,now_utc=later)
    assert ctx.high_water_mark==D("10000")
    assert ctx.drawdown_amount==D("1000")
    assert ctx.lifetime_hwm_status=="VERIFIED_SINCE_CHECKPOINT"
    with session(db) as con:
        row=con.execute("SELECT hwm_equity,updated_at_utc FROM account_hwm_state_v1 WHERE account_fingerprint=? AND program_id='lifetime'",(b.account.identity_fingerprint,)).fetchone()
        assert D(row[0])==D("10000")
        assert datetime.fromisoformat(row[1])==later


def test_legacy_hwm_row_requires_migration_not_verified(tmp_path):
    db=tmp_path/"risk.db"
    initialize(db)
    first=capture(db,SUN,D("10000"))
    build_risk_context(db,first,now_utc=SUN)
    with session(db) as con:
        con.execute(
            "UPDATE account_hwm_state_v1 SET checkpoint_balance=NULL,"
            "checkpoint_equity=NULL,checkpoint_started_at_utc=NULL")
    with pytest.raises(CashflowReconciliationPending,match="HWM_CHECKPOINT_MIGRATION_REQUIRED"):
        build_risk_context(db,first,now_utc=SUN)
