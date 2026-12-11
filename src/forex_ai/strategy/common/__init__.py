"""Common shared strategy utilities (H1 bias, keylevel detection, session filters)."""
from __future__ import annotations

from forex_ai.strategy.common.h1_bias import evaluate_h1_trend_bias
from forex_ai.strategy.common.keylevel_detector import MarketStructureLevels, SwingPoint, Trendline, detect_swings, extract_structure
from forex_ai.strategy.common.session_filter import check_session_filter
from forex_ai.strategy.common.sizing import extract_proposed_sizing
from forex_ai.strategy.common.sl_normalization import (
    resolve_broker_stop_floor,
    resolve_symbol_min_stop,
    resolve_symbol_sl_bounds,
    resolve_symbol_sl_buffer,
)

__all__ = [
    "evaluate_h1_trend_bias",
    "check_session_filter",
    "extract_proposed_sizing",
    "resolve_broker_stop_floor",
    "resolve_symbol_min_stop",
    "resolve_symbol_sl_bounds",
    "resolve_symbol_sl_buffer",
    "MarketStructureLevels",
    "SwingPoint",
    "Trendline",
    "detect_swings",
    "extract_structure",
]
