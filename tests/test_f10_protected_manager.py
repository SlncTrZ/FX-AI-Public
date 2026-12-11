"""Protected manual F10 BE/XAU trail; no broker effects except fake."""
from datetime import UTC, datetime
from pathlib import Path

from forex_ai.execution.manual_protection_manager import (
    anchor_original_r, protect_once, protect_positions,
)
from forex_ai.journal.db import initialize, session

NOW = datetime(2026, 11, 21, 14, 0, tzinfo=UTC)


def row(*, ticket=17, symbol="XAUUSDm", entry=3700.0, sl=3695.0, tp=3720.0,
        current=3702.5, side=0, magic=0, comment=""):
    return dict(ticket=ticket,symbol=symbol,price_open=entry,sl=sl,tp=tp,
                price_current=current,volume=0.01,type=side,magic=magic,
                comment=comment,profit=0.0)


class Broker:
    def __init__(self, position):
        self.row=dict(position)
        self.client=self
        self.checks=[]
        self.sends=[]
        self.result={"retcode":10009}
        self.order_check_result={"retcode":0}
        self.owned=False
        self.mutate_after_preflight=False
        self._clock=NOW

    def fingerprint(self):
        return "demo-account"

    def positions(self):
        return [dict(self.row)]

    def symbol_info(self, symbol):
        return dict(name=symbol,digits=2,point=0.01,trade_tick_size=0.01,
                    trade_contract_size=1,volume_min=0.01,volume_max=100,
                    volume_step=0.01,trade_mode=4,order_mode=127,
                    filling_mode=3)

    def tick(self, symbol):
        return dict(bid=self.row["price_current"],
                    ask=self.row["price_current"]+0.1,
                    time_msc=int(NOW.timestamp()*1000))

    def constants(self):
        return dict(POSITION_TYPE_BUY=0,POSITION_TYPE_SELL=1)

    def execution_constants(self):
        return dict(TRADE_ACTION_SLTP=6)

    def order_check(self, request):
        self.checks.append(dict(request))
        if self.mutate_after_preflight:
            self.row["sl"]+=0.01
        return self.order_check_result

    def update_protection(self, request):
        self.sends.append(dict(request))
        if self.result is not None and self.result.get("retcode")==10009:
            self.row["sl"]=request["sl"]
        return self.result


def call(tmp_path, broker, *, owned_tickets=None):
    db=Path(tmp_path)/"j.db"
    initialize(db)
    def run():
        return protect_once(db_path=db,broker=broker,raw=dict(broker.row),
                            account_fingerprint="demo-account",
                            owned_tickets=owned_tickets or set(),owned_comments=set(),
                            clock=lambda:NOW)
    return db,run


def test_xau_be_then_trail_uses_original_r_not_moved_sl(tmp_path):
    broker=Broker(row())
    db,run=call(tmp_path,broker)
    assert run()=="SENT:BREAKEVEN_0_5R"
    assert broker.row["sl"]==3700
    # Verify broker-applied SL, then XAU 0.8R trailing uses anchored original R=5.
    broker.row["price_current"]=3704
    assert run()=="SENT:XAU_TRAIL_2USD"
    assert broker.row["sl"]==3702
    with session(db) as con:
        anchor=con.execute("SELECT initial_sl,initial_r FROM manual_initial_r_v1").fetchone()
    assert tuple(anchor)==("3695.0","5.0")
    assert len(broker.sends)==2
    assert broker.sends[0]["tp"]==broker.sends[1]["tp"]==3720


def test_xau_sell_never_loosens_and_keeps_original_r(tmp_path):
    broker=Broker(row(entry=3700,sl=3705,tp=3680,current=3697.4,side=1))
    db,run=call(tmp_path,broker)
    assert run()=="SENT:BREAKEVEN_0_5R"
    assert broker.row["sl"]==3700
    broker.row["price_current"]=3695.8
    assert run()=="SENT:XAU_TRAIL_2USD"
    assert broker.row["sl"]==3697.9
    broker.row["price_current"]=3698.3
    assert run()=="HOLD"
    assert len(broker.sends)==2


def test_btc_breakeven_and_50usd_price_trail_uses_original_r(tmp_path):
    broker=Broker(row(symbol="BTCUSDm",entry=58000,sl=57900,tp=58300,current=58050))
    db,run=call(tmp_path,broker)
    assert run()=="SENT:BREAKEVEN_0_5R"
    assert broker.row["sl"]==58000
    broker.row["price_current"]=58080   # +0.8R, target bid-50 = 58030
    assert run()=="SENT:BTC_TRAIL_50USD"
    assert broker.row["sl"]==58030
    broker.row["price_current"]=58120
    assert run()=="SENT:BTC_TRAIL_50USD"
    assert broker.row["sl"]==58070
    broker.row["price_current"]=58090
    assert run()=="HOLD"  # trailing never loosens SL
    assert len(broker.sends)==3


def test_btc_sell_trail_uses_ask_plus_50_and_never_loosens(tmp_path):
    broker=Broker(row(symbol="BTCUSDm",entry=58000,sl=58100,tp=57700,
                      current=57949.8,side=1))
    db,run=call(tmp_path,broker)
    assert run()=="SENT:BREAKEVEN_0_5R"
    assert broker.row["sl"]==58000
    broker.row["price_current"]=57900  # synthetic ask=57900.10, +~1R
    assert run()=="SENT:BTC_TRAIL_50USD"
    assert broker.row["sl"]==57950.10
    broker.row["price_current"]=57950
    assert run()=="HOLD"
    assert len(broker.sends)==2


def test_unknown_send_is_quarantined_and_not_retried(tmp_path):
    broker=Broker(row())
    broker.result=None
    db,run=call(tmp_path,broker)
    assert run()=="UNKNOWN_MODIFY"
    assert run()=="RECONCILE_REQUIRED"
    assert len(broker.sends)==1
    with session(db) as con:
        assert con.execute("SELECT state FROM manual_sl_guard_v1").fetchone()[0]=="SEND_STARTED"


def test_strong_broker_readback_unblocks_next_tightening(tmp_path):
    broker=Broker(row())
    db,run=call(tmp_path,broker)
    assert run()=="SENT:BREAKEVEN_0_5R"
    assert run()=="HOLD"
    broker.row["price_current"]=3704
    assert run()=="SENT:XAU_TRAIL_2USD"
    assert len(broker.sends)==2


def test_stale_quote_foreign_account_strategy_owned_and_changed_position_no_send(tmp_path):
    broker=Broker(row())
    db,run=call(tmp_path,broker,owned_tickets={17})
    assert run()=="STRATEGY_OWNED" and not broker.sends
    _,run=call(tmp_path,broker)
    broker.mutate_after_preflight=True
    assert run()=="POSITION_CHANGED"
    assert not broker.sends
    broker.mutate_after_preflight=False
    broker.fingerprint=lambda:"other-account"
    assert run()=="ACCOUNT_DRIFT" and not broker.sends


def test_no_initial_r_is_inferred_from_existing_be_or_missing_protection(tmp_path):
    broker=Broker(row(sl=3700))
    db,run=call(tmp_path,broker)
    assert run()=="ORIGINAL_R_UNVERIFIED"
    broker.row["sl"]=0
    assert run()=="SKIP"
    with session(db) as con:
        assert con.execute("SELECT COUNT(*) FROM manual_initial_r_v1").fetchone()[0]==0


def test_ack_without_broker_confirmation_blocks_resend(tmp_path):
    broker=Broker(row())
    def unsupported_send(request):
        broker.sends.append(dict(request))
        return {"retcode":10009} # ACK but SL not updated by broker
    broker.update_protection=unsupported_send
    db,run=call(tmp_path,broker)
    assert run()=="SENT:BREAKEVEN_0_5R"
    assert run()=="RECONCILE_REQUIRED"
    assert len(broker.sends)==1


def test_runner_callback_only_processes_protected_when_due(tmp_path):
    from forex_ai.execution.manual_runner import poll_watchdog
    class NullClose(Broker):
        def check(self,p):return True
        def send(self,p):raise AssertionError("must not close protected")
    broker=NullClose(row())
    db=Path(tmp_path)/"journal.db"
    initialize(db)
    callback=lambda raws,fp:protect_positions(
        db_path=db,broker=broker,rows=raws,account_fingerprint=fp,
        owned=lambda:(set(),set()),clock=lambda:NOW)
    result=poll_watchdog(db_path=db,broker=broker,now_utc=NOW,
                         owned=lambda:(set(),set()),clock=lambda:NOW,
                         reconcile_due=False,protect_due=False,protected=callback)
    assert result==("NOT_APPLICABLE",) and not broker.sends
    result=poll_watchdog(db_path=db,broker=broker,now_utc=NOW,
                         owned=lambda:(set(),set()),clock=lambda:NOW,
                         reconcile_due=False,protect_due=True,protected=callback)
    assert any("SENT:BREAKEVEN_0_5R" in s for s in result)
    assert len(broker.sends)==1


def test_only_exact_broker_symbol_families_allow_trailing(tmp_path):
    broker=Broker(row(symbol="BTCUSDT",entry=58000,sl=57900,tp=58300,current=58150))
    _,run=call(tmp_path,broker)
    assert run()=="UNSUPPORTED_SYMBOL"
    assert broker.sends==[]


def test_pending_unknown_protection_uses_positive_sl_readback(tmp_path):
    broker=Broker(row())
    broker.result=None
    db,run=call(tmp_path,broker)
    assert run()=="UNKNOWN_MODIFY"
    assert len(broker.sends)==1
    assert run()=="RECONCILE_REQUIRED"
    broker.row["sl"]=3700.0
    assert run()=="HOLD"
    with session(db) as con:
        assert con.execute("SELECT state FROM manual_sl_guard_v1").fetchone()[0]=="VERIFIED"


def test_open_r_anchor_survives_restart_and_different_broker_object(tmp_path):
    first=Broker(row())
    db,run=call(tmp_path,first)
    assert run()=="SENT:BREAKEVEN_0_5R"
    second=Broker(dict(first.row))
    second.row["price_current"]=3704.0
    result=protect_once(
        db_path=db,broker=second,raw=dict(second.row),
        account_fingerprint="demo-account",owned_tickets=set(),
        owned_comments=set(),clock=lambda:NOW,
    )
    assert result=="SENT:XAU_TRAIL_2USD"
    assert second.row["sl"]==3702.0


def test_strategy_owner_nonstrategy_magic_and_missing_tp_never_modified(tmp_path):
    broker=Broker(row(magic=260904))
    db,run=call(tmp_path,broker)
    assert run()=="SKIP"
    assert len(broker.sends)==0
    broker.row["magic"]=0
    broker.row["tp"]=0
    assert run()=="SKIP"
    assert len(broker.sends)==0
