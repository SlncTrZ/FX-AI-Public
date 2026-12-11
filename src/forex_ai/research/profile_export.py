"""Export immutable Operating Profile & Effective Policy bundle to research (WP5.1, WP5.7).

Preserves exact source/preset/operating/effective provenance hashes and never
inherits certified LAB performance when effective profile differs from certified.
"""
from __future__ import annotations

from typing import Any

from forex_ai.risk.capital_profile import EffectiveCapitalPolicy
from forex_ai.strategy.contracts import fingerprint


def export_operating_profile_bundle(
    effective_policy: EffectiveCapitalPolicy,
    *,
    source_fingerprint: str,
    dataset_id: str,
    cost_model_id: str,
    seed: int,
    authorization_id: str | None = None,
    certified_effective_fingerprint: str | None = None,
) -> dict[str, Any]:
    """Build an immutable, SHA-bound research export from an EffectiveCapitalPolicy."""
    if not source_fingerprint or not dataset_id or not cost_model_id:
        raise ValueError("RESEARCH_EXPORT_PROVENANCE_REQUIRED")
    if isinstance(seed, bool) or not isinstance(seed, int):
        raise ValueError("RESEARCH_EXPORT_SEED_INVALID")

    if certified_effective_fingerprint is None:
        cert_status = "UNCERTIFIED"
    elif certified_effective_fingerprint == effective_policy.fingerprint:
        cert_status = "MATCHED_CERTIFIED"
    else:
        cert_status = "MODIFIED_FROM_CERTIFIED"

    scope = effective_policy.scope
    payload: dict[str, Any] = {
        "schema_version": 1,
        "strategy_id": scope.strategy_id,
        "symbol": scope.symbol,
        "decision_timeframe": scope.decision_timeframe,
        "instance_id": scope.instance_id,
        "account_fingerprint": scope.account_fingerprint,
        "source_fingerprint": source_fingerprint,
        "original_fingerprint": effective_policy.original_fingerprint,
        "operating_fingerprint": effective_policy.operating_fingerprint,
        "limits_fingerprint": getattr(effective_policy, "global_limits_fingerprint", None),
        "effective_fingerprint": effective_policy.fingerprint,
        "effective_parameters": effective_policy.as_dict(),
        "dataset_id": dataset_id,
        "cost_model_id": cost_model_id,
        "seed": seed,
        "authorization_id": authorization_id,
        "certification_status": cert_status,
        "lab_remains_certifier": True,
    }
    payload["bundle_fingerprint"] = fingerprint(payload)
    return payload
