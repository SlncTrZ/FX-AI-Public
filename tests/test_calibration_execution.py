"""Synthetic calibration execution contracts, 2026-11-07 17:51."""
from datetime import datetime, timedelta, timezone

import pytest

from forex_ai.strategy.contracts import Candle
from test_scoring_research_regressions import _bars, _buy_only, _calibration


def _candle(open: float=100, high: float=100, low: float=100, close: float=100, index=0):
    return Candle(datetime(2026, 1, 5, tzinfo=timezone.utc)+timedelta(minutes=15*index),
                  open, high, low, close, 1000)


def test_calibration_entry_uses_next_open_and_buy_ask():
    entries = []
    module = _calibration(evaluate_scoring_matrix=_buy_only)
    def simulate(candles, start_idx, side, entry, sl, tp, spread):
        entries.append((start_idx, side, entry, sl, tp, spread))
        return False, -1, "TIME_EXIT", 40
    module["simulate_trade_outcome"] = simulate
    bars = _bars(116)
    bars[75] = _candle(open=110, high=111, low=109, close=110, index=75)
    module["evaluate_dataset"](bars, "XAU", "synthetic", spread_pips=2, point_value=0.1)
    assert entries[0][0:3] == (75, "BUY", 110.2)


@pytest.mark.parametrize("side,entry,sl,tp,expected", [
    ("BUY", 100.2, 90.2, 120.2, -0.02),
    ("SELL", 100, 110, 80, -0.02),
])
def test_flat_bid_ask_round_trip_charges_one_spread(side, entry, sl, tp, expected):
    result = _calibration()["simulate_trade_outcome"]([_candle()], 0, side, entry, sl, tp, 0.2, max_bars=1)
    assert result == (False, expected, "TIME_EXIT", 1)


@pytest.mark.parametrize("side,open,high,low,sl,tp,expected", [
    ("BUY", 85, 86, 84, 90, 120, -1.5),
    ("SELL", 115, 116, 114, 110, 80, -1.52),
])
def test_stop_gap_exits_at_executable_open(side, open, high, low, sl, tp, expected):
    bars = [_candle(open=open, high=high, low=low, close=open)]
    result = _calibration()["simulate_trade_outcome"](bars, 0, side, 100, sl, tp, 0.2)
    assert result == (False, expected, "SL_GAP", 1)


@pytest.mark.parametrize("side,sl,tp", [("BUY", 90, 110), ("SELL", 110, 90)])
def test_both_barriers_touched_is_ambiguous_not_a_loss(side, sl, tp):
    bars = [_candle(high=112, low=88)]
    result = _calibration()["simulate_trade_outcome"](bars, 0, side, 100, sl, tp, 0.2)
    assert result == (None, None, "AMBIGUOUS_SL_TP", 1)


def test_positive_but_rounded_zero_time_exit_is_not_a_win():
    result = _calibration()["simulate_trade_outcome"](
        [_candle(high=100.004, close=100.004)], 0, "BUY", 100, 99, 102, 0, max_bars=1)
    assert result == (False, 0.0, "TIME_EXIT", 1)


@pytest.mark.parametrize("side,spread,max_bars", [("INVALID", 0, 1), ("BUY", -1, 1), ("BUY", 0, 0)])
def test_invalid_execution_inputs_raise(side, spread, max_bars):
    with pytest.raises(ValueError):
        _calibration()["simulate_trade_outcome"]([_candle()], 0, side, 100, 90, 120, spread, max_bars)


def test_no_future_bar_is_unknown_not_a_fabricated_loss():
    assert _calibration()["simulate_trade_outcome"]([], 0, "BUY", 100, 90, 120, 0) == (
        None, None, "UNKNOWN_NO_FUTURE_BAR", 0)


def test_truncated_data_does_not_fabricate_a_time_exit():
    assert _calibration()["simulate_trade_outcome"]([_candle()], 0, "BUY", 100, 90, 120, 0) == (
        None, None, "UNKNOWN_TRUNCATED_HORIZON", 1)


@pytest.mark.parametrize("values", [
    {"high": float("nan")}, {"high": 99}, {"close": 102},
])
def test_candle_contract_rejects_invalid_ohlc(values):
    with pytest.raises(ValueError):
        _candle(**values)


@pytest.mark.parametrize("side,expected_entry", [("BUY", 110.2), ("SELL", 110)])
def test_actual_next_open_fill_and_spread_in_ledger(side, expected_entry):
    # Keep arbitration out of this fixture: signal only the selected direction.
    from test_scoring_research_regressions import _result
    from forex_ai.market.scoring_matrix import ScoringMatrixResult
    def selected(history, entry_side, **kwargs):
        return _result(side, 0.5) if entry_side == side else ScoringMatrixResult(
            0, "FILTERED_DEAD_ZONE", {}, False, None, "TRANSITION", 1)
    bars = _bars(116)
    for i in range(75, len(bars)):
        bars[i] = _candle(open=110, high=110, low=110, close=110, index=i)
    metrics = _calibration(evaluate_scoring_matrix=selected)["evaluate_dataset"](bars, "XAU", "synthetic")
    trade = metrics["trade_ledger"][0]
    assert trade["entry_price"] == expected_entry
    assert trade["pnl_r"] < 0 and trade["win"] is False


def test_ambiguous_trade_cannot_enter_winrate_or_portfolio_totals():
    bars = _bars(160)
    bars[75] = _candle(high=110, low=90, index=75)
    metrics = _calibration(evaluate_scoring_matrix=_buy_only)["evaluate_dataset"](bars, "XAU", "synthetic")
    assert metrics["unknown_trades"] == 1
    assert metrics["win_rate"] is None and metrics["net_r"] is None
    assert metrics["max_drawdown_r"] is None
    assert len(metrics["trade_ledger"]) == 1  # Unknown exit prevents later overlapping decisions.
    assert metrics["trade_ledger"][0]["win"] is None
    assert metrics["execution_assumptions"]["cost_coverage"] == "SPREAD_ONLY"


@pytest.mark.parametrize("duration", [1, 40])
def test_actual_simulator_exit_sets_next_decision(duration):
    bars = _bars(200)
    if duration == 1:
        bars[75] = _candle(high=110, low=100, index=75)
    seen = []
    def score(history, **kwargs):
        seen.append(history[-1].time_utc)
        return _buy_only(history, **kwargs)
    module = _calibration(evaluate_scoring_matrix=score)
    metrics = module["evaluate_dataset"](bars, "XAU", "synthetic", spread_pips=0)
    ledger = metrics["trade_ledger"]
    assert ledger[0]["duration"] == duration
    assert ledger[1]["time"] == bars[75+duration].time_utc.isoformat()
    assert ledger[0]["entry_time"] == bars[75].time_utc.isoformat()


def test_breakeven_trade_is_not_counted_as_loss():
    module = _calibration(evaluate_scoring_matrix=_buy_only)
    module["simulate_trade_outcome"] = lambda *args, **kwargs: (False, 0.0, "TIME_EXIT", 5)
    bars = _bars(120)
    metrics = module["evaluate_dataset"](bars, "XAU", "synthetic")
    assert metrics["wins"] == 0
    assert metrics["losses"] == 0
    assert metrics["breakevens"] == 1
    assert metrics["avg_loss_r"] is None
    assert metrics["realized_rr"] is None
    assert metrics["expectancy"] == 0.0


def test_all_winners_has_null_avg_loss_not_fabricated_one_r():
    module = _calibration(evaluate_scoring_matrix=_buy_only)
    module["simulate_trade_outcome"] = lambda *args, **kwargs: (True, 1.5, "TP_HIT", 5)
    bars = _bars(120)
    metrics = module["evaluate_dataset"](bars, "XAU", "synthetic")
    assert metrics["wins"] == 1
    assert metrics["losses"] == 0
    assert metrics["breakevens"] == 0
    assert metrics["avg_win_r"] == 1.5
    assert metrics["avg_loss_r"] is None
    assert metrics["realized_rr"] is None


def test_cadence_reports_eligible_and_active_days_truthfully():
    module = _calibration(evaluate_scoring_matrix=_buy_only)
    # 288 bars = 3 days of 96 M15 bars
    bars = _bars(288)
    def simulate_once(candles, start_idx, *args, **kwargs):
        return True, 1.0, "TP_HIT", 200  # long holding so only 1 trade occurs
    module["simulate_trade_outcome"] = simulate_once
    metrics = module["evaluate_dataset"](bars, "XAU", "synthetic")
    assert metrics["total_trades"] == 1
    assert metrics["active_days"] == 1
    assert metrics["eligible_days"] == 3
    assert metrics["cadence_per_active_day"] == 1.0
    assert metrics["cadence_per_eligible_day"] == round(1 / 3, 2)
