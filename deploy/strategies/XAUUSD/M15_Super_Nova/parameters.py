"""Super Nova — package-local typed parameter schema (self-contained).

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


class SuperNovaParameters(_StrictModel):
    # Legacy *_usd names mean USD-quoted SYMBOL PRICE offsets, not account PnL.
    # Kept as serialized keys for existing owner-managed strategy.yaml files.
    decision_timeframe: str = "M5"
    confidence_min: float = Field(default=.80, ge=0, lt=1)
    fixed_lot: float = Field(default=.01, gt=0, allow_inf_nan=False)
    xau_sl_usd: float = Field(default=3, gt=0, lt=12, allow_inf_nan=False)
    xau_tp_usd: float = Field(default=6, gt=0, allow_inf_nan=False)
    btc_sl_usd: float = Field(default=3, gt=0, allow_inf_nan=False)
    btc_tp_usd: float = Field(default=6, gt=0, allow_inf_nan=False)
    max_signal_age_seconds: int = Field(default=120, ge=1, le=3600)
    max_tick_age_seconds: int = Field(default=5, ge=1, le=60)
    price_money_tolerance_usd: float = Field(default=.01, gt=0, le=.1)  # Legacy name: price-offset revalidation tolerance.
    account_units_per_usd: dict[str, float] = Field(default_factory=lambda: {"USD":1, "USC":100})  # Deprecated config-only; never scale SL/TP prices.

    @model_validator(mode="after")
    def validate_units(self):
        import math
        if self.decision_timeframe not in VALID_TIMEFRAMES:
            raise ValueError("invalid decision timeframe")
        if not self.account_units_per_usd or any(not math.isfinite(v) or v<=0 for v in self.account_units_per_usd.values()):
            raise ValueError("invalid USD account unit conversion")
        return self


class Parameters(SuperNovaParameters):
    """Package schema: strict unknowns; frozen semantics inherited."""

    model_config = ConfigDict(extra="forbid")
