"""AI-STW-01/02: Owner Steward config, scanner ACK, fencing, history and evidence labels.

Wing: learning | Topic: steward_config | Updated: 2026-12-16 23:06
"""
from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import pytest

from forex_ai.dashboard import owner_controls
from forex_ai.dashboard.control import ControlDenied
from forex_ai.journal.db import initialize, log_audit_event
from forex_ai.learning import steward_config as sc
from forex_ai.learning.steward_agent import (
    load_active_steward_advisory,
    run_steward_agent,
)

NOW = datetime(2026, 12, 16, 10, 0, tzinfo=UTC)


@pytest.fixture
def runtime(tmp_path, monkeypatch):
    from forex_ai.runtime import strategy_worker

    db = tmp_path / "journal.db"
    initialize(db)
    active = tmp_path / "strategy.yaml"
    active.write_text("strategies: {}\n", encoding="utf-8")
    config = tmp_path / "steward-config.json"
    monkeypatch.setattr(strategy_worker, "notify_workers", lambda **kw: {
        "candidate_scanner": False, "execution_worker": False,
    })
    return db, active, config


def _preview(db, active, config, mode, revision):
    return sc.apply_steward_config(
        {"operation": "steward_config", "preview": True, "mode": mode, "revision": revision},
        db_path=db, active_path=active, config_path=config,
    )


def _apply(db, active, config, mode, revision, *, verify_ack=True, timeout=0.0,
           verifier=None, preview_fp=None):
    plan = _preview(db, active, config, mode, revision)
    payload = {
        "operation": "steward_config", "preview": False, "mode": mode,
        "revision": revision,
        "preview_fingerprint": preview_fp or plan["preview_fingerprint"],
    }
    return sc.apply_steward_config(
        payload, db_path=db, active_path=active, config_path=config,
        verify_ack=verify_ack, ack_timeout_seconds=timeout, ack_verifier=verifier,
    )


def _ack_verifier(db):
    def verify(config, _path):
        sc.record_steward_config_applied(db, config)
        return True, None

    return verify


def _seed_advisory(db, *, generated, effective="SHADOW_ONLY", configured=None,
                   revision=None, buckets=None, timestamp=None):
    payload = {
        "generated_at_utc": generated.isoformat(),
        "expires_at_utc": (generated + timedelta(hours=6)).isoformat(),
        "configured_mode": configured or effective,
        "effective_mode": effective,
        "steward_config_revision": revision,
        "recent_performance": [],
        "buckets": buckets or [],
    }
    log_audit_event(
        db, event_type="STEWARD_ADVISORY_DECISION", source="steward_agent",
        symbol="PORTFOLIO", payload=payload,
    )
    return payload


def test_default_projection_is_fail_safe_shadow_and_insufficient_evidence(runtime):
    db, _active, config = runtime
    projection = sc.read_steward_projection(db, config_path=config, now_utc=NOW)
    assert projection["config_state"] == "DEFAULT"
    assert projection["default_fail_safe"] == "SHADOW_ONLY"
    assert projection["requested_mode"] == "SHADOW"
    assert projection["effective_mode"] == "SHADOW_ONLY"
    assert projection["effective_label"] == "SHADOW"
    assert projection["evidence"]["state"] == "INSUFFICIENT_EVIDENCE"
    assert projection["evidence"]["ranking_activation_from_fixture_allowed"] is False
    assert projection["evidence"]["real_and_shadow_sources_separated"] is True
    assert projection["history"]["read_only"] is True
    assert projection["scope"] == {
        "ranking_and_shadow_demotion_only": True,
        "intervenes_positions": False,
        "intervenes_risk": False,
    }


def test_preview_cas_apply_shadow_durable_revision_and_audit(runtime):
    db, active, config = runtime
    with pytest.raises(ControlDenied, match="STEWARD_REVISION_CONFLICT") as stale:
        _preview(db, active, config, "SHADOW", "0" * 64)
    assert stale.value.status == 409

    plan = _preview(db, active, config, "SHADOW", sc.DEFAULT_REVISION)
    assert plan["preview"] is True and plan["can_apply"] is True
    assert plan["internal_mode"] == "SHADOW_ONLY"
    assert plan["fail_safe_default"] == "SHADOW_ONLY"
    assert config.exists() is False

    with pytest.raises(ControlDenied, match="STEWARD_PREVIEW_MISMATCH") as mismatch:
        _apply(db, active, config, "SHADOW", sc.DEFAULT_REVISION, preview_fp="bad")
    assert mismatch.value.status == 409
    assert config.exists() is False

    result = _apply(db, active, config, "SHADOW", sc.DEFAULT_REVISION)
    saved = json.loads(config.read_text(encoding="utf-8"))
    assert result["applied_revision"] == saved["revision"]
    assert saved["requested_mode"] == "SHADOW"
    assert saved["previous_revision"] is None
    assert result["requested_mode"] == "SHADOW"
    assert result["requested_internal_mode"] == "SHADOW_ONLY"
    assert result["applied_mode"] == "PENDING"
    assert result["effective_mode"] == "SHADOW_ONLY"
    assert result["scanner_ack"]["state"] == "PENDING"
    assert result["fenced_active_advice_immediately"] is True
    assert result["ack_verified"] is False

    # Stale CAS after the durable revision changed is rejected.
    with pytest.raises(ControlDenied, match="STEWARD_REVISION_CONFLICT"):
        _preview(db, active, config, "SHADOW", sc.DEFAULT_REVISION)

    # Scanner records the matching revision ACK.
    assert sc.record_steward_config_applied(db, sc.read_steward_config(config)) is True
    assert sc.record_steward_config_applied(db, sc.read_steward_config(config)) is False
    projection = sc.read_steward_projection(db, config_path=config, now_utc=NOW)
    assert projection["requested_mode"] == "SHADOW"
    assert projection["applied_mode"] == "SHADOW"
    assert projection["scanner_ack"]["state"] == "ACKNOWLEDGED"
    assert projection["scanner_ack"]["matches_revision"] is True

    audit = _last_audit(db, "OWNER_STEWARD_CONFIG")
    assert audit["revision"] == saved["revision"]
    assert audit["before_mode"] == "SHADOW"
    assert audit["scope"]["intervenes_positions"] is False


def _last_audit(db, event_type):
    import sqlite3

    with sqlite3.connect(db) as con:
        row = con.execute(
            "SELECT payload_json FROM audit_events WHERE event_type=? ORDER BY id DESC LIMIT 1",
            (event_type,),
        ).fetchone()
    assert row is not None
    return json.loads(row[0])


def test_active_is_rejected_on_preview_and_apply_without_mutating_surface(runtime, monkeypatch):
    monkeypatch.delenv("FOREX_AI_STEWARD_MODE", raising=False)
    db, active, config = runtime
    shadow = _apply(db, active, config, "SHADOW", sc.DEFAULT_REVISION)
    shadow_revision = shadow["applied_revision"]
    shadow_bytes = config.read_bytes()

    with pytest.raises(ControlDenied, match="STEWARD_ACTIVE_NOT_ALLOWED") as preview_err:
        _preview(db, active, config, "ACTIVE", shadow_revision)
    assert preview_err.value.status == 400
    assert config.read_bytes() == shadow_bytes

    with pytest.raises(ControlDenied, match="STEWARD_ACTIVE_NOT_ALLOWED") as apply_err:
        sc.apply_steward_config(
            {
                "operation": "steward_config", "preview": False, "mode": "ACTIVE",
                "revision": shadow_revision, "preview_fingerprint": "forged",
            },
            db_path=db, active_path=active, config_path=config,
            verify_ack=False, ack_timeout_seconds=0.0,
        )
    assert apply_err.value.status == 400
    assert config.read_bytes() == shadow_bytes

    with pytest.raises(ControlDenied, match="STEWARD_ACTIVE_NOT_ALLOWED"):
        sc.apply_steward_config(
            {
                "operation": "steward_config", "preview": True,
                "requested_mode": "ACTIVE", "revision": shadow_revision,
            },
            db_path=db, active_path=active, config_path=config,
        )
    assert config.read_bytes() == shadow_bytes
    assert sc.read_steward_config(config)["requested_mode"] == "SHADOW"


def test_switch_to_shadow_fences_old_active_advice_and_late_receipts(runtime, monkeypatch):
    db, active, config = runtime
    monkeypatch.setenv("FOREX_AI_STEWARD_MODE", "RANKING_ACTIVE")
    # Legacy no-config ACTIVE snapshot is active only under explicit env ceiling.
    _seed_advisory(db, generated=NOW, effective="RANKING_ACTIVE", configured="RANKING_ACTIVE")
    assert load_active_steward_advisory(
        db, NOW + timedelta(minutes=5), config_path=config,
    ) is not None

    # Owner applies the durable SHADOW config; legacy active advice is fenced.
    fenced = _apply(db, active, config, "SHADOW", sc.DEFAULT_REVISION)
    assert fenced["effective_mode"] == "SHADOW_ONLY"
    assert fenced["effective_reason"] == "STEWARD_CONFIG_SHADOW"
    assert fenced["fenced_active_advice_immediately"] is True
    assert load_active_steward_advisory(
        db, NOW + timedelta(minutes=6), config_path=config,
    ) is None

    # A late scanner ACK for a superseded ACTIVE revision is ignored.
    log_audit_event(
        db, event_type="STEWARD_CONFIG_APPLIED", source="candidate_scanner",
        entity_id="superseded-active-revision",
        payload={
            "revision": "superseded-active-revision", "requested_mode": "ACTIVE",
            "mode": "RANKING_ACTIVE", "previous_revision": None,
        },
    )
    projection = sc.read_steward_projection(
        db, config_path=config, now_utc=NOW + timedelta(minutes=7),
    )
    assert projection["requested_mode"] == "SHADOW"
    assert projection["effective_mode"] == "SHADOW_ONLY"
    assert projection["scanner_ack"]["matches_revision"] is False
    assert projection["advisory"]["state"] == "FENCED"

    # A late ACTIVE advisory snapshot is also fenced.
    _seed_advisory(
        db, generated=NOW + timedelta(minutes=8), effective="RANKING_ACTIVE",
        configured="RANKING_ACTIVE", revision="superseded-active-revision",
    )
    assert load_active_steward_advisory(
        db, NOW + timedelta(minutes=9), config_path=config,
    ) is None
    late_projection = sc.read_steward_projection(
        db, config_path=config, now_utc=NOW + timedelta(minutes=9),
    )
    assert late_projection["advisory"]["state"] == "FENCED"
    assert late_projection["effective_mode"] == "SHADOW_ONLY"


def test_forged_active_config_fails_closed_and_cannot_activate(runtime, monkeypatch):
    db, _active, config = runtime
    monkeypatch.setenv("FOREX_AI_STEWARD_MODE", "RANKING_ACTIVE")
    body = sc._canonical_revision_body(
        requested_mode="ACTIVE", updated_at_utc=NOW.isoformat(),
        previous_revision=None, actor="test",
    )
    revision = sc._revision_for(body)
    config.write_text(json.dumps({**body, "revision": revision}), encoding="utf-8")

    parsed = sc.read_steward_config(config, db_path=db)
    assert parsed["present"] is True and parsed["valid"] is False
    assert parsed["reason"] == "STEWARD_ACTIVE_OWNER_APPROVAL_MISSING"
    assert parsed["requested_mode"] == "SHADOW" and parsed["mode"] == "SHADOW_ONLY"

    runtime_mode = sc.resolve_runtime_mode(db, config_path=config)
    assert runtime_mode["configured_mode"] == "SHADOW_ONLY"
    assert runtime_mode["effective_mode"] == "SHADOW_ONLY"
    assert runtime_mode["reason"] == "STEWARD_ACTIVE_OWNER_APPROVAL_MISSING"
    assert runtime_mode["config_revision"] is None

    _seed_advisory(db, generated=NOW, effective="RANKING_ACTIVE", configured="RANKING_ACTIVE")
    assert load_active_steward_advisory(db, NOW + timedelta(minutes=1), config_path=config) is None
    snapshot = run_steward_agent(db, mode="RANKING_ACTIVE", now_utc=NOW, config_path=config)
    assert snapshot["configured_mode"] == "SHADOW_ONLY"
    assert snapshot["effective_mode"] == "SHADOW_ONLY"
    assert snapshot["requested_mode"] == "SHADOW"
    assert snapshot["reason"] == "STEWARD_ACTIVE_OWNER_APPROVAL_MISSING"
    assert snapshot["steward_config_revision"] is None

    projection = sc.read_steward_projection(db, config_path=config, now_utc=NOW)
    assert projection["config_state"] == "INVALID"
    assert projection["requested_mode"] == "SHADOW"
    assert projection["applied_mode"] == "PENDING"
    assert projection["effective_mode"] == "SHADOW_ONLY"
    assert projection["effective_reason"] == "STEWARD_ACTIVE_OWNER_APPROVAL_MISSING"
    # The agent wrote a fail-safe SHADOW snapshot after fencing the legacy ACTIVE row.
    assert projection["advisory"]["state"] == "SHADOW_ONLY"

    # Even a hand-built config mapping cannot record an ACTIVE ACK.
    forged_ack = {"present": True, "valid": True, "revision": revision,
                  "requested_mode": "ACTIVE", "mode": "RANKING_ACTIVE"}
    assert sc.record_steward_config_applied(db, forged_ack) is False


def test_legacy_active_snapshot_requires_explicit_env_ceiling(tmp_path, monkeypatch):
    monkeypatch.delenv("FOREX_AI_STEWARD_MODE", raising=False)
    db = tmp_path / "journal.db"
    initialize(db)
    missing = tmp_path / "steward-config.json"
    _seed_advisory(db, generated=NOW, effective="RANKING_ACTIVE", configured="RANKING_ACTIVE")
    assert load_active_steward_advisory(
        db, NOW + timedelta(minutes=5), config_path=missing,
    ) is None
    fenced = sc.read_steward_projection(
        db, config_path=missing, now_utc=NOW + timedelta(minutes=5),
    )
    assert fenced["config_state"] == "DEFAULT"
    assert fenced["effective_mode"] == "SHADOW_ONLY"
    assert fenced["advisory"]["state"] == "FENCED"

    monkeypatch.setenv("FOREX_AI_STEWARD_MODE", "RANKING_ACTIVE")
    assert load_active_steward_advisory(
        db, NOW + timedelta(minutes=5), config_path=missing,
    ) is not None
    projection = sc.read_steward_projection(
        db, config_path=missing, now_utc=NOW + timedelta(minutes=5),
    )
    assert projection["config_state"] == "DEFAULT"
    assert projection["effective_mode"] == "RANKING_ACTIVE"
    assert projection["advisory"]["state"] == "RANKING_ACTIVE"
    assert load_active_steward_advisory(
        db, NOW + timedelta(hours=6), config_path=missing,
    ) is None


def test_legacy_env_active_requires_ceiling_and_cli_snapshot_fenced_without_env(
    tmp_path, monkeypatch,
):
    db = tmp_path / "journal.db"
    initialize(db)
    missing = tmp_path / "steward-config.json"
    monkeypatch.setenv("FOREX_AI_STEWARD_MODE", "RANKING_ACTIVE")
    resolved = sc.resolve_runtime_mode(db, config_path=missing)
    assert resolved["configured_mode"] == "RANKING_ACTIVE"
    assert resolved["effective_mode"] == "RANKING_ACTIVE"
    assert resolved["requested_mode"] == "ACTIVE"
    assert resolved["reason"] is None

    snapshot = run_steward_agent(db, now_utc=NOW, config_path=missing)
    assert snapshot["configured_mode"] == "RANKING_ACTIVE"
    assert snapshot["effective_mode"] == "RANKING_ACTIVE"
    assert snapshot["steward_config_revision"] is None
    assert load_active_steward_advisory(
        db, NOW + timedelta(hours=1), config_path=missing,
    ) is not None

    monkeypatch.delenv("FOREX_AI_STEWARD_MODE", raising=False)
    assert load_active_steward_advisory(
        db, NOW + timedelta(hours=1), config_path=missing,
    ) is None
    later = NOW + timedelta(hours=7)
    cli_snapshot = run_steward_agent(
        db, mode="RANKING_ACTIVE", now_utc=later, config_path=missing,
    )
    assert cli_snapshot["configured_mode"] == "RANKING_ACTIVE"
    assert cli_snapshot["effective_mode"] == "RANKING_ACTIVE"
    # No env ceiling means the CLI-generated active snapshot is fenced.
    assert load_active_steward_advisory(
        db, later + timedelta(minutes=5), config_path=missing,
    ) is None


def test_invalid_or_tampered_config_fails_closed_to_shadow(runtime):
    db, _active, config = runtime
    config.write_text("{not json", encoding="utf-8")
    assert sc.read_steward_config(config)["valid"] is False
    projection = sc.read_steward_projection(db, config_path=config, now_utc=NOW)
    assert projection["config_state"] == "INVALID"
    assert projection["effective_mode"] == "SHADOW_ONLY"
    assert projection["effective_reason"] == "STEWARD_CONFIG_INVALID"
    with pytest.raises(ControlDenied, match="STEWARD_CONFIG_INVALID"):
        _preview(db, _active, config, "SHADOW", sc.DEFAULT_REVISION)

    body = sc._canonical_revision_body(
        requested_mode="ACTIVE", updated_at_utc=NOW.isoformat(),
        previous_revision=None, actor="test",
    )
    config.write_text(json.dumps({
        **body, "revision": "f" * 64,
    }), encoding="utf-8")
    assert sc.read_steward_config(config)["reason"] == "STEWARD_CONFIG_HASH_MISMATCH"
    assert sc.resolve_runtime_mode(db, config_path=config)["effective_mode"] == "SHADOW_ONLY"


def test_history_is_read_only_paginated_and_reports_required_fields(runtime):
    db, _active, _config = runtime
    buckets = [
        {
            "symbol": "EURUSD", "strategy_id": "alpha", "regime": "TREND",
            "session": "LONDON", "total_samples": 8, "real_count": 3,
            "shadow_count": 5, "priority_delta": -12.5, "shadow_first": True,
        },
        {
            "symbol": "XAUUSD", "strategy_id": "beta", "regime": "RANGE",
            "session": "ASIA", "total_samples": 5, "real_count": 0,
            "shadow_count": 5, "priority_delta": 6.0, "shadow_first": False,
        },
    ]
    _seed_advisory(db, generated=NOW, effective="RANKING_ACTIVE",
                   configured="RANKING_ACTIVE", buckets=buckets)
    _seed_advisory(db, generated=NOW + timedelta(hours=1), effective="SHADOW_ONLY",
                   configured="SHADOW_ONLY", buckets=[buckets[0]])

    before = db.read_bytes()
    history = sc.read_steward_history(db, page=1, page_size=1)
    assert history["read_only"] is True
    assert history["total"] == 3 and history["pages"] == 3
    assert len(history["items"]) == 1
    second = sc.read_steward_history(db, page=2, page_size=1)
    assert second["items"][0]["at_utc"] <= history["items"][0]["at_utc"]
    assert db.read_bytes() == before

    full = sc.read_steward_history(db, page=1, page_size=10)
    first = full["items"][0]
    assert first["strategy_id"] == "alpha"
    assert first["regime"] == "TREND" and first["session"] == "LONDON"
    assert first["evidence_count"] == 8
    assert first["evidence_origin"] == {
        "real": 3, "shadow": 5, "sufficient_for_ranking": True,
    }
    assert first["recommendation"] == "SHADOW_FIRST"
    assert first["reason"] == "NEGATIVE_STRUCTURAL_EXPECTANCY"
    assert first["admission_change"] == "NOT_APPLIED_SHADOW_ONLY"
    assert first["applied"] is False
    # The active snapshot preserves applied admission change for the same bucket.
    active_item = next(i for i in full["items"] if i["at_utc"].startswith(NOW.isoformat()))
    assert active_item["admission_change"] == "SHADOW_DEMOTION"
    assert active_item["applied"] is True
    assert "at_utc" in first and first["at_utc"].endswith("+00:00")

    with pytest.raises(ValueError, match="INVALID_STEWARD_HISTORY_PAGE"):
        sc.read_steward_history(db, page=0)
    with pytest.raises(ValueError, match="INVALID_STEWARD_HISTORY_PAGE_SIZE"):
        sc.read_steward_history(db, page_size=101)


def test_owner_instance_config_dispatches_steward_preview_and_apply(runtime):
    db, active, config = runtime
    plan = owner_controls.apply_instance_config(
        {
            "operation": "steward_config", "preview": True, "mode": "SHADOW",
            "revision": sc.DEFAULT_REVISION,
        },
        db_path=db, path=active, verify_ack=True,
    )
    assert plan["preview"] is True and plan["operation"] == "steward_config"
    result = owner_controls.apply_instance_config(
        {
            "operation": "steward_config", "preview": False, "mode": "SHADOW",
            "revision": sc.DEFAULT_REVISION,
            "preview_fingerprint": plan["preview_fingerprint"],
        },
        db_path=db, path=active, verify_ack=True,
    )
    assert result["applied_revision"] == sc.read_steward_config(config)["revision"]
    assert result["fenced_active_advice_immediately"] is True

    from scripts import lan_gateway, owner_gateway

    route = "/api/owner/steward-config"
    assert route in owner_gateway.OWNER_SETUP_READ
    assert route not in owner_gateway.READ_ROUTES
    assert route not in owner_gateway.CONTROL_ROUTES
    assert route not in lan_gateway.READ_API
    assert not lan_gateway.allowed_route("GET", route)
    assert not lan_gateway.allowed_route("POST", route)


def test_exec10_virtual_only_labels_and_steward_evidence_source_separation():
    from forex_ai.research.shadow_comparison import compare_shadow_cohorts

    report = compare_shadow_cohorts([
        {"status": "CLOSED", "simulated_pnl": "1", "managed_admitted": True,
         "source": "shadow_simulation"},
    ])
    assert report["execution_scope"] == "VIRTUAL_SHADOW_ONLY"
    assert report["broker_outcomes_included"] is False
    assert report["baseline_all"]["execution_scope"] == "VIRTUAL_SHADOW_ONLY"
    assert report["baseline_all"]["broker_outcomes_included"] is False
    with pytest.raises(ValueError, match="SHADOW_CANNOT_MIX_LIVE_PNL"):
        compare_shadow_cohorts([
            {"status": "CLOSED", "simulated_pnl": "1", "source": "broker_live"},
        ])
