"""Typed parameter inventory: financial inputs versus locked Alpha geometry.

Wing: strategy | Topic: parameter-inventory | Updated: 2026-11-25 13:54

WP2.1 asks for a per-field classification of every strategy parameter. The
executable inventory below is the single classification source: a financial
field must be an Owner profile input, a legacy financial field must stay locked
until an approved migration, and everything else is Alpha/geometry which no
Owner edit may touch.

A package owns its typed schema, so the inventory is read from the verified
package model (``parameters.py``) of a registered pinned package. There is no
built-in model table. This is a read-only descriptor: it cannot size an order,
edit config or grant trade authority.
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from enum import Enum
from typing import Any, Mapping

from forex_ai.risk.capital_profile import FINANCIAL_PARAMETER_KEYS

# Financial-sounding names that stay Alpha by design: they bound stop/target
# geometry or measure signal strength, never account-money risk. Declared
# explicitly so the drift gate cannot classify them silently.
ALPHA_DECLARED_NAMES = frozenset({
    "min_risk_atr",
    "max_risk_atr",
    "xau_sl_usd",
    "xau_tp_usd",
    "btc_sl_usd",
    "btc_tp_usd",
    "account_units_per_usd",
    "price_money_tolerance_usd",
    # Volume here is traded-volume signal evidence, not order size.
    "min_volume_ratio",
    "min_pullback_volume_ratio",
    "min_volume_zscore",
    # Contract-style R multiple owned by the frozen strategy spec.
    "take_profit_r",
})

# Financial fields still embedded in a package model. They stay locked (not
# Owner-editable through the profile) until an approved typed migration; the
# inventory exists to surface them instead of hiding them as Alpha.
LEGACY_FINANCIAL_PARAMETER_KEYS = frozenset({"max_risk_usd"})

_FINANCIAL_HINTS = (
    "risk", "volume", "lot", "sizing", "capital", "drawdown", "equity",
    "margin", "loss", "profit", "money", "usd",
)


class ParameterClass(str, Enum):
    FINANCIAL_PROFILE = "financial_profile"
    LEGACY_FINANCIAL = "legacy_financial"
    ALPHA_LOCKED = "alpha_locked"


@dataclass(frozen=True)
class ParameterEntry:
    package_id: str
    name: str
    classification: ParameterClass
    owner_editable: bool
    annotation: str
    default_json: str | None
    required: bool


@dataclass(frozen=True)
class StrategyInventory:
    package_id: str
    capabilities: dict[str, Any]
    entries: tuple[ParameterEntry, ...]

    def by_class(self, classification: ParameterClass) -> tuple[ParameterEntry, ...]:
        return tuple(entry for entry in self.entries if entry.classification is classification)

    @property
    def owner_editable_names(self) -> tuple[str, ...]:
        return tuple(entry.name for entry in self.entries if entry.owner_editable)


def classify_parameter(name: str) -> ParameterClass:
    if name in FINANCIAL_PARAMETER_KEYS:
        return ParameterClass.FINANCIAL_PROFILE
    if name in LEGACY_FINANCIAL_PARAMETER_KEYS:
        return ParameterClass.LEGACY_FINANCIAL
    return ParameterClass.ALPHA_LOCKED


def _default_json(default: Any) -> str | None:
    if default is None:
        return None
    if default.__class__.__name__ in ("PydanticUndefined", "PydanticUndefinedType"):
        return None
    try:
        return json.dumps(default, default=str, sort_keys=True)
    except TypeError:
        return str(default)


def _package(package_id: str):
    from forex_ai.config import PROJECT_ROOT
    from forex_ai.strategy.v3.registry import REGISTRY, StrategyRegistryError

    try:
        REGISTRY.ensure_loaded(PROJECT_ROOT)
    except StrategyRegistryError:
        return None
    return REGISTRY.registered_package(package_id)


def inventory_for(package_id: str) -> StrategyInventory:
    """Describe one verified package's typed schema without executing the strategy.

    Raises:
        KeyError: when the id is not a registered pinned package.
    """
    from forex_ai.strategy.capabilities import capabilities_for

    package = _package(package_id)
    if package is None:
        raise KeyError(f"package not registered: {package_id}")
    model = package.plugin.metadata.parameter_model
    capabilities = capabilities_for(package_id)
    entries = tuple(
        ParameterEntry(
            package_id=package_id,
            name=name,
            classification=classify_parameter(name),
            owner_editable=classify_parameter(name) is ParameterClass.FINANCIAL_PROFILE,
            annotation=str(field.annotation),
            default_json=_default_json(field.default),
            required=field.is_required(),
        )
        for name, field in model.model_fields.items()
    )
    return StrategyInventory(
        package_id=package_id,
        capabilities={
            "context_kind": capabilities.context_kind,
            "sizing_mode": capabilities.sizing_mode,
            "entry_policy": capabilities.entry_policy,
            "lifecycle": capabilities.lifecycle,
            "research_only": capabilities.research_only,
            "schema_version": capabilities.schema_version,
        },
        entries=entries,
    )


def all_inventories() -> dict[str, StrategyInventory]:
    """Inventory every registered pinned package in the process catalog."""
    from forex_ai.config import PROJECT_ROOT
    from forex_ai.strategy.v3.registry import REGISTRY

    REGISTRY.ensure_loaded(PROJECT_ROOT)
    return {package.descriptor.strategy_id: inventory_for(package.descriptor.strategy_id)
            for package in REGISTRY.release_catalog()}


def unclassified_financial_fields() -> dict[str, tuple[str, ...]]:
    """Any financial-sounding field that is not explicitly classified.

    A new `risk_*`/`volume_*` field must be declared as a profile input, as a
    legacy financial field, or as reviewed Alpha geometry; there is no default
    that silently lets it bypass the financial profile.
    """
    result: dict[str, tuple[str, ...]] = {}
    for package_id, inventory in all_inventories().items():
        flagged = tuple(
            entry.name
            for entry in inventory.entries
            if entry.name not in ALPHA_DECLARED_NAMES
            and any(hint in entry.name for hint in _FINANCIAL_HINTS)
            and entry.classification is ParameterClass.ALPHA_LOCKED
        )
        if flagged:
            result[package_id] = flagged
    return result
