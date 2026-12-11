"""Bounded runner regressions without campaign execution, 2026-11-07 17:20."""
import ast
from datetime import datetime, timedelta, timezone
from pathlib import Path
import math
import time
from typing import cast
from types import SimpleNamespace

import numpy as np
import pytest

from forex_ai.market.indicators import atr, OHLCV
from forex_ai.market.regime_classifier import classify_detailed_regime
from forex_ai.market.scoring_matrix import ScoringMatrixResult, evaluate_scoring_matrix
from forex_ai.strategy.contracts import Candle

ROOT = Path(__file__).resolve().parents[1]


def _functions(path, names, **dependencies):
    # Only inspected pure functions are compiled, never module-level campaigns.
    tree = ast.parse((ROOT / path).read_text(encoding="utf-8"))
    nodes: list[ast.stmt] = [node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name in names]
    assert len(nodes) == len(names)
    namespace = {"Candle": Candle, "Sequence": list, "Any": object, "cast": cast, "OHLCV": OHLCV,
                 "np": np, "math": math, "time": time, "atr": atr,
                 "evaluate_scoring_matrix": evaluate_scoring_matrix,
                 "classify_detailed_regime": classify_detailed_regime,
                 "SCORING_MIN_BARS": 75, **dependencies}
    exec(compile(ast.Module(body=nodes, type_ignores=[]), path, "exec"), namespace)
    return namespace


def _bars(count, close=100):
    start = datetime(2026, 1, 5, tzinfo=timezone.utc)
    return [Candle(start + timedelta(minutes=15*i), close, close+1, close-1, close, 1000)
            for i in range(count)]


def _result(side, threshold, score=0.9, regime="SIDEWAY_WIDE"):
    return ScoringMatrixResult(score if side == "BUY" else -score,
                               "CONFIRMED_"+side, {}, False, None, regime, 1.3,
                               {"effective_threshold": threshold})


def _calibration(**dependencies):
    return _functions("scripts/calibrate_scoring_matrix.py",
                      {"evaluate_dataset", "simulate_trade_outcome"}, **dependencies)

def _buy_only(bars, entry_side, **kwargs):
    if entry_side == "BUY":
        return _result(entry_side, 0.5)
    return ScoringMatrixResult(0, "FILTERED_DEAD_ZONE", {}, False, None, "TRANSITION", 1)


def test_calibration_provides_complete_divergence_history():
    observed = []
    def score(bars, **kwargs):
        observed.append(len(bars))
        return ScoringMatrixResult(0, "FILTERED_DEAD_ZONE", {}, False, None, "TRANSITION", 1)
    _calibration(evaluate_scoring_matrix=score)["evaluate_dataset"](_bars(120), "XAU", "fixture")
    assert observed and min(observed) >= 75


def test_sideway_threshold_is_consumed():
    seen = []
    def score(bars, entry_side, entry_price, atr_val, threshold):
        seen.append(threshold)
        return _result(entry_side, threshold)
    def regime(*args, **kwargs):
        return SimpleNamespace(regime="SIDEWAY_WIDE")
    _calibration(evaluate_scoring_matrix=score, classify_detailed_regime=regime)["evaluate_dataset"](
        _bars(120), "XAU", "fixture", min_threshold_sideway=0.7, min_threshold_trend=0.9)
    assert seen and set(seen) == {0.7}


def test_calibration_does_not_overlap_holding_periods():
    entries = []
    module = _calibration(evaluate_scoring_matrix=_buy_only)
    def simulate(candles, start_idx, *args, **kwargs):
        entries.append(start_idx)
        return False, -1, "TIME_EXIT", 5
    module["simulate_trade_outcome"] = simulate
    module["evaluate_dataset"](_bars(130), "XAU", "fixture")
    assert len(entries) > 1
    assert all(b-a >= 6 for a,b in zip(entries, entries[1:]))


def test_calibration_first_loss_draws_down_from_zero():
    module = _calibration(evaluate_scoring_matrix=_buy_only)
    module["simulate_trade_outcome"] = lambda *args, **kwargs: (False, -1, "TIME_EXIT", 40)
    metrics = module["evaluate_dataset"](_bars(116), "XAU", "fixture")
    assert metrics["max_drawdown_r"] == abs(metrics["net_r"])


def test_conflicting_equal_direction_scores_do_not_default_to_buy():
    module = _calibration(evaluate_scoring_matrix=lambda bars, entry_side, **kw: _result(entry_side, 0.5))
    metrics = module["evaluate_dataset"](_bars(116), "XAU", "fixture")
    assert metrics.get("total_trades", metrics.get("trades")) == 0


def test_sell_wins_larger_threshold_excess():
    sides = []
    module = _calibration(evaluate_scoring_matrix=lambda bars, entry_side, **kw:
                          _result(entry_side, 0.5, score=0.7 if entry_side == "BUY" else 0.9))
    def simulate(candles, start_idx, side, *args, **kwargs):
        sides.append(side)
        return False, -1, "TIME_EXIT", 40
    module["simulate_trade_outcome"] = simulate
    module["evaluate_dataset"](_bars(116), "XAU", "fixture")
    assert sides and set(sides) == {"SELL"}


def test_importing_calibration_does_not_create_output_directory(monkeypatch):
    import importlib.util
    def forbidden(*args, **kwargs):
        raise AssertionError("Import must not mkdir a campaign output directory")
    monkeypatch.setattr(Path, "mkdir", forbidden)
    spec = importlib.util.spec_from_file_location("calibration_import_check", ROOT / "scripts/calibrate_scoring_matrix.py")
    assert spec is not None and spec.loader is not None
    spec.loader.exec_module(importlib.util.module_from_spec(spec))


def test_gearbox_win_agrees_with_net_after_cost():
    module = _functions("scripts/run_gearbox_mc.py", {"simulate_3tier_dca"})
    bars = [Candle(datetime(2026,1,1,tzinfo=timezone.utc), 100, 100.07, 99.99, 100.07, 1000)]
    win, net, _, _ = module["simulate_3tier_dca"](bars, 0, "BUY", 100, 1, 0, max_bars=1)
    assert net < 0
    assert win is False

@pytest.mark.parametrize("side", ["BUY", "SELL"])
@pytest.mark.parametrize("target_r,expected_net", [
    (0.0494, -0.001), (0.0496, 0.0), (0.05, 0.0),
    (0.0504, 0.0), (0.0506, 0.001), (1.5, 1.45),
])
def test_gearbox_seed_tp_win_uses_returned_net(side, target_r, expected_net):
    module = _functions("scripts/run_gearbox_mc.py", {"simulate_3tier_dca"})
    start = datetime(2026, 1, 1, tzinfo=timezone.utc)
    high, low = (103, 100) if side == "BUY" else (100, 97)
    bars = [Candle(start, 100, high, low, 100, 1000)]
    win, net, tiers, duration = module["simulate_3tier_dca"](
        bars, 0, side, 100, 1, 0, target_r=target_r)
    assert (net, tiers, duration) == (expected_net, 1, 1)
    assert win is (net > 0)


@pytest.mark.parametrize("spread,expected_net", [
    (0.1, 0.257), (0.2796, 0.001), (0.28, 0.0),
    (0.2801, 0.0), (0.2804, -0.001), (1.0, -1.029),
])
def test_gearbox_sell_basket_tp_win_uses_returned_net(spread, expected_net):
    # Preserve legacy spread arithmetic here, not an assertion of correct fills.
    module = _functions("scripts/run_gearbox_mc.py", {"simulate_3tier_dca"})
    start = datetime(2026, 1, 1, tzinfo=timezone.utc)
    bars = [Candle(start, 100, 101.2-spread, 100, 100, 1000),
            Candle(start+timedelta(minutes=15), 100, 100, 99, 100, 1000)]
    win, net, tiers, duration = module["simulate_3tier_dca"](bars, 0, "SELL", 100, 1, spread)
    assert (net, tiers, duration) == (expected_net, 2, 2)
    assert win is (net > 0)


def test_gearbox_buy_basket_tp_win_uses_returned_net():
    module = _functions("scripts/run_gearbox_mc.py", {"simulate_3tier_dca"})
    start = datetime(2026, 1, 1, tzinfo=timezone.utc)
    bars = [Candle(start, 100, 100, 98.8, 100, 1000),
            Candle(start+timedelta(minutes=15), 100, 100, 100, 100, 1000)]
    win, net, tiers, duration = module["simulate_3tier_dca"](bars, 0, "BUY", 100, 1, 0)
    assert (net, tiers, duration) == (0.4, 2, 2)
    assert win is (net > 0)


@pytest.mark.parametrize("side", ["BUY", "SELL"])
def test_gearbox_emergency_exit_win_uses_returned_net(side):
    module = _functions("scripts/run_gearbox_mc.py", {"simulate_3tier_dca"})
    high, low = (100, 96) if side == "BUY" else (104, 100)
    bars = [Candle(datetime(2026,1,1,tzinfo=timezone.utc), 100, high, low, 100, 1000)]
    win, net, tiers, duration = module["simulate_3tier_dca"](bars, 0, side, 100, 1, 0)
    assert (net, tiers, duration) == (-2.436, 1, 1)
    assert win is (net > 0)


@pytest.mark.parametrize("side", ["BUY", "SELL"])
@pytest.mark.parametrize("expected_net", [-0.001, 0.0, 0.001])
def test_gearbox_time_exit_win_uses_returned_net(side, expected_net):
    module = _functions("scripts/run_gearbox_mc.py", {"simulate_3tier_dca"})
    price_change = (0.10 + expected_net) * 1.4
    close = 100 + price_change if side == "BUY" else 100 - price_change
    bars = [Candle(datetime(2026,1,1,tzinfo=timezone.utc), 100, max(100,close), min(100,close), close, 1000)]
    win, net, tiers, duration = module["simulate_3tier_dca"](bars, 0, side, 100, 1, 0, max_bars=1)
    assert (net, tiers, duration) == (expected_net, 1, 1)
    assert win is (net > 0)


@pytest.mark.parametrize("path", ["scripts/run_gearbox_mc.py", "scripts/probe_scrapping.py", "scripts/probe_golden.py"])
def test_all_matrix_research_windows_include_warmup(path):
    tree = ast.parse((ROOT / path).read_text(encoding="utf-8"))
    assignments = [node for node in ast.walk(tree) if isinstance(node, ast.Assign)
                   and any(isinstance(target, ast.Name) and target.id == "bars" for target in node.targets)]
    assert assignments
    for node in assignments:
        expression = ast.Expression(body=node.value)
        bars = eval(compile(expression, path, "eval"), {"candles": _bars(150), "i": 100, "SCORING_MIN_BARS": 75})
        assert len(bars) >= 75


@pytest.mark.parametrize("path", ["scripts/calibrate_scoring_matrix.py", "scripts/run_gearbox_mc.py"])
def test_campaign_requires_new_explicit_output_before_loading_data(path, tmp_path):
    output = tmp_path / "existing.json"
    output.write_text("historical-evidence", encoding="utf-8")
    module = _functions(path, {"main" if "calibrate" in path else "run_simulation"},
                        Path=Path, argparse=__import__("argparse"))
    function = module["main" if "calibrate" in path else "run_simulation"]
    with pytest.raises(FileExistsError):
        function(["--output", str(output)])
    assert output.read_text(encoding="utf-8") == "historical-evidence"
    with pytest.raises(SystemExit) as error:
        function([])
    assert error.value.code == 2
