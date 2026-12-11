"""FX-AUD-04: stop fills respect executable gaps, not OHLC endpoints."""
from datetime import datetime, timedelta, timezone
import socket

import pytest


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    def denied(*args, **kwargs):
        raise AssertionError("Network access forbidden in gap audit tests")

    monkeypatch.setattr(socket.socket, "connect", denied)
    monkeypatch.setattr(socket.socket, "connect_ex", denied)
    monkeypatch.setattr(socket, "create_connection", denied)
    monkeypatch.setattr(socket, "getaddrinfo", denied)


def run_stop(side, o, h, l, c, *, sub_bars=None):
    # Import the pure simulation components only after the network guard is active.
    from forex_ai.research.realistic_engine import RealisticEventEngine
    from forex_ai.research.models.dynamic_spread import DynamicSpreadModel
    from forex_ai.research.models.slippage_impact import SlippageModel
    from forex_ai.strategy.contracts import (
        Candle, DecisionEvidence, MarketSnapshot, StrategyConfig,
        StrategyResult, StrategyVersion, TimeframeSnapshot,
    )

    class FixedSpread(DynamicSpreadModel):
        def calculate_spread(self, *args, **kwargs):
            return 0.2

    class FixedSlippage(SlippageModel):
        def calculate_slippage(self, symbol, order_type, volume, **kwargs):
            assert order_type == "STOP"
            return 0.05

    now = datetime(2026, 10, 28, 14, tzinfo=timezone.utc)
    engine = RealisticEventEngine(
        lambda *_: StrategyResult(None, None, DecisionEvidence((), {}), ()),
        StrategyConfig(StrategyVersion("gap-audit", "1"), {}),
        spread_model=FixedSpread(), slippage_model=FixedSlippage(),
    )
    engine.account.open_position(
        "gap", "XAUUSD", side, 0.01, 100.0,
        now - timedelta(minutes=5), 99.0 if side == "BUY" else 101.0,
        110.0 if side == "BUY" else 90.0,
    )
    bar = Candle(now, o, h, l, c)
    snapshot = MarketSnapshot(
        "XAUUSD", now, int(now.timestamp() * 1000), c - 0.1, c + 0.1,
        {"M5": TimeframeSnapshot("M5", (bar,), None)},
    )
    engine.process_snapshot(snapshot, now, sub_bars=sub_bars)
    trade, = engine.closed_trades
    assert not engine.account.positions
    assert trade.exit_reason == "STOP_LOSS"
    return trade


def test_buy_opening_gap_fills_at_opening_bid_minus_adverse_slippage():
    trade = run_stop("BUY", 98.0, 100.0, 97.0, 99.5)
    assert trade.exit_price == pytest.approx(97.85)
    assert trade.gross_pnl == pytest.approx(-2.15)


def test_sell_opening_gap_fills_at_opening_ask_plus_adverse_slippage():
    trade = run_stop("SELL", 102.0, 103.0, 100.0, 100.5)
    assert trade.exit_price == pytest.approx(102.15)
    assert trade.gross_pnl == pytest.approx(-2.15)


@pytest.mark.parametrize(
    "side,o,h,l,c,expected",
    [("BUY", 100.0, 100.5, 97.0, 100.2, 98.95),
     ("SELL", 100.0, 103.0, 99.5, 99.8, 101.05)],
)
def test_continuous_crossing_fills_at_stop_not_extreme(side, o, h, l, c, expected):
    trade = run_stop(side, o, h, l, c)
    assert trade.exit_price == pytest.approx(expected)
    assert trade.gross_pnl == pytest.approx(-1.05)


@pytest.mark.parametrize("side,opening,expected", [("BUY", 98.0, 97.85), ("SELL", 102.0, 102.15)])
def test_later_sub_bar_gap_uses_its_first_executable_quote(side, opening, expected):
    from forex_ai.strategy.contracts import Candle

    now = datetime(2026, 10, 28, 14, tzinfo=timezone.utc)
    sub_bars = (
        Candle(now - timedelta(minutes=4), 100.0, 100.2, 99.8, 100.0),
        Candle(now - timedelta(minutes=3), opening, opening + 0.2, opening - 0.2, opening),
    )
    trade = run_stop(side, 100.0, 103.0, 97.0, 100.0, sub_bars=sub_bars)
    assert trade.exit_price == pytest.approx(expected)
