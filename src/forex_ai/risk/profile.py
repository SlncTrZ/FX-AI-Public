from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from decimal import Decimal

from pydantic import BaseModel, ConfigDict, Field, model_validator


@dataclass(frozen=True)
class PortfolioRiskLimits:
    total_budget: Decimal
    correlated_budget: Decimal
    enforce_total: bool
    enforce_correlated: bool


class RiskProfile(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    max_risk_per_trade_pct: Decimal | None = Field(default=None, gt=0, le=Decimal("100"))
    max_total_open_risk_pct: Decimal = Field(gt=0, le=Decimal("100"))
    daily_loss_limit_pct: Decimal = Field(gt=0, le=Decimal("100"))
    weekly_loss_limit_pct: Decimal = Field(gt=0, le=Decimal("100"))
    max_active_orders: int = Field(gt=0)

    max_risk_per_trade_amount: Decimal | None = Field(default=None, gt=0)
    max_total_open_risk_amount: Decimal | None = Field(default=None, gt=0)
    daily_loss_limit_amount: Decimal | None = Field(default=None, gt=0)
    weekly_loss_limit_amount: Decimal | None = Field(default=None, gt=0)
    max_drawdown_amount: Decimal | None = Field(default=None, gt=0)

    min_risk_reward: Decimal = Field(default=Decimal("1.5"), gt=0)
    max_signal_age_seconds: int = Field(default=30, gt=0)
    max_tick_age_seconds: int = Field(default=5, gt=0)
    max_price_drift_pct: Decimal = Field(default=Decimal("0.25"), ge=0)
    # Execution compatibility only: max % increase in *the original fixed-lot
    # monetary stop loss*, never extra percentage points of account equity.
    max_price_rounding_risk_increase_pct: Decimal = Field(default=Decimal("1"), ge=0, le=Decimal("5"))
    max_spread_points: int = Field(default=100, ge=0)
    max_slippage_points: int = Field(default=50, ge=0)
    min_margin_reserve_pct: Decimal = Field(default=Decimal("20"), ge=0, lt=Decimal("100"))
    max_correlated_risk_pct: Decimal = Field(default=Decimal("3"), gt=0, le=Decimal("100"))
    cooldown_seconds: int = Field(default=0, ge=0)
    max_drawdown_pct: Decimal = Field(default=Decimal("10"), gt=0, le=Decimal("100"))
    conservative_fee_per_lot: Decimal = Field(default=Decimal("0"), ge=0)
    enable_tiered_compound: bool = False
    initial_deposit_v0: Decimal | None = Field(default=None, gt=0)
    allow_forced_min_lot: bool = False
    sizing_policy_fingerprint: str | None = None
    enabled: bool = True
    kill_switch: bool = False

    @model_validator(mode="after")
    def invariants(self):
        # Finite validation
        decimals = (
            self.max_total_open_risk_pct, self.daily_loss_limit_pct, self.weekly_loss_limit_pct,
            self.min_risk_reward, self.max_price_drift_pct,
            self.max_price_rounding_risk_increase_pct, self.min_margin_reserve_pct,
            self.max_correlated_risk_pct, self.max_drawdown_pct, self.conservative_fee_per_lot,
        )
        if any(not d.is_finite() for d in decimals):
            raise ValueError("risk profile decimal fields must be finite")
        optional_decimals = (
            self.max_risk_per_trade_pct,
            self.max_risk_per_trade_amount, self.max_total_open_risk_amount,
            self.daily_loss_limit_amount, self.weekly_loss_limit_amount,
            self.max_drawdown_amount, self.initial_deposit_v0,
        )
        if any(d is not None and not d.is_finite() for d in optional_decimals):
            raise ValueError("optional risk profile decimal fields must be finite")

        if self.max_risk_per_trade_pct is not None:
            if self.max_total_open_risk_pct < self.max_risk_per_trade_pct:
                raise ValueError("max_total_open_risk_pct must be >= max_risk_per_trade_pct")
        elif not self.enable_tiered_compound:
            raise ValueError("max_risk_per_trade_pct is required when enable_tiered_compound is False")

        if self.weekly_loss_limit_pct < self.daily_loss_limit_pct:
            raise ValueError("weekly_loss_limit_pct must be >= daily_loss_limit_pct")
        if self.max_total_open_risk_amount is not None and self.max_risk_per_trade_amount is not None:
            if self.max_total_open_risk_amount < self.max_risk_per_trade_amount:
                raise ValueError("max_total_open_risk_amount must be >= max_risk_per_trade_amount")
        if self.weekly_loss_limit_amount is not None and self.daily_loss_limit_amount is not None:
            if self.weekly_loss_limit_amount < self.daily_loss_limit_amount:
                raise ValueError("weekly_loss_limit_amount must be >= daily_loss_limit_amount")
        return self

    def canonical_json(self) -> str:
        payload = self.model_dump(mode="json")
        if self.enable_tiered_compound and not payload.get("sizing_policy_fingerprint"):
            from forex_ai.risk.sizing_policy import load_sizing_policy
            payload["sizing_policy_fingerprint"] = load_sizing_policy().fingerprint
        return json.dumps(payload, sort_keys=True, separators=(",", ":"))

    def portfolio_risk_limits(self, equity: Decimal) -> PortfolioRiskLimits:
        """Apply the same retained compatibility caps at scan and dispatch."""
        total = equity * self.max_total_open_risk_pct / 100
        if self.max_total_open_risk_amount is not None:
            total = min(total, self.max_total_open_risk_amount)
        return PortfolioRiskLimits(
            total_budget=total,
            correlated_budget=min(total, equity * self.max_correlated_risk_pct / 100),
            enforce_total=self.max_total_open_risk_pct < 100 or self.max_total_open_risk_amount is not None,
            enforce_correlated=self.max_correlated_risk_pct < 100,
        )

    @property
    def fingerprint(self) -> str:
        return hashlib.sha256(self.canonical_json().encode("utf-8")).hexdigest()
