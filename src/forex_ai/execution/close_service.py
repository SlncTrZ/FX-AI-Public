"""Guarded position close service with cross-OS locking, durable mutation CAS, and readback checks.

Wing: execution | Topic: close_service | Updated: 2026-11-10 12:25
"""
from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable

from forex_ai.execution.claims import (
    ExecutionMutation,
    MutationConflictError,
    MutationOperation,
    MutationState,
    cas_transition_mutation,
    create_mutation,
    ensure_claims_schema,
    list_mutations_for_intent,
    release_risk_reservation,
)
from forex_ai.execution.controller import SendOutcome
from forex_ai.execution.locking import dispatch_lock_path, file_lock
from forex_ai.execution.state import ExecutionState, OrderIntent
from forex_ai.mt5.contracts import BrokerDeal, BrokerOrder, BrokerPosition


def _repo_sqlite_intent_repo(db_path: Path):
    from forex_ai.journal.integration_repository import SQLiteIntentRepository
    return SQLiteIntentRepository(db_path)


def _persist_trade_closure(*args, **kwargs):
    from forex_ai.journal.integration_repository import persist_trade_closure
    return persist_trade_closure(*args, **kwargs)


def _load_trade_closure(*args, **kwargs):
    from forex_ai.journal.integration_repository import load_trade_closure
    return load_trade_closure(*args, **kwargs)


def _persist_execution_broker_event(*args, **kwargs):
    from forex_ai.journal.integration_repository import persist_execution_broker_event
    return persist_execution_broker_event(*args, **kwargs)

if TYPE_CHECKING:
    from forex_ai.execution.lifecycle import EmergencyReduceOnlyAuthority


class CloseDisarmed(RuntimeError):
    """Raised when position close is disallowed or already in-flight."""


class PartialStepAlreadyClaimed(CloseDisarmed):
    """A strategy reduction cannot be sent twice for its frozen step."""


class GuardedCloseService:
    """Explicit, auditable close path.

    Closing an existing position is intentionally not blocked by the entry kill
    switch (and supports EmergencyReduceOnlyAuthority). It still requires
    execution enablement and a matching account identity, then uses cross-OS
    locking, durable mutation CAS, broker preflight, a single send, and
    broker-truth readback reconciliation before marking the lifecycle CLOSED.

    Updated: 2026-11-10 12:25
    """

    def __init__(
        self,
        *,
        db_path: Path,
        execution_enabled: bool,
        identity_guard: Callable[[], None] | None,
        emergency_authority: EmergencyReduceOnlyAuthority | None = None,
        account_fingerprint: str = "bound-account",
        lock_path: Path | None = None,
        spooler: Any | None = None,
    ):
        self.db_path = db_path
        self.execution_enabled = execution_enabled
        self.identity_guard = identity_guard
        self.emergency_authority = emergency_authority
        self.account_fingerprint = account_fingerprint
        self.lock_path = lock_path or dispatch_lock_path(db_path, "controller")
        self.repository = _repo_sqlite_intent_repo(db_path)
        self._spooler = spooler

    @property
    def spooler(self) -> Any | None:
        if self._spooler is not None:
            return self._spooler
        try:
            from forex_ai.notifications.spooler import TelegramSpooler
            self._spooler = TelegramSpooler()
            return self._spooler
        except Exception:
            return None

    @spooler.setter
    def spooler(self, val: Any | None) -> None:
        self._spooler = val

    def _spool_close_alert(
        self,
        current: OrderIntent,
        exit_reason: str,
        final_pnl: Decimal,
        now_utc: datetime,
        close_price: float | None = None,
    ) -> None:
        spooler = self.spooler
        if spooler is None:
            return
        try:
            from forex_ai.journal.integration_repository import load_candidate
            cand = load_candidate(self.db_path, current.candidate_id)
            strat_name = cand.strategy_id if cand else "Strategy"
            holding_sec = max(0.0, (now_utc - current.created_at_utc).total_seconds()) if current.created_at_utc else 0.0
            m, s = divmod(int(holding_sec), 60)
            h, m = divmod(m, 60)
            dur_str = f"{h}h {m}m" if h else f"{m}m {s}s"
            entry_val = current.effective_original_entry if current.effective_original_entry is not None else current.entry
            sl_val = current.effective_original_stop_loss if current.effective_original_stop_loss is not None else current.stop_loss
            risk_dist = abs(entry_val - sl_val) if entry_val is not None and sl_val is not None else Decimal("0")
            effective_close = Decimal(str(close_price)) if close_price is not None else entry_val
            if risk_dist > 0 and entry_val is not None and effective_close is not None:
                price_delta = (effective_close - entry_val) if str(current.side).upper() == "BUY" else (entry_val - effective_close)
                pnl_r = float(price_delta / risk_dist)
            else:
                pnl_r = 0.0
            spooler.spool_order_close(
                strategy_name=strat_name,
                symbol=current.symbol,
                side=current.side,
                close_price=float(effective_close) if effective_close is not None else 0.0,
                net_pnl_usd=float(final_pnl),
                net_pnl_r=round(pnl_r, 2),
                close_reason=exit_reason,
                holding_duration=dur_str,
                entry_price=float(entry_val) if entry_val is not None else 0.0,
                timestamp=now_utc.isoformat(),
            )
        except Exception as exc:
            import logging
            logging.getLogger(__name__).warning("close_service: failed to spool close alert for %s: %s", current.intent_id, exc)

    def submit_close_once(
        self,
        intent_id: str,
        *,
        now_utc: datetime,
        exit_reason: str,
        request: dict[str, Any],
        final_check: Callable[[dict[str, Any]], dict[str, Any] | None],
        is_final_check_passed: Callable[[dict[str, Any] | None], bool],
        send: Callable[[dict[str, Any]], dict[str, Any] | None],
        classify: Callable[[dict[str, Any] | None], SendOutcome],
        partial_step: str | None = None,
        observed_position_volume: Decimal | None = None,
        pre_send_guard: Callable[[], None] | None = None,
    ) -> OrderIntent:
        """Submit a single close request under lock and durable mutation CAS."""
        now = now_utc.astimezone(timezone.utc)
        if not exit_reason.strip():
            raise ValueError("exit_reason is required")

        with file_lock(self.lock_path, exclusive=True, timeout_seconds=5.0):
            ensure_claims_schema(self.db_path)
            self._assert_exit_allowed()
            intent = self._require_open_intent(intent_id)
            from forex_ai.execution.manual_close_claim import close_claim_pending
            if intent.broker_position_ticket is not None and close_claim_pending(self.db_path, intent.broker_position_ticket):
                raise CloseDisarmed("operator close requires broker reconciliation")

            previous = _load_trade_closure(self.db_path, intent_id)
            if previous is not None and previous["outcome_class"] in {"SEND_STARTED", "ACCEPTED", "PARTIAL", "UNKNOWN"}:
                raise CloseDisarmed("close already submitted; reconcile broker state before retry")

            close_mutations = [m for m in list_mutations_for_intent(self.db_path, intent_id)
                               if m.operation_type is MutationOperation.CLOSE]
            if any(m.account_fingerprint != self.account_fingerprint for m in close_mutations):
                raise CloseDisarmed("close mutation account mismatch")
            baseline_volume = intent.filled_volume or intent.volume
            if close_mutations:
                proofs = [m for m in close_mutations if m.last_reason == "PARTIAL_REDUCTION_VERIFIED"]
                if proofs:
                    proof = max(proofs, key=lambda m: m.attempt_seq)
                    residual = Decimal(str(json.loads(proof.response_json or "{}")["residual_volume"]))
                    baseline_volume = residual
                    requested = Decimal(str(request.get("volume", "0")))
                    if (proof.account_fingerprint != self.account_fingerprint
                            or not requested.is_finite() or not 0 < requested <= residual
                            or request.get("position") != intent.broker_position_ticket):
                        raise CloseDisarmed("close exceeds verified residual or account/position mismatch")

            key = f"close:{intent_id}:{now.isoformat()}"
            metadata = {"_position_volume_before_close": str(baseline_volume)}
            if partial_step is not None:
                requested = Decimal(str(request.get("volume", "0")))
                if (observed_position_volume != baseline_volume
                        or not requested.is_finite() or not 0 < requested < baseline_volume
                        or request.get("position") != intent.broker_position_ticket
                        or request.get("symbol") != intent.symbol):
                    raise CloseDisarmed("strategy close requires exact position and residual volume")
                digest = hashlib.sha256(json.dumps([self.account_fingerprint, intent_id, partial_step]).encode()).hexdigest()
                base_key = f"strategy-close:{digest}"
                prior = [m for m in close_mutations
                         if m.idempotency_key == base_key or m.idempotency_key.startswith(base_key + ":r")]
                # Only a definitely-unsent pre-send disarm is retryable; any
                # accepted/unknown/broker-rejected attempt keeps at-most-once.
                if any(m.state is not MutationState.REJECTED
                       or not str(m.last_reason).startswith("PRE_SEND_DISARMED")
                       for m in prior):
                    raise PartialStepAlreadyClaimed("strategy close step already claimed")
                key = base_key if not prior else f"{base_key}:r{len(prior)}"
                request = {**request, "comment": f"FXPC:{digest[:26]}"}
                metadata["_strategy_partial_step"] = partial_step

            try:
                mutation = create_mutation(
                    self.db_path,
                    intent_id=intent_id,
                    account_fingerprint=self.account_fingerprint,
                    operation_type=MutationOperation.CLOSE,
                    idempotency_key=key,
                    request_payload={**request, **metadata},
                    broker_position_ticket=intent.broker_position_ticket,
                    expected_volume=Decimal(str(request.get("volume", intent.filled_volume or intent.volume))),
                    now_utc=now,
                )
            except MutationConflictError as exc:
                raise CloseDisarmed("close already submitted; reconcile broker state before retry") from exc

            try:
                check_response = final_check(request)
                passed = is_final_check_passed(check_response)
                if passed and pre_send_guard is not None:
                    pre_send_guard()
            except CloseDisarmed as exc:
                # Definitely unsent: the pre-send guard refused this attempt.
                # Record a retryable disarm instead of burning the partial step.
                cas_transition_mutation(
                    self.db_path,
                    mutation.mutation_id,
                    expected_states=(MutationState.CREATED,),
                    target_state=MutationState.REJECTED,
                    now_utc=now,
                    reason=f"PRE_SEND_DISARMED:{exc}"[:120],
                )
                _persist_trade_closure(
                    self.db_path,
                    intent_id=intent_id,
                    requested_at_utc=now,
                    exit_reason=exit_reason,
                    request=request,
                    response={"reason": str(exc)},
                    outcome_class="PRE_SEND_DISARMED",
                )
                raise
            except Exception:
                cas_transition_mutation(
                    self.db_path,
                    mutation.mutation_id,
                    expected_states=(MutationState.CREATED,),
                    target_state=MutationState.REJECTED,
                    now_utc=now,
                    reason="PREFLIGHT_EXCEPTION",
                )
                _persist_trade_closure(
                    self.db_path,
                    intent_id=intent_id,
                    requested_at_utc=now,
                    exit_reason=exit_reason,
                    request=request,
                    response=None,
                    outcome_class="PREFLIGHT_EXCEPTION",
                )
                raise

            _persist_execution_broker_event(
                self.db_path,
                intent_id=intent_id,
                timestamp_utc=now,
                phase="CLOSE_PREFLIGHT",
                request=request,
                response=check_response,
                outcome_class="PASSED" if passed else "REJECTED",
            )
            if not passed:
                cas_transition_mutation(
                    self.db_path,
                    mutation.mutation_id,
                    expected_states=(MutationState.CREATED,),
                    target_state=MutationState.REJECTED,
                    now_utc=now,
                    reason="PREFLIGHT_REJECTED",
                    response_payload=check_response,
                )
                _persist_trade_closure(
                    self.db_path,
                    intent_id=intent_id,
                    requested_at_utc=now,
                    exit_reason=exit_reason,
                    request=request,
                    response=check_response,
                    outcome_class="PREFLIGHT_REJECTED",
                )
                return intent

            cas_transition_mutation(
                self.db_path,
                mutation.mutation_id,
                expected_states=(MutationState.CREATED,),
                target_state=MutationState.PREFLIGHT_PASSED,
                now_utc=now,
                reason="PREFLIGHT_PASSED",
            )
            claimed = _persist_trade_closure(
                self.db_path, intent_id=intent_id, requested_at_utc=now, exit_reason=exit_reason,
                request=request, response=None, outcome_class="SEND_STARTED",
            )
            if not claimed:
                cas_transition_mutation(
                    self.db_path,
                    mutation.mutation_id,
                    expected_states=(MutationState.PREFLIGHT_PASSED,),
                    target_state=MutationState.REJECTED,
                    now_utc=now,
                    reason="ALREADY_CLAIMED",
                )
                raise CloseDisarmed("close already submitted; reconcile broker state before retry")

            cas_transition_mutation(
                self.db_path,
                mutation.mutation_id,
                expected_states=(MutationState.PREFLIGHT_PASSED,),
                target_state=MutationState.SEND_STARTED,
                now_utc=now,
                reason="SEND_STARTED",
            )

            try:
                response = send(request)
                outcome = classify(response)
            except Exception:
                cas_transition_mutation(
                    self.db_path,
                    mutation.mutation_id,
                    expected_states=(MutationState.SEND_STARTED,),
                    target_state=MutationState.UNKNOWN,
                    now_utc=now,
                    reason="UNKNOWN_EXCEPTION",
                )
                _persist_execution_broker_event(
                    self.db_path,
                    intent_id=intent_id,
                    timestamp_utc=now,
                    phase="CLOSE_SEND",
                    request=request,
                    response=None,
                    outcome_class="UNKNOWN_EXCEPTION",
                )
                _persist_trade_closure(
                    self.db_path,
                    intent_id=intent_id,
                    requested_at_utc=now,
                    exit_reason=exit_reason,
                    request=request,
                    response=None,
                    outcome_class="UNKNOWN",
                )
                return intent

            if outcome.unknown:
                outcome_class = "UNKNOWN"
                mut_target = MutationState.UNKNOWN
            elif outcome.partial:
                outcome_class = "PARTIAL"
                mut_target = MutationState.ACK_PARTIAL
            elif outcome.accepted:
                outcome_class = "ACCEPTED"
                mut_target = MutationState.ACK_ACCEPTED
            else:
                outcome_class = "REJECTED"
                mut_target = MutationState.REJECTED

            cas_transition_mutation(
                self.db_path,
                mutation.mutation_id,
                expected_states=(MutationState.SEND_STARTED,),
                target_state=mut_target,
                now_utc=now,
                reason=outcome.reason or outcome_class,
                response_payload=response,
                broker_order_ticket=outcome.broker_order_ticket,
            )
            _persist_execution_broker_event(
                self.db_path,
                intent_id=intent_id,
                timestamp_utc=now,
                phase="CLOSE_SEND",
                request=request,
                response=response,
                outcome_class=outcome_class,
            )
            _persist_trade_closure(
                self.db_path,
                intent_id=intent_id,
                requested_at_utc=now,
                exit_reason=exit_reason,
                request=request,
                response=response,
                outcome_class=outcome_class,
            )
            return intent

    def reconcile_close(
        self,
        intent_id: str,
        *,
        now_utc: datetime,
        positions: tuple[BrokerPosition, ...],
        deals: tuple[BrokerDeal, ...] = (),
        pending_orders: tuple[BrokerOrder, ...] | None = None,
    ) -> OrderIntent:
        """Mark intent CLOSED only after broker position readback proves closure."""
        with file_lock(self.lock_path, exclusive=True, timeout_seconds=5.0):
            current = self.repository.get(intent_id)
            if current is None:
                raise KeyError(intent_id)
            closure = _load_trade_closure(self.db_path, intent_id)
            if closure is None:
                return current
            close_mutations = [m for m in list_mutations_for_intent(self.db_path, intent_id)
                               if m.operation_type is MutationOperation.CLOSE]
            if not close_mutations or any(
                    m.account_fingerprint != self.account_fingerprint for m in close_mutations):
                return current
            if current.broker_position_ticket is None:
                raise CloseDisarmed("intent has no broker position ticket")
            residual_position = next((p for p in positions if p.ticket == current.broker_position_ticket), None)
            latest = max(close_mutations, key=lambda m: m.attempt_seq)
            if latest.idempotency_key.startswith("strategy-close:") and (
                latest.state in {MutationState.SEND_STARTED, MutationState.UNKNOWN,
                                 MutationState.ACK_PARTIAL, MutationState.ACK_ACCEPTED}
                or (latest.state is MutationState.RECONCILED and latest.last_reason == "PARTIAL_REDUCTION_VERIFIED"
                    and closure["outcome_class"] in {"SEND_STARTED", "UNKNOWN", "PARTIAL", "ACCEPTED"})
            ):
                if pending_orders is not None:
                    self._reconcile_strategy_step(latest, current, residual_position, deals, pending_orders, now_utc)
                return current  # Full SL/TP/other exit remains owned by reconcile_broker_exit.
            if residual_position is not None:
                if (latest is not None and latest.state is MutationState.RECONCILED
                        and latest.last_reason == "PARTIAL_REDUCTION_VERIFIED"
                        and latest.account_fingerprint == self.account_fingerprint
                        and closure["outcome_class"] in {"PARTIAL", "ACCEPTED"}):
                    # Complete a crash-interrupted projection from durable proof.
                    _persist_trade_closure(self.db_path, intent_id=intent_id,
                        requested_at_utc=datetime.fromisoformat(closure["requested_at_utc"]),
                        exit_reason=str(closure["exit_reason"]), request=json.loads(latest.request_json),
                        response=None, outcome_class="PARTIAL_REDUCTION_VERIFIED")
                if (latest is not None and latest.state in {MutationState.ACK_PARTIAL, MutationState.ACK_ACCEPTED}
                        and closure["outcome_class"] in {"PARTIAL", "ACCEPTED"}
                        and latest.account_fingerprint == self.account_fingerprint
                        and latest.broker_position_ticket == residual_position.ticket
                        and residual_position.symbol == current.symbol and residual_position.side == current.side):
                    payload = json.loads(latest.request_json)
                    baseline = Decimal(str(payload.get("_position_volume_before_close", "0")))
                    residual = Decimal(str(residual_position.volume))
                    acknowledged = Decimal(str(json.loads(latest.response_json or "{}").get("volume", "0")))
                    if (baseline.is_finite() and residual.is_finite() and acknowledged.is_finite()
                            and 0 < residual < baseline and 0 < acknowledged <= (latest.expected_volume or Decimal("0"))
                            and baseline - residual == acknowledged
                            and (latest.state is MutationState.ACK_PARTIAL
                                 or acknowledged == latest.expected_volume)):
                        cas_transition_mutation(self.db_path, latest.mutation_id,
                            expected_states=(latest.state,), target_state=MutationState.RECONCILED,
                            now_utc=now_utc, reason="PARTIAL_REDUCTION_VERIFIED", verified_at_utc=now_utc,
                            response_payload={"broker_response": json.loads(latest.response_json or "{}"),
                                              "original_volume": str(baseline), "residual_volume": str(residual)})
                        _persist_trade_closure(self.db_path, intent_id=intent_id,
                            requested_at_utc=datetime.fromisoformat(closure["requested_at_utc"]),
                            exit_reason=str(closure["exit_reason"]), request=payload, response=None,
                            outcome_class="PARTIAL_REDUCTION_VERIFIED")
                return current
            if current.state not in {ExecutionState.PROTECTION_VERIFIED, ExecutionState.RECONCILED, ExecutionState.FILLED, ExecutionState.PARTIALLY_FILLED}:
                return current
            if (any(p.identifier == current.broker_position_ticket for p in positions)
                    or any(o.ticket == current.broker_order_ticket for o in pending_orders or ())):
                return current

            related = tuple(deal for deal in deals if deal.position_id == current.broker_position_ticket)
            relevant_tickets = {deal.ticket for deal in related}
            copies = tuple(deal for deal in deals if deal.ticket in relevant_tickets)
            unique = {deal.ticket: deal for deal in copies}
            exits = {deal.ticket: deal for deal in related
                     if deal.symbol == current.symbol and deal.entry == 1}
            exited_volume = sum((Decimal(str(deal.volume)) for deal in exits.values()), Decimal("0"))
            latest_close = max(close_mutations, key=lambda mutation: mutation.attempt_seq)
            order_exit_volume = sum((Decimal(str(deal.volume)) for deal in exits.values()
                                     if deal.order == latest_close.broker_order_ticket), Decimal("0"))
            order_proven = (latest_close.broker_order_ticket is None or
                            order_exit_volume == (latest_close.expected_volume or current.filled_volume or current.volume))
            if (not exits or any(unique[deal.ticket] != deal for deal in copies)
                    or any(deal.symbol != current.symbol for deal in related)
                    or not order_proven or exited_volume != (current.filled_volume or current.volume)):
                return current
            final_pnl = sum((Decimal(str(value)) for deal in unique.values()
                             for value in (deal.profit, deal.commission or 0, deal.swap or 0, deal.fee or 0)), Decimal("0"))
            closed = current.transition(ExecutionState.CLOSED, reason=str(closure["exit_reason"]))
            self.repository.save(closed)
            _persist_trade_closure(
                self.db_path,
                intent_id=intent_id,
                requested_at_utc=datetime.fromisoformat(closure["requested_at_utc"]),
                exit_reason=str(closure["exit_reason"]),
                request={"original_request_sha256": closure["request_sha256"]},
                response=None,
                outcome_class="CLOSED_RECONCILED",
                closed_at_utc=now_utc,
                final_pnl=final_pnl,
            )
            close_px = float(
                sum((Decimal(str(deal.price)) * Decimal(str(deal.volume)) for deal in exits.values()), Decimal("0"))
                / exited_volume
            )
            self._spool_close_alert(current, str(closure["exit_reason"]), final_pnl, now_utc, close_price=close_px)
            for mut in list_mutations_for_intent(self.db_path, intent_id):
                if mut.operation_type is MutationOperation.CLOSE and mut.state in {
                    MutationState.SEND_STARTED,
                    MutationState.UNKNOWN,
                    MutationState.ACK_ACCEPTED,
                    MutationState.ACK_PARTIAL,
                    MutationState.FAILED_READBACK,
                }:
                    cas_transition_mutation(
                        self.db_path,
                        mut.mutation_id,
                        expected_states=(mut.state,),
                        target_state=MutationState.RECONCILED,
                        now_utc=now_utc,
                        reason="CLOSED_RECONCILED",
                        verified_at_utc=now_utc,
                    )
            release_risk_reservation(self.db_path, intent_id, now_utc=now_utc)
            return closed

    def _reconcile_strategy_step(
        self, mutation: ExecutionMutation, intent: OrderIntent, position: BrokerPosition | None,
        deals: tuple[BrokerDeal, ...], pending_orders: tuple[BrokerOrder, ...], now_utc: datetime,
    ) -> None:
        payload = json.loads(mutation.request_json)
        if mutation.state is not MutationState.RECONCILED:
            if (position is None or position.identifier != mutation.broker_position_ticket
                    or position.symbol != intent.symbol or position.side != intent.side):
                return
            baseline = Decimal(payload["_position_volume_before_close"])
            residual = Decimal(str(position.volume))
            related = tuple(d for d in deals if d.position_id == position.identifier)
            selected = {d.ticket: d for d in related if d.entry == 1 and d.symbol == intent.symbol
                        and int(mutation.created_at_utc.timestamp() * 1000) <= d.time_msc <= int(now_utc.timestamp() * 1000)
                        and ((mutation.broker_order_ticket is not None and d.order == mutation.broker_order_ticket)
                             or (mutation.broker_order_ticket is None and d.comment == payload["comment"]))}
            orders = {d.order for d in selected.values()}
            if (len(orders) != 1 or 0 in orders or any(o.ticket in orders for o in pending_orders)
                    or any(d.ticket in selected and selected[d.ticket] != d for d in deals)):
                return
            closed = sum((Decimal(str(d.volume)) for d in selected.values()), Decimal(0))
            if not (mutation.expected_volume is not None and 0 < closed <= mutation.expected_volume
                    and 0 < residual < baseline and baseline - residual == closed):
                return
            cas_transition_mutation(self.db_path, mutation.mutation_id,
                expected_states=(mutation.state,), target_state=MutationState.RECONCILED,
                now_utc=now_utc, reason="PARTIAL_REDUCTION_VERIFIED", verified_at_utc=now_utc,
                broker_order_ticket=next(iter(orders)),
                response_payload={"broker_response": json.loads(mutation.response_json or "{}"),
                                  "deal_tickets": sorted(selected), "original_volume": str(baseline),
                                  "residual_volume": str(residual)})
        _persist_trade_closure(self.db_path, intent_id=intent.intent_id,
            requested_at_utc=mutation.created_at_utc, exit_reason="STRATEGY_PARTIAL_CLOSE",
            request=payload, response=None, outcome_class="PARTIAL_REDUCTION_VERIFIED")

    def reconcile_broker_exit(
        self,
        intent_id: str,
        *,
        now_utc: datetime,
        positions: tuple[BrokerPosition, ...],
        deals: tuple[BrokerDeal, ...],
        pending_orders: tuple[BrokerOrder, ...] = (),
        deal_reason_sl: int | None = None,
        deal_reason_tp: int | None = None,
    ) -> OrderIntent:
        """Reconcile broker-initiated SL/TP/manual exits from broker readback evidence."""
        with file_lock(self.lock_path, exclusive=True, timeout_seconds=5.0):
            current = self.repository.get(intent_id)
            if current is None:
                raise KeyError(intent_id)
            from forex_ai.execution.claims import load_claim_by_intent, load_lifecycle_record

            claim = load_claim_by_intent(self.db_path, intent_id)
            lifecycle = load_lifecycle_record(self.db_path, intent_id)
            if any(anchor.account_fingerprint != self.account_fingerprint
                   for anchor in (claim, lifecycle) if anchor is not None):
                return current
            if current.broker_position_ticket is None:
                return current
            if (any(current.broker_position_ticket in (p.ticket, p.identifier) for p in positions)
                    or any(o.ticket == current.broker_order_ticket for o in pending_orders)):
                return current
            if current.state not in {
                ExecutionState.ACCEPTED,
                ExecutionState.PARTIALLY_FILLED,
                ExecutionState.FILLED,
                ExecutionState.PROTECTION_VERIFIED,
                ExecutionState.RECONCILED,
            }:
                return current
            related = tuple(deal for deal in deals if deal.position_id == current.broker_position_ticket)
            if not related:
                return current
            relevant_tickets = {deal.ticket for deal in related}
            copies = tuple(deal for deal in deals if deal.ticket in relevant_tickets)
            unique = {deal.ticket: deal for deal in copies}
            exit_candidates = tuple(deal for deal in unique.values()
                                    if deal.position_id == current.broker_position_ticket
                                    and deal.symbol == current.symbol and deal.entry == 1)
            exited_volume = sum((Decimal(str(deal.volume)) for deal in exit_candidates), Decimal("0"))
            if (not exit_candidates or any(unique[deal.ticket] != deal for deal in copies)
                    or any(deal.symbol != current.symbol for deal in related)
                    or exited_volume != (current.filled_volume or current.volume)):
                return current
            for mutation in list_mutations_for_intent(self.db_path, intent_id):
                if (mutation.operation_type is not MutationOperation.CLOSE
                        or not mutation.idempotency_key.startswith("strategy-close:")
                        or mutation.state not in {MutationState.SEND_STARTED, MutationState.UNKNOWN,
                                                  MutationState.ACK_ACCEPTED, MutationState.ACK_PARTIAL}):
                    continue
                if (mutation.account_fingerprint != self.account_fingerprint
                        or mutation.broker_position_ticket != current.broker_position_ticket
                        or any(o.symbol == current.symbol and (mutation.broker_order_ticket is None
                               or o.ticket == mutation.broker_order_ticket) for o in pending_orders)):
                    return current
                # The complete position exit resolves exposure, not attribution of the individual step.
                cas_transition_mutation(self.db_path, mutation.mutation_id,
                    expected_states=(mutation.state,), target_state=MutationState.RECONCILED,
                    now_utc=now_utc, reason="POSITION_FULL_EXIT_VERIFIED", verified_at_utc=now_utc)
            last = max(exit_candidates, key=lambda deal: deal.time_msc)
            comment_lower = (last.comment or "").lower()
            if (deal_reason_sl is not None and last.reason == deal_reason_sl) or last.reason == 4 or "[sl" in comment_lower:
                exit_reason = "STOP_LOSS"
            elif (deal_reason_tp is not None and last.reason == deal_reason_tp) or last.reason == 5 or "[tp" in comment_lower:
                exit_reason = "TAKE_PROFIT"
            elif last.reason in {0, 1, 2} or "close" in comment_lower or not last.reason:
                exit_reason = "MANUAL_CLOSE"
            else:
                exit_reason = "BROKER_FORCED_EXIT"
            final_pnl = sum((Decimal(str(value)) for deal in unique.values()
                             for value in (deal.profit, deal.commission or 0, deal.swap or 0, deal.fee or 0)), Decimal("0"))
            closed_source = current
            if closed_source.state is ExecutionState.ACCEPTED:
                closed_source = closed_source.transition(
                    ExecutionState.FILLED,
                    filled_volume=exited_volume,
                    reason="FILLED_BEFORE_BROKER_EXIT",
                )
            closed = closed_source.transition(ExecutionState.CLOSED, reason=exit_reason)
            self.repository.save(closed)
            _persist_trade_closure(
                self.db_path,
                intent_id=intent_id,
                requested_at_utc=now_utc,
                exit_reason=exit_reason,
                request={},
                response=None,
                outcome_class="CLOSED_BROKER_RECONCILED",
                closed_at_utc=now_utc,
                final_pnl=final_pnl,
            )
            close_px = float(
                sum((Decimal(str(deal.price)) * Decimal(str(deal.volume)) for deal in exit_candidates), Decimal("0"))
                / exited_volume
            )
            self._spool_close_alert(current, exit_reason, final_pnl, now_utc, close_price=close_px)
            release_risk_reservation(self.db_path, intent_id, now_utc=now_utc)
            return closed

    def _require_open_intent(self, intent_id: str) -> OrderIntent:
        intent = self.repository.get(intent_id)
        if intent is None:
            raise KeyError(intent_id)
        allowed_states = {ExecutionState.PROTECTION_VERIFIED, ExecutionState.RECONCILED}
        if self.emergency_authority is not None and self.emergency_authority.enabled:
            allowed_states.update({ExecutionState.FILLED, ExecutionState.PARTIALLY_FILLED})
        if intent.state not in allowed_states:
            raise CloseDisarmed("close requires an open reconciled/protected intent")
        if intent.broker_position_ticket is None:
            raise CloseDisarmed("close requires broker position ticket")
        return intent

    def _assert_exit_allowed(self) -> None:
        if self.emergency_authority is not None:
            allowed, reason = self.emergency_authority.authorizes(MutationOperation.CLOSE, is_reduce_only=True)
            if not allowed:
                raise CloseDisarmed(reason or "EMERGENCY_AUTHORITY_DENIED")
        if not self.execution_enabled:
            raise CloseDisarmed("execution_enabled=false")
        if self.identity_guard is None:
            raise CloseDisarmed("account identity guard is required")
        try:
            self.identity_guard()
        except Exception as exc:
            raise CloseDisarmed(f"account identity check failed: {exc}") from exc
