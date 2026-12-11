"""Generic fail-closed final safety fences for ENTRY/CLOSE/MODIFY/CANCEL dispatch.

Wing: execution | Topic: fences | Updated: 2026-11-10 12:10
"""
from __future__ import annotations

import hashlib
import hmac
import json
import sqlite3
from collections.abc import Collection
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any, Mapping

from forex_ai.execution.account_mode import MT5AccountTradeMode, detect_account_trade_mode
from forex_ai.execution.claims import (
    MutationOperation,
    ReservationStatus,
    ensure_claims_schema,
    load_lifecycle_record,
    load_risk_reservation,
)
from forex_ai.journal.db import log_audit_event
from forex_ai.macro.models import FreshnessPolicy, MacroRegime, MacroSnapshot, calendar_state
from forex_ai.mt5.contracts import SafetySnapshot, SymbolContract
from forex_ai.mt5.symbols import account_mapping_fingerprint
from forex_ai.release_identity import bundle_fingerprint, cutover_marker
from forex_ai.risk.account_guard import (
    AccountBindingError,
    account_fingerprint,
    canonical_account_fingerprint,
    load_bound_fingerprint,
)
from forex_ai.risk.broker_engine import BrokerRiskResult

UTC = timezone.utc


@dataclass(frozen=True)
class FenceContext:
    """Complete deterministic and live context evaluated immediately before send.

    Updated: 2026-11-10 12:10
    """

    db_path: Path
    operation: MutationOperation | str
    intent_id: str
    candidate_id: str
    symbol: str
    side: str
    volume: Decimal
    now_utc: datetime

    # 1. Control / execution / unresolved-UNKNOWN
    execution_enabled: bool = False
    emergency_reduce_only: bool = False
    allow_unrelated_unknown_in_emergency: bool = True
    is_sl_tightening: bool = False
    ignore_intent_id: str | None = None

    # 2. Config fingerprint & no edit-before-send
    strategy_id: str | None = None
    expected_config_fingerprint: str | None = None
    live_config_fingerprint: str | None = None
    strategy_can_trade: bool | None = None
    strategy_loaded_from_last_good: bool = False
    strategy_rejected_error: str | None = None
    config_path: Path | None = None
    pre_send_config_sha256: str | None = None
    expected_risk_profile_fingerprint: str | None = None
    live_risk_profile_fingerprint: str | None = None

    # 3. Release identity & cutover marker
    cutover_home: Path | None = None
    expected_release_id: str | None = None
    live_release_id: str | None = None
    release_bundle: Mapping[str, Any] | None = None
    require_release_identity: bool = False

    # 4. Account binding & terminal trade permission
    account_info: Mapping[str, Any] | None = None
    terminal_info: Mapping[str, Any] | None = None
    expected_account_fingerprint: str | None = None
    bound_account_fingerprint: str | None = None
    account_binding_path: Path | None = None
    expected_trade_mode: MT5AccountTradeMode | int | None = None

    # 5. Symbol / contract mapping fingerprint
    contract: SymbolContract | None = None
    expected_contract_fingerprint: str | None = None
    symbol_mapping: Mapping[str, str] | None = None
    expected_mapping_fingerprint: str | None = None
    require_contract_and_mapping: bool = True

    # 6. Risk reservation & fresh risk check
    require_risk_reservation: bool = True
    candidate_expires_at_utc: datetime | None = None
    fresh_risk_result: BrokerRiskResult | None = None
    expected_entry: Decimal | None = None
    expected_stop_loss: Decimal | None = None
    expected_take_profit: Decimal | None = None
    max_entry_drift_pct: Decimal = Decimal("0.5")

    # 7. Macro status fail-closed
    macro_snapshot: MacroSnapshot | None = None
    macro_policy: FreshnessPolicy | None = None
    # Optional caller-supplied veto only. False is NOT evidence of normal
    # volatility; production has no contracted volatility detector producer.
    macro_volatility_kill_switch: bool = False
    require_macro_check: bool = True

    # 8. Immutable snapshot check
    safety_snapshot: SafetySnapshot | None = None
    expected_safety_snapshot_fingerprint: str | None = None
    expected_decision_snapshot_digest: str | None = None
    live_decision_snapshot_digest: str | None = None
    max_snapshot_age_seconds: int = 30
    require_immutable_snapshot: bool = True
    original_entry: Decimal | None = None
    original_stop_loss: Decimal | None = None
    original_risk_distance: Decimal | None = None


@dataclass(frozen=True)
class FenceReport:
    """Result of evaluating all generic final safety fences.

    Updated: 2026-11-10 12:10
    """

    passed: bool
    blocking_reasons: tuple[str, ...]
    checks: dict[str, str]
    fence_digest: str
    operation: MutationOperation
    emergency_reduce_only: bool = False
    audit_event_id: int | None = None


class FenceBlockedError(RuntimeError):
    """Raised when one or more final safety fences block broker dispatch.

    Updated: 2026-11-10 12:10
    """

    def __init__(self, report: FenceReport) -> None:
        self.report = report
        self.reasons = report.blocking_reasons
        super().__init__(",".join(report.blocking_reasons) or "FINAL_FENCE_BLOCKED")


def _table_exists(con: sqlite3.Connection, table_name: str) -> bool:
    row = con.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
        (table_name,),
    ).fetchone()
    return row is not None


def _normalize_account_fps(account_fp: str | Collection[str] | None) -> tuple[str, ...]:
    if account_fp is None:
        return ()
    if isinstance(account_fp, str):
        return (account_fp,) if account_fp else ()
    return tuple(dict.fromkeys(str(fp) for fp in account_fp if fp))


def _has_unresolved_state(
    db_path: Path,
    *,
    operation: MutationOperation,
    intent_id: str,
    ignore_intent_id: str | None,
    account_fp: str | Collection[str] | None,
    allow_unrelated_in_emergency: bool,
) -> tuple[bool, bool]:
    """Return (same_op_unresolved, any_other_unresolved) cleanly closing sqlite3 connection."""
    if not Path(db_path).exists():
        return False, False
    same_op = False
    other = False
    skip_id = ignore_intent_id or intent_id
    account_fps = _normalize_account_fps(account_fp)
    with closing(sqlite3.connect(db_path, timeout=10.0)) as con:
        con.row_factory = sqlite3.Row
        con.execute("PRAGMA busy_timeout=5000")
        if _table_exists(con, "execution_mutations_v1"):
            row = con.execute(
                "SELECT 1 FROM execution_mutations_v1 "
                "WHERE intent_id=? AND operation_type=? AND state IN ('SEND_STARTED', 'UNKNOWN', 'ACK_ACCEPTED', 'ACK_PARTIAL') LIMIT 1",
                (intent_id, operation.value),
            ).fetchone()
            if row is not None:
                same_op = True
            if not allow_unrelated_in_emergency:
                if account_fps:
                    placeholders = ",".join("?" for _ in account_fps)
                    row2 = con.execute(
                        f"SELECT 1 FROM execution_mutations_v1 "
                        f"WHERE account_fingerprint IN ({placeholders}) AND state IN ('SEND_STARTED', 'UNKNOWN') AND intent_id<>? LIMIT 1",
                        (*account_fps, skip_id),
                    ).fetchone()
                else:
                    row2 = con.execute(
                        "SELECT 1 FROM execution_mutations_v1 "
                        "WHERE state IN ('SEND_STARTED', 'UNKNOWN') AND intent_id<>? LIMIT 1",
                        (skip_id,),
                    ).fetchone()
                if row2 is not None:
                    other = True
        if not allow_unrelated_in_emergency and _table_exists(con, "execution_claims_v1"):
            if account_fps:
                placeholders = ",".join("?" for _ in account_fps)
                row3 = con.execute(
                    f"SELECT 1 FROM execution_claims_v1 "
                    f"WHERE account_fingerprint IN ({placeholders}) AND state IN ('SEND_STARTED', 'UNKNOWN') AND intent_id<>? LIMIT 1",
                    (*account_fps, skip_id),
                ).fetchone()
            else:
                row3 = con.execute(
                    "SELECT 1 FROM execution_claims_v1 "
                    "WHERE state IN ('SEND_STARTED', 'UNKNOWN') AND intent_id<>? LIMIT 1",
                    (skip_id,),
                ).fetchone()
            if row3 is not None:
                other = True
        if not allow_unrelated_in_emergency and _table_exists(con, "order_intents_v1"):
            row4 = con.execute(
                "SELECT 1 FROM order_intents_v1 WHERE state IN ('SEND_STARTED', 'UNKNOWN') AND intent_id<>? LIMIT 1",
                (skip_id,),
            ).fetchone()
            if row4 is not None:
                other = True
    return same_op, other


def _check_control_and_unknown(
    ctx: FenceContext,
    op: MutationOperation,
    reasons: list[str],
    account_fp: str | Collection[str] | None,
) -> str:
    local_reasons: list[str] = []
    if op is MutationOperation.ENTRY and ctx.emergency_reduce_only:
        local_reasons.append("EMERGENCY_AUTHORITY_BLOCKS_ENTRY")
    if op is MutationOperation.MODIFY and not ctx.is_sl_tightening:
        local_reasons.append("SL_LOOSENING_FORBIDDEN")

    if not ctx.execution_enabled:
        local_reasons.append("EXECUTION_DISABLED")

    if not Path(ctx.db_path).exists():
        local_reasons.append("JOURNAL_DB_MISSING")
    else:
        from forex_ai.journal.integration_repository import load_trading_control
        control = load_trading_control(ctx.db_path)
        emergency_bypass = (
            ctx.emergency_reduce_only
            and (op in {MutationOperation.CLOSE, MutationOperation.CANCEL} or (op is MutationOperation.MODIFY and ctx.is_sl_tightening))
        )
        if not emergency_bypass:
            if not control.armed:
                local_reasons.append("CONTROL_DISARMED")
            if control.kill_switch:
                local_reasons.append("KILL_SWITCH_ACTIVE")
            if control.maintenance_mode:
                local_reasons.append("MAINTENANCE_MODE")
            if control.arm_expires_at_utc is not None and control.arm_expires_at_utc.astimezone(UTC) <= ctx.now_utc.astimezone(UTC):
                local_reasons.append("ARM_EXPIRED")

        allow_unrelated = bool(emergency_bypass and ctx.allow_unrelated_unknown_in_emergency)
        resolved_account_fp: str | Collection[str] | None = account_fp
        if ctx.account_info:
            try:
                derived_fps = (
                    canonical_account_fingerprint(ctx.account_info),
                    account_fingerprint(ctx.account_info),
                )
                extra_fps = _normalize_account_fps(account_fp)
                resolved_account_fp = tuple(dict.fromkeys((*derived_fps, *extra_fps)))
            except AccountBindingError:
                pass
        same_op, other_unknown = _has_unresolved_state(
            ctx.db_path,
            operation=op,
            intent_id=ctx.intent_id,
            ignore_intent_id=ctx.ignore_intent_id,
            account_fp=resolved_account_fp,
            allow_unrelated_in_emergency=allow_unrelated,
        )
        if same_op:
            local_reasons.append("UNRESOLVED_UNKNOWN_MUTATION")
        if other_unknown:
            local_reasons.append("UNRESOLVED_UNKNOWN")

    reasons.extend(local_reasons)
    return "blocked" if local_reasons else ("emergency_bypass" if ctx.emergency_reduce_only else "passed")


def _check_config_fence(ctx: FenceContext, op: MutationOperation, reasons: list[str]) -> str:
    local_reasons: list[str] = []
    if ctx.strategy_loaded_from_last_good:
        local_reasons.append("CONFIG_FALLBACK_ACTIVE")
    if ctx.strategy_rejected_error:
        local_reasons.append("CONFIG_RELOAD_ERROR")

    if op is MutationOperation.ENTRY:
        if ctx.strategy_can_trade is not True:
            local_reasons.append("STRATEGY_NOT_IN_TRADE_MODE")
        if not ctx.expected_config_fingerprint or not ctx.live_config_fingerprint:
            local_reasons.append("CONFIG_FINGERPRINT_MISSING")
        elif not hmac.compare_digest(ctx.expected_config_fingerprint, ctx.live_config_fingerprint):
            local_reasons.append("CONFIG_FINGERPRINT_MISMATCH")
        if ctx.expected_risk_profile_fingerprint or ctx.live_risk_profile_fingerprint:
            if not ctx.expected_risk_profile_fingerprint or not ctx.live_risk_profile_fingerprint:
                local_reasons.append("RISK_PROFILE_FINGERPRINT_MISSING")
            elif not hmac.compare_digest(ctx.expected_risk_profile_fingerprint, ctx.live_risk_profile_fingerprint):
                local_reasons.append("RISK_PROFILE_CHANGED")
    else:
        if ctx.expected_config_fingerprint and ctx.live_config_fingerprint:
            if not hmac.compare_digest(ctx.expected_config_fingerprint, ctx.live_config_fingerprint):
                local_reasons.append("CONFIG_FINGERPRINT_MISMATCH")

    if ctx.config_path is not None:
        if not ctx.config_path.is_file():
            local_reasons.append("CONFIG_FILE_MISSING")
        elif ctx.pre_send_config_sha256 is not None:
            actual_sha = hashlib.sha256(ctx.config_path.read_bytes()).hexdigest()
            if not hmac.compare_digest(actual_sha, ctx.pre_send_config_sha256):
                local_reasons.append("CONFIG_EDITED_BEFORE_SEND")

    reasons.extend(local_reasons)
    return "blocked" if local_reasons else "passed"


def _check_release_fence(ctx: FenceContext, reasons: list[str]) -> str:
    local_reasons: list[str] = []
    if (cutover_marker(ctx.cutover_home).exists()
            and not (ctx.emergency_reduce_only and MutationOperation(ctx.operation) is not MutationOperation.ENTRY)):
        local_reasons.append("RELEASE_CUTOVER_IN_PROGRESS")

    if ctx.release_bundle is not None:
        bundle_dict = dict(ctx.release_bundle)
        expected_bundle_fp = bundle_fingerprint(bundle_dict)
        if bundle_dict.get("bundle_fingerprint") != expected_bundle_fp:
            local_reasons.append("RELEASE_INTEGRITY_FAILED")
        bundle_release_id = bundle_dict.get("release_id")
        if ctx.expected_release_id and bundle_release_id != ctx.expected_release_id:
            local_reasons.append("RELEASE_IDENTITY_MISMATCH")
        if ctx.live_release_id and bundle_release_id != ctx.live_release_id:
            local_reasons.append("RELEASE_IDENTITY_MISMATCH")
    elif ctx.require_release_identity:
        local_reasons.append("RELEASE_BUNDLE_MISSING")

    if ctx.expected_release_id is not None or ctx.require_release_identity:
        if not ctx.expected_release_id or not ctx.live_release_id:
            local_reasons.append("RELEASE_IDENTITY_MISSING")
        elif ctx.expected_release_id != ctx.live_release_id:
            local_reasons.append("RELEASE_IDENTITY_MISMATCH")

    reasons.extend(local_reasons)
    return "blocked" if local_reasons else "passed"


def _check_account_and_terminal(ctx: FenceContext, reasons: list[str]) -> tuple[str, str | None]:
    local_reasons: list[str] = []
    actual_fp: str | None = None

    if not ctx.account_info:
        local_reasons.append("ACCOUNT_INFO_UNAVAILABLE")
    else:
        try:
            actual_fp = account_fingerprint(ctx.account_info)
        except AccountBindingError as exc:
            local_reasons.append(exc.reason)

    bound_fp = ctx.bound_account_fingerprint
    if bound_fp is None:
        try:
            bound_fp = load_bound_fingerprint(ctx.account_binding_path)
        except AccountBindingError as exc:
            local_reasons.append(exc.reason)
            bound_fp = None

    if bound_fp is None:
        local_reasons.append("ACCOUNT_BINDING_MISSING")
    elif actual_fp is not None and not hmac.compare_digest(bound_fp, actual_fp):
        local_reasons.append("ACCOUNT_IDENTITY_MISMATCH")

    if ctx.expected_account_fingerprint is not None and actual_fp is not None:
        if not hmac.compare_digest(ctx.expected_account_fingerprint, actual_fp):
            local_reasons.append("ACCOUNT_IDENTITY_MISMATCH")

    if ctx.expected_trade_mode is not None and ctx.account_info:
        try:
            actual_mode = detect_account_trade_mode(ctx.account_info)
            if int(actual_mode) != int(ctx.expected_trade_mode):
                local_reasons.append("ACCOUNT_TRADE_MODE_MISMATCH")
        except RuntimeError:
            local_reasons.append("ACCOUNT_TRADE_MODE_INVALID")

    if not ctx.terminal_info:
        local_reasons.append("TERMINAL_INFO_UNAVAILABLE")
    else:
        if ctx.terminal_info.get("connected") is not True:
            local_reasons.append("TERMINAL_DISCONNECTED")
        if ctx.terminal_info.get("trade_allowed") is not True:
            local_reasons.append("TERMINAL_TRADE_DISABLED")
        if ctx.terminal_info.get("tradeapi_disabled") is not False:
            local_reasons.append("TERMINAL_TRADEAPI_DISABLED")

    if ctx.account_info:
        if ctx.account_info.get("trade_allowed") is not True:
            local_reasons.append("ACCOUNT_TRADE_DISABLED")
        if ctx.account_info.get("trade_expert") is not True:
            local_reasons.append("ACCOUNT_EXPERT_DISABLED")

    reasons.extend(local_reasons)
    return ("blocked" if local_reasons else "passed"), (actual_fp or bound_fp)


def _check_symbol_contract_fence(ctx: FenceContext, op: MutationOperation, reasons: list[str]) -> str:
    local_reasons: list[str] = []
    require_full = ctx.require_contract_and_mapping and op is MutationOperation.ENTRY

    if ctx.contract is None:
        if require_full or ctx.expected_contract_fingerprint is not None:
            local_reasons.append("CONTRACT_MISSING")
    else:
        if ctx.contract.symbol != ctx.symbol:
            local_reasons.append("SYMBOL_MISMATCH")
        if not ctx.contract.trade_allowed:
            local_reasons.append("CONTRACT_TRADING_DISABLED")
        if op is MutationOperation.ENTRY:
            if not ctx.contract.market_orders_allowed:
                local_reasons.append("CONTRACT_MARKET_ORDERS_DISABLED")
            if not ctx.contract.session_open:
                local_reasons.append("CONTRACT_SESSION_CLOSED")
        if ctx.expected_contract_fingerprint is None:
            if require_full:
                local_reasons.append("CONTRACT_FINGERPRINT_MISSING")
        elif not hmac.compare_digest(ctx.contract.contract_fingerprint, ctx.expected_contract_fingerprint):
            local_reasons.append("CONTRACT_FINGERPRINT_MISMATCH")

    if ctx.symbol_mapping is None:
        if require_full or ctx.expected_mapping_fingerprint is not None:
            local_reasons.append("SYMBOL_MAPPING_MISSING")
    else:
        if ctx.symbol not in set(ctx.symbol_mapping.values()) and ctx.symbol not in ctx.symbol_mapping:
            local_reasons.append("SYMBOL_NOT_IN_MAPPING")
        actual_map_fp = account_mapping_fingerprint(ctx.symbol_mapping)
        if ctx.expected_mapping_fingerprint is None:
            if require_full:
                local_reasons.append("SYMBOL_MAPPING_FINGERPRINT_MISSING")
        elif not hmac.compare_digest(actual_map_fp, ctx.expected_mapping_fingerprint):
            local_reasons.append("SYMBOL_MAPPING_FINGERPRINT_MISMATCH")

    reasons.extend(local_reasons)
    return "blocked" if local_reasons else "passed"


def _check_risk_and_fresh_fence(ctx: FenceContext, op: MutationOperation, reasons: list[str]) -> str:
    local_reasons: list[str] = []
    now = ctx.now_utc.astimezone(UTC)

    if op is not MutationOperation.ENTRY:
        if ctx.volume <= 0 or not ctx.volume.is_finite():
            local_reasons.append("INVALID_MUTATION_VOLUME")
        reasons.extend(local_reasons)
        return "blocked" if local_reasons else "passed"

    if ctx.candidate_expires_at_utc is None or ctx.candidate_expires_at_utc.astimezone(UTC) <= now:
        local_reasons.append("CANDIDATE_EXPIRED")

    if ctx.require_risk_reservation:
        reservation = load_risk_reservation(ctx.db_path, ctx.intent_id)
        if reservation is None:
            local_reasons.append("RISK_RESERVATION_MISSING")
        elif reservation.status not in {ReservationStatus.RESERVED, ReservationStatus.ACTIVE}:
            local_reasons.append("RISK_RESERVATION_MISSING")
        elif reservation.expires_at_utc.astimezone(UTC) <= now:
            local_reasons.append("RISK_RESERVATION_EXPIRED")
        elif (
            reservation.candidate_id != ctx.candidate_id
            or reservation.symbol != ctx.symbol
            or reservation.side != ctx.side
            or reservation.reserved_volume != ctx.volume
        ):
            local_reasons.append("RISK_RESERVATION_MISMATCH")

    fresh = ctx.fresh_risk_result
    if fresh is None:
        local_reasons.append("FRESH_RISK_MISSING")
    else:
        if not fresh.approved:
            local_reasons.append("FRESH_RISK_REJECTED")
        if fresh.expires_at_utc.astimezone(UTC) <= now:
            local_reasons.append("FRESH_RISK_EXPIRED")
        if fresh.candidate_id != ctx.candidate_id:
            local_reasons.append("FRESH_CANDIDATE_CHANGED")
        if fresh.side != ctx.side:
            local_reasons.append("FRESH_SIDE_CHANGED")
        if fresh.normalized_symbol != ctx.symbol:
            local_reasons.append("FRESH_SYMBOL_CHANGED")
        if fresh.normalized_volume != ctx.volume:
            local_reasons.append("FRESH_VOLUME_CHANGED")
        if ctx.expected_entry is not None and ctx.expected_entry > 0:
            if fresh.executable_entry != ctx.expected_entry:
                drift_pct = abs(fresh.executable_entry - ctx.expected_entry) / ctx.expected_entry * Decimal("100")
                if drift_pct > ctx.max_entry_drift_pct:
                    local_reasons.append("FRESH_ENTRY_CHANGED")
        if ctx.expected_stop_loss is not None and fresh.stop_loss != ctx.expected_stop_loss:
            local_reasons.append("FRESH_STOP_CHANGED")
        if ctx.expected_take_profit is not None and fresh.take_profit != ctx.expected_take_profit:
            local_reasons.append("FRESH_TARGET_CHANGED")

    reasons.extend(local_reasons)
    return "blocked" if local_reasons else "passed"


def _check_macro_fence(ctx: FenceContext, op: MutationOperation, reasons: list[str]) -> str:
    if op is not MutationOperation.ENTRY and ctx.emergency_reduce_only:
        return "emergency_bypass"
    if op is not MutationOperation.ENTRY or not ctx.require_macro_check:
        return "skipped"

    local_reasons: list[str] = []
    now = ctx.now_utc.astimezone(UTC)
    if ctx.macro_volatility_kill_switch:
        local_reasons.append("MACRO_VOLATILITY_KILL_SWITCH")
    if ctx.macro_snapshot is None or ctx.macro_policy is None:
        local_reasons.append("MACRO_STATUS_UNAVAILABLE")
    else:
        if ctx.macro_snapshot.regime == MacroRegime.UNAVAILABLE:
            local_reasons.append("MACRO_STATUS_UNAVAILABLE")
        elif not ctx.macro_policy.is_fresh(ctx.macro_snapshot.captured_at_utc.astimezone(UTC), now):
            local_reasons.append("MACRO_STATUS_STALE")
        elif calendar_state(ctx.macro_snapshot, now, ctx.macro_policy) == "BLACKOUT":
            local_reasons.append("MACRO_EVENT_BLACKOUT")

    reasons.extend(local_reasons)
    return "blocked" if local_reasons else "passed"


def _check_immutable_snapshot_fence(ctx: FenceContext, op: MutationOperation, reasons: list[str]) -> str:
    if not ctx.require_immutable_snapshot and op is not MutationOperation.ENTRY:
        return "skipped"

    local_reasons: list[str] = []
    now = ctx.now_utc.astimezone(UTC)

    if op is MutationOperation.ENTRY or ctx.safety_snapshot is not None:
        if ctx.safety_snapshot is None:
            local_reasons.append("SAFETY_SNAPSHOT_MISSING")
        else:
            if not ctx.safety_snapshot.reconciled or ctx.safety_snapshot.blocking_reasons:
                local_reasons.append("SAFETY_SNAPSHOT_BLOCKED")
            if ctx.expected_safety_snapshot_fingerprint is not None:
                if not hmac.compare_digest(ctx.safety_snapshot.fingerprint, ctx.expected_safety_snapshot_fingerprint):
                    local_reasons.append("SAFETY_SNAPSHOT_MUTATED")
            age = (now - ctx.safety_snapshot.captured_at_utc.astimezone(UTC)).total_seconds()
            if age > ctx.max_snapshot_age_seconds or age < -2:
                local_reasons.append("SAFETY_SNAPSHOT_STALE")

    if ctx.expected_decision_snapshot_digest is not None or ctx.live_decision_snapshot_digest is not None:
        if not ctx.expected_decision_snapshot_digest or not ctx.live_decision_snapshot_digest:
            local_reasons.append("IMMUTABLE_SNAPSHOT_MISSING")
        elif not hmac.compare_digest(ctx.expected_decision_snapshot_digest, ctx.live_decision_snapshot_digest):
            local_reasons.append("IMMUTABLE_SNAPSHOT_MISMATCH")

    if any(v is not None for v in (ctx.original_entry, ctx.original_stop_loss, ctx.original_risk_distance)):
        lifecycle = load_lifecycle_record(ctx.db_path, ctx.intent_id)
        if lifecycle is not None:
            if (
                (ctx.original_entry is not None and lifecycle.original_entry != ctx.original_entry)
                or (ctx.original_stop_loss is not None and lifecycle.original_stop_loss != ctx.original_stop_loss)
                or (ctx.original_risk_distance is not None and lifecycle.original_risk_distance != ctx.original_risk_distance)
            ):
                local_reasons.append("ORIGINAL_R_MUTATED")

    reasons.extend(local_reasons)
    return "blocked" if local_reasons else "passed"


def evaluate_final_fences(ctx: FenceContext, *, audit: bool = True) -> FenceReport:
    """Evaluate all generic final safety fences and persist mandatory audit log.

    Updated: 2026-11-10 12:10
    """
    if ctx.now_utc.tzinfo is None:
        raise ValueError("now_utc must be timezone-aware")
    op = MutationOperation(ctx.operation)
    if Path(ctx.db_path).exists():
        ensure_claims_schema(ctx.db_path)

    reasons: list[str] = []
    checks: dict[str, str] = {}

    acct_status, acct_fp = _check_account_and_terminal(ctx, reasons)
    checks["account_terminal"] = acct_status
    checks["control_unknown"] = _check_control_and_unknown(ctx, op, reasons, acct_fp)
    checks["config"] = _check_config_fence(ctx, op, reasons)
    checks["release"] = _check_release_fence(ctx, reasons)
    checks["symbol_contract"] = _check_symbol_contract_fence(ctx, op, reasons)
    checks["risk_fresh"] = _check_risk_and_fresh_fence(ctx, op, reasons)
    checks["macro"] = _check_macro_fence(ctx, op, reasons)
    checks["snapshot"] = _check_immutable_snapshot_fence(ctx, op, reasons)

    unique_reasons = tuple(dict.fromkeys(reasons))
    digest_payload = {
        "operation": op.value,
        "intent_id": ctx.intent_id,
        "candidate_id": ctx.candidate_id,
        "symbol": ctx.symbol,
        "side": ctx.side,
        "volume": str(ctx.volume),
        "account_fingerprint": acct_fp,
        "checks": checks,
        "reasons": list(unique_reasons),
        "emergency_reduce_only": ctx.emergency_reduce_only,
    }
    fence_digest = hashlib.sha256(
        json.dumps(digest_payload, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
    ).hexdigest()

    audit_id: int | None = None
    if audit:
        try:
            audit_id = log_audit_event(
                ctx.db_path,
                event_type="EXECUTION_FINAL_FENCE",
                source="execution_fences",
                symbol=ctx.symbol,
                entity_id=ctx.intent_id,
                payload={
                    "candidate_id": ctx.candidate_id,
                    "operation": op.value,
                    "passed": not unique_reasons,
                    "reasons": list(unique_reasons),
                    "checks": dict(checks),
                    "fence_digest": fence_digest,
                    "emergency_reduce_only": ctx.emergency_reduce_only,
                },
            )
            checks["audit"] = "passed"
        except Exception:
            checks["audit"] = "blocked"
            unique_reasons = tuple(dict.fromkeys((*unique_reasons, "AUDIT_LOG_FAILED")))

    return FenceReport(
        passed=not unique_reasons,
        blocking_reasons=unique_reasons,
        checks=checks,
        fence_digest=fence_digest,
        operation=op,
        emergency_reduce_only=ctx.emergency_reduce_only,
        audit_event_id=audit_id,
    )


def enforce_final_fences(ctx: FenceContext, *, audit: bool = True) -> FenceReport:
    """Evaluate all final safety fences and raise FenceBlockedError if any fail.

    Updated: 2026-11-10 12:10
    """
    report = evaluate_final_fences(ctx, audit=audit)
    if not report.passed:
        raise FenceBlockedError(report)
    return report
