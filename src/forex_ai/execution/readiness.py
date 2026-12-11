"""Shared execution readiness for the currently bound MT5 account.

Wing: execution | Topic: readiness | Updated: 2026-11-10 12:15
"""
from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Any, Mapping

from forex_ai.execution.claims import list_unresolved_claims, list_unresolved_mutations
from forex_ai.macro.models import FreshnessPolicy, MacroRegime, MacroSnapshot, calendar_state
from forex_ai.release_identity import cutover_marker
from forex_ai.runtime.ops import assess_runtime_health


def execution_blockers(
    db_path: Path, *, execution_enabled: bool, account_identity_bound: bool, now_utc: datetime,
) -> tuple[str, ...]:
    """Return blocking reasons preventing live execution on the bound account."""
    reasons = []
    if not execution_enabled:
        reasons.append("EXECUTION_DISABLED")
    if not account_identity_bound:
        reasons.append("ACCOUNT_BINDING_MISSING")
    health = assess_runtime_health(db_path, now_utc=now_utc)
    if not health.healthy:
        reasons.extend("OPS_" + reason for reason in health.reasons)
    from forex_ai.journal.integration_repository import load_trading_control
    control = load_trading_control(db_path)
    if not control.armed:
        reasons.append("CONTROL_DISARMED")
    if control.kill_switch:
        reasons.append("KILL_SWITCH_ACTIVE")
    if control.maintenance_mode:
        reasons.append("MAINTENANCE_MODE")
    if control.arm_expires_at_utc is not None and control.arm_expires_at_utc <= now_utc:
        reasons.append("LEGACY_ARM_EXPIRED")
    return tuple(dict.fromkeys(reasons))


def detailed_broker_trade_permissions(
    account: Mapping[str, Any] | None,
    terminal: Mapping[str, Any] | None,
) -> tuple[str, ...]:
    """Return granular fail-closed reasons when MT5 terminal or account permissions block trading.

    Updated: 2026-11-10 12:15
    """
    reasons: list[str] = []
    if not terminal:
        reasons.append("TERMINAL_INFO_UNAVAILABLE")
    else:
        if terminal.get("connected") is not True:
            reasons.append("TERMINAL_DISCONNECTED")
        if terminal.get("trade_allowed") is not True:
            reasons.append("TERMINAL_TRADE_DISABLED")
        if terminal.get("tradeapi_disabled") is not False:
            reasons.append("TERMINAL_TRADEAPI_DISABLED")
    if not account:
        reasons.append("ACCOUNT_INFO_UNAVAILABLE")
    else:
        if account.get("trade_allowed") is not True:
            reasons.append("ACCOUNT_TRADE_DISABLED")
        if account.get("trade_expert") is not True:
            reasons.append("ACCOUNT_EXPERT_DISABLED")
    return tuple(reasons)


def broker_trade_permitted(account: Mapping[str, Any], terminal: Mapping[str, Any]) -> bool:
    """Return True only when terminal and account explicitly permit automated trading."""
    return not detailed_broker_trade_permissions(account, terminal)


def assess_execution_readiness(
    db_path: Path,
    *,
    execution_enabled: bool,
    account_identity_bound: bool,
    now_utc: datetime,
    account_info: Mapping[str, Any] | None = None,
    terminal_info: Mapping[str, Any] | None = None,
    cutover_home: Path | None = None,
    macro_snapshot: MacroSnapshot | None = None,
    macro_policy: FreshnessPolicy | None = None,
    require_macro: bool = False,
) -> tuple[str, ...]:
    """Full P7 readiness evaluation combining ops/control, claims/mutations, cutover, permissions, and macro.

    Updated: 2026-11-10 12:15
    """
    reasons = list(
        execution_blockers(
            db_path,
            execution_enabled=execution_enabled,
            account_identity_bound=account_identity_bound,
            now_utc=now_utc,
        )
    )
    if cutover_marker(cutover_home).exists():
        reasons.append("RELEASE_CUTOVER_IN_PROGRESS")
    if list_unresolved_claims(db_path, include_claimed=False) or list_unresolved_mutations(db_path):
        reasons.append("UNRESOLVED_CLAIM_OR_MUTATION")
    if account_info is not None or terminal_info is not None:
        reasons.extend(detailed_broker_trade_permissions(account_info, terminal_info))
    if require_macro:
        if macro_snapshot is None or macro_policy is None or macro_snapshot.regime == MacroRegime.UNAVAILABLE:
            reasons.append("MACRO_STATUS_UNAVAILABLE")
        elif not macro_policy.is_fresh(macro_snapshot.captured_at_utc, now_utc):
            reasons.append("MACRO_STATUS_STALE")
        elif calendar_state(macro_snapshot, now_utc, macro_policy) == "BLACKOUT":
            reasons.append("MACRO_EVENT_BLACKOUT")
    return tuple(dict.fromkeys(reasons))
