from __future__ import annotations

import logging
from dataclasses import replace
from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from time import monotonic
from typing import Any, Callable

logger = logging.getLogger(__name__)

from forex_ai.advisory.decision_provider import DecisionProviderProtocol, GateUnavailable, SafetyVerdict
from forex_ai.advisory.ollama_safety_gate import _deterministic_block

from forex_ai.execution.controller import ExecutionController, SendOutcome
from forex_ai.execution.reconcile import ReconcileResult, reconcile_intent
from forex_ai.execution.state import ExecutionState, OrderIntent
from forex_ai.journal.db import log_audit_event, session
from forex_ai.journal.integration_repository import (
    SQLiteIntentRepository,
    load_trading_control,
    persist_execution_broker_event,
)
from forex_ai.mt5.contracts import BrokerDeal, BrokerOrder, BrokerPosition, SymbolContract
from forex_ai.risk.broker_engine import BrokerRiskResult
from forex_ai.release_identity import cutover_marker
from forex_ai.strategy.config import StrategyConfigSnapshot, load_strategy_snapshot
from forex_ai.strategy.scope import entry_scope_reason

PRE_SEND_INVALID_ORDER_VALUES = "PRE_SEND_INVALID_ORDER_VALUES"
PRE_SEND_BUY_PROTECTION_CONFLICT = "PRE_SEND_BUY_PROTECTION_CONFLICT"
PRE_SEND_SELL_PROTECTION_CONFLICT = "PRE_SEND_SELL_PROTECTION_CONFLICT"
PRE_SEND_SYMBOL_MISMATCH = "PRE_SEND_SYMBOL_MISMATCH"
PRE_SEND_REQUEST_MISMATCH = "PRE_SEND_REQUEST_MISMATCH"
MACRO_SOURCE_REFUSED = "MACRO_SOURCE_UNAVAILABLE_EXPIRED_OR_CHANGED"


class CanonicalReason(str):
    """String subclass supporting bidirectional compatibility with legacy D3_* codes."""

    _aliases: set[str]

    def __new__(cls, value: str, aliases: tuple[str, ...] = ()):
        obj = str.__new__(cls, value)
        obj._aliases = set(aliases)
        obj._aliases.add(value)
        return obj

    def __eq__(self, other: object) -> bool:
        if super().__eq__(other):
            return True
        if isinstance(other, str) and other in self._aliases:
            return True
        return False

    def __hash__(self) -> int:
        return super().__hash__()


PRE_SEND_REASONS: dict[str, CanonicalReason] = {
    "D3_INVALID_ORDER_VALUES": CanonicalReason(PRE_SEND_INVALID_ORDER_VALUES, ("D3_INVALID_ORDER_VALUES", "INVALID_ORDER_VALUES")),
    "D3_BUY_PROTECTION_CONFLICT": CanonicalReason(PRE_SEND_BUY_PROTECTION_CONFLICT, ("D3_BUY_PROTECTION_CONFLICT",)),
    "D3_SELL_PROTECTION_CONFLICT": CanonicalReason(PRE_SEND_SELL_PROTECTION_CONFLICT, ("D3_SELL_PROTECTION_CONFLICT",)),
    "D3_ORDER_SYMBOL_MISMATCH": CanonicalReason(PRE_SEND_SYMBOL_MISMATCH, ("D3_ORDER_SYMBOL_MISMATCH", "ORDER_SYMBOL_MISMATCH", "ORDER_REQUEST_MISMATCH")),
    "D3_ORDER_REQUEST_MISMATCH": CanonicalReason(PRE_SEND_REQUEST_MISMATCH, ("D3_ORDER_REQUEST_MISMATCH", "ORDER_REQUEST_MISMATCH")),
    "ORDER_REQUEST_MISMATCH": CanonicalReason(PRE_SEND_REQUEST_MISMATCH, ("D3_ORDER_REQUEST_MISMATCH", "ORDER_REQUEST_MISMATCH")),
    "D3_INVALID_ORDER_SIDE": CanonicalReason(PRE_SEND_INVALID_ORDER_VALUES, ("D3_INVALID_ORDER_VALUES", "D3_INVALID_ORDER_SIDE")),
    PRE_SEND_INVALID_ORDER_VALUES: CanonicalReason(PRE_SEND_INVALID_ORDER_VALUES, ("D3_INVALID_ORDER_VALUES",)),
    PRE_SEND_BUY_PROTECTION_CONFLICT: CanonicalReason(PRE_SEND_BUY_PROTECTION_CONFLICT, ("D3_BUY_PROTECTION_CONFLICT",)),
    PRE_SEND_SELL_PROTECTION_CONFLICT: CanonicalReason(PRE_SEND_SELL_PROTECTION_CONFLICT, ("D3_SELL_PROTECTION_CONFLICT",)),
    PRE_SEND_SYMBOL_MISMATCH: CanonicalReason(PRE_SEND_SYMBOL_MISMATCH, ("D3_ORDER_SYMBOL_MISMATCH", "ORDER_SYMBOL_MISMATCH", "ORDER_REQUEST_MISMATCH")),
    PRE_SEND_REQUEST_MISMATCH: CanonicalReason(PRE_SEND_REQUEST_MISMATCH, ("D3_ORDER_REQUEST_MISMATCH", "ORDER_REQUEST_MISMATCH")),
}


def pre_send_safety_check(intent: OrderIntent, request: dict[str, Any]) -> str | None:
    """Deterministic pre-send safety validation returning canonical PRE_SEND_* reason code."""
    block = _deterministic_block(intent, request)
    if block is None:
        return None
    return PRE_SEND_REASONS.get(block, CanonicalReason(block, (block,)))


class ExecutionDisarmed(RuntimeError):
    pass


def _package_source_guard(config) -> Callable[..., object] | None:
    """Return the verified package's own pre-send provenance guard, if declared.

    A package that ships ``assert_source_current`` in its verified ``strategy.py``
    asks the send boundary to re-verify its source evidence. There is no
    strategy-ID table: the guard is discovered from the registered package's own
    module namespace.
    """
    import sys as _sys

    from forex_ai.strategy.v3.registry import REGISTRY, StrategyRegistryError

    try:
        package = REGISTRY.bound_package(config)
    except (StrategyRegistryError, ValueError):
        return None
    module = _sys.modules.get(getattr(package.plugin.evaluate, "__module__", ""))
    guard = getattr(module, "assert_source_current", None)
    return guard if callable(guard) else None


class GuardedExecutionService:
    """Persistent execution boundary with explicit arming checks.

    The service checks control state before preflight and again immediately
    before send. It also blocks on unresolved SEND_STARTED/UNKNOWN intents.
    """

    def __init__(
        self,
        *,
        db_path: Path,
        execution_enabled: bool,
        identity_guard: Callable[[], None] | None = None,
        safety_gate: DecisionProviderProtocol | Callable[[OrderIntent, dict[str, Any]], SafetyVerdict] | None = None,
        require_safety_gate: bool = False,
        strategy_snapshot: StrategyConfigSnapshot | Callable[[], StrategyConfigSnapshot] | None = None,
        decision_provider: DecisionProviderProtocol | None = None,
        bound_account_fingerprint: str | None = None,
        spooler: Any | None = None,
    ):
        self.db_path = db_path
        self.bound_account_fingerprint = bound_account_fingerprint
        self.execution_enabled = execution_enabled
        self.identity_guard = identity_guard
        self.safety_gate = decision_provider if decision_provider is not None else safety_gate
        self.require_safety_gate = require_safety_gate
        self.strategy_snapshot = strategy_snapshot
        self.repository = SQLiteIntentRepository(db_path)
        self.controller = ExecutionController(self.repository)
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

    @property
    def decision_provider(self) -> DecisionProviderProtocol | Callable[[OrderIntent, dict[str, Any]], SafetyVerdict] | None:
        return self.safety_gate

    @decision_provider.setter
    def decision_provider(
        self, val: DecisionProviderProtocol | Callable[[OrderIntent, dict[str, Any]], SafetyVerdict] | None
    ) -> None:
        self.safety_gate = val

    def create_intent(self, result: BrokerRiskResult, *, now_utc: datetime) -> OrderIntent:
        now = now_utc.astimezone(timezone.utc)
        if not result.approved:
            raise ExecutionDisarmed("risk result is not approved")
        if result.expires_at_utc.astimezone(timezone.utc) <= now:
            raise ExecutionDisarmed("APPROVAL_EXPIRED")
        if self._candidate_expiry(result.candidate_id) <= now:
            raise ExecutionDisarmed("CANDIDATE_EXPIRED")
        self._assert_entry_allowed(now)
        self._assert_strategy_can_trade(result.candidate_id, expected_symbol=result.normalized_symbol, now_utc=now)
        key = OrderIntent.derive_idempotency_key(
            result.candidate_id, result.risk_profile_fingerprint, result.safety_snapshot_fingerprint
        )
        intent = OrderIntent(
            intent_id=f"intent-{key[:32]}", candidate_id=result.candidate_id, idempotency_key=key,
            symbol=result.normalized_symbol, side=result.side,
            volume=result.normalized_volume, entry=result.executable_entry, stop_loss=result.stop_loss,
            take_profit=result.take_profit, state=ExecutionState.INTENT_CREATED, created_at_utc=now,
        )
        registered = self.controller.register(intent)
        if registered.state in {ExecutionState.INTENT_CREATED, ExecutionState.RISK_APPROVED,
                                ExecutionState.PREFLIGHT_PASSED}:
            fields = ("symbol", "side", "volume", "entry", "stop_loss", "take_profit")
            if any(getattr(registered, field) != getattr(intent, field) for field in fields):
                raise ExecutionDisarmed("PRE_SEND_APPROVAL_CHANGED")
        if registered.state is ExecutionState.INTENT_CREATED:
            registered = self.controller.approve_risk(registered.intent_id)
        return registered

    def preflight(
        self,
        intent_id: str,
        *,
        now_utc: datetime,
        request: dict[str, Any],
        check: Callable[[dict[str, Any]], dict[str, Any] | None],
        is_passed: Callable[[dict[str, Any] | None], bool],
    ) -> OrderIntent:
        now = now_utc.astimezone(timezone.utc)
        self._assert_entry_allowed(now, ignore_intent_id=intent_id)
        current = self.repository.get(intent_id)
        if current is None:
            raise KeyError(intent_id)
        if self._candidate_expiry(current.candidate_id) <= now:
            return self._reject_before_send(current, "CANDIDATE_EXPIRED")
        from forex_ai.strategy.certificates import REASONS as CERTIFICATE_REASONS
        try:
            self._assert_strategy_can_trade(current.candidate_id, expected_symbol=current.symbol, now_utc=now)
        except ExecutionDisarmed as exc:
            if str(exc) in CERTIFICATE_REASONS or str(exc) == MACRO_SOURCE_REFUSED:
                return self._reject_before_send(current, str(exc))
            # Preserve existing non-certificate preflight behavior; all other
            # authority checks are still enforced by the final send fence.

        def audited_check(payload: dict[str, Any]) -> dict[str, Any] | None:
            try:
                response = check(payload)
                return response
            except Exception:
                persist_execution_broker_event(
                    self.db_path,
                    intent_id=intent_id,
                    timestamp_utc=now,
                    phase="PREFLIGHT",
                    request=payload,
                    response=None,
                    outcome_class="EXCEPTION",
                )
                raise

        def audited_passed(response: dict[str, Any] | None) -> bool:
            passed = is_passed(response)
            persist_execution_broker_event(
                self.db_path,
                intent_id=intent_id,
                timestamp_utc=now,
                phase="PREFLIGHT",
                request=request,
                response=response,
                outcome_class="PASSED" if passed else "REJECTED",
            )
            return passed

        result = self.controller.preflight(
            intent_id, request, audited_check, audited_passed,
            reject=lambda item: self.reject_before_dispatch(
                item.intent_id, reason="PREFLIGHT_REJECTED", now_utc=now),
        )
        if result.state is ExecutionState.REJECTED:
            return self.reject_before_dispatch(intent_id, reason=result.last_reason or "PREFLIGHT_REJECTED", now_utc=now)
        return result

    def send_once(
        self,
        intent_id: str,
        *,
        now_utc: datetime,
        request: dict[str, Any],
        send: Callable[[dict[str, Any]], dict[str, Any] | None],
        classify: Callable[[dict[str, Any] | None], SendOutcome],
        fresh_revalidate: Callable[[OrderIntent], BrokerRiskResult],
        final_check: Callable[[dict[str, Any]], dict[str, Any] | None],
        is_final_check_passed: Callable[[dict[str, Any] | None], bool],
        is_market_request: bool = False,
        fresh_capacity: Callable[[], Any] | None = None,
    ) -> OrderIntent:
        now = now_utc.astimezone(timezone.utc)
        started = monotonic()

        def current_time() -> datetime:
            if self.require_safety_gate:
                return max(now, datetime.now(timezone.utc))
            return now + timedelta(seconds=monotonic() - started)

        try:
            self._assert_entry_allowed(now, ignore_intent_id=intent_id)
        except ExecutionDisarmed as exc:
            blocked = self.repository.get(intent_id)
            if blocked is not None:
                self._audit_execution_stage(blocked, 'owner', 'blocked', reason=str(exc))
            raise
        current = self.repository.get(intent_id)
        if current is None:
            raise KeyError(intent_id)
        self._audit_execution_stage(current, 'owner', 'passed')
        candidate_expiry = self._candidate_expiry(current.candidate_id)
        if candidate_expiry <= current_time():
            self._audit_fresh_observation(current, "fresh", "blocked", "CANDIDATE_EXPIRED", {
                "scope": "RISK_ENGINE_AND_INTENT_ONLY",
                "fresh_risk_evidence": {"schema": "fxai.fresh-risk.v1", "evaluation": "NOT_EVALUATED"},
            })
            return self._reject_before_send(current, "CANDIDATE_EXPIRED")
        if self.require_safety_gate:
            # Required once per genuine new-entry attempt. No AI can enlarge
            # order volume or bypass the subsequent fresh deterministic checks.
            if self.safety_gate is None:
                self._audit_safety_gate(current, "UNAVAILABLE", "AI_GATE_NOT_CONFIGURED")
            else:
                try:
                    verdict = self.safety_gate(current, request)
                    if not isinstance(verdict, SafetyVerdict):
                        raise GateUnavailable("AI_GATE_INVALID_VERDICT")
                except Exception:
                    self._audit_safety_gate(current, "UNAVAILABLE", "AI_GATE_PROVIDER_UNAVAILABLE")
                else:
                    self._audit_safety_gate(
                        current, "ALLOW" if verdict.allowed else "BLOCK", verdict.reason_code,
                        model_fingerprint=verdict.model_fingerprint,
                        latency_ms=verdict.latency_ms,
                        request_digest=verdict.request_digest,
                        confidence=verdict.confidence, threshold=verdict.threshold,
                    )
            # D3 is diagnostic; deterministic controls and fresh broker risk still decide.
            # Inference consumed wall time. Expired ARM/candidate risk must
            # not be rescued by send_once's original timestamp.
            after_inference = current_time()
            if candidate_expiry <= after_inference:
                return self._reject_before_send(current, "CANDIDATE_EXPIRED")
            try:
                self._assert_entry_allowed(after_inference, ignore_intent_id=intent_id)
            except Exception as exc:
                self._audit_execution_stage(current, 'owner', 'blocked', reason="AI_SAFETY_GATE_CONTROL_EXPIRED", details={"error": str(exc)})
                return self._reject_before_send(current, "AI_SAFETY_GATE_CONTROL_EXPIRED")
        # Request/intent consistency is deterministic, independent of D3.
        violation = pre_send_safety_check(current, request)
        if violation is not None:
            return self._reject_before_send(current, violation)
        # Risk approval is a short-lived lease. Refresh broker/account/safety/risk
        # immediately before the final broker-side order_check and send.
        try:
            fresh_result = fresh_revalidate(current)
        except Exception as exc:
            self._audit_execution_stage(
                current, "fresh", "unknown", reason=f"FRESH_REVALIDATION_EXCEPTION:{type(exc).__name__}",
                details={"fresh_risk_evidence": {"schema": "fxai.fresh-risk.v1", "evaluation": "NOT_AVAILABLE"}},
            )
            return self._reject_before_send(current, f"FRESH_REVALIDATION_EXCEPTION:{type(exc).__name__}")
        now_after_refresh = current_time()
        fresh_details = {
            "scope": "RISK_ENGINE_AND_INTENT_ONLY",
            "reason_codes": getattr(fresh_result, "reason_codes", ()),
            "fresh_risk_evidence": getattr(fresh_result, "fresh_risk_evidence", None)
            or {"schema": "fxai.fresh-risk.v1", "evaluation": "NOT_AVAILABLE"},
        }
        if candidate_expiry <= now_after_refresh:
            self._audit_fresh_observation(current, "fresh", "blocked", "CANDIDATE_EXPIRED", fresh_details)
            return self._reject_before_send(current, "CANDIDATE_EXPIRED")
        mismatch = self._fresh_risk_mismatch(current, fresh_result, now_utc=now_after_refresh, is_market=is_market_request)
        if mismatch is not None:
            self._audit_execution_stage(current, 'fresh', 'blocked', reason=mismatch, details=fresh_details)
            return self._reject_before_send(current, mismatch)
        self._audit_execution_stage(current, 'fresh', 'passed', details=fresh_details)

        # Approval-time originals for the lifecycle R anchor. repository.save
        # cannot persist OrderIntent.original_* (no columns), so the DB re-read
        # below loses them; capture them here while they are in memory.
        dispatch_original_entry: Decimal | None = None
        dispatch_original_stop_loss: Decimal | None = None

        if is_market_request:
            # Fresh market prices are permitted within the approved volume
            # and the atomic reserved risk/margin envelope. Broker-grid
            # normalization remains the sole geometry compatibility path.
            # Preserve the approval-time R anchor; never resize the lot.
            # Prepare the broker request, but do not persist a stale intent
            # before acquiring the final lock and claim. Another worker can
            # already have sent while this worker was refreshing its quote.
            request["price"] = float(fresh_result.executable_entry)
            request["sl"] = float(fresh_result.stop_loss)
            request["tp"] = float(fresh_result.take_profit)
            request["volume"] = float(fresh_result.normalized_volume)

        try:
            final_response = final_check(request)
            final_passed = is_final_check_passed(final_response)
        except Exception as exc:
            persist_execution_broker_event(
                self.db_path,
                intent_id=intent_id,
                timestamp_utc=now,
                phase="FINAL_PREFLIGHT",
                request=request,
                response=None,
                outcome_class="EXCEPTION",
            )
            return self._reject_before_send(current, f"FINAL_PREFLIGHT_EXCEPTION:{type(exc).__name__}")
        persist_execution_broker_event(
            self.db_path,
            intent_id=intent_id,
            timestamp_utc=now,
            phase="FINAL_PREFLIGHT",
            request=request,
            response=final_response,
            outcome_class="PASSED" if final_passed else "REJECTED",
        )
        if not final_passed:
            return self._reject_before_send(current, "FINAL_PREFLIGHT_REJECTED")
        try:
            self._assert_entry_allowed(current_time(), ignore_intent_id=intent_id)
        except ExecutionDisarmed as exc:
            self._audit_execution_stage(current, 'owner', 'blocked', reason=str(exc))
            raise
        try:
            self._assert_strategy_can_trade(current.candidate_id, expected_symbol=current.symbol, now_utc=current_time())
        except ExecutionDisarmed as exc:
            from forex_ai.strategy.certificates import REASONS
            if str(exc) in REASONS or str(exc) == MACRO_SOURCE_REFUSED:
                return self._reject_before_send(current,str(exc))
            raise

        dispatch_candidate_id = current.candidate_id

        def audited_send(payload: dict[str, Any]) -> dict[str, Any] | None:
            from forex_ai.execution.claims import load_claim_by_candidate, cas_transition_claim
            _res, account = self._find_active_reservation(dispatch_candidate_id)
            if account is None:
                raise ValueError("RESERVATION_REQUIRED")
            claim = load_claim_by_candidate(self.db_path, account, dispatch_candidate_id)
            if claim is None or claim.intent_id != intent_id:
                raise ValueError("DISPATCH_CLAIM_REQUIRED")
            cas_transition_claim(self.db_path, claim.claim_id, expected_states=('CLAIMED',),
                                 target_state='SEND_STARTED', now_utc=current_time())
            try:
                return send(payload)
            except Exception:
                persist_execution_broker_event(
                    self.db_path,
                    intent_id=intent_id,
                    timestamp_utc=now,
                    phase="SEND",
                    request=payload,
                    response=None,
                    outcome_class="UNKNOWN_EXCEPTION",
                )
                raise

        def audited_classify(response: dict[str, Any] | None) -> SendOutcome:
            try:
                outcome = classify(response)
            except Exception:
                persist_execution_broker_event(
                    self.db_path,
                    intent_id=intent_id,
                    timestamp_utc=now,
                    phase="SEND",
                    request=request,
                    response=response,
                    outcome_class="CLASSIFIER_EXCEPTION",
                )
                raise
            if outcome.unknown:
                outcome_class = "UNKNOWN"
            elif outcome.partial:
                outcome_class = "PARTIAL"
            elif outcome.accepted:
                outcome_class = "ACCEPTED"
            else:
                outcome_class = "REJECTED"
            persist_execution_broker_event(
                self.db_path,
                intent_id=intent_id,
                timestamp_utc=now,
                phase="SEND",
                request=request,
                response=response,
                outcome_class=outcome_class,
            )
            return outcome

        # Fence BEFORE begin_send: an OFF racing with final_check is a known
        # rejection, never a synthetic UNKNOWN broker outcome.
        from forex_ai.dashboard.strategy_controls import strategy_mode_lock
        provider = self.strategy_snapshot
        snapshot = provider() if callable(provider) else provider
        if snapshot is None:
            snapshot = load_strategy_snapshot(allow_last_good=False)
        with strategy_mode_lock(snapshot.source_path), self.controller._mem_lock, self.controller._guard():
            # Another worker may have completed while final checks ran outside the lock.
            stored = self.repository.get(intent_id)
            if stored is None:
                raise KeyError(intent_id)
            if stored.state is not ExecutionState.PREFLIGHT_PASSED or stored != current:
                return stored
            current = stored
            try:
                self._assert_entry_allowed(
                    current_time(),
                    ignore_intent_id=intent_id,
                )
                revision = getattr(fresh_result, "applied_config_fingerprint", None)
                self._assert_strategy_can_trade(current.candidate_id, expected_symbol=current.symbol, now_utc=current_time(),
                    **({"expected_applied_revision": revision} if revision is not None else {}))
            except ExecutionDisarmed as exc:
                self._audit_execution_stage(current, 'owner', 'blocked')
                return self._reject_before_send(current, str(exc))
            dispatch_at = current_time()
            if candidate_expiry <= dispatch_at:
                self._audit_fresh_observation(current, "fresh", "blocked", "CANDIDATE_EXPIRED", fresh_details)
                return self._reject_before_send(current, "CANDIDATE_EXPIRED")
            if fresh_result.expires_at_utc <= dispatch_at:
                self._audit_execution_stage(current, 'fresh', 'blocked', reason="FRESH_RISK_EXPIRED", details=fresh_details)
                return self._reject_before_send(current, "FRESH_RISK_EXPIRED")
            # R4: Acquire DB CAS claim FIRST (so a duplicate loser never promotes or releases the winner's reservation),
            # then promote any active PENDING reservation to INFLIGHT before send.
            try:
                claim_token = self._acquire_dispatch_claim(current, dispatch_at)
            except ValueError as exc:
                return self._reject_before_send(current, str(exc))
            if claim_token is False:
                # Another worker owns the dispatch claim for this candidate.
                # Back off without touching state: rejecting here would write
                # a REJECTED row with no unsent-rejection proof (and could
                # overwrite the winner's PREFLIGHT_PASSED row), which the
                # reconciler then treats as an unsent dispatch and fences
                # every later entry. The claim owner completes the dispatch.
                stored = self.repository.get(intent_id)
                return stored if stored is not None else current
            evidence = None
            promotion_entered = False
            try:
                evidence = fresh_capacity() if fresh_capacity is not None else None
                if fresh_capacity is not None and evidence is None:
                    raise ValueError("CAPACITY_EVIDENCE_UNAVAILABLE")
                if evidence is not None and evidence.profile_fingerprint != fresh_result.risk_profile_fingerprint:
                    raise ValueError("CAPACITY_RISK_PROFILE_MISMATCH")
                promotion_entered = True
                self._promote_reservation_inflight(current.candidate_id, dispatch_at,
                    fresh_result=fresh_result,capacity_evidence=evidence)
            except ValueError as exc:
                self._audit_reservation_observation(
                    current, fresh_result, evidence, dispatch_at, promotion_entered=promotion_entered,
                    failure=exc,
                )
                from forex_ai.execution.claims import load_claim_by_candidate, release_unsent_claim, ClaimConflictError
                _res, acct_fp = self._find_active_reservation(current.candidate_id)
                if acct_fp is not None:
                    claim = load_claim_by_candidate(self.db_path, acct_fp, current.candidate_id)
                    if claim is not None and claim.intent_id == intent_id:
                        try:
                            release_unsent_claim(self.db_path, claim.claim_id, now_utc=dispatch_at, reason=str(exc))
                        except ClaimConflictError:
                            pass
                return self._reject_before_send(current, str(exc))
            self._audit_reservation_observation(current, fresh_result, evidence, dispatch_at, promotion_entered=True)
            try:
                if is_market_request:
                    refreshed = replace(current.anchor_original_r(),
                        entry=fresh_result.executable_entry,
                        stop_loss=fresh_result.stop_loss,
                        take_profit=fresh_result.take_profit,
                        volume=fresh_result.normalized_volume)
                    dispatch_original_entry = refreshed.original_entry
                    dispatch_original_stop_loss = refreshed.original_stop_loss
                    self.repository.save(refreshed)
                    current = refreshed
                from forex_ai.execution.lifecycle import DurableExecutionLifecycle
                reservation_id, account_fp = self._find_active_reservation(current.candidate_id)
                if reservation_id is None or account_fp is None:
                    raise ValueError("RESERVATION_REQUIRED")
                lifecycle = DurableExecutionLifecycle(db_path=self.db_path, account_fingerprint=account_fp,
                    repository=self.repository, lock_path=self.controller.lock_path)
                # Last certificate check before durable SEND_STARTED. A
                # claim or reservation promotion may have crossed expiry.
                from forex_ai.strategy.certificates import REASONS
                try:
                    self._assert_strategy_can_trade(current.candidate_id,expected_symbol=current.symbol,now_utc=current_time())
                except ExecutionDisarmed as exc:
                    if str(exc) in REASONS or str(exc) == MACRO_SOURCE_REFUSED:
                        return self._reject_before_send(current,str(exc))
                    raise
                def last_known_unsent_guard():
                    at=current_time()
                    self._assert_entry_allowed(at, ignore_intent_id=intent_id)
                    self._assert_strategy_can_trade(current.candidate_id,expected_symbol=current.symbol,
                        now_utc=at,**({"expected_applied_revision":revision} if revision is not None else {}))
                    if fresh_result.expires_at_utc<=at:
                        raise ValueError("FRESH_RISK_EXPIRED")
                    if evidence is not None:
                        evidence.assert_current(account_fingerprint=account_fp,currency=evidence.currency,now=at)
                sent = lifecycle.dispatch_claimed_entry(controller=self.controller, intent_id=intent_id,
                    request=request, reservation_id=reservation_id, risk_result=fresh_result,
                    original_entry=dispatch_original_entry, original_stop_loss=dispatch_original_stop_loss,
                    send=audited_send, classify=audited_classify, now_utc=dispatch_at,
                    pre_send_guard=last_known_unsent_guard)
            except Exception as exc:
                if isinstance(exc, ExecutionDisarmed):
                    latest_unsent = self.repository.get(intent_id)
                    if latest_unsent is not None and latest_unsent.state is ExecutionState.PREFLIGHT_PASSED:
                        return self._reject_before_send(current, str(exc))
                    raise
                # Only release unsent claim/reservation if begin_send did NOT persist SEND_STARTED/UNKNOWN.
                # W6/PRE_SEND (2026-11-21): the inner exception is no longer
                # swallowed — its class, message and traceback go into the
                # audit trail, and its class/message into the rejection
                # record, so a PRE_SEND failure is diagnosable. Blocking
                # semantics are unchanged: the rejection still happens only
                # for unsent states, and the error still propagates.
                import traceback

                inner = f"{type(exc).__name__}:{exc}"
                try:
                    self._audit_execution_stage(
                        current, "pre_send", "blocked",
                        reason=f"PRE_SEND_CONTROLLER_ERROR:{type(exc).__name__}",
                        details={"error": inner, "traceback": traceback.format_exc()},
                    )
                except Exception:
                    pass
                latest_intent = self.repository.get(intent_id)
                if latest_intent is not None and latest_intent.state in {ExecutionState.RISK_APPROVED, ExecutionState.PREFLIGHT_PASSED}:
                    self.reject_before_dispatch(intent_id, reason=f"PRE_SEND_CONTROLLER_ERROR:{inner}", now_utc=current_time())
                raise
            from forex_ai.execution.claims import load_claim_by_candidate, cas_transition_claim
            _reservation, account = self._find_active_reservation(current.candidate_id)
            if account is not None:
                claim = load_claim_by_candidate(self.db_path, account, current.candidate_id)
                if claim is not None:
                    cas_transition_claim(self.db_path, claim.claim_id, expected_states=('SEND_STARTED',),
                                         target_state=sent.state.value, now_utc=current_time())
            if sent.state in {ExecutionState.REJECTED, ExecutionState.CANCELLED}:
                self._release_reservation_if_present(
                    sent.candidate_id,
                    dispatch_at,
                    reason=sent.last_reason or sent.state.value,
                )
            elif sent.state in {
                ExecutionState.ACCEPTED,
                ExecutionState.PARTIALLY_FILLED,
                ExecutionState.FILLED,
                ExecutionState.PROTECTION_VERIFIED,
                ExecutionState.RECONCILED,
            }:
                from forex_ai.macro.two_pass import MacroFlowStore

                macro_stage = (
                    "BROKER_FILLED"
                    if sent.state in {ExecutionState.FILLED, ExecutionState.PROTECTION_VERIFIED, ExecutionState.RECONCILED}
                    else "SENT"
                )
                MacroFlowStore(self.db_path).update_stage(
                    candidate_id=sent.candidate_id,
                    stage=macro_stage,
                    reason=sent.state.value,
                    now_utc=dispatch_at,
                    account_fingerprint=account,
                )
                spooler = self.spooler
                if spooler is not None:
                    try:
                        from forex_ai.journal.integration_repository import load_candidate
                        cand = load_candidate(self.db_path, sent.candidate_id)
                        strat_name = cand.strategy_id if cand else "Strategy"
                        proj_loss = getattr(fresh_result, "projected_loss_account_currency", None)
                        risk_usd = float(proj_loss) if proj_loss is not None else (float(abs(sent.entry - sent.stop_loss) * sent.volume) if sent.entry and sent.stop_loss else 0.0)
                        nom_pct = getattr(fresh_result, "nominal_risk_pct", None)
                        eq_before = getattr(fresh_result, "equity_before_entry", None)
                        if nom_pct is not None:
                            risk_pct = float(nom_pct)
                        elif eq_before is not None and eq_before > 0 and proj_loss is not None:
                            risk_pct = float(proj_loss / eq_before * Decimal("100"))
                        else:
                            risk_pct = 0.0
                        spooler.spool_order_entry(
                            strategy_name=strat_name,
                            symbol=sent.symbol,
                            side=sent.side,
                            entry_price=float(sent.entry),
                            stop_loss=float(sent.stop_loss),
                            take_profit=float(sent.take_profit),
                            lots=float(sent.volume),
                            risk_usd=risk_usd,
                            risk_pct=round(risk_pct, 4),
                            timestamp=dispatch_at.isoformat(),
                        )
                    except Exception as _notify_err:
                        logger.debug("Failed to spool order entry alert: %s", _notify_err)
            return sent

    def _audit_fresh_observation(
        self, intent: OrderIntent, stage: str, status: str, reason: str | None, details: dict,
    ) -> None:
        # These additive diagnostics may not change existing execution outcomes.
        try:
            self._audit_execution_stage(intent, stage, status, reason=reason, details=details)
        except Exception:
            logger.warning("Unable to persist additive Fresh audit stage: %s", stage)

    def _audit_reservation_observation(
        self, intent: OrderIntent, fresh_result: BrokerRiskResult, evidence: Any,
        dispatch_at: datetime, *, promotion_entered: bool, failure: ValueError | None = None,
    ) -> None:
        # Do not record account identifiers or arbitrary callback/exception text.
        stable_reasons = {
            "CAPACITY_EVIDENCE_UNAVAILABLE", "CAPACITY_RISK_PROFILE_MISMATCH",
            "CAPACITY_ACCOUNT_MISMATCH", "CAPACITY_EVIDENCE_STALE", "CAPACITY_EVIDENCE_INVALID",
            "CAPACITY_LEDGER_INVALID", "BROKER_EXPOSURE_DUPLICATE", "BROKER_EXPOSURE_UNPRICED",
            "BROKER_PENDING_IDENTITY_UNAVAILABLE", "UNQUANTIFIED_ACTIVE_EXPOSURE",
            "RESERVATION_REQUIRED", "RESERVATION_NOT_DISPATCHABLE",
            "RESERVATION_ACCOUNT_MISMATCH", "RESERVATION_ACCOUNT_IDENTITY_AMBIGUOUS", "RESERVATION_LEASE_EXPIRED",
            "FRESH_RESERVATION_ENVELOPE_INCOMPLETE", "FRESH_RESERVATION_VOLUME_CHANGED",
            "FRESH_RESERVATION_RISK_EXCEEDED", "FRESH_RESERVATION_MARGIN_EXCEEDED", "PER_TRADE_RISK_LIMIT",
            "STRATEGY_ORDER_QUOTA_EXCEEDED", "STRATEGY_RISK_QUOTA_EXCEEDED", "MAX_ACTIVE_ORDERS",
            "CORRELATED_ORDER_LIMIT", "MARGIN_RESERVE_LIMIT", "BASKET_NOT_FOUND", "BASKET_FENCED",
            "BASKET_ORDER_LIMIT", "BASKET_RISK_LIMIT", "BROKER_EXPOSURE_LINK_AMBIGUOUS",
            "BROKER_EXPOSURE_LINK_MISMATCH",
        }
        reason = None
        try:
            raw = failure.args[0] if failure is not None and len(failure.args) == 1 else None
            if failure is not None:
                reason = raw if isinstance(raw, str) and raw in stable_reasons else "RESERVATION_REASON_UNAVAILABLE"
            trial = fresh_result.projected_loss_account_currency
            cap = getattr(evidence, "hard_trade_budget", None)
            valid_trial = isinstance(trial, Decimal) and trial.is_finite() and trial >= 0
            valid_cap = isinstance(cap, Decimal) and cap.is_finite() and cap >= 0
            currency = getattr(evidence, "currency", None)
            valid_currency = (
                isinstance(currency, str) and currency.isascii() and currency.isalpha() and 3 <= len(currency) <= 8
            )
            actual_cap_veto = promotion_entered and reason == "PER_TRADE_RISK_LIMIT"
            details = {
                "scope": "RESERVATION_PROMOTION_ONLY",
                "dispatch_at_utc": dispatch_at.isoformat(),
                "promotion_entered": promotion_entered,
                "capacity_evidence_present": evidence is not None,
                "fresh_projected_loss": str(trial) if valid_trial else None,
                # This is the capacity snapshot's cap, not the risk-engine sizing cap.
                "supplied_capacity_hard_trade_budget": str(cap) if valid_cap else None,
                "supplied_capacity_currency": currency if valid_currency else None,
                "capacity_hard_cap_excess": (
                    str(trial - cap) if actual_cap_veto and valid_trial and valid_cap and trial > cap else None
                ),
            }
            self._audit_fresh_observation(
                intent, "fresh_reservation", "passed" if failure is None else "blocked", reason, details,
            )
        except Exception:
            logger.warning("Unable to build additive Fresh reservation audit")

    def _audit_execution_stage(self, intent: OrderIntent, stage: str, status: str, *, reason: str | None = None, details: dict | None = None) -> None:
        payload: dict[str, Any] = {'candidate_id': intent.candidate_id, 'stage': stage, 'status': status}
        if reason:
            payload['reason'] = reason
        if details:
            payload['details'] = details
        log_audit_event(
            self.db_path, event_type='EXECUTION_STAGE_DECISION',
            source='guarded_execution', symbol=intent.symbol, entity_id=intent.intent_id,
            payload=payload,
        )

    def _audit_safety_gate(
        self, intent: OrderIntent, decision: str, reason_code: str, *,
        model_fingerprint: str = "", latency_ms: int = 0,
        request_digest: str = "",
        confidence: float | None = None, threshold: float | None = None,
    ) -> None:
        # Audit must persist before an ALLOW can reach the send path.
        # Only fixed metadata, never broker credentials or raw LLM output.
        log_audit_event(
            self.db_path,
            event_type="AI_SAFETY_GATE_DECISION",
            source="decision_safety_gate",
            symbol=intent.symbol,
            entity_id=intent.intent_id,
            payload={
                "candidate_id": intent.candidate_id,
                "decision": decision, "reason_code": reason_code,
                "model_fingerprint": model_fingerprint,
                "latency_ms": latency_ms, "request_digest": request_digest,
                "confidence": confidence, "threshold": threshold,
            },
        )

    @staticmethod
    def _fresh_risk_mismatch(intent: OrderIntent, result: BrokerRiskResult, *, now_utc: datetime, is_market: bool = False) -> str | None:
        """Fresh revalidation: identity, unchanged protection and risk envelope.

        The approved lot remains immutable. Market prices can be refreshed
        without exceeding reserved capacity. Broker-grid normalization may
        refresh market protection; limit order geometry remains frozen.
        The reservation transaction checks actual loss and margin even when
        fresh locked-lot pricing exceeds the nominal sizing target.
        """
        if not result.approved:
            return "FRESH_RISK_REJECTED"
        if result.expires_at_utc.astimezone(timezone.utc) <= now_utc:
            return "FRESH_RISK_EXPIRED"
        if result.candidate_id != intent.candidate_id:
            return "FRESH_CANDIDATE_CHANGED"
        if result.side != intent.side:
            return "FRESH_SIDE_CHANGED"
        if result.normalized_symbol != intent.symbol:
            return "FRESH_SYMBOL_CHANGED"
        if result.normalized_volume != intent.volume:
            return "FRESH_VOLUME_CHANGED"
        if not is_market:
            if result.approved_volume_repriced and result.executable_entry != intent.entry:
                return "FRESH_LIMIT_ENTRY_CHANGED"
            if result.stop_loss != intent.stop_loss:
                return "FRESH_STOP_CHANGED"
            if result.take_profit != intent.take_profit:
                return "FRESH_TARGET_CHANGED"
        budget = getattr(result, "risk_budget", None)
        if (budget is not None and result.projected_loss_account_currency > budget
                and not (result.minimum_lot_applied or result.approved_volume_repriced)):
            return "FRESH_RISK_REJECTED"
        return None

    def reject_before_dispatch(self, intent_id: str, *, reason: str, now_utc: datetime) -> OrderIntent:
        """Compensate only journal-proven unsent work under the dispatch lock."""
        from forex_ai.execution.rejection import reject_unsent_entry, UnsentRejectionBlocked
        with self.controller._mem_lock, self.controller._guard():
            try:
                return reject_unsent_entry(self.db_path, intent_id=intent_id,
                    account_fingerprint=self.bound_account_fingerprint, reason=reason, now_utc=now_utc)
            except UnsentRejectionBlocked as exc:
                raise ExecutionDisarmed(str(exc)) from None

    def _reject_before_send(self, intent: OrderIntent, reason: str) -> OrderIntent:
        # The argument may be stale after an order_check, AI call, or another worker.
        # Never persist its state over a newer SEND_STARTED/UNKNOWN/ACCEPTED row.
        return self.reject_before_dispatch(intent.intent_id, reason=reason, now_utc=datetime.now(timezone.utc))

    def reconcile(
        self,
        intent_id: str,
        *,
        orders: tuple[BrokerOrder, ...] = (),
        deals: tuple[BrokerDeal, ...] = (),
        positions: tuple[BrokerPosition, ...] = (),
        contract: SymbolContract | None = None,
        pending_orders: tuple[BrokerOrder, ...] | None = None,
        calc_profit: Callable | None = None,
        observed_account_fingerprint: str | None = None,
        observed_at_utc: datetime | None = None,
        now_utc: datetime | None = None,
    ) -> ReconcileResult:
        with self.controller._mem_lock, self.controller._guard():
            current = self.repository.get(intent_id)
            if current is None:
                raise KeyError(intent_id)
            from forex_ai.execution.claims import load_claim_by_intent
            claim = load_claim_by_intent(self.db_path,intent_id)
            if (claim is not None and self.bound_account_fingerprint is not None
                    and claim.account_fingerprint != self.bound_account_fingerprint):
                raise ExecutionDisarmed("ENTRY_READBACK_ACCOUNT_MISMATCH")
            from forex_ai.execution.claims import load_lifecycle_record
            from forex_ai.execution.lifecycle import DurableExecutionLifecycle
            anchor = load_lifecycle_record(self.db_path,intent_id)
            if (anchor is not None and self.bound_account_fingerprint is not None
                    and anchor.account_fingerprint != self.bound_account_fingerprint):
                raise ExecutionDisarmed("ENTRY_READBACK_ACCOUNT_MISMATCH")
            result = reconcile_intent(current, orders=orders, deals=deals, positions=positions, contract=contract)
            account = (self.bound_account_fingerprint
                       or (claim.account_fingerprint if claim is not None else None)
                       or (anchor.account_fingerprint if anchor is not None else None)
                       or self._find_active_reservation(current.candidate_id)[1]
                       or "__unscoped__")
            self._ensure_protection_fences()
            protection_reasons = tuple(r for r in result.blocking_reasons
                                       if r in {"PROTECTION_MISMATCH", "UNPROTECTED_POSITION", "PROTECTION_CONTRACT_MISMATCH"})
            matching_position = any(p.ticket == result.intent.broker_position_ticket
                                    and p.symbol == current.symbol and p.side == current.side for p in positions)
            with session(self.db_path) as con:
                if protection_reasons:
                    con.execute("INSERT INTO execution_protection_fences_v1(account_fingerprint,intent_id,reason) "
                                "VALUES(?,?,?) ON CONFLICT(account_fingerprint,intent_id) DO UPDATE SET reason=excluded.reason",
                                (account, intent_id, ",".join(protection_reasons)))
                elif matching_position and not result.blocking_reasons:
                    con.execute("DELETE FROM execution_protection_fences_v1 WHERE account_fingerprint=? AND intent_id=?",
                                (account, intent_id))
            for transition in result.transition_path:
                self.repository.save(transition)
            if anchor is not None:
                DurableExecutionLifecycle(db_path=self.db_path,account_fingerprint=anchor.account_fingerprint,
                    repository=self.repository,lock_path=self.controller.lock_path).record_guarded_readback(
                        result, now_utc=now_utc or datetime.now(timezone.utc),
                        positions=positions, deals=deals, pending_orders=pending_orders,
                        calc_profit=calc_profit, observed_at_utc=observed_at_utc,
                        observed_account_fingerprint=observed_account_fingerprint)
            else:
                from forex_ai.execution.fill_risk import calculate_fill_risk
                from forex_ai.journal.integration_repository import (
                    has_proven_unsent_rejection, persist_fill_risk_reconciliation,
                )
                account = self.bound_account_fingerprint or observed_account_fingerprint
                # An atomically rejected, never-dispatched intent has no fill
                # exposure to value. Never manufacture a missing-fill-risk fence.
                # Legacy or uncertain REJECTED states without proof still reconcile
                # fail-closed through the normal monetary readback path.
                # Pre-send intents (INTENT_CREATED / RISK_APPROVED /
                # PREFLIGHT_PASSED) have no dispatch receipt by definition, so
                # measuring fill risk for them can only invent an UNAVAILABLE
                # fence that blocks every later entry. Mirror the guard in
                # DurableExecutionLifecycle.record_guarded_readback
                # (execution/lifecycle.py): skip them here too.
                proven_unsent = (
                    account is not None
                    and result.intent.state is ExecutionState.REJECTED
                    and has_proven_unsent_rejection(
                        self.db_path, account_fingerprint=account,
                        intent_id=result.intent.intent_id,
                    )
                )
                pre_send = result.intent.state in {
                    ExecutionState.INTENT_CREATED,
                    ExecutionState.RISK_APPROVED,
                    ExecutionState.PREFLIGHT_PASSED,
                }
                if account is not None and not pre_send and not proven_unsent:
                    stamp = now_utc or datetime.now(timezone.utc)
                    actual_loss, evidence = calculate_fill_risk(self.db_path, intent=result.intent,
                        account_fingerprint=account,
                        observed_account_fingerprint=observed_account_fingerprint,
                        observed_at_utc=observed_at_utc, now_utc=stamp,
                        positions=positions, deals=deals, pending_orders=pending_orders,
                        calc_profit=calc_profit)
                    persist_fill_risk_reconciliation(self.db_path,
                        account_fingerprint=account, intent_id=result.intent.intent_id,
                        approved_loss=None, actual_loss=actual_loss,
                        timestamp_utc=stamp, evidence=evidence)
            self._finalize_reservation_on_reconcile(result.intent)
            if result.intent.state in {
                ExecutionState.FILLED,
                ExecutionState.PROTECTION_VERIFIED,
                ExecutionState.RECONCILED,
            }:
                from forex_ai.macro.two_pass import MacroFlowStore

                MacroFlowStore(self.db_path).update_stage(
                    candidate_id=result.intent.candidate_id,
                    stage="BROKER_FILLED",
                    reason=result.intent.state.value,
                )
            return result

    def _find_active_reservation(self, candidate_id: str):
        import sqlite3
        from forex_ai.risk.reservations import RiskReservationStore
        if not self.db_path.is_file():
            return None, None
        con = sqlite3.connect(str(self.db_path), timeout=10.0)
        con.row_factory = sqlite3.Row
        try:
            exists = con.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='risk_reservations_v1'"
            ).fetchone()
            if exists is None:
                return None, None
            query = ("SELECT reservation_id, account_fingerprint, state FROM risk_reservations_v1 "
                     "WHERE candidate_id=? AND state IN ('PENDING','INFLIGHT','OPEN')")
            params = [candidate_id]
            if self.bound_account_fingerprint is not None:
                query += " AND account_fingerprint=?"
                params.append(self.bound_account_fingerprint)
            rows = con.execute(query, params).fetchall()
            if not rows:
                return None, None
            if len(rows) != 1:
                raise ValueError("RESERVATION_ACCOUNT_IDENTITY_AMBIGUOUS")
            row = rows[0]
            return str(row["reservation_id"]), str(row["account_fingerprint"])
        finally:
            con.close()

    def _promote_reservation_inflight(self, candidate_id: str, now_utc: datetime, *,
                                      fresh_result: BrokerRiskResult | None = None,
                                      capacity_evidence=None) -> None:
        res_id, acct_fp = self._find_active_reservation(candidate_id)
        if res_id is None or acct_fp is None:
            raise ValueError("RESERVATION_REQUIRED")
        from forex_ai.risk.reservations import RiskReservationStore
        store = RiskReservationStore(self.db_path)
        current_res = store.get_reservation(res_id)
        if current_res is None or current_res.state.value not in {"PENDING", "INFLIGHT"}:
            raise ValueError("RESERVATION_NOT_DISPATCHABLE")
        envelope = {} if fresh_result is None else {
            "dispatch_volume": fresh_result.normalized_volume,
            "dispatch_risk": fresh_result.projected_loss_account_currency,
            "dispatch_margin": fresh_result.margin_required,
        }
        if capacity_evidence is not None and fresh_result is not None:
            for field in ("instance_order_limit", "instance_open_risk_budget"):
                limit = getattr(fresh_result, field, None)
                if limit is not None:
                    envelope[field] = limit
        store.mark_inflight(res_id, account_fingerprint=acct_fp, now_utc=now_utc,
            **envelope, **({"capacity_evidence":capacity_evidence} if capacity_evidence is not None else {}))

    def _release_reservation_if_present(self, candidate_id: str, now_utc: datetime, *, reason: str) -> None:
        res_id, acct_fp = self._find_active_reservation(candidate_id)
        if res_id is None or acct_fp is None:
            return
        from forex_ai.risk.reservations import RiskReservationStore
        RiskReservationStore(self.db_path).release(
            res_id, account_fingerprint=acct_fp, now_utc=now_utc, reason=reason,
        )

    def _finalize_reservation_on_reconcile(self, intent: OrderIntent) -> None:
        res_id, acct_fp = self._find_active_reservation(intent.candidate_id)
        if res_id is None or acct_fp is None:
            return
        from forex_ai.risk.reservations import RiskReservationStore
        store = RiskReservationStore(self.db_path)
        now = datetime.now(timezone.utc)
        if intent.state in {
            ExecutionState.ACCEPTED,
            ExecutionState.PARTIALLY_FILLED,
            ExecutionState.FILLED,
            ExecutionState.PROTECTION_VERIFIED,
            ExecutionState.RECONCILED,
        }:
            current_res = store.get_reservation(res_id)
            if current_res is not None and current_res.state.value in ("PENDING", "INFLIGHT", "OPEN"):
                store.mark_open(
                    res_id,
                    account_fingerprint=acct_fp,
                    now_utc=now,
                    broker_order_ticket=getattr(intent, "broker_order_id", None) or getattr(intent, "broker_order_ticket", None),
                    broker_position_ticket=getattr(intent, "broker_position_id", None) or getattr(intent, "broker_position_ticket", None),
                )
        elif intent.state in {ExecutionState.REJECTED, ExecutionState.CANCELLED, ExecutionState.CLOSED}:
            store.release(
                res_id,
                account_fingerprint=acct_fp,
                now_utc=now,
                reason=intent.last_reason or intent.state.value,
            )

    def _acquire_dispatch_claim(self, intent: OrderIntent, now_utc: datetime) -> bool:
        res_id, acct_fp = self._find_active_reservation(intent.candidate_id)
        if res_id is None or acct_fp is None:
            raise ValueError("RESERVATION_REQUIRED")
        try:
            from forex_ai.execution.claims import claim_dispatch, recover_expired_unsent_claim
            outcome = claim_dispatch(
                self.db_path,
                account_fingerprint=acct_fp,
                candidate_id=intent.candidate_id,
                intent_id=intent.intent_id,
                idempotency_key=intent.idempotency_key,
                worker_id="guarded_execution_service",
                fence_digest=intent.idempotency_key,
                now_utc=now_utc,
            )
            if not outcome.acquired and outcome.claim is not None:
                if recover_expired_unsent_claim(self.db_path, outcome.claim.claim_id, now_utc=now_utc, controller_locked=True):
                    return bool(claim_dispatch(
                        self.db_path, account_fingerprint=acct_fp, candidate_id=intent.candidate_id,
                        intent_id=intent.intent_id, idempotency_key=intent.idempotency_key,
                        worker_id="guarded_execution_service", fence_digest=intent.idempotency_key,
                        now_utc=now_utc,
                    ).acquired)
            return bool(outcome.acquired)
        except Exception as exc:
            raise ValueError("DISPATCH_CLAIM_UNAVAILABLE") from exc

    def _ensure_protection_fences(self) -> None:
        with session(self.db_path) as con:
            con.execute("CREATE TABLE IF NOT EXISTS execution_protection_fences_v1 ("
                        "account_fingerprint TEXT NOT NULL, intent_id TEXT NOT NULL, reason TEXT NOT NULL, "
                        "PRIMARY KEY(account_fingerprint,intent_id))")

    def _assert_entry_allowed(self, now_utc: datetime, *, ignore_intent_id: str | None = None) -> None:
        if cutover_marker().exists():
            raise ExecutionDisarmed("RELEASE_CUTOVER_IN_PROGRESS")
        if not self.execution_enabled:
            raise ExecutionDisarmed("execution_enabled=false")
        if self.identity_guard is None:
            raise ExecutionDisarmed("account identity guard is required")
        try:
            self.identity_guard()
        except Exception as exc:
            raise ExecutionDisarmed(f"account identity check failed: {exc}") from exc
        control = load_trading_control(self.db_path)
        if not control.allows_new_entries(now_utc=now_utc):
            raise ExecutionDisarmed("trading control is disarmed, expired, in maintenance, or kill-switched")
        from forex_ai.journal.integration_repository import load_fill_risk_blockers
        try:
            if self.bound_account_fingerprint is None:
                with session(self.db_path) as con:
                    accounts = tuple(row[0] for row in con.execute(
                        "SELECT DISTINCT account_fingerprint FROM execution_fill_risk_v1"))
            else:
                accounts = (self.bound_account_fingerprint,)
            blockers = tuple(blocker for account in accounts for blocker in
                load_fill_risk_blockers(self.db_path, account_fingerprint=account, downgrade_proven_overruns=True))
        except Exception as exc:
            raise ExecutionDisarmed("ACTUAL_FILL_RISK_PROOF_UNAVAILABLE") from exc
        if blockers:
            raise ExecutionDisarmed(f"ACTUAL_FILL_RISK_RECONCILIATION_REQUIRED:{blockers[0][1]}")
        self._ensure_protection_fences()
        with session(self.db_path) as con:
            fences = con.execute(
                "SELECT f.reason, f.intent_id, i.symbol FROM execution_protection_fences_v1 f "
                "JOIN order_intents_v1 i ON i.intent_id=f.intent_id "
                "WHERE i.state!='CLOSED' AND (? IS NULL OR f.account_fingerprint IN (?, '__unscoped__'))",
                (self.bound_account_fingerprint, self.bound_account_fingerprint)).fetchall()
        # W6/G8 (2026-11-21): the protection fence is per intent/symbol,
        # not account-wide. A fence on another symbol does not block this
        # entry — a new order cannot make an unrelated position lose its
        # SL/TP. The same intent, or any fenced intent on the same symbol,
        # still blocks. With no current-intent context, stay account-wide
        # (fail-closed).
        current_intent = self.repository.get(ignore_intent_id) if ignore_intent_id else None
        current_symbol = current_intent.symbol if current_intent is not None else None
        blocking = [
            row for row in fences
            if ignore_intent_id is None
            or row["intent_id"] == ignore_intent_id
            or (current_symbol is not None and row["symbol"] == current_symbol)
        ]
        if blocking:
            raise ExecutionDisarmed(f"PROTECTION_RECONCILIATION_REQUIRED:{blocking[0]['reason']}")
        if fences and current_intent is not None:
            # Alert: a fence exists, but on another symbol — the entry
            # proceeds. The alert must never block the entry it describes.
            try:
                self._audit_execution_stage(
                    current_intent, "protection_fence", "scoped_out",
                    reason="PROTECTION_FENCE_OTHER_SYMBOL",
                    details={"fenced_intent_id": fences[0]["intent_id"],
                             "fenced_symbol": fences[0]["symbol"],
                             "fenced_reason": fences[0]["reason"]},
                )
            except Exception:
                pass
        unresolved = tuple(
            intent for intent in self.repository.all()
            if intent.intent_id != ignore_intent_id and intent.state in {ExecutionState.SEND_STARTED, ExecutionState.UNKNOWN}
        )
        if unresolved:
            raise ExecutionDisarmed("unresolved execution intent requires reconciliation")

    def _candidate_expiry(self, candidate_id: str) -> datetime:
        if not self.db_path.is_file():
            raise ExecutionDisarmed("strategy journal unavailable")
        with session(self.db_path) as con:
            row = con.execute(
                "SELECT expires_at_utc FROM candidate_decisions WHERE candidate_id=?",
                (candidate_id,),
            ).fetchone()
        if row is None:
            raise ExecutionDisarmed("candidate strategy identity unavailable")
        try:
            expiry = datetime.fromisoformat(row["expires_at_utc"])
        except (TypeError, ValueError) as exc:
            raise ExecutionDisarmed("CANDIDATE_EXPIRY_INVALID") from exc
        if expiry.tzinfo is None:
            raise ExecutionDisarmed("CANDIDATE_EXPIRY_INVALID")
        return expiry

    def _assert_strategy_can_trade(self, candidate_id: str, *, expected_symbol: str | None = None,
                                   now_utc: datetime | None = None,
                                   expected_applied_revision: str | None = None) -> None:
        """Fence the originating instance, not an unrelated canonical sibling."""
        import json
        if not self.db_path.is_file():
            raise ExecutionDisarmed("strategy journal unavailable")
        with session(self.db_path) as con:
            row = con.execute(
                "SELECT strategy_id,strategy_version,symbol,strategy_config_fingerprint,generated_at_utc,payload_json FROM candidate_decisions WHERE candidate_id=?",
                (candidate_id,),
            ).fetchone()
        if row is None:
            raise ExecutionDisarmed("candidate strategy identity unavailable")
        strategy_id = str(row["strategy_id"])
        provider = self.strategy_snapshot
        snapshot = provider() if callable(provider) else provider
        if snapshot is None:
            snapshot = load_strategy_snapshot(allow_last_good=False)
        if expected_applied_revision is not None and snapshot.fingerprint != expected_applied_revision:
            raise ExecutionDisarmed("CAPITAL_POLICY_CHANGED")
        try:
            payload = json.loads(row["payload_json"] or "{}")
            if not isinstance(payload, dict):
                raise ValueError("invalid candidate")
        except (TypeError, ValueError):
            raise ExecutionDisarmed("CANDIDATE_INSTANCE_IDENTITY_INVALID") from None
        instance_id = payload.get("instance_id")
        candidate_fp = str(row["strategy_config_fingerprint"] or "")
        if instance_id is not None:
            if not isinstance(instance_id, str) or instance_id not in snapshot.strategies:
                raise ExecutionDisarmed("strategy missing from active config")
            spec = snapshot.strategies[instance_id]
        else:
            # Schema-4 candidates always carry instance_id; accept a legacy row
            # only when its config fingerprint identifies exactly one instance.
            matches = {s.config.resolved_instance_id: s for s in snapshot.strategies.values()
                       if s.config.fingerprint == candidate_fp}
            if len(matches) != 1:
                raise ExecutionDisarmed("STRATEGY_PARAMETERS_CHANGED")
            instance_id, spec = next(iter(matches.items()))
        if spec.config.version.strategy_id != strategy_id:
            raise ExecutionDisarmed("STRATEGY_INSTANCE_TYPE_MISMATCH")
        if spec.run_mode.value != "trade":
            raise ExecutionDisarmed(f"strategy {instance_id} is in {spec.run_mode.value} mode; execution blocked")
        if not candidate_fp or candidate_fp != spec.config.fingerprint:
            raise ExecutionDisarmed("STRATEGY_PARAMETERS_CHANGED")
        if payload.get("symbol", row["symbol"]) != row["symbol"]:
            raise ExecutionDisarmed("CANDIDATE_SYMBOL_MISMATCH")
        if row["strategy_version"] != spec.config.version.version:
            raise ExecutionDisarmed("CANDIDATE_SCOPE_IDENTITY_MISMATCH")
        reason = entry_scope_reason(
            spec.config, symbol=row["symbol"],
            decision_timeframe=payload.get("decision_timeframe"),
            expected_symbol=expected_symbol if expected_symbol is not None else row["symbol"],
            candidate_canonical=payload.get("canonical_symbol"),
        )
        if reason:
            raise ExecutionDisarmed(reason)
        from forex_ai.strategy.certificates import entry_certificate_status, utc_instant
        status = entry_certificate_status(spec.config, db_path=self.db_path,
            now_utc=now_utc or datetime.now(timezone.utc), path=snapshot.source_path.with_name("strategy-certificates.json"),
            candidate_at=utc_instant(row["generated_at_utc"]))
        if status.reason:
            raise ExecutionDisarmed(status.reason)
        from forex_ai.integration.engine import package_declares
        from forex_ai.macro.entry_deadline import assert_catalyst_current

        if package_declares(spec.config, "pass2_min_confidence"):
            try:
                assert_catalyst_current(
                    self.db_path, candidate_id=candidate_id, opportunity_key=payload.get("opportunity_key", ""),
                    side=payload.get("side", ""), asset=spec.config.symbols[0],
                    max_age_minutes=int(spec.config.parameters.get("max_signal_age_minutes", 120)),
                    now=now_utc or datetime.now(UTC),
                )
            except (ValueError, TypeError, OverflowError) as exc:
                raise ExecutionDisarmed(MACRO_SOURCE_REFUSED) from exc
        # A package may declare its own pre-send provenance guard in the verified
        # ``strategy.py`` module. When it does, the guard must pass: an
        # unimportable or failing guard disarms exactly like an expired one.
        guard = _package_source_guard(spec.config)
        if guard is not None:
            try:
                guard(self.db_path, candidate_id, spec.config, datetime.now(timezone.utc))
            except (ImportError, ValueError, KeyError, TypeError):
                raise ExecutionDisarmed("PACKAGE_SOURCE_UNAVAILABLE_EXPIRED_OR_CHANGED") from None
