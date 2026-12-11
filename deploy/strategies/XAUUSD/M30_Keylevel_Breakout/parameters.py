"""Keylevel Breakout — package-local typed parameter schema (self-contained).

Wing: code | Topic: strategy_package | Updated: 2026-11-25 13:22

Typed model and constants moved verbatim from the reviewed built-in source
`src/forex_ai/strategy/config.py`; the package owns its preset schema and the
evaluator imports it from here.
"""
from __future__ import annotations

from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


class _StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    session_mode: str = Field(default="session")
    proposed_volume: Decimal | None = Field(default=None, gt=0, allow_inf_nan=False)
    proposed_risk_pct: Decimal | None = Field(default=None, gt=0, allow_inf_nan=False)
    sizing_mode: Literal["fixed_lot", "risk_budget", "tiered_compound"] | None = None
    # Absence means unchanged legacy strategy policy; explicit opt-in only.
    level_policy: Literal["off", "factor", "absolute"] | None = None

    @model_validator(mode="after")
    def validate_level_opt_in(self):
        if self.level_policy in ("factor", "absolute") and (
            self.sizing_mode != "risk_budget" or self.proposed_risk_pct is None
        ):
            raise ValueError("STRATEGY_LEVEL_POLICY_REQUIRES_RISK_BUDGET")
        return self

    @field_validator("proposed_volume", "proposed_risk_pct", mode="before")
    @classmethod
    def reject_boolean_money(cls, value):
        if isinstance(value, bool):
            raise ValueError("strategy sizing must be a positive finite decimal")
        return value


VALID_TIMEFRAMES: frozenset[str] = frozenset({"M1", "M5", "M15", "M30", "H1", "H4", "D1"})
VALID_TRIGGER_MODES: frozenset[str] = frozenset({"CROSS_DOWN", "CROSS_UP", "K_CROSS_D", "PINBAR"})
VALID_SL_MODES: frozenset[str] = frozenset({"ST_BUFFER", "ATR"})


class KeylevelBreakoutParameters(_StrictModel):
    decision_timeframe: str = "M30"
    target_r: float | None = Field(default=None, gt=0.0)
    min_stop_distance: float = Field(default=0.0, ge=0.0)
    left_bars: int = Field(default=15, ge=2)
    right_bars: int = Field(default=5, ge=1)
    require_h1_trend: bool = Field(default=True)
    h1_ema_fast_period: int = Field(default=50, ge=2)
    h1_ema_slow_period: int = Field(default=200, ge=2)
    atr_period: int = Field(default=14, ge=2)
    session_start_hour: float = Field(default=6.5, ge=0.0, le=24.0)
    session_end_hour: float = Field(default=16.5, ge=0.0, le=24.0)
    expiry_minutes: int = Field(default=120, gt=0)

    @model_validator(mode="after")
    def validate_invariants(self) -> KeylevelBreakoutParameters:
        if self.decision_timeframe not in VALID_TIMEFRAMES:
            raise ValueError(f"invalid decision_timeframe: {self.decision_timeframe}")
        if self.h1_ema_fast_period >= self.h1_ema_slow_period:
            raise ValueError(f"h1_ema_fast_period ({self.h1_ema_fast_period}) must be < h1_ema_slow_period ({self.h1_ema_slow_period})")
        if self.session_start_hour >= self.session_end_hour:
            raise ValueError(f"session_start_hour ({self.session_start_hour}) must be < session_end_hour ({self.session_end_hour})")
        return self


class Parameters(KeylevelBreakoutParameters):
    """Package schema: strict unknowns; frozen semantics inherited."""

    model_config = ConfigDict(extra="forbid")
