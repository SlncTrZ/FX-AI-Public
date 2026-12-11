"""Default strategy capability contract for self-contained packages.

Wing: strategy | Topic: capabilities | Updated: 2026-11-25 13:54

A Strategy Package owns its evaluator, typed parameters and geometry. This
module therefore holds no strategy-ID table: every package shares one reviewed
default shape (market context, risk-budget sizing, market entry, single entry).
Per-instance behaviour that is genuinely financial comes from the typed
parameters and the FX-AI risk engine; it is never selected by a strategy name.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Literal


@dataclass(frozen=True)
class StrategyCapabilities:
    context_kind: Literal["market", "cash_targets", "macro", "basket"] = "market"
    sizing_mode: Literal["risk_budget", "fixed_lot"] = "risk_budget"
    entry_policy: Literal["market", "smart_limit"] = "market"
    lifecycle: Literal["single_entry", "basket"] = "single_entry"
    research_only: bool = False
    schema_version: int = 1


DEFAULT_CAPABILITIES = StrategyCapabilities()


def capabilities_for(strategy_id: str | None = None) -> StrategyCapabilities:
    """Return the single package capability shape.

    Params:
        strategy_id: accepted for call-site compatibility; it must not change the
            answer. Package-specific behaviour belongs to the package itself.
    Returns:
        The reviewed default capability contract.
    """
    return DEFAULT_CAPABILITIES
