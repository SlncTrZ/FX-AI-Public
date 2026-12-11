"""Strategy Protocol V3 runtime package."""
from __future__ import annotations

from forex_ai.strategy.v3.base import BaseStrategy, PluginMetadata, register_strategy
from forex_ai.strategy.v3.registry import REGISTRY, StrategyRegistry, StrategyRegistryError
from forex_ai.strategy.v3.session import is_session_open
from forex_ai.strategy.v3.history import (
    CompositeIndicatorCache,
    HistoryRequirement,
    aggregate_history_requirements,
    slice_closed_bars,
)

__all__ = [
    "BaseStrategy",
    "PluginMetadata",
    "register_strategy",
    "REGISTRY",
    "StrategyRegistry",
    "StrategyRegistryError",
    "is_session_open",
    "CompositeIndicatorCache",
    "HistoryRequirement",
    "aggregate_history_requirements",
    "slice_closed_bars",
]
