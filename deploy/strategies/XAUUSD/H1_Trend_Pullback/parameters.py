"""Typed frozen preset for the H1 trend pullback."""
from typing import Literal

from forex_ai.strategy.common.trend_pullback import TrendPullbackParameters


class Parameters(TrendPullbackParameters):
    decision_timeframe: Literal["H1", "M30"] = "H1"
