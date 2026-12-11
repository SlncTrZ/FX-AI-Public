"""Batch 3 focused tests: positive drain evaluator, explicit migration/archive planner,
and fail-closed certificate rollback safety.
"""
from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
import yaml

from forex_ai.dashboard.package_lifecycle import evaluate_drain_status
from forex_ai.journal.db import initialize
from forex_ai.strategy.certificates import effective_mode_after_rollback
from forex_ai.strategy.package_release import PACKAGE_ROOT, PackageReleaseError
from forex_ai.strategy.package_transition import PROTOCOL, RUNTIME_PROTOCOL, plan_package_migration
from test_p0_package_registry import package, sealed_release
from test_p0_package_release import make_release, registry, write_active
from test_strategy_certificates import env as cert_env

import json as _json

UTC = timezone.utc


def _write_protocol(root: Path) -> None:
    p = root / RUNTIME_PROTOCOL
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(_json.dumps(PROTOCOL), encoding="utf-8")


def test_evaluate_drain_status_fail_closed_and_positive():
    clean_journal = {
        "nonterminal_intents": 0,
        "unknown_intents": 0,
        "unresolved_claims": 0,
        "active_reservations": 0,
        "unresolved_mutations": 0,
        "open_shadow": 0,
    }
    status, reasons = evaluate_drain_status(clean_journal, broker_open_positions=None)
    assert status == "UNVERIFIED"
    assert "POSITIVE_BROKER_DRAIN_UNVERIFIED" in reasons

    status, reasons = evaluate_drain_status(
        {**clean_journal, "unknown_intents": 1}, broker_open_positions=0, broker_pending_orders=0
    )
    assert status == "ACTIVE_EXPOSURE"
    assert "JOURNAL_UNKNOWN_INTENTS_NONZERO" in reasons

    status, reasons = evaluate_drain_status(clean_journal, broker_open_positions=2, broker_pending_orders=0)
    assert status == "ACTIVE_EXPOSURE"
    assert "BROKER_OPEN_POSITIONS_NONZERO" in reasons

    status, reasons = evaluate_drain_status(clean_journal, broker_open_positions=0, broker_pending_orders=0)
    assert status == "DRAINED"
    assert reasons == ()


def _build_sealed_release(root: Path, packages: list[tuple[str, str]]) -> dict[str, str]:
    pins = dict(packages)
    _write_protocol(root)
    sealed_release(root, pins)
    return pins


def test_plan_package_migration_upgrade_and_archive(tmp_path, registry):
    prior_root = tmp_path / "prior" / "release"
    rel_ex, pin_ex = package(prior_root / PACKAGE_ROOT)
    rel_btc, pin_btc = package(prior_root / PACKAGE_ROOT, "M15_BTC", sid="btc_test_package", symbol="BTCUSD")
    prior_pins = _build_sealed_release(prior_root, [(rel_ex, pin_ex), (rel_btc, pin_btc)])
    registry.load_release_packages(prior_root)
    active = tmp_path / "strategy.yaml"
    write_active(active, registry)

    # Target release upgrades example_package (new code hash) and omits btc_test_package (to archive)
    target_root = tmp_path / "target" / "release"
    rel_up, pin_up = package(
        target_root / PACKAGE_ROOT,
        sid="example_package",
        code="# upgraded\n",
    )
    _build_sealed_release(target_root, [(rel_up, pin_up)])

    # Fails without retirement for archived package
    with pytest.raises(PackageReleaseError, match="PACKAGE_TRANSITION_NOT_RETIRED"):
        plan_package_migration(
            active=active,
            prior_root=prior_root,
            target_root=target_root,
            migration_map={"example_package": pin_up, "btc_test_package": "ARCHIVE"},
            drain_receipts={"example_package": "DRAINED", "btc_test_package": "DRAINED"},
        )

    # Retire btc_test_package in active config, then verify drain receipt is required
    raw = yaml.safe_load(active.read_text(encoding="utf-8"))
    raw["lifecycle"] = {
        "inactive_instances": {},
        "retired_packages": {"btc_test_package": prior_pins[next(k for k in prior_pins if "BTC" in k)]},
    }
    active.write_text(yaml.safe_dump(raw), encoding="utf-8")

    with pytest.raises(PackageReleaseError, match="PACKAGE_TRANSITION_DRAIN_REQUIRED"):
        plan_package_migration(
            active=active,
            prior_root=prior_root,
            target_root=target_root,
            migration_map={"example_package": pin_up, "btc_test_package": "ARCHIVE"},
        )

    plan = plan_package_migration(
        active=active,
        prior_root=prior_root,
        target_root=target_root,
        migration_map={"example_package": pin_up, "btc_test_package": "ARCHIVE"},
        drain_receipts={"example_package": "DRAINED", "btc_test_package": "DRAINED"},
    )
    assert plan is not None
    assert plan["state"] == "EXPLICIT_MIGRATION_VALIDATED"
    assert plan["upgraded"][0]["new_pin"] == pin_up
    assert plan["force_shadow_instances"] == ["gold_test"]
    assert plan["archived_tombstones"][0]["status"] == "ARCHIVED_TOMBSTONE"


def test_plan_package_migration_rejects_scope_change(tmp_path, registry):
    prior_root = tmp_path / "prior" / "release"
    rel_ex, pin_ex = package(prior_root / PACKAGE_ROOT)
    _build_sealed_release(prior_root, [(rel_ex, pin_ex)])
    registry.load_release_packages(prior_root)
    active = tmp_path / "strategy.yaml"
    write_active(active, registry)

    target_root = tmp_path / "target" / "release"
    rel_bad, pin_bad = package(
        target_root / PACKAGE_ROOT,
        "M15_EUR",
        sid="example_package",
        symbol="EURUSD",
    )
    _build_sealed_release(target_root, [(rel_bad, pin_bad)])

    with pytest.raises(PackageReleaseError, match="PACKAGE_TRANSITION_SCOPE_MISMATCH"):
        plan_package_migration(
            active=active,
            prior_root=prior_root,
            target_root=target_root,
            migration_map={"example_package": pin_bad},
            drain_receipts={"example_package": "DRAINED"},
        )


def test_effective_mode_after_rollback_enforces_pinned_package_and_scope(cert_env):
    from forex_ai.strategy.config import load_strategy_snapshot

    path, db, _ = cert_env
    cfg = load_strategy_snapshot(path, allow_last_good=False).config_for("unified_pkg_fixture")
    now = datetime.now(UTC)

    # Unpinned rollback -> shadow
    mode, reason = effective_mode_after_rollback(
        replace(cfg, package_fingerprint=None, preset_fingerprint=None), desired_mode="trade", db_path=db, now_utc=now,
    )
    assert mode == "shadow"
    assert reason == "PACKAGE_PIN_REQUIRED"

    # Valid pinned package -> trade
    mode, reason = effective_mode_after_rollback(
        cfg, desired_mode="trade", db_path=db, now_utc=now,
    )
    assert mode == "trade" and reason is None

    # Altered/unverified parameter preset mismatch -> shadow
    rolled_back_cfg = replace(cfg, parameters={**cfg.parameters, "proposed_risk_pct": "0.25"})
    mode, reason = effective_mode_after_rollback(
        rolled_back_cfg, desired_mode="trade", db_path=db, now_utc=now,
    )
    assert mode == "shadow"
    assert reason == "CERTIFICATE_BINDING_MISMATCH"


def test_drain_preview_treats_reconciled_claim_as_terminal(tmp_path):
    import sqlite3
    from forex_ai.dashboard.package_lifecycle import _db_preview
    db = tmp_path / "journal.db"
    initialize(db)
    now = "2026-12-02T00:00:00+00:00"
    with sqlite3.connect(db) as con:
        for cid in ("c1", "c2"):
            con.execute("INSERT INTO candidate_decisions VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                        (cid, "corr", "svc_sid", "1", "cfg", "XAUUSD", "BUY",
                         now, now, "e", "m", "{}"))
        for claim, cid, state in (("cl1", "c1", "RECONCILED"), ("cl2", "c2", "SEND_STARTED")):
            con.execute(
                "INSERT INTO execution_claims_v1(claim_id,account_fingerprint,candidate_id,"
                "intent_id,idempotency_key,worker_id,fence_digest,state,lease_expires_at_utc,"
                "claimed_at_utc,updated_at_utc,payload_json) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                (claim, "acct", cid, f"i-{cid}", f"k-{cid}", "w", "f", state, now, now, now, "{}"))
    counts = _db_preview(db, ("inst",), ("svc_sid",))
    # A reconciled claim is terminal; only the SEND_STARTED claim blocks drain.
    assert counts["unresolved_claims"] == 1
