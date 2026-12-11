"""Proposed sizing helper for V3 strategy candidates."""
from __future__ import annotations

from typing import Any, Mapping
from decimal import Decimal, InvalidOperation


def extract_proposed_sizing(params: Mapping[str, Any]) -> dict[str, Any]:
    """Extract proposed_volume, sizing_mode, and proposed_risk_pct from parameters."""
    res: dict[str, Any] = {}
    for key in ("proposed_volume", "proposed_risk_pct"):
        raw = params.get(key)
        if raw is None:
            continue
        try:
            if isinstance(raw, bool):
                raise ValueError(key)
            value = Decimal(str(raw))
            if not value.is_finite() or value <= 0:
                raise ValueError(key)
        except (InvalidOperation, ValueError, TypeError) as exc:
            raise ValueError(f"invalid {key}: positive finite decimal required") from exc
        res[key] = value

    raw_mode = params.get("sizing_mode")
    if raw_mode is not None:
        if raw_mode not in ("fixed_lot", "risk_budget", "tiered_compound"):
            raise ValueError("invalid sizing_mode")
        res["sizing_mode"] = raw_mode

    return res
