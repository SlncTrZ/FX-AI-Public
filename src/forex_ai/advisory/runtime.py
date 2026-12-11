"""Advisory Runtime — lineage-bound cache, budget/circuit guards, and append-only audit telemetry.
Updated: 2026-11-10 14:50.
"""
from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Protocol, Sequence

from forex_ai.advisory.registry import AUTHORITY_MODE
from forex_ai.intelligence.sanitization import sanitize_context
from forex_ai.strategy.contracts import CandidateEnvelope

from .models import AdvisoryStatus, ProviderResult
from .provider import (
    AdvisoryProvider,
    BudgetPolicy,
    BudgetState,
    CircuitBreaker,
    CircuitBreakerPolicy,
    request_fingerprint,
)

UTC = timezone.utc


class BudgetStore(Protocol):
    def load(self, *, now_utc: datetime) -> BudgetState: ...
    def save(self, state: BudgetState, *, now_utc: datetime) -> None: ...
    def try_claim(
        self, policy: BudgetPolicy, *, calls: int, tokens: int, cost: float, now_utc: datetime
    ) -> BudgetState | None: ...
    def adjust(
        self, *, calls: int = 0, tokens: int = 0, cost: float = 0.0, now_utc: datetime
    ) -> BudgetState: ...


@dataclass(frozen=True)
class AdvisoryRuntimePolicy:
    budget: BudgetPolicy
    cache_ttl_seconds: int = 300
    circuit_breaker: CircuitBreakerPolicy = CircuitBreakerPolicy()
    max_batch_candidates: int = 16


@dataclass
class _CacheEntry:
    expires_at_utc: datetime
    results: tuple[ProviderResult, ...]


@dataclass
class AdvisoryRuntime:
    provider: AdvisoryProvider
    provider_model_id: str
    policy: AdvisoryRuntimePolicy
    budget_state: BudgetState = field(default_factory=BudgetState)
    budget_store: BudgetStore | None = None
    endpoint_digest: str = ""
    model_revision: str = ""
    protocol: str = ""
    audit_db_path: Path | str | None = None
    circuit: CircuitBreaker = field(init=False)
    cache: dict[str, _CacheEntry] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self.circuit = CircuitBreaker(self.policy.circuit_breaker)

    def _unavailable(self, count: int, *, reason: str) -> tuple[ProviderResult, ...]:
        return tuple(
            ProviderResult(
                status=AdvisoryStatus.UNAVAILABLE,
                evidence=None,
                model_fingerprint=self.provider_model_id,
                error=reason,
            )
            for _ in range(count)
        )

    def _record_assessments(
        self,
        *,
        candidates: tuple[CandidateEnvelope, ...],
        results: tuple[ProviderResult, ...],
        config_fingerprint: str,
        cache_key: str,
        cache_hit: bool,
        cutoff_key: str,
        now_utc: datetime,
    ) -> None:
        if self.audit_db_path is None:
            return
        db_path = Path(self.audit_db_path)
        ts = now_utc.astimezone(UTC).isoformat(timespec="microseconds")
        epoch_ms = int(now_utc.astimezone(UTC).timestamp() * 1000)
        with closing(sqlite3.connect(db_path)) as con:
            for cand, res in zip(candidates, results):
                reason = res.error or (res.evidence.reason_code if res.evidence else "ADVISORY_OBSERVED")
                payload = sanitize_context({
                    "schema_version": "advisory-assessment-v1",
                    "authority": AUTHORITY_MODE,
                    "candidate_id": cand.candidate_id,
                    "correlation_id": cand.correlation_id,
                    "symbol": cand.symbol,
                    "status": res.status.value,
                    "suggested_action": res.suggested_action.value,
                    "suggested_multiplier": res.suggested_multiplier,
                    "reason_code": reason,
                    "evidence_id": res.evidence.evidence_id if res.evidence else None,
                    "model_fingerprint": res.model_fingerprint or self.provider_model_id,
                    "model_revision": self.model_revision,
                    "endpoint_digest": self.endpoint_digest,
                    "protocol": self.protocol,
                    "config_fingerprint": config_fingerprint,
                    "cache_key": cache_key,
                    "cache_hit": cache_hit,
                    "cutoff_utc": cutoff_key,
                    "assessed_at_utc": ts,
                })
                con.execute(
                    """INSERT INTO audit_events(
                        timestamp_utc,epoch_ms,correlation_id,event_type,source,symbol,entity_id,market_time_msc,payload_json
                    ) VALUES(?,?,?,?,?,?,?,?,?)""",
                    (
                        ts,
                        epoch_ms,
                        cand.correlation_id,
                        "ADVISORY_DECISION_ASSESSMENT",
                        "advisory_runtime",
                        cand.symbol,
                        cand.candidate_id,
                        cand.market_time_msc,
                        json.dumps(payload, ensure_ascii=False, sort_keys=True),
                    ),
                )
            con.commit()

    def _release_claim(self, *, tokens: int, cost: float, now_utc: datetime) -> None:
        """Refund an atomic budget claim after a failed provider call.

        Preserves the pre-F07 semantics where a provider error or a
        cardinality mismatch consumed no budget. Only called when a claim
        was actually made (try_claim path). Falls back to load/mutate/save
        for a store that offers try_claim without adjust.
        """
        if self.budget_store is None:
            return
        adjust = getattr(self.budget_store, "adjust", None)
        if adjust is not None:
            self.budget_state = adjust(calls=-1, tokens=-tokens, cost=-cost, now_utc=now_utc)
        else:
            self.budget_state = self.budget_store.load(now_utc=now_utc)
            self.budget_state.calls = max(0, self.budget_state.calls - 1)
            self.budget_state.tokens = max(0, self.budget_state.tokens - tokens)
            self.budget_state.cost = max(0.0, self.budget_state.cost - cost)
            self.budget_store.save(self.budget_state, now_utc=now_utc)

    def review_batch(
        self,
        candidates: Sequence[CandidateEnvelope],
        *,
        macro_context: object,
        macro_cache_key: str,
        now_utc: datetime,
        config_fingerprint: str,
        estimated_tokens: int,
        estimated_cost: float,
        cutoff_utc: datetime | str | None = None,
    ) -> tuple[ProviderResult, ...]:
        rows = tuple(candidates)
        if not rows:
            return ()
        cutoff_value = (
            cutoff_utc
            if cutoff_utc is not None
            else max((c.generated_at_utc for c in rows), default=now_utc)
        )
        cutoff_key = (
            cutoff_value.astimezone(UTC).isoformat(timespec="microseconds")
            if isinstance(cutoff_value, datetime)
            else str(cutoff_value)
        )
        key = request_fingerprint(
            candidate_ids=tuple(candidate.candidate_id for candidate in rows),
            macro_cache_key=macro_cache_key,
            provider_id=self.provider.provider_id,
            model_id=self.provider_model_id,
            config=config_fingerprint,
            endpoint_digest=self.endpoint_digest,
            model_revision=self.model_revision,
            cutoff_utc=cutoff_key,
            protocol=self.protocol,
        )
        if len(rows) > self.policy.max_batch_candidates:
            results = self._unavailable(len(rows), reason="ADVISORY_BATCH_LIMIT")
            self._record_assessments(
                candidates=rows,
                results=results,
                config_fingerprint=config_fingerprint,
                cache_key=key,
                cache_hit=False,
                cutoff_key=cutoff_key,
                now_utc=now_utc,
            )
            return results
        cached = self.cache.get(key)
        if cached and now_utc < cached.expires_at_utc:
            self._record_assessments(
                candidates=rows,
                results=cached.results,
                config_fingerprint=config_fingerprint,
                cache_key=key,
                cache_hit=True,
                cutoff_key=cutoff_key,
                now_utc=now_utc,
            )
            return cached.results
        if not self.circuit.available(now_utc):
            results = self._unavailable(len(rows), reason="ADVISORY_CIRCUIT_OPEN")
            self._record_assessments(
                candidates=rows,
                results=results,
                config_fingerprint=config_fingerprint,
                cache_key=key,
                cache_hit=False,
                cutoff_key=cutoff_key,
                now_utc=now_utc,
            )
            return results
        estimated_tokens = max(estimated_tokens, 0)
        estimated_cost = max(estimated_cost, 0.0)
        claimed = False
        admitted = True
        if self.budget_store is not None:
            claim = getattr(self.budget_store, "try_claim", None)
            if claim is not None:
                # F07 atomic claim: admission + consume happen inside one
                # BEGIN IMMEDIATE transaction in the store. A second runtime
                # sharing this DB sees the claimed row and is denied before
                # it can call the provider. On provider failure the claim is
                # released below, so a failed call burns no budget.
                claimed_state = claim(
                    self.policy.budget,
                    calls=1,
                    tokens=estimated_tokens,
                    cost=estimated_cost,
                    now_utc=now_utc,
                )
                if claimed_state is None:
                    admitted = False
                else:
                    self.budget_state = claimed_state
                    claimed = True
            else:
                self.budget_state = self.budget_store.load(now_utc=now_utc)
                admitted = self.budget_state.can_consume(
                    self.policy.budget,
                    calls=1,
                    tokens=estimated_tokens,
                    cost=estimated_cost,
                )
        else:
            admitted = self.budget_state.can_consume(
                self.policy.budget,
                calls=1,
                tokens=estimated_tokens,
                cost=estimated_cost,
            )
        if not admitted:
            results = self._unavailable(len(rows), reason="ADVISORY_BUDGET_EXHAUSTED")
            self._record_assessments(
                candidates=rows,
                results=results,
                config_fingerprint=config_fingerprint,
                cache_key=key,
                cache_hit=False,
                cutoff_key=cutoff_key,
                now_utc=now_utc,
            )
            return results
        try:
            results = tuple(self.provider.review(rows, macro_context, now_utc))
        except Exception as exc:
            if claimed:
                self._release_claim(tokens=estimated_tokens, cost=estimated_cost, now_utc=now_utc)
            self.circuit.record_failure(now_utc)
            results = self._unavailable(len(rows), reason=f"ADVISORY_PROVIDER_ERROR:{type(exc).__name__}")
            self._record_assessments(
                candidates=rows,
                results=results,
                config_fingerprint=config_fingerprint,
                cache_key=key,
                cache_hit=False,
                cutoff_key=cutoff_key,
                now_utc=now_utc,
            )
            return results
        if len(results) != len(rows):
            if claimed:
                self._release_claim(tokens=estimated_tokens, cost=estimated_cost, now_utc=now_utc)
            self.circuit.record_failure(now_utc)
            results = self._unavailable(len(rows), reason="ADVISORY_PROVIDER_CARDINALITY")
            self._record_assessments(
                candidates=rows,
                results=results,
                config_fingerprint=config_fingerprint,
                cache_key=key,
                cache_hit=False,
                cutoff_key=cutoff_key,
                now_utc=now_utc,
            )
            return results
        actual_cost = sum(max(result.cost, 0.0) for result in results)
        if claimed:
            # Calls + estimated tokens/cost were already claimed atomically
            # before the provider call; settle only the actual-vs-estimated
            # cost delta (cost is charged at actual, as before).
            delta = actual_cost - estimated_cost
            if delta:
                self.budget_state = self.budget_store.adjust(cost=delta, now_utc=now_utc)
        else:
            self.budget_state.consume(calls=1, tokens=estimated_tokens, cost=actual_cost)
            if self.budget_store is not None:
                self.budget_store.save(self.budget_state, now_utc=now_utc)
        if all(result.status == AdvisoryStatus.AVAILABLE for result in results):
            self.circuit.record_success()
        else:
            self.circuit.record_failure(now_utc)
        self.cache[key] = _CacheEntry(
            expires_at_utc=now_utc + timedelta(seconds=self.policy.cache_ttl_seconds),
            results=results,
        )
        self._record_assessments(
            candidates=rows,
            results=results,
            config_fingerprint=config_fingerprint,
            cache_key=key,
            cache_hit=False,
            cutoff_key=cutoff_key,
            now_utc=now_utc,
        )
        return results
