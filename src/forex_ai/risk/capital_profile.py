"""Typed Owner financial inputs, single effective resolver and stable identities.

Wing: risk | Topic: capital-profile | Updated: 2026-11-25 11:57

This module owns the *financial* input layer only (WP1.1/1.3/1.4, WP2.2/2.3/2.4):
an immutable Original Preset, a separate Owner-editable Operating Profile, typed
global limits, one deterministic resolver with per-field provenance, and
separate original/profile/effective/risk-decision fingerprints.

It deliberately does not size orders, size against the broker, mutate live
config, send Telegram, or grant execution authority. Alpha/geometry fields
(indicator, Entry, SL/TP, exit) are not part of this schema, so a profile edit
can never touch them. Nothing here is a new financial authority beside the
existing `RiskProfile`/`BrokerAwareRiskEngine` path; callers must integrate the
resolved values through that path under separate acceptance.
"""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from decimal import Decimal
from enum import Enum
from types import MappingProxyType
from typing import Any, Iterable, Literal, Mapping

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

_HUNDRED = Decimal("100")
OWNER_SIZING_BUDGET_FACTOR = Decimal("0.95")
_CAP_SIZING_VIOLATIONS = frozenset({"RISK_EXCEEDS_PER_TRADE_CAP", "RISK_EXCEEDS_TOTAL_OPEN_CAP"})


def blocking_capital_policy_violations(violations: Iterable[str]) -> tuple[str, ...]:
    """Nominal risk above a cap is bounded during sizing; other violations block."""
    return tuple(reason for reason in violations if reason not in _CAP_SIZING_VIOLATIONS)

# Only these strategy parameter keys are financial inputs an Owner profile may
# edit. Every other parameter (indicators, SL/TP geometry, exit logic) must stay
# byte-identical; enforcement lives in `financial_only_diff`.
FINANCIAL_PARAMETER_KEYS = frozenset({
    "proposed_risk_pct",
    "proposed_volume",
    "sizing_mode",
    "level_policy",
    "fixed_lot",
})


class CapitalProfileError(ValueError):
    """Deterministic, reason-coded rejection. Never a silent adjustment."""

    def __init__(self, code: str, detail: str | None = None) -> None:
        self.code = code
        super().__init__(code if not detail else f"{code}:{detail}")


class ProfileTaxonomy(str, Enum):
    ORIGINAL = "original"
    PERSONAL = "personal"
    FUND = "fund"
    CUSTOM = "custom"


class RiskUnit(str, Enum):
    PERCENT_POINTS = "percent_points"
    FRACTION = "fraction"


class CapitalBasis(str, Enum):
    EQUITY = "equity"
    BALANCE = "balance"
    ALLOCATED = "allocated"


class SizingMode(str, Enum):
    RISK_BUDGET = "risk_budget"
    TIERED_COMPOUND = "tiered_compound"
    FIXED_LOT = "fixed_lot"


class LevelPolicy(str, Enum):
    OFF = "off"
    FACTOR = "factor"
    ABSOLUTE = "absolute"


class DeRiskMode(str, Enum):
    EXACT_RISK = "exact_risk"
    ALLOW_DERISK = "allow_derisk"


class MinLotPolicy(str, Enum):
    BROKER_FLOOR = "broker"
    DENY = "deny"


def _canonical_json(payload: Any) -> str:
    def default(value: Any) -> Any:
        if isinstance(value, Enum):
            return value.value
        if isinstance(value, Decimal):
            return str(value)
        raise TypeError(f"unserializable {type(value)!r}")

    return json.dumps(payload, sort_keys=True, separators=(",", ":"), default=default)


def _digest(payload: Any) -> str:
    return hashlib.sha256(_canonical_json(payload).encode("utf-8")).hexdigest()


def _require_text(value: Any, code: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise CapitalProfileError(code)
    return value.strip()


def _check_finite(value: Decimal | None, name: str) -> None:
    if value is not None and not value.is_finite():
        raise CapitalProfileError("NON_FINITE_VALUE", name)


_CODE_RE = re.compile(r"[A-Z][A-Z0-9_]{2,}")


def _reason_code(exc: ValidationError) -> str:
    """Preserve deterministic reason codes instead of leaking a raw pydantic error."""
    error = exc.errors()[0]
    message = str(error.get("msg", ""))
    if "Value error, " in message:
        marker = message.split("Value error, ", 1)[1].strip()
        code = marker.split(":", 1)[0].strip()
        if _CODE_RE.fullmatch(code):
            return code
    location = ".".join(str(part) for part in error.get("loc", ()))
    suffix = re.sub(r"[^A-Z0-9]+", "_", location.upper()).strip("_") or "PAYLOAD"
    return f"INVALID_{suffix}"


class _StrictFinancialModel(BaseModel):
    """Strict model whose validation failures still carry a stable reason code."""

    def __init__(self, **data: Any) -> None:
        try:
            super().__init__(**data)
        except ValidationError as exc:
            raise CapitalProfileError(_reason_code(exc)) from None


class ProfileScope(_StrictFinancialModel):
    """Exact account/instance/strategy/symbol/timeframe identity."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    account_fingerprint: str
    strategy_id: str
    symbol: str
    decision_timeframe: str
    instance_id: str
    package_fingerprint: str | None = None
    preset_fingerprint: str | None = None

    @model_validator(mode="after")
    def _normalise(self):
        object.__setattr__(self, "account_fingerprint", _require_text(self.account_fingerprint, "ACCOUNT_FINGERPRINT_REQUIRED"))
        object.__setattr__(self, "strategy_id", _require_text(self.strategy_id, "STRATEGY_ID_REQUIRED"))
        object.__setattr__(self, "symbol", _require_text(self.symbol, "SYMBOL_REQUIRED").upper())
        object.__setattr__(self, "instance_id", _require_text(self.instance_id, "INSTANCE_ID_REQUIRED"))
        timeframe = _require_text(self.decision_timeframe, "DECISION_TIMEFRAME_REQUIRED").upper()
        if not timeframe.isalnum() or not timeframe[:1].isalpha() or not timeframe[-1].isdigit():
            raise CapitalProfileError("DECISION_TIMEFRAME_INVALID", timeframe)
        object.__setattr__(self, "decision_timeframe", timeframe)
        if (self.package_fingerprint is None) != (self.preset_fingerprint is None):
            raise CapitalProfileError("PACKAGE_FINGERPRINT_PAIR_REQUIRED")
        return self


class InstanceCaps(_StrictFinancialModel):
    """Optional per-instance restrictions; None means "not set here"."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    max_risk_per_trade_pct: Decimal | None = Field(default=None, gt=0, le=_HUNDRED)
    max_total_open_risk_pct: Decimal | None = Field(default=None, gt=0, le=_HUNDRED)
    daily_loss_limit_pct: Decimal | None = Field(default=None, gt=0, le=_HUNDRED)
    weekly_loss_limit_pct: Decimal | None = Field(default=None, gt=0, le=_HUNDRED)
    max_drawdown_pct: Decimal | None = Field(default=None, gt=0, le=_HUNDRED)
    max_active_orders: int | None = Field(default=None, gt=0)

    @model_validator(mode="after")
    def _validate(self):
        for name in ("max_risk_per_trade_pct", "max_total_open_risk_pct",
                     "daily_loss_limit_pct", "weekly_loss_limit_pct", "max_drawdown_pct"):
            _check_finite(getattr(self, name), name)
        daily, weekly = self.daily_loss_limit_pct, self.weekly_loss_limit_pct
        if daily is not None and weekly is not None and weekly < daily:
            raise CapitalProfileError("WEEKLY_BELOW_DAILY")
        per_trade, total = self.max_risk_per_trade_pct, self.max_total_open_risk_pct
        if per_trade is not None and total is not None and total < per_trade:
            raise CapitalProfileError("TOTAL_OPEN_BELOW_PER_TRADE")
        return self

    def as_dict(self) -> dict[str, Any]:
        return self.model_dump(mode="json")


class DeRiskPolicy(_StrictFinancialModel):
    """Owner-selected D06 behaviour; de-risk may only reduce, never increase."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    mode: DeRiskMode
    de_risk_after_losses: int | None = Field(default=None, gt=0)
    de_risk_factor: Decimal | None = Field(default=None, gt=0, lt=1)
    min_effective_risk_pct: Decimal | None = Field(default=None, gt=0, le=_HUNDRED)

    @model_validator(mode="after")
    def _validate(self):
        _check_finite(self.de_risk_factor, "de_risk_factor")
        _check_finite(self.min_effective_risk_pct, "min_effective_risk_pct")
        if self.mode is DeRiskMode.EXACT_RISK:
            if any(v is not None for v in (self.de_risk_after_losses, self.de_risk_factor, self.min_effective_risk_pct)):
                raise CapitalProfileError("EXACT_RISK_FORBIDS_DERISK_FIELDS")
        else:
            if (self.de_risk_after_losses is None or self.de_risk_factor is None
                    or self.min_effective_risk_pct is None):
                raise CapitalProfileError("ALLOW_DERISK_REQUIRES_TRIGGER_FACTOR_MINIMUM")
            if self.min_effective_risk_pct > _HUNDRED:
                raise CapitalProfileError("DERISK_MINIMUM_INVALID")
        return self

    def as_dict(self) -> dict[str, Any]:
        return self.model_dump(mode="json")


class FinancialInputs(_StrictFinancialModel):
    """Shared financial field set; None means inherit (Operating) / unset (Original)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    sizing_mode: SizingMode | None = None
    risk_per_trade: Decimal | None = Field(default=None, gt=0)
    risk_unit: RiskUnit = RiskUnit.PERCENT_POINTS
    fixed_volume: Decimal | None = Field(default=None, gt=0)
    level_policy: LevelPolicy | None = None
    capital_basis: CapitalBasis | None = None
    allocated_capital_amount: Decimal | None = Field(default=None, gt=0)
    derisk: DeRiskPolicy | None = None
    min_lot_floor: MinLotPolicy | None = None
    caps: InstanceCaps = Field(default_factory=InstanceCaps)

    @model_validator(mode="after")
    def _validate_financials(self):
        _check_finite(self.risk_per_trade, "risk_per_trade")
        _check_finite(self.fixed_volume, "fixed_volume")
        _check_finite(self.allocated_capital_amount, "allocated_capital_amount")
        if self.risk_per_trade is not None and self.risk_unit is RiskUnit.FRACTION and self.risk_per_trade > 1:
            raise CapitalProfileError("RISK_FRACTION_OUT_OF_RANGE")
        if self.risk_per_trade is not None and self.risk_unit is RiskUnit.PERCENT_POINTS and self.risk_per_trade > _HUNDRED:
            raise CapitalProfileError("RISK_PERCENT_OUT_OF_RANGE")
        if self.risk_per_trade is not None and self.fixed_volume is not None:
            raise CapitalProfileError("AMBIGUOUS_RISK_AND_FIXED_VOLUME")
        if self.capital_basis is CapitalBasis.ALLOCATED and self.allocated_capital_amount is None:
            raise CapitalProfileError("ALLOCATED_CAPITAL_AMOUNT_REQUIRED")
        if self.capital_basis is not None and self.capital_basis is not CapitalBasis.ALLOCATED \
                and self.allocated_capital_amount is not None:
            raise CapitalProfileError("ALLOCATED_AMOUNT_WITHOUT_ALLOCATED_BASIS")
        if self.sizing_mode is SizingMode.FIXED_LOT:
            if self.level_policy not in (None, LevelPolicy.OFF):
                raise CapitalProfileError("FIXED_LOT_FORBIDS_LEVEL_POLICY")
            if self.risk_per_trade is not None:
                raise CapitalProfileError("FIXED_LOT_FORBIDS_RISK_PCT")
            if self.derisk is not None and self.derisk.mode is not DeRiskMode.EXACT_RISK:
                raise CapitalProfileError("FIXED_LOT_FORBIDS_DERISK")
        if self.sizing_mode in (SizingMode.RISK_BUDGET, SizingMode.TIERED_COMPOUND) and self.fixed_volume is not None:
            raise CapitalProfileError("RISK_MODE_FORBIDS_FIXED_VOLUME")
        per_trade, total = self.caps.max_risk_per_trade_pct, self.caps.max_total_open_risk_pct
        if per_trade is not None and total is not None and total < per_trade:
            raise CapitalProfileError("TOTAL_OPEN_BELOW_PER_TRADE")
        risk_pct = self.risk_per_trade_pct
        if risk_pct is not None and total is not None and risk_pct > total:
            raise CapitalProfileError("RISK_EXCEEDS_TOTAL_OPEN_CAP")
        return self

    @property
    def risk_per_trade_pct(self) -> Decimal | None:
        """Risk expressed as percentage points, regardless of the input unit."""
        if self.risk_per_trade is None:
            return None
        if self.risk_unit is RiskUnit.FRACTION:
            return self.risk_per_trade * _HUNDRED
        return self.risk_per_trade

    def as_dict(self) -> dict[str, Any]:
        return self.model_dump(mode="json")


class OriginalPresetProfile(FinancialInputs):
    """Immutable research/package baseline. Never rewritten by an Owner edit."""

    taxonomy: Literal[ProfileTaxonomy.ORIGINAL] = ProfileTaxonomy.ORIGINAL
    scope: ProfileScope
    revision: int = Field(default=1, gt=0)

    @property
    def fingerprint(self) -> str:
        return _digest({"kind": "original_preset", **self.as_dict()})


class OperatingProfile(FinancialInputs):
    """Owner-editable financial inputs; None fields inherit the Original Preset."""

    taxonomy: ProfileTaxonomy = ProfileTaxonomy.PERSONAL
    scope: ProfileScope
    revision: int = Field(default=1, gt=0)

    @model_validator(mode="after")
    def _taxonomy(self):
        if self.taxonomy is ProfileTaxonomy.ORIGINAL:
            raise CapitalProfileError("OPERATING_TAXONOMY_CANNOT_BE_ORIGINAL")
        return self

    @property
    def fingerprint(self) -> str:
        return _digest({"kind": "operating_profile", **self.as_dict()})


class GlobalLimits(_StrictFinancialModel):
    """System/account limits enforced for every strategy, Built-in and LAB."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    schema_version: Literal[1] = 1
    account_fingerprint: str
    min_lot_floor: MinLotPolicy
    max_risk_per_trade_pct: Decimal | None = Field(default=None, gt=0, le=_HUNDRED)
    max_total_open_risk_pct: Decimal | None = Field(default=None, gt=0, le=_HUNDRED)
    daily_loss_limit_pct: Decimal | None = Field(default=None, gt=0, le=_HUNDRED)
    weekly_loss_limit_pct: Decimal | None = Field(default=None, gt=0, le=_HUNDRED)
    max_drawdown_pct: Decimal | None = Field(default=None, gt=0, le=_HUNDRED)
    max_active_orders: int | None = Field(default=None, gt=0)

    @model_validator(mode="after")
    def _validate(self):
        object.__setattr__(self, "account_fingerprint",
                           _require_text(self.account_fingerprint, "ACCOUNT_FINGERPRINT_REQUIRED"))
        for name in ("max_risk_per_trade_pct", "max_total_open_risk_pct",
                     "daily_loss_limit_pct", "weekly_loss_limit_pct", "max_drawdown_pct"):
            _check_finite(getattr(self, name), name)
        daily, weekly = self.daily_loss_limit_pct, self.weekly_loss_limit_pct
        if daily is not None and weekly is not None and weekly < daily:
            raise CapitalProfileError("WEEKLY_BELOW_DAILY")
        per_trade, total = self.max_risk_per_trade_pct, self.max_total_open_risk_pct
        if per_trade is not None and total is not None and total < per_trade:
            raise CapitalProfileError("TOTAL_OPEN_BELOW_PER_TRADE")
        return self

    def as_dict(self) -> dict[str, Any]:
        return self.model_dump(mode="json")

    @property
    def fingerprint(self) -> str:
        return _digest({"kind": "global_limits", **self.as_dict()})


@dataclass(frozen=True)
class EffectiveCapitalPolicy:
    """Resolved financial values with explicit provenance. No ambiguity remains."""

    scope: ProfileScope
    sizing_mode: SizingMode
    risk_per_trade_pct: Decimal | None
    fixed_volume: Decimal | None
    level_policy: LevelPolicy
    capital_basis: CapitalBasis
    allocated_capital_amount: Decimal | None
    derisk: DeRiskPolicy
    min_lot_floor: MinLotPolicy
    caps: InstanceCaps
    provenance: Mapping[str, str]
    original_fingerprint: str
    operating_fingerprint: str | None
    global_limits_fingerprint: str
    violations: tuple[str, ...] = ()
    account_fingerprint: str = field(default="")
    declared_caps: InstanceCaps = field(default_factory=InstanceCaps)
    owner_sizing_budget: bool = False

    def __post_init__(self) -> None:
        object.__setattr__(self, "provenance", MappingProxyType(dict(self.provenance)))
        object.__setattr__(self, "violations", tuple(self.violations))
        if not self.account_fingerprint:
            object.__setattr__(self, "account_fingerprint", self.scope.account_fingerprint)

    @property
    def identity(self) -> Mapping[str, str | None]:
        """Separate identities: original, operating profile, effective, limits."""
        return MappingProxyType({
            "original_preset_fingerprint": self.original_fingerprint,
            "operating_profile_fingerprint": self.operating_fingerprint,
            "effective_policy_fingerprint": self.fingerprint,
            "global_limits_fingerprint": self.global_limits_fingerprint,
        })

    def as_dict(self) -> dict[str, Any]:
        return {
            "scope": self.scope.model_dump(mode="json"),
            "sizing_mode": self.sizing_mode.value,
            "risk_per_trade_pct": None if self.risk_per_trade_pct is None else str(self.risk_per_trade_pct),
            "fixed_volume": None if self.fixed_volume is None else str(self.fixed_volume),
            "level_policy": self.level_policy.value,
            "capital_basis": self.capital_basis.value,
            "allocated_capital_amount": (
                None if self.allocated_capital_amount is None else str(self.allocated_capital_amount)
            ),
            "derisk": self.derisk.as_dict(),
            "min_lot_floor": self.min_lot_floor.value,
            "caps": self.caps.as_dict(),
            "provenance": dict(self.provenance),
            "violations": list(self.violations),
        }

    @property
    def fingerprint(self) -> str:
        payload = {
            "kind": "effective_capital_policy",
            "values": self.as_dict(),
            "original": self.original_fingerprint,
            "operating": self.operating_fingerprint,
            "limits": self.global_limits_fingerprint,
        }
        if self.declared_caps.max_total_open_risk_pct is not None or self.declared_caps.max_active_orders is not None:
            payload["declared_caps"] = self.declared_caps.as_dict()
        if self.owner_sizing_budget:
            payload["owner_sizing_budget_factor"] = str(OWNER_SIZING_BUDGET_FACTOR)
        return _digest(payload)


def _require_complete(values: Mapping[str, Any]) -> None:
    """Fail closed on every financial field still unresolved after the merge."""
    for name in ("sizing_mode", "capital_basis", "derisk", "min_lot_floor"):
        if values.get(name) is None:
            raise CapitalProfileError(f"{name.upper()}_UNSET")
    mode = values["sizing_mode"]
    if mode is SizingMode.RISK_BUDGET and values.get("risk_per_trade_pct") is None:
        raise CapitalProfileError("RISK_PER_TRADE_UNSET")
    if mode is SizingMode.FIXED_LOT and values.get("fixed_volume") is None:
        raise CapitalProfileError("FIXED_VOLUME_UNSET")


def _pick(operating: Any, original: Any, name: str, provenance: dict[str, str]) -> Any:
    if operating is not None:
        provenance[name] = "operating"
        return operating
    if original is not None:
        provenance[name] = "original"
        return original
    provenance[name] = "unset"
    return None


def resolve_effective_policy(
    *,
    original: OriginalPresetProfile,
    operating: OperatingProfile | None,
    limits: GlobalLimits,
    use_owner_sizing_budget: bool = False,
) -> EffectiveCapitalPolicy:
    """Merge Original + Operating + global limits with downward-only caps.

    Precedence is field-by-field: Operating overrides Original for fields it
    explicitly sets, global limits can only tighten (min) the result, and
    anything left unset raises instead of inventing a financial value.
    """
    if operating is not None and operating.scope != original.scope:
        raise CapitalProfileError("SCOPE_MISMATCH")
    if limits.account_fingerprint != original.scope.account_fingerprint:
        raise CapitalProfileError("ACCOUNT_SCOPE_MISMATCH")

    provenance: dict[str, str] = {}
    violations: list[str] = []
    sizing_mode = _pick(operating.sizing_mode if operating else None, original.sizing_mode,
                        "sizing_mode", provenance)

    operating_risk_pct = None if operating is None else operating.risk_per_trade_pct
    risk_pct = _pick(operating_risk_pct, original.risk_per_trade_pct, "risk_per_trade_pct", provenance)
    fixed_volume = _pick(operating.fixed_volume if operating else None, original.fixed_volume,
                         "fixed_volume", provenance)
    level_policy = _pick(operating.level_policy if operating else None, original.level_policy,
                         "level_policy", provenance)
    capital_basis = _pick(operating.capital_basis if operating else None, original.capital_basis,
                          "capital_basis", provenance)
    allocated = _pick(operating.allocated_capital_amount if operating else None,
                      original.allocated_capital_amount, "allocated_capital_amount", provenance)
    derisk = _pick(operating.derisk if operating else None, original.derisk, "derisk", provenance)

    operating_caps = operating.caps if operating else InstanceCaps()
    original_caps = original.caps
    caps_values: dict[str, Any] = {}
    for name in InstanceCaps.model_fields:
        caps_values[name] = _pick(getattr(operating_caps, name), getattr(original_caps, name),
                                  f"caps.{name}", provenance)

    owner_sizing_budget = (
        use_owner_sizing_budget and limits.max_risk_per_trade_pct is not None
        and sizing_mode in (SizingMode.RISK_BUDGET, SizingMode.TIERED_COMPOUND)
    )
    if owner_sizing_budget:
        sizing_mode = SizingMode.RISK_BUDGET
        risk_pct = limits.max_risk_per_trade_pct
        level_policy = LevelPolicy.OFF
        for name in ("sizing_mode", "risk_per_trade_pct", "level_policy"):
            provenance[name] = "owner_account_budget"

    if sizing_mode is SizingMode.FIXED_LOT and risk_pct is not None:
        raise CapitalProfileError("FIXED_LOT_FORBIDS_RISK_PCT")
    if sizing_mode not in (SizingMode.FIXED_LOT, None) and fixed_volume is not None:
        raise CapitalProfileError("RISK_MODE_FORBIDS_FIXED_VOLUME")
    if sizing_mode is SizingMode.FIXED_LOT and level_policy not in (None, LevelPolicy.OFF):
        raise CapitalProfileError("FIXED_LOT_FORBIDS_LEVEL_POLICY")
    if level_policy not in (None, LevelPolicy.OFF) and sizing_mode is not SizingMode.RISK_BUDGET:
        raise CapitalProfileError("LEVEL_POLICY_REQUIRES_RISK_BUDGET")
    if capital_basis is CapitalBasis.ALLOCATED and allocated is None:
        raise CapitalProfileError("ALLOCATED_CAPITAL_AMOUNT_REQUIRED")
    if (not owner_sizing_budget and risk_pct is not None and derisk is not None
            and derisk.mode is DeRiskMode.ALLOW_DERISK
            and derisk.min_effective_risk_pct is not None
            and risk_pct < derisk.min_effective_risk_pct):
        raise CapitalProfileError("DERISK_MINIMUM_ABOVE_RISK")

    # Keep declared caps for money checks where instance and account bases can differ.
    declared_caps = InstanceCaps(**caps_values)
    # Global limits: ceiling only. Equal values keep the instance provenance.
    for name, global_value in (
        ("max_risk_per_trade_pct", limits.max_risk_per_trade_pct),
        ("max_total_open_risk_pct", limits.max_total_open_risk_pct),
        ("daily_loss_limit_pct", limits.daily_loss_limit_pct),
        ("weekly_loss_limit_pct", limits.weekly_loss_limit_pct),
        ("max_drawdown_pct", limits.max_drawdown_pct),
        ("max_active_orders", limits.max_active_orders),
    ):
        key = f"caps.{name}"
        current = caps_values[name]
        if global_value is None:
            continue
        if current is None or global_value < current:
            caps_values[name] = global_value
            provenance[key] = "global_cap"

    if risk_pct is not None:
        per_trade = caps_values["max_risk_per_trade_pct"]
        total = caps_values["max_total_open_risk_pct"]
        if per_trade is not None and risk_pct > per_trade:
            violations.append("RISK_EXCEEDS_PER_TRADE_CAP")
        if total is not None and risk_pct > total:
            violations.append("RISK_EXCEEDS_TOTAL_OPEN_CAP")

    # SSOT-02: the broker minimum-lot floor is global policy, not per-strategy.
    declared_floor = _pick(operating.min_lot_floor if operating else None, original.min_lot_floor,
                           "min_lot_floor", provenance)
    if declared_floor is not None and declared_floor is not limits.min_lot_floor:
        raise CapitalProfileError("MIN_LOT_POLICY_CONFLICT", declared_floor.value)
    provenance["min_lot_floor"] = "global"
    min_lot_floor = limits.min_lot_floor

    resolved = {
        "sizing_mode": sizing_mode,
        "risk_per_trade_pct": risk_pct,
        "fixed_volume": fixed_volume,
        "capital_basis": capital_basis,
        "derisk": derisk,
        "min_lot_floor": min_lot_floor,
    }
    _require_complete(resolved)
    if sizing_mode is SizingMode.FIXED_LOT and derisk.mode is not DeRiskMode.EXACT_RISK:
        raise CapitalProfileError("FIXED_LOT_FORBIDS_DERISK")

    caps = InstanceCaps(**caps_values)
    return EffectiveCapitalPolicy(
        scope=original.scope,
        sizing_mode=sizing_mode,
        risk_per_trade_pct=risk_pct,
        fixed_volume=fixed_volume,
        level_policy=level_policy or LevelPolicy.OFF,
        capital_basis=capital_basis,
        allocated_capital_amount=allocated,
        derisk=derisk,
        min_lot_floor=min_lot_floor,
        caps=caps,
        provenance=provenance,
        original_fingerprint=original.fingerprint,
        operating_fingerprint=None if operating is None else operating.fingerprint,
        global_limits_fingerprint=limits.fingerprint,
        violations=tuple(violations),
        declared_caps=declared_caps,
        owner_sizing_budget=owner_sizing_budget,
    )


def risk_decision_fingerprint(
    effective: EffectiveCapitalPolicy,
    *,
    candidate_id: str,
    config_revision: int | str,
    account_fingerprint: str | None = None,
) -> str:
    """Stable idempotency key for an approved risk decision.

    Same candidate + same effective policy + same config revision yields the
    same fingerprint on retry, so a profile edit cannot duplicate the candidate
    or reset an existing quota. A changed profile or revision changes it.
    """
    candidate = _require_text(candidate_id, "CANDIDATE_ID_REQUIRED")
    account = _require_text(account_fingerprint or effective.account_fingerprint,
                            "ACCOUNT_FINGERPRINT_REQUIRED")
    if account != effective.account_fingerprint:
        raise CapitalProfileError("ACCOUNT_SCOPE_MISMATCH")
    if not ((type(config_revision) is int and config_revision >= 1)
            or (isinstance(config_revision, str) and re.fullmatch(r"[a-f0-9]{64}", config_revision))):
        raise CapitalProfileError("CONFIG_REVISION_INVALID")
    return _digest({
        "kind": "risk_decision",
        "effective_policy": effective.fingerprint,
        "candidate_id": candidate,
        "account_fingerprint": account,
        "config_revision": config_revision,
    })


def financial_only_diff(before: Mapping[str, Any], after: Mapping[str, Any]) -> tuple[str, ...]:
    """Validate an Owner profile edit against the Alpha boundary.

    Raises when any non-financial parameter changed. Returns the changed
    financial keys, so callers can reject no-op edits or record provenance.
    """
    changed = {key for key in set(before) | set(after) if before.get(key) != after.get(key)}
    forbidden = sorted(changed - FINANCIAL_PARAMETER_KEYS)
    if forbidden:
        raise CapitalProfileError("NON_FINANCIAL_MUTATION", ",".join(forbidden))
    return tuple(sorted(changed))


def original_profile_from_parameters(
    *,
    scope: ProfileScope,
    parameters: Mapping[str, Any],
    capital_basis: CapitalBasis,
    min_lot_floor: MinLotPolicy = MinLotPolicy.BROKER_FLOOR,
    derisk: DeRiskPolicy | None = None,
    caps: InstanceCaps | None = None,
    revision: int = 1,
) -> OriginalPresetProfile:
    """Map reviewed legacy schema parameters to a typed Original Preset.

    Only explicit financial keys are read; there is no wildcard fallback and no
    invented risk default. Missing financial identity stays unset so that
    resolution fails closed instead of guessing.
    """
    from forex_ai.strategy.common.sizing import extract_proposed_sizing

    try:
        sizing = extract_proposed_sizing(parameters)
    except ValueError as exc:
        raise CapitalProfileError("INVALID_SIZING_INPUT", str(exc)) from None
    raw_level = parameters.get("level_policy")
    try:
        level_policy = LevelPolicy(raw_level) if raw_level is not None else None
    except ValueError:
        raise CapitalProfileError("INVALID_LEVEL_POLICY", str(raw_level)) from None
    fixed_lot = parameters.get("fixed_lot")
    if fixed_lot is not None and "proposed_volume" in sizing:
        raise CapitalProfileError("AMBIGUOUS_FIXED_LOT_SOURCES")

    mode = sizing.get("sizing_mode")
    if mode is None:
        if "proposed_volume" in sizing or fixed_lot is not None:
            mode = SizingMode.FIXED_LOT
        elif "proposed_risk_pct" in sizing:
            mode = SizingMode.RISK_BUDGET
        else:
            raise CapitalProfileError("SIZING_MODE_UNAVAILABLE")
    else:
        try:
            mode = SizingMode(mode)
        except ValueError:
            raise CapitalProfileError("INVALID_SIZING_MODE", str(mode)) from None

    fixed_volume = sizing.get("proposed_volume")
    if fixed_volume is None and mode is SizingMode.FIXED_LOT and fixed_lot is not None:
        fixed = extract_proposed_sizing({"proposed_volume": fixed_lot})
        fixed_volume = fixed["proposed_volume"]

    if derisk is None:
        derisk = DeRiskPolicy(mode=DeRiskMode.EXACT_RISK)

    return OriginalPresetProfile(
        taxonomy=ProfileTaxonomy.ORIGINAL,
        scope=scope,
        revision=revision,
        sizing_mode=mode,
        risk_per_trade=sizing.get("proposed_risk_pct"),
        risk_unit=RiskUnit.PERCENT_POINTS,
        fixed_volume=fixed_volume,
        level_policy=level_policy,
        capital_basis=capital_basis,
        derisk=derisk,
        min_lot_floor=min_lot_floor,
        caps=caps or InstanceCaps(),
    )


def operating_profile_from_parameters(
    *,
    scope: ProfileScope,
    parameters: Mapping[str, Any],
    taxonomy: ProfileTaxonomy = ProfileTaxonomy.PERSONAL,
    capital_basis: CapitalBasis | None = None,
    allocated_capital_amount: Decimal | None = None,
    min_lot_floor: MinLotPolicy | None = None,
    derisk: DeRiskPolicy | None = None,
    caps: InstanceCaps | None = None,
    revision: int = 1,
) -> OperatingProfile:
    """Map owner-configured parameters to a typed Operating Profile.

    Extracts financial keys (proposed_risk_pct, proposed_volume, sizing_mode,
    fixed_lot, level_policy) without touching Alpha geometry parameters.
    """
    from forex_ai.strategy.common.sizing import extract_proposed_sizing

    try:
        sizing = extract_proposed_sizing(parameters)
    except ValueError as exc:
        raise CapitalProfileError("INVALID_SIZING_INPUT", str(exc)) from None
    raw_level = parameters.get("level_policy")
    try:
        level_policy = LevelPolicy(raw_level) if raw_level is not None else None
    except ValueError:
        raise CapitalProfileError("INVALID_LEVEL_POLICY", str(raw_level)) from None
    fixed_lot = parameters.get("fixed_lot")
    if fixed_lot is not None and "proposed_volume" in sizing:
        raise CapitalProfileError("AMBIGUOUS_FIXED_LOT_SOURCES")

    mode = sizing.get("sizing_mode")
    if mode is not None:
        try:
            mode = SizingMode(mode)
        except ValueError:
            raise CapitalProfileError("INVALID_SIZING_MODE", str(mode)) from None

    fixed_volume = sizing.get("proposed_volume")
    if fixed_volume is None and mode is SizingMode.FIXED_LOT and fixed_lot is not None:
        fixed = extract_proposed_sizing({"proposed_volume": fixed_lot})
        fixed_volume = fixed["proposed_volume"]

    return OperatingProfile(
        taxonomy=taxonomy,
        scope=scope,
        revision=revision,
        sizing_mode=mode,
        risk_per_trade=sizing.get("proposed_risk_pct"),
        risk_unit=RiskUnit.PERCENT_POINTS,
        fixed_volume=fixed_volume,
        level_policy=level_policy,
        capital_basis=capital_basis,
        allocated_capital_amount=allocated_capital_amount,
        derisk=derisk,
        min_lot_floor=min_lot_floor,
        caps=caps or InstanceCaps(),
    )


def resolve_instance_capital_policy(
    config,
    operating_profile: Mapping[str, Any] | None,
    *,
    account_fingerprint: str,
    risk_profile,
) -> EffectiveCapitalPolicy:
    """Resolve the applied instance against actual account-native limits.

    The package preset is immutable. Only the separately persisted Owner
    financial fields are read here. The same function is used at scan and
    known-unsent revalidation; no UI defaults or ambient fixed lot.
    """
    if len(config.symbols) != 1 or not config.parameters.get("decision_timeframe"):
        raise CapitalProfileError("CAPITAL_PROFILE_SCOPE_UNAVAILABLE")
    scope = ProfileScope(
        account_fingerprint=account_fingerprint,
        strategy_id=config.version.strategy_id,
        symbol=config.symbols[0],
        decision_timeframe=str(config.parameters["decision_timeframe"]),
        instance_id=config.resolved_instance_id,
        package_fingerprint=config.package_fingerprint,
        preset_fingerprint=config.preset_fingerprint,
    )
    params = dict(config.parameters)
    # Reviewed LAB native presets expose InpRiskPercent as the immutable
    # financial baseline. Do not modify the native evaluator or its inputs.
    if (not any(params.get(k) is not None for k in
                ("sizing_mode", "proposed_risk_pct", "proposed_volume", "fixed_lot"))
            and params.get("InpRiskPercent") is not None):
        params["sizing_mode"] = "risk_budget"
        params["proposed_risk_pct"] = params["InpRiskPercent"]
    original = original_profile_from_parameters(scope=scope, parameters=params,
        capital_basis=CapitalBasis.EQUITY)
    operating = None
    if operating_profile is not None:
        if not isinstance(operating_profile, Mapping):
            raise CapitalProfileError("OPERATING_PROFILE_INVALID")
        supported = {"taxonomy", "risk_per_trade_pct", "sizing_mode", "fixed_volume", "level_policy",
                     "capital_basis", "allocated_capital_amount", "derisk", "caps", "revision"}
        if set(operating_profile) - supported:
            raise CapitalProfileError("OPERATING_PROFILE_FIELDS_UNSUPPORTED")
        try:
            raw = operating_profile
            taxonomy = ProfileTaxonomy(raw.get("taxonomy", "personal"))
            operating = OperatingProfile(
                scope=scope, taxonomy=taxonomy, revision=raw.get("revision", 1),
                sizing_mode=raw.get("sizing_mode"), risk_per_trade=raw.get("risk_per_trade_pct"),
                risk_unit=RiskUnit.PERCENT_POINTS, fixed_volume=raw.get("fixed_volume"),
                level_policy=raw.get("level_policy"), capital_basis=raw.get("capital_basis"),
                allocated_capital_amount=raw.get("allocated_capital_amount"),
                derisk=raw.get("derisk"), caps=raw.get("caps") or InstanceCaps(),
            )
        except (TypeError, ValueError) as exc:
            raise CapitalProfileError("OPERATING_PROFILE_INVALID") from exc
    limits = GlobalLimits(
        account_fingerprint=account_fingerprint, min_lot_floor=MinLotPolicy.BROKER_FLOOR,
        max_risk_per_trade_pct=risk_profile.max_risk_per_trade_pct,
        max_total_open_risk_pct=risk_profile.max_total_open_risk_pct,
        daily_loss_limit_pct=risk_profile.daily_loss_limit_pct,
        weekly_loss_limit_pct=risk_profile.weekly_loss_limit_pct,
        max_drawdown_pct=risk_profile.max_drawdown_pct,
        max_active_orders=risk_profile.max_active_orders,
    )
    return resolve_effective_policy(original=original, operating=operating, limits=limits,
                                    use_owner_sizing_budget=True)
