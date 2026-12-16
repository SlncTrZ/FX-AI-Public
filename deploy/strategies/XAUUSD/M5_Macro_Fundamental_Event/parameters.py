"""Macro Fundamental Event — package-local typed parameter schema (self-contained).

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


class MacroFundamentalEventParameters(_StrictModel):
    decision_timeframe: str = "M5"
    max_signal_age_minutes: int = Field(default=120, ge=5, le=1440)
    min_relevance_score: float = Field(default=0.60, ge=0.0, le=1.0)
    min_direction_confidence: float = Field(default=0.70, ge=0.0, le=1.0)
    pass2_min_confidence: float = Field(default=0.50, ge=0.0, le=1.0)
    required_closed_bars: int = Field(default=20, ge=20, le=100)
    max_tick_age_seconds: int = Field(default=15, ge=1, le=300)
    atr_period: int = Field(default=14, ge=2)
    stop_buffer_atr: float = Field(default=0.2, ge=0.0)
    min_stop_distance: float = Field(default=5.0, ge=0.0)
    max_risk_usd: float = Field(default=10.0, gt=0.0, lt=12.0)
    min_risk_atr: float = Field(default=0.2, gt=0.0)
    max_risk_atr: float = Field(default=6.0, gt=0.0)
    target_r: float = Field(default=2.0, gt=0.0)
    expiry_minutes: int = Field(default=120, gt=0)

    @model_validator(mode="after")
    def validate_invariants(self) -> MacroFundamentalEventParameters:
        # Macro uses risk-budget or explicit compound sizing, not fixed volume.
        if self.sizing_mode == "fixed_lot" or self.proposed_volume is not None:
            raise ValueError("MACRO_FIXED_VOLUME_NOT_SUPPORTED")
        if self.decision_timeframe not in VALID_TIMEFRAMES:
            raise ValueError(f"invalid decision_timeframe: {self.decision_timeframe}")
        if self.min_risk_atr >= self.max_risk_atr:
            raise ValueError(f"min_risk_atr ({self.min_risk_atr}) must be < max_risk_atr ({self.max_risk_atr})")
        if self.max_risk_usd < self.min_stop_distance:
            raise ValueError(f"max_risk_usd ({self.max_risk_usd}) must be >= min_stop_distance ({self.min_stop_distance})")
        return self


class Parameters(MacroFundamentalEventParameters):
    """Package schema: strict unknowns; frozen semantics inherited."""

    model_config = ConfigDict(extra="forbid")
