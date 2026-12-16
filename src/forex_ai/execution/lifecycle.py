"""Unified durable ENTRY/CLOSE/MODIFY/CANCEL lifecycle with broker readback verification.

Wing: execution | Topic: lifecycle | Updated: 2026-11-10 12:25
"""
from __future__ import annotations

import uuid
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any, Callable, Mapping

from forex_ai.execution.claims import (
    ClaimOutcome,
    ClaimState,
    ExecutionClaim,
    ExecutionMutation,
    LifecycleRecord,
    MutationConflictError,
    MutationOperation,
    MutationState,
    activate_risk_reservation,
    cas_transition_claim,
    cas_transition_mutation,
    claim_dispatch,
    create_mutation,
    ensure_claims_schema,
    load_claim_by_intent,
    load_lifecycle_record,
    load_mutation,
    load_risk_reservation,
    release_risk_reservation,
    release_unsent_claim,
    reserve_risk,
    update_lifecycle_record,
    upsert_lifecycle_anchor,
)
from forex_ai.execution.controller import SendOutcome
from forex_ai.execution.fences import FenceBlockedError, FenceContext, FenceReport, enforce_final_fences
from forex_ai.execution.locking import dispatch_lock_path, file_lock
from forex_ai.execution.mt5 import (
    MT5MarketRequestPolicy,
    MT5RequestError,
    ProtectionPolicy,
    build_cancel_request,
    build_close_request,
    build_protection_request,
    intent_comment,
    order_check_passed,
)
from forex_ai.execution.reconcile import reconcile_intent, verify_protection_readback
from forex_ai.execution.state import (
    ExecutionState,
    IntentRepository,
    OrderIntent,
    is_sl_tightening,
)
from forex_ai.mt5.contracts import (
    BrokerDeal,
    BrokerOrder,
    BrokerPosition,
    SymbolContract,
    TickSnapshot,
)
from forex_ai.risk.broker_engine import BrokerRiskResult

UTC = timezone.utc


@dataclass(frozen=True)
class EmergencyReduceOnlyAuthority:
    """Explicit authority allowing reduce-only CLOSE/CANCEL/SL-tightening during DISARM/KILL.

    Entries and SL loosening remain unconditionally blocked.

    Updated: 2026-11-10 12:25
    """

    enabled: bool = True
    allow_during_disarm: bool = True
    allow_during_kill: bool = True
    allow_during_maintenance: bool = True
    allow_unrelated_unknown: bool = True
    reason: str = "EMERGENCY_REDUCE_ONLY"

    def authorizes(
        self,
        operation: MutationOperation | str,
        *,
        is_sl_tightening: bool = False,
        is_reduce_only: bool = True,
    ) -> tuple[bool, str | None]:
        """Return (authorized, blocking_reason) for the requested operation."""
        op = MutationOperation(operation)
        if not self.enabled:
            return False, "EMERGENCY_AUTHORITY_DISABLED"
        if op is MutationOperation.ENTRY:
            return False, "EMERGENCY_AUTHORITY_BLOCKS_ENTRY"
        if op is MutationOperation.MODIFY and not is_sl_tightening:
            return False, "EMERGENCY_AUTHORITY_BLOCKS_SL_LOOSENING"
        if not is_reduce_only:
            return False, "EMERGENCY_AUTHORITY_REQUIRES_REDUCE_ONLY"
        return True, None


@dataclass(frozen=True)
class OriginalRiskAnchor:
    """Immutable 1R reference captured at intent creation and never modified by trailing SL.

    Updated: 2026-11-10 12:25
    """

    intent_id: str
    side: str
    original_entry: Decimal
    original_stop_loss: Decimal
    original_take_profit: Decimal
    original_risk_distance: Decimal

    def __post_init__(self) -> None:
        if self.side not in {"BUY", "SELL"}:
            raise ValueError("OriginalRiskAnchor side must be BUY or SELL")
        if not all(
            v.is_finite() and v > 0
            for v in (
                self.original_entry,
                self.original_stop_loss,
                self.original_take_profit,
                self.original_risk_distance,
            )
        ):
            raise ValueError("OriginalRiskAnchor values must be finite and > 0")
        expected = abs(self.original_entry - self.original_stop_loss)
        if self.original_risk_distance != expected:
            raise ValueError("original_risk_distance mismatch")

    def r_multiple(self, exit_price: Decimal) -> Decimal:
        """Compute signed R-multiple using immutable initial entry and 1R risk distance."""
        if not exit_price.is_finite() or exit_price <= 0:
            raise ValueError("exit_price must be finite and > 0")
        if self.side == "BUY":
            return (exit_price - self.original_entry) / self.original_risk_distance
        return (self.original_entry - exit_price) / self.original_risk_distance


@dataclass(frozen=True)
class BrokerReadbackSnapshot:
    """Point-in-time broker truth fetched from MT5 for readback verification.

    Updated: 2026-11-10 12:25
    """

    orders: tuple[BrokerOrder, ...] = ()
    deals: tuple[BrokerDeal, ...] = ()
    positions: tuple[BrokerPosition, ...] = ()
    contract: SymbolContract | None = None
    pending_orders: tuple[BrokerOrder, ...] | None = None
    observed_account_fingerprint: str | None = None
    observed_at_utc: datetime | None = None
    calc_profit: Callable[[str, str, Decimal, Decimal, Decimal], Decimal] | None = None


@dataclass(frozen=True)
class LifecycleOperationResult:
    """Unified return contract for ENTRY, CLOSE, MODIFY, and CANCEL operations.

    Updated: 2026-11-10 12:25
    """

    operation: MutationOperation
    intent: OrderIntent
    mutation: ExecutionMutation | None
    lifecycle: LifecycleRecord | None
    claim: ExecutionClaim | None = None
    fence_report: FenceReport | None = None
    protection_verified: bool = False
    blocking_reasons: tuple[str, ...] = ()
    broker_send_attempted: bool = False
    reconciled: bool = False


class DurableExecutionLifecycle:
    """Unified durable state machine for ENTRY, CLOSE, MODIFY, and CANCEL.

    Guarantees:
    - Cross-OS file locking + SQLite BEGIN IMMEDIATE CAS claims/mutations.
    - Generic final safety fences executed immediately before SEND_STARTED.
    - Immutable original R anchor persisted across SL tightening.
    - ACK alone is NEVER verified protection; broker readback reconciliation is mandatory.
    - EmergencyReduceOnlyAuthority permits reduce-only CLOSE/CANCEL/SL-tightening during DISARM/KILL.

    Updated: 2026-11-10 12:25
    """

    def __init__(
        self,
        *,
        db_path: Path,
        account_fingerprint: str,
        worker_id: str = "execution_worker",
        lock_path: Path | None = None,
        policy: MT5MarketRequestPolicy | None = None,
        protection_policy: ProtectionPolicy = ProtectionPolicy(),
        repository: IntentRepository | None = None,
    ) -> None:
        self.db_path = Path(db_path)
        self.account_fingerprint = account_fingerprint
        self.worker_id = worker_id
        self.lock_path = lock_path or dispatch_lock_path(self.db_path, "controller")
        self.policy = policy or MT5MarketRequestPolicy(deviation_points=20, magic=260904)
        self.protection_policy = protection_policy
        if repository is None:
            from forex_ai.journal.integration_repository import SQLiteIntentRepository
            self.repository = SQLiteIntentRepository(self.db_path)
        else:
            self.repository = repository
        ensure_claims_schema(self.db_path)

    @staticmethod
    def _fence_digest_for_ctx(ctx: FenceContext | None) -> str:
        if ctx is None:
            return "0" * 64
        import hashlib
        import json

        payload = {
            "intent_id": ctx.intent_id,
            "candidate_id": ctx.candidate_id,
            "symbol": ctx.symbol,
            "side": ctx.side,
            "volume": str(ctx.volume),
            "operation": str(ctx.operation),
        }
        return hashlib.sha256(json.dumps(payload, sort_keys=True).encode("utf-8")).hexdigest()

    @staticmethod
    def _resolve_fence(
        fence_context: FenceContext | Callable[[OrderIntent], FenceContext],
        intent: OrderIntent,
        *,
        emergency_authority: EmergencyReduceOnlyAuthority | None = None,
        is_sl_tightening_op: bool = False,
    ) -> FenceContext:
        ctx = fence_context(intent) if callable(fence_context) else fence_context
        if emergency_authority is not None and emergency_authority.enabled:
            ctx = replace(
                ctx,
                emergency_reduce_only=True,
                allow_unrelated_unknown_in_emergency=emergency_authority.allow_unrelated_unknown,
            )
        if is_sl_tightening_op:
            ctx = replace(ctx, is_sl_tightening=True)
        return ctx

    def _safe_persist_broker_event(
        self,
        *,
        intent_id: str,
        now_utc: datetime,
        phase: str,
        request: dict[str, Any],
        response: dict[str, Any] | None,
        outcome_class: str,
    ) -> None:
        try:
            from forex_ai.journal.integration_repository import persist_execution_broker_event
            persist_execution_broker_event(
                self.db_path,
                intent_id=intent_id,
                timestamp_utc=now_utc,
                phase=phase,
                request=request,
                response=response,
                outcome_class=outcome_class,
            )
        except Exception as exc:
            # Allow lifecycle usage in lightweight test DBs lacking journal tables,
            # but surface real database/lock errors instead of swallowing silently.
            import logging
            import sqlite3
            if isinstance(exc, sqlite3.OperationalError) and "no such table" in str(exc).lower():
                return
            logging.getLogger(__name__).warning(
                "lifecycle: failed to persist execution broker event (intent=%s phase=%s): %s",
                intent_id,
                phase,
                exc,
            )

    @staticmethod
    def _claim_state_from_intent(state: ExecutionState) -> ClaimState:
        return ClaimState(state.value)

    def dispatch_claimed_entry(self, *, controller, intent_id: str, request: dict[str, Any],
                               reservation_id: str, risk_result: BrokerRiskResult,
                               send: Callable, classify: Callable, now_utc: datetime,
                               original_entry: Decimal | None = None,
                               original_stop_loss: Decimal | None = None,
                               pre_send_guard: Callable[[], None] | None = None) -> OrderIntent:
        """Durable send primitive used after GuardedExecutionService's final fences.

        Reuse its controller lock and canonical risk_reservations_v1 allocation.
        This path never creates execution_risk_reservations_v1 budget rows.
        It cannot send without the matching claim, INFLIGHT reservation and a
        stored PREFLIGHT_PASSED intent. Unknown outcomes are never re-sent.
        """
        from forex_ai.risk.reservations import RiskReservationStore
        from forex_ai.journal.integration_repository import load_candidate
        with controller._mem_lock, controller._guard():
            current = self.repository.get(intent_id)
            claim = load_claim_by_intent(self.db_path, intent_id)
            reservation = RiskReservationStore(self.db_path).get_reservation(reservation_id)
            if current is None or current.state is not ExecutionState.PREFLIGHT_PASSED:
                raise ValueError("ENTRY_NOT_PREFLIGHT_PASSED")
            if (claim is None or claim.state is not ClaimState.CLAIMED
                    or claim.account_fingerprint != self.account_fingerprint
                    or claim.candidate_id != current.candidate_id):
                raise ValueError("ENTRY_CLAIM_OWNERSHIP_MISMATCH")
            # The canonical reservation owns both identity and shared
            # monetary capacity. The atomic promotion and durable receipt
            # independently verify the fresh broker-priced exposure.
            if (reservation is None or reservation.state.value != "INFLIGHT"
                    or reservation.account_fingerprint != self.account_fingerprint
                    or reservation.candidate_id != current.candidate_id
                    or reservation.broker_symbol != current.symbol or reservation.side != current.side):
                raise ValueError("ENTRY_CANONICAL_RESERVATION_MISMATCH")
            if (not risk_result.approved or risk_result.candidate_id != current.candidate_id
                    or risk_result.expires_at_utc <= now_utc):
                raise ValueError("ENTRY_FRESH_RISK_UNAVAILABLE")
            from forex_ai.risk.reservations import dispatch_envelope_reason
            reason = dispatch_envelope_reason(
                reserved_volume=reservation.volume, reserved_risk=reservation.risk_amount,
                reserved_margin=reservation.margin_required, volume=risk_result.normalized_volume,
                risk=risk_result.projected_loss_account_currency, margin=risk_result.margin_required,
            )
            if reason is not None:
                raise ValueError(reason)
            if current.volume != risk_result.normalized_volume:
                raise ValueError("FRESH_VOLUME_CHANGED")
            candidate = load_candidate(self.db_path, current.candidate_id)
            # original_entry / original_stop_loss are the approval-time R anchor.
            # send_once passes them explicitly: repository.save cannot persist
            # OrderIntent.original_* (no columns), so the DB re-read above
            # loses them. Callers that omit them fall back to the intent's
            # effective originals (the frozen approval values when unrefreshed).
            upsert_lifecycle_anchor(self.db_path, intent_id=intent_id,
                account_fingerprint=self.account_fingerprint, candidate_id=current.candidate_id,
                symbol=current.symbol, side=current.side,
                original_entry=original_entry if original_entry is not None else current.effective_original_entry,
                original_stop_loss=original_stop_loss if original_stop_loss is not None else current.effective_original_stop_loss,
                original_take_profit=current.take_profit,
                expected_volume=current.volume, lifecycle_state=current.state.value, now_utc=now_utc,
                config_fingerprint=candidate.strategy_config_fingerprint if candidate else None,
                snapshot_fingerprint=risk_result.safety_snapshot_fingerprint)
            mutation = create_mutation(self.db_path, intent_id=intent_id,
                account_fingerprint=self.account_fingerprint, operation_type=MutationOperation.ENTRY,
                idempotency_key="guarded-entry:" + current.idempotency_key,
                request_payload=request, expected_sl=current.stop_loss, expected_tp=current.take_profit,
                expected_volume=current.volume, now_utc=now_utc)
            if mutation.state is not MutationState.CREATED:
                raise ValueError("ENTRY_MUTATION_RECONCILIATION_REQUIRED")
            mutation = cas_transition_mutation(self.db_path, mutation.mutation_id,
                expected_states=(MutationState.CREATED,), target_state=MutationState.PREFLIGHT_PASSED,
                now_utc=now_utc, reason="GUARDED_FINAL_FENCES_PASSED")
            from forex_ai.journal.integration_repository import persist_fill_risk_dispatch_receipt
            persist_fill_risk_dispatch_receipt(
                self.db_path,
                account_fingerprint=self.account_fingerprint,
                intent_id=intent_id,
                reservation_id=reservation_id,
                risk_result=risk_result,
                timestamp_utc=now_utc,
            )
            response = None
            def durable_send(payload):
                nonlocal mutation, response
                mutation = cas_transition_mutation(self.db_path, mutation.mutation_id,
                    expected_states=(MutationState.PREFLIGHT_PASSED,), target_state=MutationState.SEND_STARTED,
                    now_utc=now_utc, reason="BROKER_SEND_STARTED")
                response = send(payload)
                return response
            if pre_send_guard is not None:
                pre_send_guard()  # still known-unsent, before durable SEND_STARTED
            sent = controller.send_once(intent_id, request, durable_send, classify)
            target = {ExecutionState.ACCEPTED: MutationState.ACK_ACCEPTED,
                      ExecutionState.PARTIALLY_FILLED: MutationState.ACK_PARTIAL,
                      ExecutionState.REJECTED: MutationState.REJECTED}.get(sent.state, MutationState.UNKNOWN)
            cas_transition_mutation(self.db_path, mutation.mutation_id,
                expected_states=(mutation.state,), target_state=target, now_utc=now_utc,
                response_payload=response, reason=sent.last_reason,
                broker_order_ticket=sent.broker_order_ticket, broker_position_ticket=sent.broker_position_ticket)
            update_lifecycle_record(self.db_path, intent_id, now_utc=now_utc,
                lifecycle_state=sent.state.value, filled_volume=sent.filled_volume,
                broker_order_ticket=sent.broker_order_ticket, broker_position_ticket=sent.broker_position_ticket,
                last_reason=sent.last_reason)
            return sent

    def record_guarded_readback(self, result, *, now_utc: datetime,
                                positions=None, deals=None, pending_orders=None,
                                calc_profit=None, observed_at_utc=None,
                                observed_account_fingerprint=None) -> None:
        """Project verified guarded reconciliation into the existing durable receipts.

        Caller owns the controller dispatch lock. Canonical reservation updates
        stay in GuardedExecutionService; no duplicate risk allocation is touched.
        """
        current = result.intent
        anchor = load_lifecycle_record(self.db_path, current.intent_id)
        if anchor is None:
            return  # Legacy intents are still reconciled by the guarded service.
        if anchor.account_fingerprint != self.account_fingerprint:
            raise ValueError("ENTRY_READBACK_ACCOUNT_MISMATCH")
        verified = current.state in {ExecutionState.PROTECTION_VERIFIED, ExecutionState.RECONCILED} and not result.blocking_reasons
        terminal = current.state in {ExecutionState.REJECTED, ExecutionState.CANCELLED, ExecutionState.CLOSED}
        mutations = [m for m in list_mutations_for_intent_safe(self.db_path,current.intent_id)
                     if m.operation_type is MutationOperation.ENTRY]
        if mutations and (verified or terminal):
            mutation = mutations[-1]
            if mutation.account_fingerprint != self.account_fingerprint:
                raise ValueError("ENTRY_READBACK_ACCOUNT_MISMATCH")
            target = MutationState.RECONCILED if verified or current.state is ExecutionState.CLOSED else MutationState(current.state.value)
            if mutation.state is not target:
                if verified and mutation.state is not MutationState.READBACK_VERIFIED:
                    mutation = cas_transition_mutation(self.db_path, mutation.mutation_id,
                        expected_states=(mutation.state,), target_state=MutationState.READBACK_VERIFIED,
                        now_utc=now_utc, reason="BROKER_READBACK_VERIFIED", verified_at_utc=now_utc)
                cas_transition_mutation(self.db_path, mutation.mutation_id,
                    expected_states=(mutation.state,), target_state=target, now_utc=now_utc,
                    reason=current.last_reason, broker_order_ticket=current.broker_order_ticket,
                    broker_position_ticket=current.broker_position_ticket,
                    verified_at_utc=now_utc if verified else None)
        claim = load_claim_by_intent(self.db_path, current.intent_id)
        if claim is not None and claim.state.value != current.state.value and (verified or terminal):
            if claim.account_fingerprint != self.account_fingerprint:
                raise ValueError("ENTRY_READBACK_ACCOUNT_MISMATCH")
            cas_transition_claim(self.db_path, claim.claim_id, expected_states=(claim.state,),
                target_state=current.state.value, now_utc=now_utc, reason=current.last_reason,
                broker_order_ticket=current.broker_order_ticket, broker_position_ticket=current.broker_position_ticket)
        update_lifecycle_record(self.db_path, current.intent_id, now_utc=now_utc,
            lifecycle_state=current.state.value, filled_volume=current.filled_volume,
            broker_order_ticket=current.broker_order_ticket, broker_position_ticket=current.broker_position_ticket,
            protection_verified=verified, protection_verified_at_utc=now_utc if verified else None,
            last_reason=current.last_reason)
        if current.state not in {ExecutionState.INTENT_CREATED, ExecutionState.RISK_APPROVED,
                                 ExecutionState.PREFLIGHT_PASSED}:
            from forex_ai.journal.integration_repository import persist_fill_risk_reconciliation
            from forex_ai.execution.fill_risk import calculate_fill_risk
            actual_loss, evidence = calculate_fill_risk(self.db_path, intent=current,
                account_fingerprint=self.account_fingerprint,
                observed_account_fingerprint=observed_account_fingerprint,
                observed_at_utc=observed_at_utc, now_utc=now_utc,
                positions=positions, deals=deals, pending_orders=pending_orders,
                calc_profit=calc_profit)
            persist_fill_risk_reconciliation(
                self.db_path,
                account_fingerprint=self.account_fingerprint,
                intent_id=current.intent_id,
                approved_loss=None,
                actual_loss=actual_loss,
                timestamp_utc=now_utc,
                evidence=evidence,
            )

    def dispatch_entry(
        self,
        *,
        intent: OrderIntent,
        request: dict[str, Any],
        fence_context: FenceContext | Callable[[OrderIntent], FenceContext],
        order_check: Callable[[dict[str, Any]], dict[str, Any] | None],
        order_send: Callable[[dict[str, Any]], dict[str, Any] | None],
        classify: Callable[[dict[str, Any] | None], SendOutcome],
        now_utc: datetime,
        risk_result: BrokerRiskResult | None = None,
        is_check_passed: Callable[[dict[str, Any] | None], bool] = order_check_passed,
        readback_provider: Callable[[], BrokerReadbackSnapshot] | None = None,
        on_boundary: Callable[[str], None] | None = None,
    ) -> LifecycleOperationResult:
        """Atomically claim, fence, persist SEND_STARTED, send once, and optionally verify readback."""
        now = now_utc.astimezone(UTC)
        anchored = intent.anchor_original_r()
        if anchored.state is ExecutionState.INTENT_CREATED:
            working = anchored.transition(ExecutionState.RISK_APPROVED, reason="RISK_APPROVED")
        else:
            working = anchored

        with file_lock(self.lock_path, exclusive=True, timeout_seconds=5.0):
            ensure_claims_schema(self.db_path)

            existing_repo = self.repository.get(working.intent_id)
            if existing_repo is not None and existing_repo.state in {
                ExecutionState.SEND_STARTED,
                ExecutionState.UNKNOWN,
                ExecutionState.ACCEPTED,
                ExecutionState.PARTIALLY_FILLED,
                ExecutionState.FILLED,
                ExecutionState.PROTECTION_VERIFIED,
                ExecutionState.RECONCILED,
                ExecutionState.CLOSED,
                ExecutionState.CANCELLED,
                ExecutionState.REJECTED,
            }:
                lc_rec = load_lifecycle_record(self.db_path, working.intent_id)
                claim_rec = load_claim_by_intent(self.db_path, working.intent_id)
                return LifecycleOperationResult(
                    operation=MutationOperation.ENTRY,
                    intent=existing_repo,
                    mutation=None,
                    lifecycle=lc_rec,
                    claim=claim_rec,
                    protection_verified=bool(lc_rec.protection_verified) if lc_rec else False,
                    blocking_reasons=(f"INTENT_ALREADY_{existing_repo.state.value}",),
                    broker_send_attempted=False,
                    reconciled=existing_repo.state is ExecutionState.RECONCILED,
                )

            initial_ctx = self._resolve_fence(fence_context, working)
            claim_outcome: ClaimOutcome = claim_dispatch(
                self.db_path,
                account_fingerprint=self.account_fingerprint,
                candidate_id=working.candidate_id,
                intent_id=working.intent_id,
                idempotency_key=working.idempotency_key,
                worker_id=self.worker_id,
                fence_digest=self._fence_digest_for_ctx(initial_ctx),
                now_utc=now,
            )
            if not claim_outcome.acquired or claim_outcome.claim is None:
                lc_rec = load_lifecycle_record(self.db_path, working.intent_id)
                return LifecycleOperationResult(
                    operation=MutationOperation.ENTRY,
                    intent=existing_repo or working,
                    mutation=None,
                    lifecycle=lc_rec,
                    claim=claim_outcome.claim,
                    protection_verified=bool(lc_rec.protection_verified) if lc_rec else False,
                    blocking_reasons=(claim_outcome.reason or "CLAIM_ALREADY_EXISTS",),
                    broker_send_attempted=False,
                    reconciled=False,
                )
            claim = claim_outcome.claim

            # Ensure risk reservation exists if risk_result is supplied
            if risk_result is not None and load_risk_reservation(self.db_path, working.intent_id) is None:
                try:
                    reserve_risk(
                        self.db_path,
                        account_fingerprint=self.account_fingerprint,
                        candidate_id=working.candidate_id,
                        intent_id=working.intent_id,
                        symbol=working.symbol,
                        side=working.side,
                        reserved_volume=risk_result.normalized_volume,
                        reserved_risk_amount=risk_result.projected_loss_account_currency,
                        reserved_margin=risk_result.margin_required,
                        expires_at_utc=risk_result.expires_at_utc,
                        now_utc=now,
                    )
                except Exception as exc:
                    release_unsent_claim(self.db_path, claim.claim_id, now_utc=now, reason=str(exc))
                    return LifecycleOperationResult(
                        operation=MutationOperation.ENTRY,
                        intent=working,
                        mutation=None,
                        lifecycle=None,
                        claim=claim,
                        blocking_reasons=(str(exc) or "RISK_RESERVATION_FAILED",),
                        broker_send_attempted=False,
                    )

            # Persist initial intent + immutable original R anchor + ENTRY mutation
            if existing_repo is None:
                seed_intent = anchored if anchored.state is ExecutionState.INTENT_CREATED else working
                self.repository.save(seed_intent)
                if seed_intent.state is ExecutionState.INTENT_CREATED:
                    self.repository.save(working)
            elif existing_repo.state is ExecutionState.INTENT_CREATED:
                self.repository.save(working)
            else:
                working = existing_repo.anchor_original_r()

            lc_rec = upsert_lifecycle_anchor(
                self.db_path,
                intent_id=working.intent_id,
                account_fingerprint=self.account_fingerprint,
                candidate_id=working.candidate_id,
                symbol=working.symbol,
                side=working.side,
                original_entry=working.effective_original_entry,
                original_stop_loss=working.effective_original_stop_loss,
                original_take_profit=working.take_profit,
                expected_volume=working.volume,
                lifecycle_state=working.state.value,
                now_utc=now,
                config_fingerprint=initial_ctx.expected_config_fingerprint,
                contract_fingerprint=initial_ctx.expected_contract_fingerprint,
                mapping_fingerprint=initial_ctx.expected_mapping_fingerprint,
                snapshot_fingerprint=initial_ctx.expected_safety_snapshot_fingerprint,
                release_id=initial_ctx.expected_release_id,
                last_reason="CLAIMED",
            )
            mutation = create_mutation(
                self.db_path,
                intent_id=working.intent_id,
                account_fingerprint=self.account_fingerprint,
                operation_type=MutationOperation.ENTRY,
                idempotency_key=f"entry:{working.intent_id}:{working.idempotency_key}",
                request_payload=request,
                expected_sl=working.stop_loss,
                expected_tp=working.take_profit,
                expected_volume=working.volume,
                now_utc=now,
            )

            if on_boundary is not None:
                on_boundary("CLAIMED")

            # Broker preflight check (unless already PREFLIGHT_PASSED)
            if working.state is ExecutionState.RISK_APPROVED:
                try:
                    chk_resp = order_check(request)
                    chk_ok = bool(is_check_passed(chk_resp))
                except Exception as exc:
                    self._safe_persist_broker_event(
                        intent_id=working.intent_id, now_utc=now, phase="PREFLIGHT",
                        request=request, response=None, outcome_class="EXCEPTION",
                    )
                    rejected = working.transition(ExecutionState.REJECTED, reason=f"PREFLIGHT_EXCEPTION:{type(exc).__name__}")
                    self.repository.save(rejected)
                    mutation = cas_transition_mutation(
                        self.db_path, mutation.mutation_id, expected_states=(MutationState.CREATED,),
                        target_state=MutationState.REJECTED, now_utc=now, reason=rejected.last_reason,
                    )
                    release_unsent_claim(self.db_path, claim.claim_id, now_utc=now, reason=rejected.last_reason or "PREFLIGHT_EXCEPTION")
                    release_risk_reservation(self.db_path, working.intent_id, now_utc=now)
                    lc_rec = update_lifecycle_record(self.db_path, working.intent_id, now_utc=now, lifecycle_state="REJECTED", last_reason=rejected.last_reason)
                    return LifecycleOperationResult(
                        operation=MutationOperation.ENTRY, intent=rejected, mutation=mutation,
                        lifecycle=lc_rec, claim=claim, blocking_reasons=(rejected.last_reason or "PREFLIGHT_EXCEPTION",),
                        broker_send_attempted=False,
                    )

                self._safe_persist_broker_event(
                    intent_id=working.intent_id, now_utc=now, phase="PREFLIGHT",
                    request=request, response=chk_resp, outcome_class="PASSED" if chk_ok else "REJECTED",
                )
                if not chk_ok:
                    rejected = working.transition(ExecutionState.REJECTED, reason="PREFLIGHT_REJECTED")
                    self.repository.save(rejected)
                    mutation = cas_transition_mutation(
                        self.db_path, mutation.mutation_id, expected_states=(MutationState.CREATED,),
                        target_state=MutationState.REJECTED, now_utc=now, reason="PREFLIGHT_REJECTED",
                        response_payload=chk_resp,
                    )
                    release_unsent_claim(self.db_path, claim.claim_id, now_utc=now, reason="PREFLIGHT_REJECTED")
                    release_risk_reservation(self.db_path, working.intent_id, now_utc=now)
                    lc_rec = update_lifecycle_record(self.db_path, working.intent_id, now_utc=now, lifecycle_state="REJECTED", last_reason="PREFLIGHT_REJECTED")
                    return LifecycleOperationResult(
                        operation=MutationOperation.ENTRY, intent=rejected, mutation=mutation,
                        lifecycle=lc_rec, claim=claim, blocking_reasons=("PREFLIGHT_REJECTED",),
                        broker_send_attempted=False,
                    )
                working = working.transition(ExecutionState.PREFLIGHT_PASSED, reason="PREFLIGHT_PASSED")
                self.repository.save(working)
                mutation = cas_transition_mutation(
                    self.db_path, mutation.mutation_id, expected_states=(MutationState.CREATED,),
                    target_state=MutationState.PREFLIGHT_PASSED, now_utc=now, reason="PREFLIGHT_PASSED",
                )
            else:
                mutation = cas_transition_mutation(
                    self.db_path, mutation.mutation_id, expected_states=(MutationState.CREATED,),
                    target_state=MutationState.PREFLIGHT_PASSED, now_utc=now, reason="PREFLIGHT_PASSED",
                )

            if on_boundary is not None:
                on_boundary("PREFLIGHT_PASSED")

            # Enforce ALL generic final safety fences under the lock right before SEND_STARTED
            live_ctx = self._resolve_fence(fence_context, working)
            try:
                fence_report = enforce_final_fences(live_ctx)
            except FenceBlockedError as blocked:
                reason_code = blocked.reasons[0] if blocked.reasons else "FINAL_FENCE_BLOCKED"
                rejected = working.transition(ExecutionState.REJECTED, reason=reason_code)
                self.repository.save(rejected)
                mutation = cas_transition_mutation(
                    self.db_path, mutation.mutation_id, expected_states=(MutationState.PREFLIGHT_PASSED,),
                    target_state=MutationState.REJECTED, now_utc=now, reason=reason_code,
                )
                release_unsent_claim(self.db_path, claim.claim_id, now_utc=now, reason=reason_code)
                release_risk_reservation(self.db_path, working.intent_id, now_utc=now)
                lc_rec = update_lifecycle_record(self.db_path, working.intent_id, now_utc=now, lifecycle_state="REJECTED", last_reason=reason_code)
                return LifecycleOperationResult(
                    operation=MutationOperation.ENTRY, intent=rejected, mutation=mutation,
                    lifecycle=lc_rec, claim=claim, fence_report=blocked.report,
                    blocking_reasons=blocked.reasons, broker_send_attempted=False,
                )

            # Persist SEND_STARTED BEFORE calling broker order_send
            claim = cas_transition_claim(
                self.db_path, claim.claim_id, expected_states=(ClaimState.CLAIMED,),
                target_state=ClaimState.SEND_STARTED, now_utc=now, reason="SEND_STARTED",
                fence_digest=fence_report.fence_digest,
            )
            mutation = cas_transition_mutation(
                self.db_path, mutation.mutation_id, expected_states=(MutationState.PREFLIGHT_PASSED,),
                target_state=MutationState.SEND_STARTED, now_utc=now, reason="SEND_STARTED",
            )
            working = working.transition(ExecutionState.SEND_STARTED, reason="SEND_STARTED")
            self.repository.save(working)
            lc_rec = update_lifecycle_record(self.db_path, working.intent_id, now_utc=now, lifecycle_state="SEND_STARTED", last_reason="SEND_STARTED")

            if on_boundary is not None:
                on_boundary("SEND_STARTED")

            # Single broker network call — NEVER retried on exception or UNKNOWN
            try:
                response = order_send(request)
            except Exception as exc:
                if on_boundary is not None:
                    on_boundary("NETWORK_SENT")
                reason = f"SEND_RESULT_UNKNOWN:{type(exc).__name__}"
                self._safe_persist_broker_event(
                    intent_id=working.intent_id, now_utc=now, phase="SEND",
                    request=request, response=None, outcome_class="UNKNOWN_EXCEPTION",
                )
                working = working.transition(ExecutionState.UNKNOWN, reason=reason)
                self.repository.save(working)
                claim = cas_transition_claim(
                    self.db_path, claim.claim_id, expected_states=(ClaimState.SEND_STARTED,),
                    target_state=ClaimState.UNKNOWN, now_utc=now, reason=reason,
                )
                mutation = cas_transition_mutation(
                    self.db_path, mutation.mutation_id, expected_states=(MutationState.SEND_STARTED,),
                    target_state=MutationState.UNKNOWN, now_utc=now, reason=reason,
                )
                lc_rec = update_lifecycle_record(self.db_path, working.intent_id, now_utc=now, lifecycle_state="UNKNOWN", last_reason=reason)
                return LifecycleOperationResult(
                    operation=MutationOperation.ENTRY, intent=working, mutation=mutation,
                    lifecycle=lc_rec, claim=claim, fence_report=fence_report,
                    protection_verified=False, blocking_reasons=("UNRESOLVED_UNKNOWN",),
                    broker_send_attempted=True, reconciled=False,
                )

            if on_boundary is not None:
                on_boundary("NETWORK_SENT")

            try:
                outcome = classify(response)
            except Exception:
                outcome = SendOutcome(False, unknown=True, reason="SEND_CLASSIFICATION_UNKNOWN")

            if outcome.unknown:
                self._safe_persist_broker_event(
                    intent_id=working.intent_id, now_utc=now, phase="SEND",
                    request=request, response=response, outcome_class="UNKNOWN",
                )
                reason = outcome.reason or "SEND_RESULT_UNKNOWN"
                working = working.transition(ExecutionState.UNKNOWN, reason=reason)
                self.repository.save(working)
                claim = cas_transition_claim(
                    self.db_path, claim.claim_id, expected_states=(ClaimState.SEND_STARTED,),
                    target_state=ClaimState.UNKNOWN, now_utc=now, reason=reason,
                )
                mutation = cas_transition_mutation(
                    self.db_path, mutation.mutation_id, expected_states=(MutationState.SEND_STARTED,),
                    target_state=MutationState.UNKNOWN, now_utc=now, reason=reason, response_payload=response,
                )
                lc_rec = update_lifecycle_record(self.db_path, working.intent_id, now_utc=now, lifecycle_state="UNKNOWN", last_reason=reason)
                return LifecycleOperationResult(
                    operation=MutationOperation.ENTRY, intent=working, mutation=mutation,
                    lifecycle=lc_rec, claim=claim, fence_report=fence_report,
                    protection_verified=False, blocking_reasons=("UNRESOLVED_UNKNOWN",),
                    broker_send_attempted=True, reconciled=False,
                )

            if not outcome.accepted:
                self._safe_persist_broker_event(
                    intent_id=working.intent_id, now_utc=now, phase="SEND",
                    request=request, response=response, outcome_class="REJECTED",
                )
                reason = outcome.reason or "BROKER_REJECTED"
                working = working.transition(ExecutionState.REJECTED, reason=reason)
                self.repository.save(working)
                claim = cas_transition_claim(
                    self.db_path, claim.claim_id, expected_states=(ClaimState.SEND_STARTED,),
                    target_state=ClaimState.REJECTED, now_utc=now, reason=reason,
                )
                mutation = cas_transition_mutation(
                    self.db_path, mutation.mutation_id, expected_states=(MutationState.SEND_STARTED,),
                    target_state=MutationState.REJECTED, now_utc=now, reason=reason, response_payload=response,
                )
                release_risk_reservation(self.db_path, working.intent_id, now_utc=now)
                lc_rec = update_lifecycle_record(self.db_path, working.intent_id, now_utc=now, lifecycle_state="REJECTED", last_reason=reason)
                return LifecycleOperationResult(
                    operation=MutationOperation.ENTRY, intent=working, mutation=mutation,
                    lifecycle=lc_rec, claim=claim, fence_report=fence_report,
                    protection_verified=False, blocking_reasons=(reason,),
                    broker_send_attempted=True, reconciled=False,
                )

            # Accepted or partial ACK — protection is STILL NOT VERIFIED until readback!
            target_state = ExecutionState.PARTIALLY_FILLED if outcome.partial else ExecutionState.ACCEPTED
            claim_target = ClaimState.PARTIALLY_FILLED if outcome.partial else ClaimState.ACCEPTED
            mut_target = MutationState.ACK_PARTIAL if outcome.partial else MutationState.ACK_ACCEPTED
            self._safe_persist_broker_event(
                intent_id=working.intent_id, now_utc=now, phase="SEND",
                request=request, response=response, outcome_class="PARTIAL" if outcome.partial else "ACCEPTED",
            )
            working = working.transition(
                target_state,
                reason=outcome.reason or ("BROKER_PARTIAL" if outcome.partial else "BROKER_ACCEPTED"),
                broker_order_ticket=outcome.broker_order_ticket,
                broker_position_ticket=outcome.broker_position_ticket,
                filled_volume=outcome.filled_volume if outcome.partial else working.filled_volume,
            )
            self.repository.save(working)
            claim = cas_transition_claim(
                self.db_path, claim.claim_id, expected_states=(ClaimState.SEND_STARTED,),
                target_state=claim_target, now_utc=now, reason=working.last_reason,
                broker_order_ticket=outcome.broker_order_ticket,
                broker_position_ticket=outcome.broker_position_ticket,
            )
            mutation = cas_transition_mutation(
                self.db_path, mutation.mutation_id, expected_states=(MutationState.SEND_STARTED,),
                target_state=mut_target, now_utc=now, reason=working.last_reason,
                response_payload=response,
                broker_order_ticket=outcome.broker_order_ticket,
                broker_position_ticket=outcome.broker_position_ticket,
            )
            lc_rec = update_lifecycle_record(
                self.db_path,
                working.intent_id,
                now_utc=now,
                lifecycle_state=target_state.value,
                filled_volume=working.filled_volume,
                broker_order_ticket=outcome.broker_order_ticket,
                broker_position_ticket=outcome.broker_position_ticket,
                protection_verified=False,
                last_reason=working.last_reason,
            )

            if on_boundary is not None:
                on_boundary("ACK_PERSISTED")

        if readback_provider is not None:
            rec_res = self.reconcile_entry(working.intent_id, readback=readback_provider(), now_utc=now)
            return replace(rec_res, fence_report=fence_report, broker_send_attempted=True)

        return LifecycleOperationResult(
            operation=MutationOperation.ENTRY,
            intent=working,
            mutation=mutation,
            lifecycle=lc_rec,
            claim=claim,
            fence_report=fence_report,
            protection_verified=False,
            blocking_reasons=(),
            broker_send_attempted=True,
            reconciled=False,
        )

    def reconcile_entry(
        self,
        intent_id: str,
        *,
        readback: BrokerReadbackSnapshot,
        now_utc: datetime,
        duplicate_ack: SendOutcome | None = None,
    ) -> LifecycleOperationResult:
        """Verify entry fill and SL/TP protection against live broker readback."""
        with file_lock(self.lock_path, exclusive=True, timeout_seconds=5.0):
            return self._reconcile_entry_unlocked(
                intent_id,
                readback=readback,
                now_utc=now_utc,
                duplicate_ack=duplicate_ack,
            )

    def _reconcile_entry_unlocked(
        self,
        intent_id: str,
        *,
        readback: BrokerReadbackSnapshot,
        now_utc: datetime,
        duplicate_ack: SendOutcome | None = None,
    ) -> LifecycleOperationResult:
        now = now_utc.astimezone(UTC)
        ensure_claims_schema(self.db_path)
        current = self.repository.get(intent_id)
        if current is None:
            raise KeyError(intent_id)

        if duplicate_ack is not None:
            if (
                duplicate_ack.broker_order_ticket is not None
                and current.broker_order_ticket is not None
                and duplicate_ack.broker_order_ticket != current.broker_order_ticket
            ):
                raise MutationConflictError("DUPLICATE_ACK_CONFLICT:order_ticket")
            if (
                duplicate_ack.broker_position_ticket is not None
                and current.broker_position_ticket is not None
                and duplicate_ack.broker_position_ticket != current.broker_position_ticket
            ):
                raise MutationConflictError("DUPLICATE_ACK_CONFLICT:position_ticket")

        res = reconcile_intent(
            current,
            orders=readback.orders,
            deals=readback.deals,
            positions=readback.positions,
            contract=readback.contract,
            allow_stronger_stop=True,
        )
        for step in res.transition_path:
            self.repository.save(step)
        updated = res.intent
        claim = load_claim_by_intent(self.db_path, intent_id)
        entry_mutations = [m for m in list_mutations_for_intent_safe(self.db_path, intent_id) if m.operation_type is MutationOperation.ENTRY]
        mut = entry_mutations[-1] if entry_mutations else None

        verified = updated.state in {ExecutionState.PROTECTION_VERIFIED, ExecutionState.RECONCILED} and not res.blocking_reasons
        if verified:
            if claim is not None and claim.state is not ClaimState.RECONCILED:
                claim = cas_transition_claim(
                    self.db_path,
                    claim.claim_id,
                    expected_states=(claim.state,),
                    target_state=ClaimState.RECONCILED,
                    now_utc=now,
                    reason=updated.last_reason,
                    broker_order_ticket=updated.broker_order_ticket,
                    broker_position_ticket=updated.broker_position_ticket,
                )
            if mut is not None and mut.state is not MutationState.RECONCILED:
                if mut.state is not MutationState.READBACK_VERIFIED:
                    mut = cas_transition_mutation(
                        self.db_path,
                        mut.mutation_id,
                        expected_states=(mut.state,),
                        target_state=MutationState.READBACK_VERIFIED,
                        now_utc=now,
                        reason="BROKER_READBACK_VERIFIED",
                        broker_order_ticket=updated.broker_order_ticket,
                        broker_position_ticket=updated.broker_position_ticket,
                        verified_at_utc=now,
                    )
                mut = cas_transition_mutation(
                    self.db_path,
                    mut.mutation_id,
                    expected_states=(MutationState.READBACK_VERIFIED,),
                    target_state=MutationState.RECONCILED,
                    now_utc=now,
                    reason="BROKER_STATE_RECONCILED",
                    verified_at_utc=now,
                )
            activate_risk_reservation(self.db_path, intent_id, now_utc=now)
            lc_rec = update_lifecycle_record(
                self.db_path,
                intent_id,
                now_utc=now,
                lifecycle_state=updated.state.value,
                filled_volume=updated.filled_volume,
                broker_order_ticket=updated.broker_order_ticket,
                broker_position_ticket=updated.broker_position_ticket,
                protection_verified=True,
                protection_verified_at_utc=now,
                last_reason=updated.last_reason,
            )
        else:
            if updated.state is ExecutionState.CANCELLED:
                if claim is not None and claim.state is not ClaimState.CANCELLED:
                    claim = cas_transition_claim(
                        self.db_path, claim.claim_id, expected_states=(claim.state,),
                        target_state=ClaimState.CANCELLED, now_utc=now, reason=updated.last_reason,
                    )
                if mut is not None and mut.state is not MutationState.CANCELLED:
                    mut = cas_transition_mutation(
                        self.db_path, mut.mutation_id, expected_states=(mut.state,),
                        target_state=MutationState.CANCELLED, now_utc=now, reason=updated.last_reason,
                    )
                release_risk_reservation(self.db_path, intent_id, now_utc=now)
            else:
                if claim is not None and claim.state.value != updated.state.value:
                    claim = cas_transition_claim(
                        self.db_path, claim.claim_id, expected_states=(claim.state,),
                        target_state=self._claim_state_from_intent(updated.state), now_utc=now,
                        reason=updated.last_reason,
                        broker_order_ticket=updated.broker_order_ticket,
                        broker_position_ticket=updated.broker_position_ticket,
                    )
            lc_rec = None
            if load_lifecycle_record(self.db_path, intent_id) is not None:
                lc_rec = update_lifecycle_record(
                    self.db_path,
                    intent_id,
                    now_utc=now,
                    lifecycle_state=updated.state.value,
                    filled_volume=updated.filled_volume,
                    broker_order_ticket=updated.broker_order_ticket,
                    broker_position_ticket=updated.broker_position_ticket,
                    protection_verified=False,
                    last_reason=",".join(res.blocking_reasons) if res.blocking_reasons else updated.last_reason,
                )

        from forex_ai.execution.fill_risk import calculate_fill_risk
        from forex_ai.journal.integration_repository import persist_fill_risk_reconciliation
        actual_loss, evidence = calculate_fill_risk(self.db_path, intent=updated,
            account_fingerprint=self.account_fingerprint,
            observed_account_fingerprint=readback.observed_account_fingerprint,
            observed_at_utc=readback.observed_at_utc, now_utc=now,
            positions=readback.positions, deals=readback.deals,
            pending_orders=readback.pending_orders, calc_profit=readback.calc_profit)
        persist_fill_risk_reconciliation(self.db_path,
            account_fingerprint=self.account_fingerprint, intent_id=updated.intent_id,
            approved_loss=None, actual_loss=actual_loss, timestamp_utc=now, evidence=evidence)

        return LifecycleOperationResult(
            operation=MutationOperation.ENTRY,
            intent=updated,
            mutation=mut,
            lifecycle=lc_rec,
            claim=claim,
            protection_verified=verified,
            blocking_reasons=res.blocking_reasons,
            broker_send_attempted=False,
            reconciled=verified,
        )

    def submit_modify_protection(
        self,
        *,
        intent_id: str,
        new_stop_loss: Decimal,
        new_take_profit: Decimal | None,
        position: BrokerPosition,
        contract: SymbolContract,
        constants: Mapping[str, int],
        fence_context: FenceContext | Callable[[OrderIntent], FenceContext],
        order_check: Callable[[dict[str, Any]], dict[str, Any] | None],
        order_send: Callable[[dict[str, Any]], dict[str, Any] | None],
        classify: Callable[[dict[str, Any] | None], SendOutcome],
        now_utc: datetime,
        emergency_authority: EmergencyReduceOnlyAuthority | None = None,
        is_check_passed: Callable[[dict[str, Any] | None], bool] = order_check_passed,
        readback_provider: Callable[[], BrokerReadbackSnapshot] | None = None,
    ) -> LifecycleOperationResult:
        """Tighten SL (never loosen) through durable CAS, final fences, single send, and readback."""
        now = now_utc.astimezone(UTC)
        with file_lock(self.lock_path, exclusive=True, timeout_seconds=5.0):
            ensure_claims_schema(self.db_path)
            current = self.repository.get(intent_id)
            if current is None:
                raise KeyError(intent_id)
            lc_rec = load_lifecycle_record(self.db_path, intent_id)
            current_sl = lc_rec.current_stop_loss if lc_rec is not None else current.stop_loss
            target_tp = new_take_profit if new_take_profit is not None else (lc_rec.current_take_profit if lc_rec else current.take_profit)

            # Check SL tightening invariant BEFORE anything touches the broker
            if not is_sl_tightening(current.side, current_sl=current_sl, new_sl=new_stop_loss):
                return LifecycleOperationResult(
                    operation=MutationOperation.MODIFY,
                    intent=current,
                    mutation=None,
                    lifecycle=lc_rec,
                    protection_verified=bool(lc_rec.protection_verified) if lc_rec else False,
                    blocking_reasons=("SL_LOOSENING_FORBIDDEN",),
                    broker_send_attempted=False,
                    reconciled=False,
                )

            if emergency_authority is not None:
                auth_ok, auth_reason = emergency_authority.authorizes(
                    MutationOperation.MODIFY, is_sl_tightening=True, is_reduce_only=True
                )
                if not auth_ok:
                    return LifecycleOperationResult(
                        operation=MutationOperation.MODIFY,
                        intent=current,
                        mutation=None,
                        lifecycle=lc_rec,
                        blocking_reasons=(auth_reason or "EMERGENCY_AUTHORITY_DENIED",),
                        broker_send_attempted=False,
                    )

            def fresh_position_guard() -> tuple[str, ...]:
                """Re-read the bound broker position and require tightening vs both SL anchors."""
                if readback_provider is None:
                    return ("MODIFY_READBACK_REQUIRED",)
                try:
                    snapshot = readback_provider()
                except Exception:  # noqa: BLE001 - readback failure must fail closed.
                    return ("MODIFY_READBACK_UNAVAILABLE",)
                if snapshot is None:
                    return ("MODIFY_READBACK_UNAVAILABLE",)
                observed = snapshot.observed_account_fingerprint
                if observed is not None and observed != self.account_fingerprint:
                    return ("MODIFY_READBACK_ACCOUNT_MISMATCH",)
                if current.broker_position_ticket is not None and position.ticket != current.broker_position_ticket:
                    return ("MODIFY_POSITION_IDENTITY_MISMATCH",)
                matches = [p for p in snapshot.positions if p.ticket == position.ticket]
                if len(matches) != 1:
                    return ("MODIFY_POSITION_READBACK_MISSING",)
                fresh = matches[0]
                if (
                    (fresh.identifier is not None and position.identifier is not None
                     and fresh.identifier != position.identifier)
                    or fresh.symbol != current.symbol
                    or fresh.side != current.side
                    or position.symbol != current.symbol
                    or position.side != current.side
                    or Decimal(str(fresh.volume)) != Decimal(str(position.volume))
                    or Decimal(str(fresh.sl)) != Decimal(str(position.sl))
                    or Decimal(str(fresh.tp)) != Decimal(str(position.tp))
                ):
                    return ("MODIFY_POSITION_READBACK_CHANGED",)
                if not is_sl_tightening(
                    current.side, current_sl=Decimal(str(fresh.sl)), new_sl=new_stop_loss,
                ):
                    return ("SL_LOOSENING_FORBIDDEN", "SL_NOT_TIGHTER_THAN_BROKER_SL")
                return ()

            fresh_reasons = fresh_position_guard()
            if fresh_reasons:
                return LifecycleOperationResult(
                    operation=MutationOperation.MODIFY,
                    intent=current,
                    mutation=None,
                    lifecycle=lc_rec,
                    protection_verified=bool(lc_rec.protection_verified) if lc_rec else False,
                    blocking_reasons=fresh_reasons,
                    broker_send_attempted=False,
                    reconciled=False,
                )

            try:
                request = build_protection_request(
                    position,
                    stop_loss=new_stop_loss,
                    take_profit=target_tp,
                    contract=contract,
                    constants=constants,
                )
            except MT5RequestError as exc:
                return LifecycleOperationResult(
                    operation=MutationOperation.MODIFY,
                    intent=current,
                    mutation=None,
                    lifecycle=lc_rec,
                    blocking_reasons=(str(exc),),
                    broker_send_attempted=False,
                )

            try:
                mutation = create_mutation(
                    self.db_path,
                    intent_id=intent_id,
                    account_fingerprint=self.account_fingerprint,
                    operation_type=MutationOperation.MODIFY,
                    idempotency_key=f"modify:{intent_id}:{new_stop_loss}:{target_tp}:{uuid.uuid4().hex[:8]}",
                    request_payload=request,
                    expected_sl=new_stop_loss,
                    expected_tp=target_tp,
                    expected_volume=Decimal(str(position.volume)),
                    broker_position_ticket=position.ticket,
                    now_utc=now,
                )
            except MutationConflictError as exc:
                return LifecycleOperationResult(
                    operation=MutationOperation.MODIFY,
                    intent=current,
                    mutation=None,
                    lifecycle=lc_rec,
                    blocking_reasons=(str(exc),),
                    broker_send_attempted=False,
                )

            try:
                chk_resp = order_check(request)
                chk_ok = bool(is_check_passed(chk_resp))
            except Exception:
                mutation = cas_transition_mutation(
                    self.db_path, mutation.mutation_id, expected_states=(MutationState.CREATED,),
                    target_state=MutationState.REJECTED, now_utc=now, reason="MODIFY_PREFLIGHT_EXCEPTION",
                )
                return LifecycleOperationResult(
                    operation=MutationOperation.MODIFY, intent=current, mutation=mutation,
                    lifecycle=lc_rec, blocking_reasons=("MODIFY_PREFLIGHT_EXCEPTION",), broker_send_attempted=False,
                )
            if not chk_ok:
                mutation = cas_transition_mutation(
                    self.db_path, mutation.mutation_id, expected_states=(MutationState.CREATED,),
                    target_state=MutationState.REJECTED, now_utc=now, reason="MODIFY_PREFLIGHT_REJECTED",
                    response_payload=chk_resp,
                )
                return LifecycleOperationResult(
                    operation=MutationOperation.MODIFY, intent=current, mutation=mutation,
                    lifecycle=lc_rec, blocking_reasons=("MODIFY_PREFLIGHT_REJECTED",), broker_send_attempted=False,
                )

            mutation = cas_transition_mutation(
                self.db_path, mutation.mutation_id, expected_states=(MutationState.CREATED,),
                target_state=MutationState.PREFLIGHT_PASSED, now_utc=now, reason="PREFLIGHT_PASSED",
            )

            live_ctx = self._resolve_fence(
                fence_context, current, emergency_authority=emergency_authority, is_sl_tightening_op=True
            )
            try:
                fence_report = enforce_final_fences(live_ctx)
            except FenceBlockedError as blocked:
                reason = blocked.reasons[0] if blocked.reasons else "FINAL_FENCE_BLOCKED"
                mutation = cas_transition_mutation(
                    self.db_path, mutation.mutation_id, expected_states=(MutationState.PREFLIGHT_PASSED,),
                    target_state=MutationState.REJECTED, now_utc=now, reason=reason,
                )
                return LifecycleOperationResult(
                    operation=MutationOperation.MODIFY, intent=current, mutation=mutation,
                    lifecycle=lc_rec, fence_report=blocked.report, blocking_reasons=blocked.reasons,
                    broker_send_attempted=False,
                )

            # Re-read the fresh broker position immediately before the single send.
            changed_reasons = fresh_position_guard()
            if changed_reasons:
                mutation = cas_transition_mutation(
                    self.db_path, mutation.mutation_id, expected_states=(MutationState.PREFLIGHT_PASSED,),
                    target_state=MutationState.REJECTED, now_utc=now, reason=changed_reasons[0],
                )
                return LifecycleOperationResult(
                    operation=MutationOperation.MODIFY, intent=current, mutation=mutation,
                    lifecycle=lc_rec, fence_report=fence_report, blocking_reasons=changed_reasons,
                    broker_send_attempted=False,
                )

            mutation = cas_transition_mutation(
                self.db_path, mutation.mutation_id, expected_states=(MutationState.PREFLIGHT_PASSED,),
                target_state=MutationState.SEND_STARTED, now_utc=now, reason="SEND_STARTED",
            )

            try:
                response = order_send(request)
                outcome = classify(response)
            except Exception as exc:
                mutation = cas_transition_mutation(
                    self.db_path, mutation.mutation_id, expected_states=(MutationState.SEND_STARTED,),
                    target_state=MutationState.UNKNOWN, now_utc=now, reason=f"MODIFY_UNKNOWN:{type(exc).__name__}",
                )
                return LifecycleOperationResult(
                    operation=MutationOperation.MODIFY, intent=current, mutation=mutation,
                    lifecycle=lc_rec, fence_report=fence_report, blocking_reasons=("UNRESOLVED_UNKNOWN",),
                    broker_send_attempted=True,
                )

            if outcome.unknown:
                mutation = cas_transition_mutation(
                    self.db_path, mutation.mutation_id, expected_states=(MutationState.SEND_STARTED,),
                    target_state=MutationState.UNKNOWN, now_utc=now, reason=outcome.reason or "MODIFY_UNKNOWN",
                    response_payload=response,
                )
                return LifecycleOperationResult(
                    operation=MutationOperation.MODIFY, intent=current, mutation=mutation,
                    lifecycle=lc_rec, fence_report=fence_report, blocking_reasons=("UNRESOLVED_UNKNOWN",),
                    broker_send_attempted=True,
                )
            if not outcome.accepted:
                mutation = cas_transition_mutation(
                    self.db_path, mutation.mutation_id, expected_states=(MutationState.SEND_STARTED,),
                    target_state=MutationState.REJECTED, now_utc=now, reason=outcome.reason or "MODIFY_REJECTED",
                    response_payload=response,
                )
                return LifecycleOperationResult(
                    operation=MutationOperation.MODIFY, intent=current, mutation=mutation,
                    lifecycle=lc_rec, fence_report=fence_report, blocking_reasons=(outcome.reason or "MODIFY_REJECTED",),
                    broker_send_attempted=True,
                )

            mutation = cas_transition_mutation(
                self.db_path, mutation.mutation_id, expected_states=(MutationState.SEND_STARTED,),
                target_state=MutationState.ACK_ACCEPTED, now_utc=now, reason=outcome.reason or "MODIFY_ACKED",
                response_payload=response,
            )
            if lc_rec is not None:
                lc_rec = update_lifecycle_record(
                    self.db_path, intent_id, now_utc=now, protection_verified=False, last_reason="MODIFY_PENDING_READBACK"
                )

        # ACK alone is never verification: always reconcile against broker readback.
        verification_snapshot = None
        if readback_provider is not None:
            try:
                verification_snapshot = readback_provider()
            except Exception:  # noqa: BLE001 - unverifiable readback is never ACK-verified.
                verification_snapshot = None
        if verification_snapshot is None:
            return LifecycleOperationResult(
                operation=MutationOperation.MODIFY,
                intent=current,
                mutation=mutation,
                lifecycle=lc_rec,
                fence_report=fence_report,
                protection_verified=False,
                blocking_reasons=("MODIFY_READBACK_UNAVAILABLE",),
                broker_send_attempted=True,
                reconciled=False,
            )
        rb_res = self.reconcile_modify(
            mutation.mutation_id, readback=verification_snapshot, now_utc=now,
        )
        return replace(rb_res, fence_report=fence_report, broker_send_attempted=True)

    def reconcile_modify(
        self,
        mutation_id: str,
        *,
        readback: BrokerReadbackSnapshot,
        now_utc: datetime,
    ) -> LifecycleOperationResult:
        """Verify SL/TP modification against real broker position readback (ACK alone never verifies)."""
        now = now_utc.astimezone(UTC)
        with file_lock(self.lock_path, exclusive=True, timeout_seconds=5.0):
            mut = load_mutation(self.db_path, mutation_id)
            if mut is None:
                raise KeyError(mutation_id)
            if mut.operation_type is not MutationOperation.MODIFY:
                raise ValueError("MUTATION_OPERATION_MISMATCH")
            if mut.account_fingerprint != self.account_fingerprint:
                raise ValueError("MUTATION_ACCOUNT_OWNERSHIP_UNPROVEN")
            current = self.repository.get(mut.intent_id)
            if current is None:
                raise KeyError(mut.intent_id)
            lc_rec = load_lifecycle_record(self.db_path, mut.intent_id)
            pos_ticket = mut.broker_position_ticket or current.broker_position_ticket
            position = next((p for p in readback.positions if p.ticket == pos_ticket), None)
            if position is None:
                mut = cas_transition_mutation(
                    self.db_path, mut.mutation_id, expected_states=(mut.state,),
                    target_state=MutationState.FAILED_READBACK, now_utc=now, reason="POSITION_MISSING_ON_READBACK",
                )
                if lc_rec is not None:
                    lc_rec = update_lifecycle_record(
                        self.db_path, mut.intent_id, now_utc=now, protection_verified=False,
                        last_reason="POSITION_MISSING_ON_READBACK",
                    )
                return LifecycleOperationResult(
                    operation=MutationOperation.MODIFY, intent=current, mutation=mut, lifecycle=lc_rec,
                    protection_verified=False, blocking_reasons=("POSITION_MISSING_ON_READBACK",), reconciled=False,
                )

            assert mut.expected_sl is not None and mut.expected_tp is not None
            ok, reasons = verify_protection_readback(
                position,
                side=current.side,
                expected_stop_loss=mut.expected_sl,
                expected_take_profit=mut.expected_tp,
                contract=readback.contract,
                expected_symbol=current.symbol,
                allow_stronger_stop=True,
            )
            if not ok:
                mut = cas_transition_mutation(
                    self.db_path, mut.mutation_id, expected_states=(mut.state,),
                    target_state=MutationState.FAILED_READBACK, now_utc=now, reason="PROTECTION_READBACK_MISMATCH",
                )
                if lc_rec is not None:
                    lc_rec = update_lifecycle_record(
                        self.db_path, mut.intent_id, now_utc=now, protection_verified=False,
                        last_reason="PROTECTION_READBACK_MISMATCH",
                    )
                return LifecycleOperationResult(
                    operation=MutationOperation.MODIFY, intent=current, mutation=mut, lifecycle=lc_rec,
                    protection_verified=False, blocking_reasons=("PROTECTION_READBACK_MISMATCH", *reasons),
                    reconciled=False,
                )

            actual_sl = Decimal(str(position.sl))
            actual_tp = Decimal(str(position.tp))
            mut = cas_transition_mutation(
                self.db_path, mut.mutation_id, expected_states=(mut.state,),
                target_state=MutationState.READBACK_VERIFIED, now_utc=now,
                reason="MODIFY_READBACK_VERIFIED", verified_at_utc=now,
            )
            mut = cas_transition_mutation(
                self.db_path, mut.mutation_id, expected_states=(MutationState.READBACK_VERIFIED,),
                target_state=MutationState.RECONCILED, now_utc=now,
                reason="MODIFY_RECONCILED", verified_at_utc=now,
            )
            updated_intent = current.with_tightened_protection(
                stop_loss=actual_sl, take_profit=actual_tp, reason="MODIFY_READBACK_VERIFIED"
            )
            self.repository.save(updated_intent)
            if lc_rec is not None:
                lc_rec = update_lifecycle_record(
                    self.db_path,
                    mut.intent_id,
                    now_utc=now,
                    current_stop_loss=actual_sl,
                    current_take_profit=actual_tp,
                    protection_verified=True,
                    protection_verified_at_utc=now,
                    last_reason="MODIFY_READBACK_VERIFIED",
                )
            return LifecycleOperationResult(
                operation=MutationOperation.MODIFY,
                intent=updated_intent,
                mutation=mut,
                lifecycle=lc_rec,
                protection_verified=True,
                blocking_reasons=(),
                reconciled=True,
            )

    def submit_close(
        self,
        *,
        intent_id: str,
        position: BrokerPosition,
        tick: TickSnapshot | None,
        fence_context: FenceContext | Callable[[OrderIntent], FenceContext],
        order_check: Callable[[dict[str, Any]], dict[str, Any] | None],
        order_send: Callable[[dict[str, Any]], dict[str, Any] | None],
        classify: Callable[[dict[str, Any] | None], SendOutcome],
        now_utc: datetime,
        request: dict[str, Any] | None = None,
        contract: SymbolContract | None = None,
        constants: Mapping[str, int] | None = None,
        volume: Decimal | None = None,
        emergency_authority: EmergencyReduceOnlyAuthority | None = None,
        is_check_passed: Callable[[dict[str, Any] | None], bool] = order_check_passed,
        readback_provider: Callable[[], BrokerReadbackSnapshot] | None = None,
    ) -> LifecycleOperationResult:
        """Close an open position (or partial reduce-only volume) through fences, CAS, and readback."""
        now = now_utc.astimezone(UTC)
        with file_lock(self.lock_path, exclusive=True, timeout_seconds=5.0):
            ensure_claims_schema(self.db_path)
            current = self.repository.get(intent_id)
            if current is None:
                raise KeyError(intent_id)
            lc_rec = load_lifecycle_record(self.db_path, intent_id)
            from forex_ai.execution.manual_close_claim import close_claim_pending
            if close_claim_pending(self.db_path, position.ticket, position.identifier):
                return LifecycleOperationResult(
                    operation=MutationOperation.CLOSE, intent=current, mutation=None, lifecycle=lc_rec,
                    blocking_reasons=("OPERATOR_CLOSE_RECONCILIATION_REQUIRED",), broker_send_attempted=False,
                )
            if emergency_authority is not None:
                auth_ok, auth_reason = emergency_authority.authorizes(MutationOperation.CLOSE, is_reduce_only=True)
                if not auth_ok:
                    return LifecycleOperationResult(
                        operation=MutationOperation.CLOSE, intent=current, mutation=None, lifecycle=lc_rec,
                        blocking_reasons=(auth_reason or "EMERGENCY_AUTHORITY_DENIED",), broker_send_attempted=False,
                    )

            if request is None:
                if tick is None or contract is None or constants is None:
                    raise ValueError("request or (tick, contract, constants) required for submit_close")
                request = build_close_request(
                    position, tick=tick, contract=contract, constants=constants, policy=self.policy, volume=volume
                )
            close_vol = Decimal(str(request.get("volume", volume or position.volume)))
            try:
                mutation = create_mutation(
                    self.db_path,
                    intent_id=intent_id,
                    account_fingerprint=self.account_fingerprint,
                    operation_type=MutationOperation.CLOSE,
                    idempotency_key=f"close:{intent_id}:{position.ticket}:{close_vol}:{uuid.uuid4().hex[:8]}",
                    request_payload=request,
                    expected_volume=close_vol,
                    broker_position_ticket=position.ticket,
                    now_utc=now,
                )
            except MutationConflictError as exc:
                return LifecycleOperationResult(
                    operation=MutationOperation.CLOSE, intent=current, mutation=None, lifecycle=lc_rec,
                    blocking_reasons=(str(exc),), broker_send_attempted=False,
                )

            try:
                chk_resp = order_check(request)
                chk_ok = bool(is_check_passed(chk_resp))
            except Exception:
                mutation = cas_transition_mutation(
                    self.db_path, mutation.mutation_id, expected_states=(MutationState.CREATED,),
                    target_state=MutationState.REJECTED, now_utc=now, reason="CLOSE_PREFLIGHT_EXCEPTION",
                )
                return LifecycleOperationResult(
                    operation=MutationOperation.CLOSE, intent=current, mutation=mutation, lifecycle=lc_rec,
                    blocking_reasons=("CLOSE_PREFLIGHT_EXCEPTION",), broker_send_attempted=False,
                )
            if not chk_ok:
                mutation = cas_transition_mutation(
                    self.db_path, mutation.mutation_id, expected_states=(MutationState.CREATED,),
                    target_state=MutationState.REJECTED, now_utc=now, reason="CLOSE_PREFLIGHT_REJECTED",
                    response_payload=chk_resp,
                )
                return LifecycleOperationResult(
                    operation=MutationOperation.CLOSE, intent=current, mutation=mutation, lifecycle=lc_rec,
                    blocking_reasons=("CLOSE_PREFLIGHT_REJECTED",), broker_send_attempted=False,
                )

            mutation = cas_transition_mutation(
                self.db_path, mutation.mutation_id, expected_states=(MutationState.CREATED,),
                target_state=MutationState.PREFLIGHT_PASSED, now_utc=now, reason="PREFLIGHT_PASSED",
            )
            live_ctx = self._resolve_fence(fence_context, current, emergency_authority=emergency_authority)
            try:
                fence_report = enforce_final_fences(live_ctx)
            except FenceBlockedError as blocked:
                reason = blocked.reasons[0] if blocked.reasons else "FINAL_FENCE_BLOCKED"
                mutation = cas_transition_mutation(
                    self.db_path, mutation.mutation_id, expected_states=(MutationState.PREFLIGHT_PASSED,),
                    target_state=MutationState.REJECTED, now_utc=now, reason=reason,
                )
                return LifecycleOperationResult(
                    operation=MutationOperation.CLOSE, intent=current, mutation=mutation, lifecycle=lc_rec,
                    fence_report=blocked.report, blocking_reasons=blocked.reasons, broker_send_attempted=False,
                )

            mutation = cas_transition_mutation(
                self.db_path, mutation.mutation_id, expected_states=(MutationState.PREFLIGHT_PASSED,),
                target_state=MutationState.SEND_STARTED, now_utc=now, reason="SEND_STARTED",
            )
            try:
                response = order_send(request)
                outcome = classify(response)
            except Exception as exc:
                mutation = cas_transition_mutation(
                    self.db_path, mutation.mutation_id, expected_states=(MutationState.SEND_STARTED,),
                    target_state=MutationState.UNKNOWN, now_utc=now, reason=f"CLOSE_UNKNOWN:{type(exc).__name__}",
                )
                return LifecycleOperationResult(
                    operation=MutationOperation.CLOSE, intent=current, mutation=mutation, lifecycle=lc_rec,
                    fence_report=fence_report, blocking_reasons=("UNRESOLVED_UNKNOWN",), broker_send_attempted=True,
                )

            if outcome.unknown:
                mutation = cas_transition_mutation(
                    self.db_path, mutation.mutation_id, expected_states=(MutationState.SEND_STARTED,),
                    target_state=MutationState.UNKNOWN, now_utc=now, reason=outcome.reason or "CLOSE_UNKNOWN",
                    response_payload=response,
                )
                return LifecycleOperationResult(
                    operation=MutationOperation.CLOSE, intent=current, mutation=mutation, lifecycle=lc_rec,
                    fence_report=fence_report, blocking_reasons=("UNRESOLVED_UNKNOWN",), broker_send_attempted=True,
                )
            if not outcome.accepted:
                mutation = cas_transition_mutation(
                    self.db_path, mutation.mutation_id, expected_states=(MutationState.SEND_STARTED,),
                    target_state=MutationState.REJECTED, now_utc=now, reason=outcome.reason or "CLOSE_REJECTED",
                    response_payload=response,
                )
                return LifecycleOperationResult(
                    operation=MutationOperation.CLOSE, intent=current, mutation=mutation, lifecycle=lc_rec,
                    fence_report=fence_report, blocking_reasons=(outcome.reason or "CLOSE_REJECTED",), broker_send_attempted=True,
                )

            mut_state = MutationState.ACK_PARTIAL if outcome.partial else MutationState.ACK_ACCEPTED
            mutation = cas_transition_mutation(
                self.db_path, mutation.mutation_id, expected_states=(MutationState.SEND_STARTED,),
                target_state=mut_state, now_utc=now, reason=outcome.reason or "CLOSE_ACKED",
                response_payload=response, broker_order_ticket=outcome.broker_order_ticket,
            )

        if readback_provider is not None:
            rb_res = self.reconcile_close(mutation.mutation_id, readback=readback_provider(), now_utc=now)
            return replace(rb_res, fence_report=fence_report, broker_send_attempted=True)

        return LifecycleOperationResult(
            operation=MutationOperation.CLOSE, intent=current, mutation=mutation, lifecycle=lc_rec,
            fence_report=fence_report, broker_send_attempted=True, reconciled=False,
        )

    def reconcile_close(
        self,
        mutation_id: str,
        *,
        readback: BrokerReadbackSnapshot,
        now_utc: datetime,
    ) -> LifecycleOperationResult:
        """Confirm position closure on broker readback before transitioning intent to CLOSED."""
        now = now_utc.astimezone(UTC)
        with file_lock(self.lock_path, exclusive=True, timeout_seconds=5.0):
            mut = load_mutation(self.db_path, mutation_id)
            if mut is None:
                raise KeyError(mutation_id)
            if mut.operation_type is not MutationOperation.CLOSE:
                raise ValueError("MUTATION_OPERATION_MISMATCH")
            if mut.account_fingerprint != self.account_fingerprint:
                raise ValueError("MUTATION_ACCOUNT_OWNERSHIP_UNPROVEN")
            current = self.repository.get(mut.intent_id)
            if current is None:
                raise KeyError(mut.intent_id)
            lc_rec = load_lifecycle_record(self.db_path, mut.intent_id)
            pos_ticket = mut.broker_position_ticket or current.broker_position_ticket
            still_open = next((p for p in readback.positions if p.ticket == pos_ticket), None)
            if still_open is not None:
                mut = cas_transition_mutation(
                    self.db_path, mut.mutation_id, expected_states=(mut.state,),
                    target_state=MutationState.FAILED_READBACK, now_utc=now,
                    reason="CLOSE_READBACK_POSITION_STILL_OPEN",
                )
                return LifecycleOperationResult(
                    operation=MutationOperation.CLOSE, intent=current, mutation=mut, lifecycle=lc_rec,
                    blocking_reasons=("CLOSE_READBACK_POSITION_STILL_OPEN",), reconciled=False,
                )

            if mut.state is MutationState.RECONCILED and current.state is ExecutionState.CLOSED:
                return LifecycleOperationResult(
                    operation=MutationOperation.CLOSE, intent=current, mutation=mut, lifecycle=lc_rec,
                    claim=load_claim_by_intent(self.db_path, current.intent_id), reconciled=True,
                )

            exit_deals = tuple(d for d in readback.deals
                if d.position_id == pos_ticket and d.symbol == current.symbol
                and d.entry == 1 and mut.broker_order_ticket is not None
                and d.order == mut.broker_order_ticket)
            unique_exit_deals = {d.ticket: d for d in exit_deals}
            exit_volume = sum((Decimal(str(d.volume)) for d in unique_exit_deals.values()), Decimal("0"))
            conflicting_exits = any(unique_exit_deals[d.ticket] != d for d in exit_deals)
            relevant_tickets = {d.ticket for d in readback.deals
                if d.position_id == pos_ticket or d.order == mut.broker_order_ticket}
            relevant_deals = tuple(d for d in readback.deals if d.ticket in relevant_tickets)
            unique_relevant_deals = {d.ticket: d for d in relevant_deals}
            conflicting_exits = conflicting_exits or any(
                unique_relevant_deals[d.ticket] != d for d in relevant_deals)
            position_exits = tuple(d for d in readback.deals
                if d.position_id == pos_ticket and d.symbol == current.symbol and d.entry == 1)
            unique_position_exits = {d.ticket: d for d in position_exits}
            total_exited = sum((Decimal(str(d.volume)) for d in unique_position_exits.values()), Decimal("0"))
            filled_volume = current.filled_volume or current.volume
            if (not exit_deals or conflicting_exits or mut.expected_volume is None
                    or exit_volume != mut.expected_volume or total_exited != filled_volume
                    or any(unique_position_exits[d.ticket] != d for d in position_exits)):
                mut = cas_transition_mutation(
                    self.db_path, mut.mutation_id, expected_states=(mut.state,),
                    target_state=MutationState.FAILED_READBACK, now_utc=now,
                    reason="CLOSE_READBACK_UNCONFIRMED",
                )
                return LifecycleOperationResult(
                    operation=MutationOperation.CLOSE, intent=current, mutation=mut, lifecycle=lc_rec,
                    blocking_reasons=("CLOSE_READBACK_UNCONFIRMED",), reconciled=False,
                )

            mut = cas_transition_mutation(
                self.db_path, mut.mutation_id, expected_states=(mut.state,),
                target_state=MutationState.READBACK_VERIFIED, now_utc=now,
                reason="CLOSE_READBACK_VERIFIED", verified_at_utc=now,
            )
            mut = cas_transition_mutation(
                self.db_path, mut.mutation_id, expected_states=(MutationState.READBACK_VERIFIED,),
                target_state=MutationState.RECONCILED, now_utc=now,
                reason="CLOSE_RECONCILED", verified_at_utc=now,
            )
            closed = current.transition(ExecutionState.CLOSED, reason="CLOSE_READBACK_VERIFIED") if current.state is not ExecutionState.CLOSED else current
            self.repository.save(closed)
            claim = load_claim_by_intent(self.db_path, current.intent_id)
            if claim is not None and claim.state is not ClaimState.CLOSED:
                claim = cas_transition_claim(
                    self.db_path, claim.claim_id, expected_states=(claim.state,),
                    target_state=ClaimState.CLOSED, now_utc=now, reason="CLOSE_READBACK_VERIFIED",
                )
            release_risk_reservation(self.db_path, current.intent_id, now_utc=now)
            if lc_rec is not None:
                lc_rec = update_lifecycle_record(
                    self.db_path, current.intent_id, now_utc=now, lifecycle_state="CLOSED", last_reason="CLOSE_READBACK_VERIFIED"
                )
            return LifecycleOperationResult(
                operation=MutationOperation.CLOSE, intent=closed, mutation=mut, lifecycle=lc_rec,
                claim=claim, reconciled=True, blocking_reasons=(),
            )

    def submit_cancel(
        self,
        *,
        intent_id: str,
        order: BrokerOrder | int,
        constants: Mapping[str, int],
        fence_context: FenceContext | Callable[[OrderIntent], FenceContext],
        order_check: Callable[[dict[str, Any]], dict[str, Any] | None],
        order_send: Callable[[dict[str, Any]], dict[str, Any] | None],
        classify: Callable[[dict[str, Any] | None], SendOutcome],
        now_utc: datetime,
        symbol: str | None = None,
        policy: MT5MarketRequestPolicy | None = None,
        emergency_authority: EmergencyReduceOnlyAuthority | None = None,
        is_check_passed: Callable[[dict[str, Any] | None], bool] = order_check_passed,
        readback_provider: Callable[[], BrokerReadbackSnapshot] | None = None,
    ) -> LifecycleOperationResult:
        """Cancel a pending order via build_cancel_request, fences, CAS, and broker readback."""
        now = now_utc.astimezone(UTC)
        with file_lock(self.lock_path, exclusive=True, timeout_seconds=5.0):
            ensure_claims_schema(self.db_path)
            current = self.repository.get(intent_id)
            if current is None:
                raise KeyError(intent_id)
            lc_rec = load_lifecycle_record(self.db_path, intent_id)
            if emergency_authority is not None:
                auth_ok, auth_reason = emergency_authority.authorizes(MutationOperation.CANCEL, is_reduce_only=True)
                if not auth_ok:
                    return LifecycleOperationResult(
                        operation=MutationOperation.CANCEL, intent=current, mutation=None, lifecycle=lc_rec,
                        blocking_reasons=(auth_reason or "EMERGENCY_AUTHORITY_DENIED",), broker_send_attempted=False,
                    )

            request = build_cancel_request(
                order,
                symbol=symbol or current.symbol,
                constants=constants,
                policy=policy or self.policy,
            )
            order_ticket = int(request["order"])
            try:
                mutation = create_mutation(
                    self.db_path,
                    intent_id=intent_id,
                    account_fingerprint=self.account_fingerprint,
                    operation_type=MutationOperation.CANCEL,
                    idempotency_key=f"cancel:{intent_id}:{order_ticket}:{uuid.uuid4().hex[:8]}",
                    request_payload=request,
                    broker_order_ticket=order_ticket,
                    now_utc=now,
                )
            except MutationConflictError as exc:
                return LifecycleOperationResult(
                    operation=MutationOperation.CANCEL, intent=current, mutation=None, lifecycle=lc_rec,
                    blocking_reasons=(str(exc),), broker_send_attempted=False,
                )

            try:
                chk_resp = order_check(request)
                chk_ok = bool(is_check_passed(chk_resp))
            except Exception:
                mutation = cas_transition_mutation(
                    self.db_path, mutation.mutation_id, expected_states=(MutationState.CREATED,),
                    target_state=MutationState.REJECTED, now_utc=now, reason="CANCEL_PREFLIGHT_EXCEPTION",
                )
                return LifecycleOperationResult(
                    operation=MutationOperation.CANCEL, intent=current, mutation=mutation, lifecycle=lc_rec,
                    blocking_reasons=("CANCEL_PREFLIGHT_EXCEPTION",), broker_send_attempted=False,
                )
            if not chk_ok:
                mutation = cas_transition_mutation(
                    self.db_path, mutation.mutation_id, expected_states=(MutationState.CREATED,),
                    target_state=MutationState.REJECTED, now_utc=now, reason="CANCEL_PREFLIGHT_REJECTED",
                    response_payload=chk_resp,
                )
                return LifecycleOperationResult(
                    operation=MutationOperation.CANCEL, intent=current, mutation=mutation, lifecycle=lc_rec,
                    blocking_reasons=("CANCEL_PREFLIGHT_REJECTED",), broker_send_attempted=False,
                )

            mutation = cas_transition_mutation(
                self.db_path, mutation.mutation_id, expected_states=(MutationState.CREATED,),
                target_state=MutationState.PREFLIGHT_PASSED, now_utc=now, reason="PREFLIGHT_PASSED",
            )
            live_ctx = self._resolve_fence(fence_context, current, emergency_authority=emergency_authority)
            try:
                fence_report = enforce_final_fences(live_ctx)
            except FenceBlockedError as blocked:
                reason = blocked.reasons[0] if blocked.reasons else "FINAL_FENCE_BLOCKED"
                mutation = cas_transition_mutation(
                    self.db_path, mutation.mutation_id, expected_states=(MutationState.PREFLIGHT_PASSED,),
                    target_state=MutationState.REJECTED, now_utc=now, reason=reason,
                )
                return LifecycleOperationResult(
                    operation=MutationOperation.CANCEL, intent=current, mutation=mutation, lifecycle=lc_rec,
                    fence_report=blocked.report, blocking_reasons=blocked.reasons, broker_send_attempted=False,
                )

            mutation = cas_transition_mutation(
                self.db_path, mutation.mutation_id, expected_states=(MutationState.PREFLIGHT_PASSED,),
                target_state=MutationState.SEND_STARTED, now_utc=now, reason="SEND_STARTED",
            )
            try:
                response = order_send(request)
                outcome = classify(response)
            except Exception as exc:
                mutation = cas_transition_mutation(
                    self.db_path, mutation.mutation_id, expected_states=(MutationState.SEND_STARTED,),
                    target_state=MutationState.UNKNOWN, now_utc=now, reason=f"CANCEL_UNKNOWN:{type(exc).__name__}",
                )
                return LifecycleOperationResult(
                    operation=MutationOperation.CANCEL, intent=current, mutation=mutation, lifecycle=lc_rec,
                    fence_report=fence_report, blocking_reasons=("UNRESOLVED_UNKNOWN",), broker_send_attempted=True,
                )

            if outcome.unknown:
                mutation = cas_transition_mutation(
                    self.db_path, mutation.mutation_id, expected_states=(MutationState.SEND_STARTED,),
                    target_state=MutationState.UNKNOWN, now_utc=now, reason=outcome.reason or "CANCEL_UNKNOWN",
                    response_payload=response,
                )
                return LifecycleOperationResult(
                    operation=MutationOperation.CANCEL, intent=current, mutation=mutation, lifecycle=lc_rec,
                    fence_report=fence_report, blocking_reasons=("UNRESOLVED_UNKNOWN",), broker_send_attempted=True,
                )
            if not outcome.accepted:
                mutation = cas_transition_mutation(
                    self.db_path, mutation.mutation_id, expected_states=(MutationState.SEND_STARTED,),
                    target_state=MutationState.REJECTED, now_utc=now, reason=outcome.reason or "CANCEL_REJECTED",
                    response_payload=response,
                )
                return LifecycleOperationResult(
                    operation=MutationOperation.CANCEL, intent=current, mutation=mutation, lifecycle=lc_rec,
                    fence_report=fence_report, blocking_reasons=(outcome.reason or "CANCEL_REJECTED",), broker_send_attempted=True,
                )

            mutation = cas_transition_mutation(
                self.db_path, mutation.mutation_id, expected_states=(MutationState.SEND_STARTED,),
                target_state=MutationState.ACK_ACCEPTED, now_utc=now, reason=outcome.reason or "CANCEL_ACKED",
                response_payload=response,
            )

        if readback_provider is not None:
            rb_res = self.reconcile_cancel(mutation.mutation_id, readback=readback_provider(), now_utc=now)
            return replace(rb_res, fence_report=fence_report, broker_send_attempted=True)

        return LifecycleOperationResult(
            operation=MutationOperation.CANCEL, intent=current, mutation=mutation, lifecycle=lc_rec,
            fence_report=fence_report, broker_send_attempted=True, reconciled=False,
        )

    def reconcile_cancel(
        self,
        mutation_id: str,
        *,
        readback: BrokerReadbackSnapshot,
        now_utc: datetime,
    ) -> LifecycleOperationResult:
        """Verify pending-order cancellation against broker truth (detecting fills that raced cancel)."""
        now = now_utc.astimezone(UTC)
        with file_lock(self.lock_path, exclusive=True, timeout_seconds=5.0):
            mut = load_mutation(self.db_path, mutation_id)
            if mut is None:
                raise KeyError(mutation_id)
            if mut.operation_type is not MutationOperation.CANCEL:
                raise ValueError("MUTATION_OPERATION_MISMATCH")
            current = self.repository.get(mut.intent_id)
            if current is None:
                raise KeyError(mut.intent_id)
            lc_rec = load_lifecycle_record(self.db_path, mut.intent_id)
            owned_claim = load_claim_by_intent(self.db_path, current.intent_id)
            if (
                mut.account_fingerprint != self.account_fingerprint
                or (owned_claim is not None and owned_claim.account_fingerprint != self.account_fingerprint)
                or (lc_rec is not None and lc_rec.account_fingerprint != self.account_fingerprint)
            ):
                raise ValueError("CANCEL_ACCOUNT_OWNERSHIP_UNPROVEN")
            order_ticket = mut.broker_order_ticket or current.broker_order_ticket

            # Check if order actually filled before cancel took effect
            expected_comment = intent_comment(current.intent_id)
            fill_deals = tuple(
                d for d in readback.deals
                if d.symbol == current.symbol and d.entry in (0, None) and (
                    (order_ticket and d.order == order_ticket) or (d.comment == expected_comment)
                )
            )
            matching_pos = next(
                (p for p in readback.positions if p.symbol == current.symbol and p.comment == expected_comment),
                None,
            )
            if fill_deals or matching_pos is not None:
                mut = cas_transition_mutation(
                    self.db_path, mut.mutation_id, expected_states=(mut.state,),
                    target_state=MutationState.FAILED_READBACK, now_utc=now,
                    reason="ORDER_FILLED_BEFORE_CANCEL",
                )
                entry_res = self._reconcile_entry_unlocked(current.intent_id, readback=readback, now_utc=now)
                return LifecycleOperationResult(
                    operation=MutationOperation.CANCEL,
                    intent=entry_res.intent,
                    mutation=mut,
                    lifecycle=entry_res.lifecycle,
                    claim=entry_res.claim,
                    protection_verified=entry_res.protection_verified,
                    blocking_reasons=("ORDER_FILLED_BEFORE_CANCEL", *entry_res.blocking_reasons),
                    reconciled=False,
                )

            matching_orders = tuple(o for o in readback.orders if o.ticket == order_ticket)
            broker_order = next(iter(matching_orders), None)
            cancel_evidence_error = (
                "CANCEL_READBACK_UNCONFIRMED" if broker_order is None else
                "CANCEL_READBACK_EVIDENCE_CONFLICT" if any(o != broker_order for o in matching_orders) else
                "CANCEL_READBACK_SYMBOL_MISMATCH" if broker_order.symbol != current.symbol else None
            )
            if cancel_evidence_error is not None:
                mut = cas_transition_mutation(
                    self.db_path, mut.mutation_id, expected_states=(mut.state,),
                    target_state=MutationState.FAILED_READBACK, now_utc=now,
                    reason=cancel_evidence_error,
                )
                return LifecycleOperationResult(
                    operation=MutationOperation.CANCEL, intent=current, mutation=mut, lifecycle=lc_rec,
                    blocking_reasons=(cancel_evidence_error,), reconciled=False,
                )
            if broker_order is not None and broker_order.state not in {2, 5, 6}:
                mut = cas_transition_mutation(
                    self.db_path, mut.mutation_id, expected_states=(mut.state,),
                    target_state=MutationState.FAILED_READBACK, now_utc=now,
                    reason="CANCEL_READBACK_ORDER_STILL_ACTIVE",
                )
                return LifecycleOperationResult(
                    operation=MutationOperation.CANCEL, intent=current, mutation=mut, lifecycle=lc_rec,
                    blocking_reasons=("CANCEL_READBACK_ORDER_STILL_ACTIVE",), reconciled=False,
                )

            mut = cas_transition_mutation(
                self.db_path, mut.mutation_id, expected_states=(mut.state,),
                target_state=MutationState.READBACK_VERIFIED, now_utc=now,
                reason="CANCEL_READBACK_VERIFIED", verified_at_utc=now,
            )
            mut = cas_transition_mutation(
                self.db_path, mut.mutation_id, expected_states=(MutationState.READBACK_VERIFIED,),
                target_state=MutationState.RECONCILED, now_utc=now,
                reason="CANCEL_RECONCILED", verified_at_utc=now,
            )
            cancelled = current.transition(ExecutionState.CANCELLED, reason="CANCEL_READBACK_VERIFIED") if current.state is not ExecutionState.CANCELLED else current
            self.repository.save(cancelled)
            claim = load_claim_by_intent(self.db_path, current.intent_id)
            if claim is not None and claim.state is not ClaimState.CANCELLED:
                claim = cas_transition_claim(
                    self.db_path, claim.claim_id, expected_states=(claim.state,),
                    target_state=ClaimState.CANCELLED, now_utc=now, reason="CANCEL_READBACK_VERIFIED",
                )
            release_risk_reservation(self.db_path, current.intent_id, now_utc=now)
            if lc_rec is not None:
                lc_rec = update_lifecycle_record(
                    self.db_path, current.intent_id, now_utc=now, lifecycle_state="CANCELLED", last_reason="CANCEL_READBACK_VERIFIED"
                )
            return LifecycleOperationResult(
                operation=MutationOperation.CANCEL, intent=cancelled, mutation=mut, lifecycle=lc_rec,
                claim=claim, reconciled=True, blocking_reasons=(),
            )


def list_mutations_for_intent_safe(db_path: Path, intent_id: str) -> tuple[ExecutionMutation, ...]:
    """Read mutations for intent_id if schema exists."""
    from forex_ai.execution.claims import list_mutations_for_intent

    return list_mutations_for_intent(db_path, intent_id)
