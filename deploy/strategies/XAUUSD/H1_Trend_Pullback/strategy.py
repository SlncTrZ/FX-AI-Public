"""Scoped XAUUSD/H1 LAB trend pullback package."""
from forex_ai.strategy.common.trend_pullback import ClosedTrendPullback
from forex_ai.strategy.v3.base import register_strategy

from .parameters import Parameters


@register_strategy("xauusd_h1_trend_pullback", "1.0.0", Parameters, symbols=("XAUUSD",),
                   description="XAUUSD H1 Trend Pullback")
class Strategy(ClosedTrendPullback):
    decision_timeframe = "H1"
    bar_minutes = 60
