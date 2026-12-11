"""Persistence-first execution controller with cross-OS locking and idempotent ACK handling.

Wing: execution | Topic: controller | Updated: 2026-11-10 12:25
"""
from __future__ import annotations

import threading
from contextlib import nullcontext
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Any, Callable

from forex_ai.execution.locking import dispatch_lock_path, file_lock
from forex_ai.execution.state import ExecutionState, IntentRepository, OrderIntent


@dataclass(frozen=True)
class SendOutcome:
    """Normalized classification of a single broker order_send result."""

    accepted: bool
    broker_order_ticket: int | None = None
    broker_position_ticket: int | None = None
    reason: str | None = None
    unknown: bool = False
    partial: bool = False
    filled_volume: Decimal = Decimal("0")


class ExecutionController:
    """Persistence-first lifecycle controller.

    It never retries SEND_STARTED or UNKNOWN intents. Callers must reconcile those
    states against broker evidence before another execution attempt is possible.

    Updated: 2026-11-10 12:25
    """

    def __init__(self, repository: IntentRepository, *, lock_path: Path | None = None):
        self.repository = repository
        self._mem_lock = threading.RLock()
        self._guard_depth = 0
        db_path = getattr(repository, "db_path", None)
        self.lock_path = lock_path or (dispatch_lock_path(Path(db_path), "controller") if db_path is not None else None)

    def _guard(self):
        target_path = self.lock_path
        if target_path is None:
            return nullcontext()
        from contextlib import contextmanager

        @contextmanager
        def _reentrant_file_guard():
            if self._guard_depth == 0:
                with file_lock(target_path, exclusive=True, timeout_seconds=5.0):
                    self._guard_depth += 1
                    try:
                        yield
                    finally:
                        self._guard_depth -= 1
            else:
                self._guard_depth += 1
                try:
                    yield
                finally:
                    self._guard_depth -= 1

        return _reentrant_file_guard()

    def register(self, intent: OrderIntent) -> OrderIntent:
        """Persist a new OrderIntent idempotently by idempotency_key."""
        with self._mem_lock, self._guard():
            existing = self.repository.get_by_idempotency_key(intent.idempotency_key)
            if existing is not None:
                return existing
            if intent.state is not ExecutionState.INTENT_CREATED:
                raise ValueError("new intent must start at INTENT_CREATED")
            self.repository.save(intent)
            return intent

    def approve_risk(self, intent_id: str) -> OrderIntent:
        """Transition INTENT_CREATED -> RISK_APPROVED."""
        with self._mem_lock, self._guard():
            return self._transition(intent_id, ExecutionState.RISK_APPROVED, "RISK_APPROVED")

    def preflight(
        self,
        intent_id: str,
        request: dict[str, Any],
        check: Callable[[dict[str, Any]], dict[str, Any] | None],
        is_passed: Callable[[dict[str, Any] | None], bool],
        reject: Callable[[OrderIntent], OrderIntent] | None = None,
    ) -> OrderIntent:
        """Run broker order_check and persist PREFLIGHT_PASSED or REJECTED."""
        with self._mem_lock, self._guard():
            intent = self._require(intent_id)
            if intent.state is not ExecutionState.RISK_APPROVED:
                raise ValueError("preflight requires RISK_APPROVED")
            result = check(request)
            target = ExecutionState.PREFLIGHT_PASSED if is_passed(result) else ExecutionState.REJECTED
            if target is ExecutionState.REJECTED and reject is not None:
                return reject(intent)
            return self._save(intent.transition(target, reason="PREFLIGHT_PASSED" if target is ExecutionState.PREFLIGHT_PASSED else "PREFLIGHT_REJECTED"))

    def begin_send(self, intent_id: str) -> OrderIntent:
        """Atomically persist SEND_STARTED prior to invoking the broker network call."""
        with self._mem_lock, self._guard():
            intent = self._require(intent_id)
            if intent.state is not ExecutionState.PREFLIGHT_PASSED:
                raise ValueError("send requires PREFLIGHT_PASSED; reconcile uncertain states before retry")
            return self._save(intent.transition(ExecutionState.SEND_STARTED, reason="SEND_STARTED"))

    def apply_broker_outcome(self, intent_id: str, outcome: SendOutcome) -> OrderIntent:
        """Apply a SendOutcome idempotently; duplicate matching ACKs are no-ops, conflicts fail closed."""
        with self._mem_lock, self._guard():
            intent = self._require(intent_id)
            if intent.state in {
                ExecutionState.ACCEPTED,
                ExecutionState.PARTIALLY_FILLED,
                ExecutionState.FILLED,
                ExecutionState.PROTECTION_VERIFIED,
                ExecutionState.RECONCILED,
            }:
                if (
                    outcome.broker_order_ticket is not None
                    and intent.broker_order_ticket is not None
                    and outcome.broker_order_ticket != intent.broker_order_ticket
                ):
                    raise ValueError("DUPLICATE_ACK_CONFLICT:order_ticket")
                if (
                    outcome.broker_position_ticket is not None
                    and intent.broker_position_ticket is not None
                    and outcome.broker_position_ticket != intent.broker_position_ticket
                ):
                    raise ValueError("DUPLICATE_ACK_CONFLICT:position_ticket")
                return intent
            if intent.state is not ExecutionState.SEND_STARTED:
                raise ValueError(f"cannot apply broker outcome from state {intent.state}")
            if outcome.unknown:
                return self._save(intent.transition(ExecutionState.UNKNOWN, reason=outcome.reason or "SEND_RESULT_UNKNOWN"))
            if not outcome.accepted:
                return self._save(intent.transition(ExecutionState.REJECTED, reason=outcome.reason or "BROKER_REJECTED"))
            target = ExecutionState.PARTIALLY_FILLED if outcome.partial else ExecutionState.ACCEPTED
            return self._save(
                intent.transition(
                    target,
                    reason=outcome.reason or ("BROKER_PARTIAL" if outcome.partial else "BROKER_ACCEPTED"),
                    broker_order_ticket=outcome.broker_order_ticket,
                    broker_position_ticket=outcome.broker_position_ticket,
                    filled_volume=outcome.filled_volume if outcome.partial else intent.filled_volume,
                )
            )

    def send_once(
        self,
        intent_id: str,
        request: dict[str, Any],
        send: Callable[[dict[str, Any]], dict[str, Any] | None],
        classify: Callable[[dict[str, Any] | None], SendOutcome],
    ) -> OrderIntent:
        """Persist SEND_STARTED before calling send(), classify once, and never blind-retry UNKNOWN."""
        with self._mem_lock, self._guard():
            intent = self.begin_send(intent_id)
            try:
                response = send(request)
            except Exception:
                # Once SEND_STARTED is persisted, any broker-call exception leaves the
                # external outcome uncertain. Reconciliation is required before retry.
                return self._save(intent.transition(ExecutionState.UNKNOWN, reason="SEND_RESULT_UNKNOWN"))
            try:
                outcome = classify(response)
            except Exception:
                return self._save(intent.transition(ExecutionState.UNKNOWN, reason="SEND_CLASSIFICATION_UNKNOWN"))
            return self.apply_broker_outcome(intent_id, outcome)

    def _transition(self, intent_id: str, target: ExecutionState, reason: str) -> OrderIntent:
        return self._save(self._require(intent_id).transition(target, reason=reason))

    def _require(self, intent_id: str) -> OrderIntent:
        intent = self.repository.get(intent_id)
        if intent is None:
            raise KeyError(intent_id)
        return intent

    def _save(self, intent: OrderIntent) -> OrderIntent:
        self.repository.save(intent)
        return intent
