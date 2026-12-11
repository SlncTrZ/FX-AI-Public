"""Offline causal execution/accounting regressions for source audit BT1–5/SIM1."""
from datetime import datetime, timedelta, timezone
import socket

import pytest

UTC = timezone.utc
T = datetime(2026, 11, 14, 12, tzinfo=UTC)


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    def denied(*args, **kwargs):
        raise AssertionError("Network/broker access forbidden")
    for attr in ("connect", "connect_ex"):
        monkeypatch.setattr(socket.socket, attr, denied)
    monkeypatch.setattr(socket, "create_connection", denied)
    monkeypatch.setattr(socket, "getaddrinfo", denied)


def engine_fixture(side="BUY", limit_slip: float = 0):
    from forex_ai.research.realistic_engine import RealisticEventEngine
    from forex_ai.strategy.contracts import StrategyConfig, StrategyVersion, StrategyResult, DecisionEvidence
    from forex_ai.research.models.dynamic_spread import DynamicSpreadModel
    from forex_ai.research.models.slippage_impact import SlippageModel
    class Spread(DynamicSpreadModel):
        def calculate_spread(self, *args, **kwargs):
            return 0
    class Slippage(SlippageModel):
        def calculate_slippage(self, symbol, order_type, volume, *, volatility_atr=0.0, market_volume=1000.0):
            return limit_slip if order_type == "LIMIT" else 0
    engine = RealisticEventEngine(lambda *_: StrategyResult(None, None, DecisionEvidence((), {})),
        StrategyConfig(StrategyVersion("audit", "1"), {"decision_timeframe":"M15"}),
        spread_model=Spread(), slippage_model=Slippage())
    engine.account.open_position("p", "XAUUSD", side, .01, 100, T,
                                 90 if side == "BUY" else 110, 110 if side == "BUY" else 90)
    return engine


def test_bt1_engine_protects_on_all_unseen_lower_timeframe_bars():
    from forex_ai.strategy.contracts import Candle, MarketSnapshot, TimeframeSnapshot
    engine = engine_fixture()
    bars = (Candle(T, 100, 101, 89, 100),
            Candle(T+timedelta(minutes=5),100,101,99,100),
            Candle(T+timedelta(minutes=10),100,101,99,100))
    # Decision bar has not changed; a new M5 protective stop must still resolve.
    snap = MarketSnapshot("XAUUSD", T+timedelta(minutes=15), 1, 100, 100,
        {"M15": TimeframeSnapshot("M15", (Candle(T-timedelta(minutes=15),100,101,99,100),)),
         "M5": TimeframeSnapshot("M5", bars)})
    engine.process_snapshot(snap, snap.captured_at_utc)
    assert len(engine.closed_trades) == 1
    assert engine.closed_trades[0].exit_reason == "STOP_LOSS"
    assert engine.closed_trades[0].exit_time_utc == T+timedelta(minutes=5)


@pytest.mark.parametrize("symbol,price,account_currency,rates,expected", [
    ("USDJPY",150,"USD",{},1000), ("USDJPYm",150,"JPY",{},150000),
    ("EURUSD",1.1,"USD",{},1100), ("XAUUSD",2000,"USD",{},2000),
    ("EURGBP",.8,"USD",{"GBP":1.25},1000),
    ("EURUSD",1.1,"EUR",{},1000),
])
def test_bt2_margin_in_account_currency(symbol, price, account_currency, rates, expected):
    from forex_ai.research.models.simulated_account import SimulatedBrokerAccount
    account = SimulatedBrokerAccount(account_currency=account_currency, conversion_rates=rates)
    assert account.calculate_margin(symbol, 1, price) == pytest.approx(expected)


def test_bt2_missing_conversion_rejected_without_mutating_position():
    from forex_ai.research.models.simulated_account import SimulatedBrokerAccount
    account = SimulatedBrokerAccount()
    with pytest.raises(ValueError, match="conversion"):
        account.open_position("p", "EURGBP", "BUY", 1, .8, T, .7, .9)
    assert account.positions == {}
    assert account.balance == 10000


def test_bt2_usdjpy_admission_uses_usd_not_yen():
    from forex_ai.research.models.simulated_account import SimulatedBrokerAccount
    account = SimulatedBrokerAccount(initial_balance=2000)
    assert account.can_open("USDJPY", 1, 150, {})
    account.open_position("p", "USDJPY", "BUY", 1, 150, T, 149, 152)
    assert account.get_total_margin() == pytest.approx(1000)
    assert account.check_stop_out({"USDJPY":{"bid":150,"ask":150.01}}) == []


@pytest.mark.parametrize("symbol,price,exit_price,currency,rates,expected", [
    ("USDJPY",150,151,"JPY",{},100000),
    ("EURGBP",.8,.81,"USD",{"GBP":1.25},1250),
    ("EURUSD",1.1,1.2,"EUR",{},10000/1.2),
])
def test_bt2_realized_and_floating_pnl_use_account_conversion(symbol,price,exit_price,currency,rates,expected):
    from forex_ai.research.models.simulated_account import SimulatedBrokerAccount
    account = SimulatedBrokerAccount(account_currency=currency, conversion_rates=rates,
                                     commission_per_lot_round_turn=0)
    account.open_position("p",symbol,"BUY",1,price,T,price*.9,price*1.1)
    assert account.get_floating_pnl({symbol:{"bid":exit_price,"ask":exit_price}}) == pytest.approx(expected)
    assert account.close_position("p",exit_price,T) == pytest.approx(expected)


def candidate(side="BUY"):
    from forex_ai.strategy.contracts import CandidateEnvelope
    return CandidateEnvelope(candidate_id="c", correlation_id="corr", strategy_id="audit",
        strategy_version="1", symbol="XAUUSD", side=side, reference_entry=100,
        stop_loss=90 if side == "BUY" else 110, take_profit=110 if side == "BUY" else 90,
        generated_at_utc=T, market_time_msc=int(T.timestamp()*1000),
        expires_at_utc=T+timedelta(hours=2), evidence_hash="e", market_snapshot_fingerprint="s")


@pytest.mark.parametrize("side", ["BUY", "SELL"])
def test_bt3_replay_charges_two_not_three_slippage_fills(side):
    from forex_ai.research.replay import ReplayEngine, ReplayEvent, CostModel
    from forex_ai.strategy.contracts import Candle, MarketSnapshot, TimeframeSnapshot, StrategyResult, StrategyConfig, StrategyVersion, DecisionEvidence
    cand = candidate(side)
    def strategy(snap, cfg, now):
        return StrategyResult(cand if now == T else None, None, DecisionEvidence((), {}))
    def event(clock, bar):
        return ReplayEvent(clock, MarketSnapshot("XAUUSD",clock,1,100,100,
            {"M15":TimeframeSnapshot("M15",(bar,))}))
    events = [event(T,Candle(T-timedelta(minutes=15),100,101,99,100)),
              event(T+timedelta(minutes=15),Candle(T,100,111 if side == "BUY" else 101,99 if side == "BUY" else 89,100))]
    artifact = ReplayEngine(strategy,StrategyConfig(StrategyVersion("audit","1"),{}),CostModel(slippage=1)).run(events)
    trade, = artifact.trades
    assert trade.gross_r == pytest.approx(.9)  # Entry slippage is already in gross.
    assert trade.total_cost == pytest.approx(1)  # Only the exit remains a cost.
    assert trade.net_r == pytest.approx(.8)


@pytest.mark.parametrize("side,expected", [("BUY",110.25),("SELL",89.75)])
def test_bt4_limit_improvement_is_side_aware(side,expected):
    from forex_ai.strategy.contracts import Candle, MarketSnapshot, TimeframeSnapshot
    engine = engine_fixture(side, limit_slip=-.25)
    bar = Candle(T,100,111 if side == "BUY" else 101,99 if side == "BUY" else 89,100)
    snap = MarketSnapshot("XAUUSD",T+timedelta(minutes=5),1,100,100,
                          {"M5":TimeframeSnapshot("M5",(bar,))})
    engine.process_snapshot(snap,snap.captured_at_utc)
    trade, = engine.closed_trades
    assert trade.exit_price == pytest.approx(expected)
    assert trade.gross_pnl == pytest.approx(10.25)


@pytest.mark.parametrize("bar_time,now,expected", [
    (T-timedelta(minutes=15),T+timedelta(minutes=5),None),
    (T+timedelta(minutes=10),T+timedelta(minutes=5),"INVALID"),
    (T+timedelta(hours=3),T+timedelta(hours=3),"EXPIRED"),
    (T,T+timedelta(hours=3),"EXPIRED"),
    (T,T+timedelta(minutes=5),"CLOSED_TP"),
])
def test_sim1_causal_entry_expiry_precedes_unproven_touches(tmp_path,bar_time,now,expected):
    from forex_ai.journal.db import initialize, session
    from forex_ai.strategy.v3.simulator import ShadowSimulator
    from forex_ai.strategy.contracts import Candle
    db = tmp_path / "shadow.db"
    initialize(db)
    sim = ShadowSimulator(db)
    # Explicit synthetic lot size; this causal test supplies no financial evidence.
    sim.open_virtual_trade(candidate(), volume=0.01)
    bar = Candle(bar_time,100,111,99,100)
    if expected == "INVALID":
        with pytest.raises(ValueError,match="candle"):
            sim.update_virtual_positions("XAUUSD",bar,now)
    else:
        resolved = sim.update_virtual_positions("XAUUSD",bar,now)
        assert [r.status for r in resolved] == ([] if expected is None else [expected])
        assert all(r.pnl_gross is None and r.pnl_net is None for r in resolved)
    with session(db) as con:
        trade = con.execute("SELECT volume, status, pnl_gross, pnl_net FROM shadow_trades_v3").fetchone()
        assert trade["volume"] == pytest.approx(0.01)
        assert trade["status"] == ("OPEN" if expected in (None, "INVALID") else expected)
        assert trade["pnl_gross"] is None
        assert trade["pnl_net"] is None
        assert con.execute("SELECT COUNT(*) FROM mt5_deals").fetchone()[0] == 0


@pytest.mark.parametrize("side,scenario", [(1,"flat"),(-1,"flat"),(-1,"ask_stop"),(-1,"bid_only_target"),(1,"dca")])
def test_bt5_actual_backtest_uses_executable_historical_quotes(monkeypatch,side,scenario):
    import pandas as pd
    import forex_ai.research.mt5_backtest as module
    class Broker:
        def symbol_info(self,symbol):
            return dict(point=.01,volume_min=.01,volume_max=1,volume_step=.01)
        def bars_range(self,symbol,tf,start,end):
            count = 1100 if tf == 5 else 100
            data = [dict(row(T+timedelta(minutes=tf*i),spread=20),high=100.1,low=99.9) for i in range(count)]
            if tf == 5:
                if scenario == "ask_stop":
                    data[-1]["high"] = 109.9
                elif scenario == "bid_only_target":
                    data[-1]["low"] = 89.9
                elif scenario == "dca":
                    data[-1]["low"] = 97.15
            return data
        def order_calc_profit(self,order_type,symbol,volume,entry,exit_price):
            return (1 if order_type == 0 else -1)*(exit_price-entry)*volume*100
    def ema(values,period):
        if period in (2,3):
            return values-side*(1 if period == 2 else 2)
        return pd.Series([value+(side if i%2 == 0 else -side) for i,value in enumerate(values)],index=values.index)
    monkeypatch.setattr(module,"_ema",ema)
    monkeypatch.setattr(module,"_rsi",lambda values: pd.Series(80 if side == 1 else 20,index=values.index))
    result = module.run_mt5_backtest(Broker(),module.BacktestRequest(
        "XAUUSD",2,3,70,4,10,1,2,10000,"24_5",scenario == "dca",3,3))
    trade = result["trades"][0]
    assert trade["entry"] == pytest.approx(100.2 if side == 1 else 100)
    if scenario == "ask_stop":
        assert trade["reason"] == "basket_stop"
        assert trade["exit"] == pytest.approx(110)
    else:
        assert trade["reason"] == "end_of_history"
        assert trade["exit"] == pytest.approx(100 if side == 1 else 100.2)
    assert trade["layers"] == 1
    assert trade["pnl"] < 0


def test_bt5_realistic_engine_treats_mt5_ohlc_as_bid_not_mid():
    from forex_ai.research.mt5_dataset import build_replay_events_from_mt5_bars
    engine = engine_fixture()
    engine.account.positions["p"].stop_loss = 98.95
    engine.spread_model.calculate_spread = lambda *args, **kwargs: .2
    events = build_replay_events_from_mt5_bars(
        symbol="XAUUSD",point=.1,m15_rows=[row(T)],h1_rows=[row(T-timedelta(hours=1))],
        h4_rows=[row(T-timedelta(hours=4))],min_bars=1)
    event, = events
    # Historical bid low=99 stays above stop even though spread is .2.
    engine.process_snapshot(event.snapshot,event.clock_utc)
    assert not engine.closed_trades
    assert engine.account.positions["p"].open_price == 100


def test_bt1_replay_consumes_all_m5_bars_from_actual_producer():
    from forex_ai.research.mt5_dataset import build_replay_events_from_mt5_bars
    from forex_ai.research.replay import ReplayEngine
    from forex_ai.strategy.contracts import StrategyResult, StrategyConfig, StrategyVersion, DecisionEvidence
    from dataclasses import replace
    rows = [row(T+timedelta(minutes=i)) for i in (0,5,10,15,20,25)]
    rows[1]["low"] = 89
    events = build_replay_events_from_mt5_bars(symbol="XAUUSD",point=.01,
        m15_rows=[row(T-timedelta(minutes=15)),row(T),row(T+timedelta(minutes=15))],
        h1_rows=[row(T-timedelta(hours=1))],h4_rows=[row(T-timedelta(hours=4))],
        m5_rows=rows,min_bars=1)
    cand = replace(candidate(),generated_at_utc=T+timedelta(minutes=5))
    artifact = ReplayEngine(lambda snap,cfg,now: StrategyResult(cand if now == events[0].clock_utc else None,None,DecisionEvidence((), {})),
        StrategyConfig(StrategyVersion("audit","1"),{})).run(events)
    trade, = artifact.trades
    assert trade.exit_reason == "STOP"
    assert trade.exit_time_utc == T+timedelta(minutes=10)


def test_bt1_engine_never_replays_old_or_unclosed_protective_bars():
    from forex_ai.strategy.contracts import Candle, MarketSnapshot, TimeframeSnapshot
    engine = engine_fixture()
    engine.account.positions["p"].stop_loss = 98.95
    old = Candle(T,100,101,99,100)
    def snap(clock,bars):
        return MarketSnapshot("XAUUSD",clock,1,100,100,{"M5":TimeframeSnapshot("M5",bars)})
    engine.process_snapshot(snap(T+timedelta(minutes=5),(old,)),T+timedelta(minutes=5))
    engine.spread_model.calculate_spread = lambda *args, **kwargs: .2
    future = Candle(T+timedelta(minutes=10),100,101,89,100)
    engine.process_snapshot(snap(T+timedelta(minutes=10),(old,future)),T+timedelta(minutes=10))
    assert engine.closed_trades == []


@pytest.mark.parametrize("bad_spread", [None, -1, float("nan")])
def test_bt5_history_spread_is_required_valid_data(monkeypatch,bad_spread):
    import forex_ai.research.mt5_backtest as module
    class Broker:
        def symbol_info(self,symbol):
            return dict(point=.01,volume_min=.01,volume_max=1,volume_step=.01)
        def bars_range(self,symbol,tf,start,end):
            count = 1100 if tf == 5 else 100
            return [row(T+timedelta(minutes=tf*i),spread=bad_spread) for i in range(count)]
        def order_calc_profit(self,*args):
            return 10
    with pytest.raises(ValueError, match="spread"):
        module.run_mt5_backtest(Broker(),module.BacktestRequest(
            "XAUUSD",2,3,70,4,10,1,2,10000,"24_5",False,3,3))


def row(t, close=100, spread=2):
    return dict(time=int(t.timestamp()), open=close, high=close+1, low=close-1,
                close=close, spread=spread, tick_volume=1)


def test_bt1_actual_dataset_producer_drives_every_m5_close():
    from forex_ai.research.mt5_dataset import build_replay_events_from_mt5_bars
    m5 = [row(T + timedelta(minutes=i), close=100+i) for i in (0, 5, 10)]
    events = build_replay_events_from_mt5_bars(
        symbol="XAUUSD", point=.01, m15_rows=[row(T-timedelta(minutes=15)), row(T)],
        h1_rows=[row(T-timedelta(hours=1))], h4_rows=[row(T-timedelta(hours=4))],
        m5_rows=m5, min_bars=1)
    assert [e.clock_utc for e in events] == [T+timedelta(minutes=i) for i in (5,10,15)]
    assert [e.snapshot.bid for e in events] == [100,105,110]
    assert all(e.snapshot.ask-e.snapshot.bid == pytest.approx(.02) for e in events)
    for event in events:
        assert all(b.time_utc+timedelta(minutes={"M5":5,"M15":15,"H1":60,"H4":240}[name]) <= event.clock_utc
                   for name, tf in event.snapshot.timeframes.items() for b in tf.closed_bars)
