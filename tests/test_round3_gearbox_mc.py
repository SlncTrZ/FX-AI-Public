"""R3-01/02 exact run_simulation regression with controlled synthetic samples only.

No market data is loaded and no source module-level campaign is executed.
"""
import argparse
import ast
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import random
import time

import numpy as np
import pytest


ROOT = Path(__file__).resolve().parents[1]


def _load_actual_runner(samples):
    source = (ROOT / "scripts/run_gearbox_mc.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    names = {"GearboxEngine", "run_simulation"}
    nodes = [node for node in tree.body
             if isinstance(node, (ast.ClassDef, ast.FunctionDef)) and node.name in names]
    assert {node.name for node in nodes} == names
    scope = {
        "argparse": argparse, "Path": Path, "datetime": datetime, "timezone": timezone,
        "json": json, "random": random, "time": time, "np": np,
        "extract_trades_for_samples": lambda: samples,
    }
    exec(compile(ast.Module(body=nodes, type_ignores=[]), "scripts/run_gearbox_mc.py", "exec"), scope)
    return scope["run_simulation"]


def _trade(enter, exit_, pnl_r, symbol):
    assert exit_ >= enter
    return {
        "time": enter - timedelta(minutes=5), "entry_time": enter, "exit_time": exit_,
        "date": enter.date().isoformat(), "symbol": symbol, "pnl_r": pnl_r,
    }


def _samples():
    utc = timezone.utc
    at = lambda day, hour, minute: datetime(2026, 1, day, hour, minute, tzinfo=utc)
    return {
        "Sample_3": ([
            _trade(at(5, 10, 0), at(5, 11, 0), +1.0, "XAU"),
            _trade(at(5, 10, 0), at(5, 11, 0), -0.5, "BTC"),
        ], [], "overlap multi-asset"),
        "Sample_2": ([
            _trade(at(6, 23, 45), at(7, 0, 20), -1.0, "XAU"),
        ], [], "cross-day hold"),
        "Sample_1": ([
            _trade(at(8, 10, 0), at(8, 11, 0), 0.0, "BTC"),
        ], [], "breakeven"),
    }


def test_r3_01_02_actual_runner_consumes_one_exit_outcome_per_trade(tmp_path):
    samples = _samples()
    runner = _load_actual_runner(samples)
    out = tmp_path / "synthetic.json"
    runner(["--output", str(out), "--mc-iterations", "5"])
    data = json.loads(out.read_text(encoding="utf-8"))
    assert data["mc_observation_count"] == 4
    assert data["mc_unique_trade_count"] == 4
    assert len(data["trade_ledger"]) == 4
    assert data["calendar_contract"] == "3x200_XAU_SESSION_UTC_INTERVALS_BTC_ALL_CALENDAR_DAYS"
    assert data["trade_counts_by_symbol"] == {"BTC": 2, "XAU": 2}
    assert len({row['trade_id'] for row in data['trade_ledger']}) == 4
    assert [row['exit_time_utc'] for row in data['trade_ledger']] == sorted(
        row['exit_time_utc'] for row in data['trade_ledger'])
    assert data["mc_exit_day_counts"] == {
        "2026-01-05": 2, "2026-01-07": 1, "2026-01-08": 1
    }
    assert data["mc_iterations"] == 5
    assert data["mc_grouping"] == "completed_trade_exit_utc_date"
    assert data["mc_scope"] == "realized_trade_sequence_sensitivity_not_portfolio_risk"
    assert "mc_99_dd" not in data
    assert "mc_sequence_99_dd_pct" in data


def test_r3_02_realized_sequence_is_seed_reproducible_and_no_clobber(tmp_path):
    runner = _load_actual_runner(_samples())
    out_a, out_b = tmp_path / "first.json", tmp_path / "second.json"
    runner(["--output", str(out_a), "--mc-iterations", "7"])
    runner(["--output", str(out_b), "--mc-iterations", "7"])
    assert json.loads(out_a.read_text(encoding="utf-8")) == json.loads(out_b.read_text(encoding="utf-8"))
    with pytest.raises(FileExistsError):
        runner(["--output", str(out_a), "--mc-iterations", "1"])

def test_r4_global_clock_across_samples_prevents_future_loss_from_sizing_earlier_btc(tmp_path):
    at = lambda day, hour: datetime(2026, 1, day, hour, tzinfo=timezone.utc)
    cases = {
        "Sample_3": ([_trade(at(5, 10), at(8, 18), -15.0, "XAU")], [], "older entry"),
        "Sample_2": ([_trade(at(6, 10), at(7, 11), +1.0, "BTC")], [], "overlap"),
        "Sample_1": ([_trade(at(9, 10), at(9, 11), +1.0, "BTC")], [], "later entry"),
    }
    out = tmp_path / "causal.json"
    _load_actual_runner(cases)(["--output", str(out), "--mc-iterations", "3"])
    data = json.loads(out.read_text(encoding="utf-8"))
    assert data["mc_observation_count"] == 3
    # First two entries must BOTH lock gear 3. The early XAU loss is
    # unknown to the BTC entry; only the third entry can be gear 1.
    assert data["gear_breakdown"]["gear_3_pct"] == 66.7
    assert data["gear_breakdown"]["gear_1_pct"] == 33.3
    assert [row['gear_at_entry'] for row in data['trade_ledger']] == [3, 3, 1]
    assert all(row['entry_time_utc'] <= row['exit_time_utc'] for row in data['trade_ledger'])


def _load_calendar_functions(bars_by_symbol, scorer, simulator):
    from bisect import bisect_right
    from datetime import timedelta
    from types import SimpleNamespace
    source = (ROOT / "scripts/run_gearbox_mc.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    names = {"build_sample_windows", "extract_trades_for_samples"}
    nodes = [n for n in tree.body
             if isinstance(n, ast.FunctionDef) and n.name in names]
    assert {n.name for n in nodes} == names

    def load(path, first, last):
        symbol = path.name.split("_", 1)[0]
        candles = bars_by_symbol[symbol]
        return candles, sorted({bar.time_utc.date().isoformat() for bar in candles})

    def classify(bars, side, *args, **kwargs):
        return SimpleNamespace(action=(
            "CONFIRMED_BUY" if side == "BUY" and scorer(bars[-1]) else "FILTERED"
        ))

    scope = {
        "datetime": datetime, "timezone": timezone, "timedelta": timedelta,
        "bisect_right": bisect_right, "SCORING_MIN_BARS": 75,
        "PARQUET_DIR": Path("/fixture"),
        "load_candles_slice": load,
        "atr": lambda bars, period: 1.0,
        "is_in_red_news_blackout": lambda *args: False,
        "evaluate_scoring_matrix": classify,
        "simulate_3tier_dca": simulator,
    }
    exec(compile(ast.Module(body=nodes, type_ignores=[]), "scripts/run_gearbox_mc.py", "exec"), scope)
    return scope


def _daily_ohlcv(start, count, price, weekdays_only=False):
    from forex_ai.strategy.contracts import Candle
    daily = []
    stamp = start
    while len(daily) < count:
        if not weekdays_only or stamp.weekday() < 5:
            daily.append(Candle(stamp, price, price + 1, price - 1, price, 100))
        stamp += timedelta(days=1)
    return daily


def test_r4_unified_utc_calendar_preserves_btc_weekends_and_cross_sample_cooldown():
    start = datetime(2024, 1, 1, 10, 0, tzinfo=timezone.utc)
    xau = _daily_ohlcv(start, 600, 100, weekdays_only=True)
    btc = _daily_ohlcv(start, 860, 200)
    # Confirm BTC every Saturday; each outcome lasts two daily BTC bars,
    # therefore Sunday entry and Monday exit. XAU never generates a trade.
    scope = _load_calendar_functions(
        {"XAUUSDm": xau, "BTCUSDm": btc},
        scorer=lambda bar: bar.open == 200 and bar.time_utc.weekday() == 5,
        simulator=lambda *args, **kwargs: (True, 1.0, 1, 2),
    )
    result = scope["extract_trades_for_samples"]()
    trades = [trade for key in ("Sample_3", "Sample_2", "Sample_1")
              for trade in result[key][0]]
    assert trades, "BTC weekend setup must survive the XAU calendar"
    assert all(trade["symbol"] == "BTCUSDm" for trade in trades)
    assert all(trade["time"].weekday() == 5 for trade in trades)
    assert all(trade["entry_time"].weekday() == 6 for trade in trades)
    assert all(trade["exit_time"].weekday() == 0 for trade in trades)
    assert len({trade["time"] for trade in trades}) == len(trades)
    assert all(len(result[name][1]) == 200 for name in ("Sample_3", "Sample_2", "Sample_1"))
    assert any(t["time"].date().isoformat() not in set(result[t["entry_sample"]][1])
               for t in trades), "Weekend sessions must not be gated by XAU dates"
    assert result["Sample_3"][2].endswith("UTC")


def test_r4_sample_windows_non_overlapping_with_trailing_btc_weekend():
    from datetime import timedelta
    xau_days = [str((datetime(2025, 1, 1) + timedelta(days=i)).date()) for i in range(600)]
    btc_days = xau_days + [str((datetime(2025, 1, 1) + timedelta(days=600 + i)).date())
                           for i in range(2)]
    scope = _load_calendar_functions(
        {}, scorer=lambda *_: False,
        simulator=lambda *args, **kwargs: (False, -1.0, 1, 2),
    )
    windows = scope["build_sample_windows"](xau_days, btc_days)
    assert [name for name, *_ in windows] == ["Sample_3", "Sample_2", "Sample_1"]
    assert windows[0][2] == windows[1][1]
    assert windows[1][2] == windows[2][1]
    assert windows[2][2] > btc_days[-1]
    assert sum(len(x) for x in (xau_days[:200], xau_days[200:400], xau_days[400:])) == 600

def test_r4_same_symbol_cooldown_survives_window_boundary_and_exit_credit():
    start = datetime(2024, 1, 1, 10, 0, tzinfo=timezone.utc)
    xau = _daily_ohlcv(start, 600, 100, weekdays_only=True)
    btc = _daily_ohlcv(start, 860, 200)
    boundary = xau[200].time_utc.date()
    preceding_day = boundary - timedelta(days=1)
    scope = _load_calendar_functions(
        {"XAUUSDm": xau, "BTCUSDm": btc},
        scorer=lambda bar: bar.open == 200 and bar.time_utc.date() in {preceding_day, boundary},
        simulator=lambda *args, **kwargs: (True, 1.0, 1, 4),
    )
    samples = scope["extract_trades_for_samples"]()
    all_trades = [t for name in ("Sample_3", "Sample_2", "Sample_1")
                  for t in samples[name][0]]
    assert len(all_trades) == 1
    trade = all_trades[0]
    assert trade["time"].date() == preceding_day
    assert trade["entry_sample"] == "Sample_3"
    assert trade["exit_sample"] == "Sample_2"
    assert trade["exit_time"] > datetime.combine(boundary, datetime.min.time(), timezone.utc)
