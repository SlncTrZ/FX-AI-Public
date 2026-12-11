"""Fail-closed, read-only research audit sign-off preflight (not an IAM/RBAC enforcement layer).

Usage:
    python scripts/research_audit_gate.py --manifest path/to/review.json
    python scripts/research_audit_gate.py --manifest ... --policy ...  # testing

A PASS manifest without independent reviewer and evidence is always rejected. C2
subjects cannot act as the signatory for terminal positive audit verdicts.
No trade, deployment, or files are mutated by this command.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from typing import Any, Mapping

PROJECT_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_POLICY = PROJECT_ROOT / "_private/handoffs/2026-11-06_MEI01_C2_POLICY.json"
VERIFIED_VERDICTS = frozenset(
    {"PASS", "AUDIT_PASS", "VERIFIED", "RESEARCH_VERIFIED", "PRODUCTION_READY", "RELEASE_READY"}
)
ALLOWED_VERDICTS = VERIFIED_VERDICTS | frozenset(
    {"UNVERIFIED", "PENDING_INDEPENDENT_REVIEW", "FAIL", "BLOCKED", "UNKNOWN"}
)
REQUIRED_EVIDENCE = (
    "source_sha256", "config_sha256", "dataset_sha256", "run_id",
    "ledger_reference", "test_reference", "cost_model", "validation_design",
)


def normalize(value: object) -> str:
    return re.sub(r"[^a-z0-9]", "", str(value or "").casefold())


def audit_verdict_gate(
    manifest: Mapping[str, Any],
    policy: Mapping[str, Any],
) -> tuple[bool, tuple[str, ...]]:
    """Pure validation; NO external identity attestation or file side effects."""
    reasons: list[str] = []
    if manifest.get("schema_version") != 1:
        reasons.append("unsupported manifest schema")
    if policy.get("schema_version") != 1 or policy.get("status") != "ACTIVE":
        reasons.append("C2 policy missing/invalid/inactive: fail closed")
    verdict = str(manifest.get("verdict", "")).upper().strip()
    if verdict not in ALLOWED_VERDICTS:
        reasons.append("unknown or missing verdict")

    author = normalize(manifest.get("author_id"))
    owner = normalize(manifest.get("research_owner_id"))
    reviewer = normalize(manifest.get("reviewer_id"))
    restricted = {normalize(x) for x in policy.get("aliases", ())}
    restricted.add(normalize(policy.get("subject")))
    if not author or not owner:
        reasons.append("author_id and research_owner_id are required")

    if verdict in VERIFIED_VERDICTS:
        if not reviewer:
            reasons.append("independent reviewer_id required")
        if reviewer in restricted:
            reasons.append("C2 subject Mei01 may not sign a positive audit verdict")
        if reviewer == owner or reviewer == author:
            reasons.append("self-review is prohibited")
        evidence = manifest.get("evidence")
        if not isinstance(evidence, dict):
            reasons.append("evidence object required")
        else:
            for key in REQUIRED_EVIDENCE:
                if not isinstance(evidence.get(key), str) or not evidence[key].strip():
                    reasons.append(f"evidence.{key} required")
            for key in ("source_sha256", "config_sha256", "dataset_sha256"):
                value = evidence.get(key, "")
                if value and not re.fullmatch(r"[a-fA-F0-9]{64}", value):
                    reasons.append(f"evidence.{key} must be SHA-256")
            # This is a metadata-only audit gate. A separate trusted reviewer
            # must actually verify files, hashes, signatures, ledger and identity.
            if not manifest.get("review_attestation_reference"):
                reasons.append("independent review attestation reference required")
    return not reasons, tuple(reasons)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", required=True, type=Path)
    parser.add_argument("--policy", default=DEFAULT_POLICY, type=Path)
    args = parser.parse_args(argv)
    try:
        manifest = json.loads(args.manifest.read_text(encoding="utf-8"))
        policy = json.loads(args.policy.read_text(encoding="utf-8"))
        if not isinstance(manifest, dict) or not isinstance(policy, dict):
            raise ValueError("manifest and policy must be objects")
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        print(f"DENIED: unable to validate audit manifest/policy: {type(exc).__name__}", file=sys.stderr)
        return 2
    allowed, reasons = audit_verdict_gate(manifest, policy)
    if allowed:
        print("PREFLIGHT OK (metadata only; not a signed authorization)")
        return 0
    for reason in reasons:
        print(f"DENIED: {reason}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
