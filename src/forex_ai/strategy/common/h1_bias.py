"""Causal H1 Trend Bias Evaluation with fail-closed warm-up checks."""
from __future__ import annotations

from typing import Any, Mapping
from forex_ai.market.indicators import ema
from forex_ai.strategy.contracts import MarketSnapshot


def evaluate_h1_trend_bias(
    snapshot: MarketSnapshot,
    params: Mapping[str, Any],
    *,
    default_required: bool = True,
    default_fast: int = 20,
    default_slow: int = 50,
    min_bars_floor: int = 0,
) -> tuple[str, dict[str, Any] | None]:
    """Evaluate causal H1 EMA trend bias with fail-closed warm-up check.

    Returns:
        ("IGNORED", None) if require_h1_trend is False.
        ("UP" | "DOWN", None) if valid and warm-up satisfied.
        ("UNAVAILABLE", details_dict) if required but H1 is missing or insufficient.
    """
    if not bool(params.get("require_h1_trend", default_required)):
        return "IGNORED", None

    fast_period = int(params.get("h1_ema_fast_period", default_fast))
    slow_period = int(params.get("h1_ema_slow_period", default_slow))
    min_bars = max(min_bars_floor, fast_period, slow_period)

    h1_tf = snapshot.timeframes.get(str(params.get("bias_timeframe", "H1")))
    bars_count = len(h1_tf.closed_bars) if h1_tf else 0
    if not h1_tf or bars_count < min_bars:
        return "UNAVAILABLE", {
            "bars_count": bars_count,
            "min_required": min_bars,
            "fast_period": fast_period,
            "slow_period": slow_period,
        }

    h1_closes = [b.close for b in h1_tf.closed_bars]
    h1_fast = ema(h1_closes, fast_period)
    h1_slow = ema(h1_closes, slow_period)
    return ("UP" if h1_fast > h1_slow else "DOWN"), None
