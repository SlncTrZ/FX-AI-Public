"""Shared closed-bar evaluator for scoped LAB trend pullback ports."""
from __future__ import annotations

import math
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from forex_ai.market.indicators import atr, ema
from forex_ai.strategy.contracts import (
    DecisionEvidence,
    Invalidation,
    MarketSnapshot,
    StrategyConfig,
    StrategyResult,
    build_candidate,
)
from forex_ai.strategy.scope import market_scope_reason
from forex_ai.strategy.v3.base import BaseStrategy

_HISTORY_BARS = 240


class TrendPullbackParameters(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)

    decision_timeframe: Literal["H1", "M30"]
    fast_ema_bars: int = Field(ge=2, lt=_HISTORY_BARS)
    slow_ema_bars: int = Field(ge=3, le=_HISTORY_BARS // 3)
    signal_atr_bars: int = Field(ge=2, lt=_HISTORY_BARS)
    atr_bars: int = Field(ge=2, lt=_HISTORY_BARS)
    strength_atr_min: float = Field(ge=0)
    stop_atr_multiple: float = Field(gt=0)
    target_r: float = Field(gt=0)
    stop_lookback: int = Field(ge=0, le=_HISTORY_BARS)
    entry_max_spread_atr: float = Field(ge=0)
    session_start_hour: int | None = Field(ge=0, le=23)
    session_end_hour: int | None = Field(ge=1, le=24)
    expiry_minutes: int = Field(gt=0)
    sizing_mode: Literal["risk_budget"] = "risk_budget"
    proposed_risk_pct: str = "1.0"

    @model_validator(mode="after")
    def validate_windows(self) -> TrendPullbackParameters:
        if self.fast_ema_bars >= self.slow_ema_bars:
            raise ValueError("EMA periods must be ordered")
        start, end = self.session_start_hour, self.session_end_hour
        if (start is None) != (end is None) or (start is not None and end is not None and start >= end):
            raise ValueError("Invalid session window")
        return self


class ClosedTrendPullback(BaseStrategy):
    """Long-only, first-close seeded EMA recapture with an optional structure stop."""

    decision_timeframe: str
    bar_minutes: int

    def history_requirements(self, params: Any) -> dict[str, int]:
        return {self.decision_timeframe: _HISTORY_BARS}

    def evaluate(self, snapshot: MarketSnapshot, config: StrategyConfig, now_utc: datetime) -> StrategyResult:
        if (config.version.strategy_id != self.metadata.strategy_id
                or config.version.version != self.metadata.version
                or config.symbols != self.metadata.symbols
                or config.parameters.get("decision_timeframe") != self.decision_timeframe):
            return StrategyResult.no_setup("PACKAGE_BINDING_MISMATCH")
        if reason := market_scope_reason(config, snapshot):
            return StrategyResult.no_setup(reason)
        params = self.metadata.parameter_model.model_validate(config.parameters)
        if not isinstance(params, TrendPullbackParameters):
            return StrategyResult.no_setup("PACKAGE_BINDING_MISMATCH")
        if now_utc.tzinfo is None:
            return StrategyResult.no_setup("STRATEGY_TIMEZONE_UNVERIFIED")
        now = now_utc.astimezone(UTC)
        if (params.session_start_hour is not None and params.session_end_hour is not None
                and not params.session_start_hour <= now.hour < params.session_end_hour):
            return StrategyResult.no_setup("SESSION_BLACKOUT")
        timeframe = snapshot.timeframes.get(self.decision_timeframe)
        minimum = max(params.slow_ema_bars * 3, params.signal_atr_bars + 1,
                      params.atr_bars + 1, params.stop_lookback)
        if timeframe is None or len(timeframe.closed_bars) < minimum:
            return StrategyResult.no_setup("INSUFFICIENT_CLOSED_BARS")
        bars = timeframe.closed_bars[-_HISTORY_BARS:]
        if bars[-1].time_utc + timedelta(minutes=self.bar_minutes) > now:
            return StrategyResult.no_setup("LOOK_AHEAD_STRATEGY_BAR")
        signal_atr, stop_atr = atr(bars, params.signal_atr_bars), atr(bars, params.atr_bars)
        if not all(math.isfinite(v) and v > 0 for v in (signal_atr, stop_atr)):
            return StrategyResult.no_setup("INDICATOR_UNAVAILABLE")
        closes = [bar.close for bar in bars]
        fast_prev = ema(closes[:-1], params.fast_ema_bars)
        fast, slow = ema(closes, params.fast_ema_bars), ema(closes, params.slow_ema_bars)
        if not (fast > slow + params.strength_atr_min * signal_atr and fast > fast_prev
                and closes[-2] <= fast_prev and closes[-1] > fast):
            return StrategyResult.no_setup("NO_PULLBACK_RECAPTURE")
        if params.entry_max_spread_atr and snapshot.ask - snapshot.bid > params.entry_max_spread_atr * stop_atr:
            return StrategyResult.no_setup("SPREAD_ATR_LIMIT")
        entry = snapshot.ask
        anchor = min(bar.low for bar in bars[-params.stop_lookback:]) if params.stop_lookback else entry
        stop = anchor - params.stop_atr_multiple * stop_atr
        target = entry + (entry - stop) * params.target_r
        if not 0 < stop < entry < target or not math.isfinite(target):
            return StrategyResult.no_setup("INVALID_RISK_RANGE")
        evidence = DecisionEvidence(("TREND_PULLBACK_RECAPTURE",), {"signal_atr": signal_atr, "stop_atr": stop_atr})
        candidate = build_candidate(snapshot=snapshot, config=config, side="BUY", entry=entry,
                                    stop_loss=stop, take_profit=target, generated_at_utc=now,
                                    expires_at_utc=now + timedelta(minutes=params.expiry_minutes),
                                    evidence=evidence, decision_timeframe=self.decision_timeframe)
        return StrategyResult.from_candidate(candidate, evidence, Invalidation("STOP_LOSS", stop, "TREND_PULLBACK_STOP"))
