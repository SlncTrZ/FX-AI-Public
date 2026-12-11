"""Contract tests: Mei01 C2 cannot self-certify, fail-closed audit preflight."""
from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
from research_audit_gate import audit_verdict_gate, main  # noqa: E402


def policy():
    # Synthetic validator input, not an operator policy or approval document.
    return {"schema_version": 1, "status": "ACTIVE", "subject": "Mei01",
            "aliases": ["mei_01", "MEI_01"]}


def valid_manifest():
    return {
        "schema_version": 1,
        "author_id": "mei_01",
        "research_owner_id": "Mei_01",
        "reviewer_id": "independent_auditor",
        "verdict": "PASS",
        "review_attestation_reference": "research/independent-review.json",
        "evidence": {
            "source_sha256": "a" * 64,
            "config_sha256": "b" * 64,
            "dataset_sha256": "c" * 64,
            "run_id": "revalidation-20261106",
            "ledger_reference": "evidence/trades.jsonl",
            "test_reference": "evidence/test-output.txt",
            "cost_model": "broker-cost-model-v1",
            "validation_design": "chronological-purged-holdout",
        },
    }


def test_mei01_cannot_sign_pass_even_with_evidence():
    m = valid_manifest()
    m["reviewer_id"] = "MEI_01"
    ok, reasons = audit_verdict_gate(m, policy())
    assert not ok
    assert any("C2 subject" in reason for reason in reasons)


def test_mei01_draft_unverified_allowed():
    m = valid_manifest()
    m["reviewer_id"] = "mei01"
    m["verdict"] = "UNVERIFIED"
    ok, reasons = audit_verdict_gate(m, policy())
    assert ok and not reasons


def test_no_self_review_for_any_subject():
    m = valid_manifest()
    m["author_id"] = "analyst"
    m["research_owner_id"] = "analyst"
    m["reviewer_id"] = "analyst"
    assert not audit_verdict_gate(m, policy())[0]


def test_manifest_absent_evidence_rejected():
    m = valid_manifest()
    m.pop("evidence")
    assert not audit_verdict_gate(m, policy())[0]


def test_missing_independent_attestation_rejected():
    m = valid_manifest()
    del m["review_attestation_reference"]
    assert not audit_verdict_gate(m, policy())[0]


def test_independent_pass_metadata_preflight():
    assert audit_verdict_gate(valid_manifest(), policy()) == (True, ())


def test_inactive_policy_fail_closed():
    p = policy()
    p["status"] = "INACTIVE"
    assert not audit_verdict_gate(valid_manifest(), p)[0]


def test_unknown_verdict_and_missing_owner_rejected():
    m = valid_manifest()
    m["verdict"] = "PERFECT"
    m["research_owner_id"] = ""
    assert not audit_verdict_gate(m, policy())[0]


def test_cli_missing_manifest_fail_closed(tmp_path, capsys):
    assert main(["--manifest", str(tmp_path / "not-found.json")]) == 2
    assert "DENIED" in capsys.readouterr().err


def test_cli_explicit_policy(tmp_path, capsys):
    m = valid_manifest()
    m["reviewer_id"] = "Mei01"
    manifest = tmp_path / "audit.json"
    manifest.write_text(json.dumps(m), encoding="utf-8")
    explicit_policy = tmp_path / "synthetic-policy.json"
    explicit_policy.write_text(json.dumps(policy()), encoding="utf-8")
    assert main(["--manifest", str(manifest), "--policy", str(explicit_policy)]) == 1
    assert "C2 subject" in capsys.readouterr().err
