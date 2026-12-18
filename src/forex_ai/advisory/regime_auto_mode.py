"""Deterministic Regime Hysteresis and Auto TRADE/SHADOW compatibility router.

Pure, immutable and fail-closed. Never forces broker position closure and never
promotes SHADOW -> TRADE without explicit auto-trade eligibility.
Wing: advisory | Topic: regime_auto_mode | Updated: 2026-12-18 16:10
"""
from __future__ import annotations

from dataclasses import dataclass

HOLD_REGIMES: frozenset[str] = frozenset({"UNCERTAIN", "DATA_UNAVAILABLE"})
VALID_MODES: frozenset[str] = frozenset({"trade", "shadow"})


@dataclass(frozen=True)
class RegimeHysteresisState:
    active_regime: str
    pending_regime: str | None
    pending_bars: int
    min_confirm_bars: int = 2


@dataclass(frozen=True)
class AutoModeDecision:
    strategy_id: str
    previous_mode: str
    target_mode: str
    changed: bool
    close_open_positions: bool
    reason_code: str
    active_regime: str
    detailed_regime: str | None


def advance_regime_hysteresis(
    state: RegimeHysteresisState,
    observed_regime: str,
) -> RegimeHysteresisState:
    """Confirm a regime switch only after N consecutive closed-H1 observations.

    Unavailable/uncertain observations hold the active regime and clear the
    pending switch so noise cannot accumulate toward a transition.
    """
    min_confirm = max(1, int(state.min_confirm_bars))
    if not isinstance(observed_regime, str) or not observed_regime or observed_regime in HOLD_REGIMES:
        return RegimeHysteresisState(state.active_regime, None, 0, min_confirm)
    if observed_regime == state.active_regime:
        return RegimeHysteresisState(state.active_regime, None, 0, min_confirm)
    if observed_regime == state.pending_regime:
        pending_bars = state.pending_bars + 1
    else:
        pending_bars = 1
    if pending_bars >= min_confirm:
        return RegimeHysteresisState(observed_regime, None, 0, min_confirm)
    return RegimeHysteresisState(state.active_regime, observed_regime, pending_bars, min_confirm)


def evaluate_auto_run_mode(
    *,
    strategy_id: str,
    current_mode: str,
    active_regime: str,
    detailed_regime: str | None,
    allowed_regimes: frozenset[str],
    auto_trade_eligible: bool,
    macro_veto: bool = False,
) -> AutoModeDecision:
    """Route a strategy between TRADE and SHADOW, fail-closed.

    HARD SAFETY LOCK 1: ``close_open_positions`` is always False.
    HARD SAFETY LOCK 2: SHADOW never promotes to TRADE without eligibility.
    """
    eligible = bool(auto_trade_eligible)
    active = active_regime if isinstance(active_regime, str) else ""
    detail = detailed_regime if isinstance(detailed_regime, str) else None
    allowed = allowed_regimes if isinstance(allowed_regimes, (frozenset, set, tuple, list)) else frozenset()
    previous = current_mode if current_mode in VALID_MODES else "shadow"

    if active in HOLD_REGIMES:
        target, reason = "shadow", "REGIME_DATA_UNAVAILABLE"
    elif macro_veto:
        target, reason = "shadow", "MACRO_VETO_SHADOW"
    elif active in allowed or (detail is not None and detail in allowed):
        if eligible:
            target, reason = "trade", "REGIME_COMPATIBLE_TRADE"
        else:
            target, reason = "shadow", "AUTO_TRADE_NOT_ELIGIBLE"
    else:
        target, reason = "shadow", "REGIME_INCOMPATIBLE_SHADOW"

    if target == "trade" and not eligible:
        target, reason = "shadow", "AUTO_TRADE_NOT_ELIGIBLE"
    if previous == "shadow" and target == "trade" and not eligible:
        target, reason = "shadow", "AUTO_TRADE_NOT_ELIGIBLE"

    return AutoModeDecision(
        strategy_id=strategy_id,
        previous_mode=previous,
        target_mode=target,
        changed=target != previous,
        close_open_positions=False,
        reason_code=reason,
        active_regime=active,
        detailed_regime=detail,
    )
