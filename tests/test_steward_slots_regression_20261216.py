"""AI-STW-01/AI-STR-17 regressions: receipt fencing and M5/M15 slot capacity.

Wing: learning | Topic: steward_slots_regression | Updated: 2026-12-16 23:06
"""

from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from forex_ai.dashboard.control import ControlDenied
from forex_ai.journal.db import initialize, log_audit_event
from forex_ai.learning import steward_config as sc
from forex_ai.learning.steward_agent import (
    load_active_steward_advisory,
    run_steward_agent,
)
from forex_ai.research.models.dynamic_spread import DynamicSpreadModel
from forex_ai.research.models.slippage_impact import SlippageModel
from forex_ai.research.realistic_engine import RealisticEventEngine
from forex_ai.risk.portfolio_arbiter import (
    PortfolioArbiter,
    PortfolioArbiterPolicy,
    PortfolioCandidate,
    UnknownCorrelationPolicy,
)
from forex_ai.strategy.contracts import (
    CandidateEnvelope,
    Candle,
    DecisionEvidence,
    MarketSnapshot,
    StrategyConfig,
    StrategyResult,
    StrategyVersion,
    TimeframeSnapshot,
)

D = Decimal
NOW = datetime(2026, 12, 16, 10, 0, tzinfo=UTC)
TF_DELTA = {"M5": timedelta(minutes=5), "M15": timedelta(minutes=15)}


@pytest.fixture
def runtime(tmp_path, monkeypatch):
    from forex_ai.runtime import strategy_worker

    db = tmp_path / "journal.db"
    initialize(db)
    active = tmp_path / "strategy.yaml"
    active.write_text("strategies: {}\n", encoding="utf-8")
    config = tmp_path / "steward-config.json"
    monkeypatch.setattr(
        strategy_worker,
        "notify_workers",
        lambda **kw: {
            "candidate_scanner": False,
            "execution_worker": False,
        },
    )
    return db, active, config


def _apply_shadow(db, active, config, revision):
    plan = sc.apply_steward_config(
        {
            "operation": "steward_config",
            "preview": True,
            "mode": "SHADOW",
            "revision": revision,
        },
        db_path=db,
        active_path=active,
        config_path=config,
    )
    return sc.apply_steward_config(
        {
            "operation": "steward_config",
            "preview": False,
            "mode": "SHADOW",
            "revision": revision,
            "preview_fingerprint": plan["preview_fingerprint"],
        },
        db_path=db,
        active_path=active,
        config_path=config,
        verify_ack=False,
        ack_timeout_seconds=0.0,
    )


def _seed_ack(db, revision, *, requested_mode="SHADOW", mode="SHADOW_ONLY"):
    log_audit_event(
        db,
        event_type=sc.ACK_EVENT,
        source=sc.SCANNER_SOURCE,
        entity_id=revision,
        payload={
            "revision": revision,
            "requested_mode": requested_mode,
            "mode": mode,
            "previous_revision": None,
        },
    )


def _seed_advisory(
    db,
    *,
    generated,
    effective,
    configured,
    revision,
    expires_hours=6,
):
    payload = {
        "generated_at_utc": generated.isoformat(),
        "expires_at_utc": (generated + timedelta(hours=expires_hours)).isoformat(),
        "configured_mode": configured,
        "effective_mode": effective,
        "steward_config_revision": revision,
        "recent_performance": [],
        "buckets": [],
    }
    log_audit_event(
        db,
        event_type="STEWARD_ADVISORY_DECISION",
        source="steward_agent",
        symbol="PORTFOLIO",
        payload=payload,
    )
    return payload


def _seed_real_outcomes(
    db,
    *,
    count=5,
    now=NOW,
    start_index=0,
    account="acct-synthetic",
    instance="inst-synthetic",
    config_fp="cfg-synthetic",
):
    """Synthetic offline broker-reconciled, account/instance/config scoped rows."""
    for offset in range(count):
        index = start_index + offset
        candidate_id = f"real-{index}"
        intent_id = f"intent-{index}"
        generated = now - timedelta(days=2) + timedelta(minutes=index)
        closed = now - timedelta(days=1) + timedelta(minutes=index)
        with sqlite3.connect(db) as con:
            con.execute(
                "INSERT INTO candidate_decisions("
                "candidate_id,correlation_id,strategy_id,strategy_version,"
                "strategy_config_fingerprint,symbol,side,generated_at_utc,"
                "expires_at_utc,evidence_hash,market_snapshot_fingerprint,payload_json"
                ") VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    candidate_id, f"corr-{index}", "alpha", "1.0.0", config_fp,
                    "EURUSD", "BUY", generated.isoformat(),
                    (generated + timedelta(hours=1)).isoformat(), "evidence",
                    "market", json.dumps({"instance_id": instance}),
                ),
            )
            con.execute(
                "INSERT INTO order_intents_v1("
                "intent_id,candidate_id,idempotency_key,symbol,side,volume,entry,"
                "stop_loss,take_profit,state,created_at_utc,broker_order_ticket,"
                "broker_position_ticket,filled_volume,last_reason,updated_at_utc"
                ") VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    intent_id, candidate_id, f"key-{index}", "EURUSD", "BUY",
                    "0.1", "1.0", "0.9", "1.2", "CLOSED", generated.isoformat(),
                    None, None, "0.1", None, closed.isoformat(),
                ),
            )
            con.execute(
                "INSERT INTO execution_fill_risk_dispatch_v1("
                "account_fingerprint,intent_id,reservation_id,timestamp_utc,"
                "approved_loss,risk_result_json) VALUES(?,?,?,?,?,?)",
                (
                    account, intent_id, f"res-{index}", generated.isoformat(),
                    "100", "{}",
                ),
            )
            con.execute(
                "INSERT INTO trade_closures_v1("
                "intent_id,requested_at_utc,exit_reason,request_sha256,"
                "response_sha256,outcome_class,broker_retcode,closed_at_utc,"
                "final_pnl,payload_json) VALUES(?,?,?,?,?,?,?,?,?,?)",
                (
                    intent_id, closed.isoformat(), "TAKE_PROFIT", "req", "resp",
                    "CLOSED_BROKER_RECONCILED", 0, closed.isoformat(), "10", "{}",
                ),
            )


def _active_ack_verifier(db):
    def verify(config, _path):
        recorded = sc.record_steward_config_applied(db, config)
        return recorded, None

    return verify


def _preview_active(db, active, config, revision):
    return sc.apply_steward_config(
        {
            "operation": "steward_config",
            "preview": True,
            "mode": "ACTIVE",
            "revision": revision,
        },
        db_path=db,
        active_path=active,
        config_path=config,
    )


def test_second_shadow_revision_requires_current_ack_and_fences_late_old_ack(runtime):
    db, active, config = runtime
    first = _apply_shadow(db, active, config, sc.DEFAULT_REVISION)
    first_rev = first["applied_revision"]
    assert sc.record_steward_config_applied(db, sc.read_steward_config(config)) is True
    first_projection = sc.read_steward_projection(db, config_path=config, now_utc=NOW)
    assert first_projection["scanner_ack"]["state"] == "ACKNOWLEDGED"
    assert first_projection["applied_mode"] == "SHADOW"

    second = _apply_shadow(db, active, config, first_rev)
    second_rev = second["applied_revision"]
    assert second_rev != first_rev
    saved = json.loads(config.read_text(encoding="utf-8"))
    assert saved["previous_revision"] == first_rev

    pending = sc.read_steward_projection(
        db, config_path=config, now_utc=NOW + timedelta(minutes=1)
    )
    assert pending["scanner_ack"]["state"] == "PENDING"
    assert pending["scanner_ack"]["revision"] == first_rev
    assert pending["scanner_ack"]["requested_revision"] == second_rev
    assert pending["scanner_ack"]["matches_revision"] is False
    assert pending["applied_mode"] == "PENDING"
    assert pending["effective_mode"] == "SHADOW_ONLY"
    assert pending["effective_reason"] == "STEWARD_CONFIG_SHADOW"

    # A late receipt for the superseded revision cannot authorize the new one.
    _seed_ack(db, first_rev)
    late = sc.read_steward_projection(
        db, config_path=config, now_utc=NOW + timedelta(minutes=2)
    )
    assert late["scanner_ack"]["matches_revision"] is False
    assert late["applied_mode"] == "PENDING"
    assert late["effective_mode"] == "SHADOW_ONLY"

    with pytest.raises(ControlDenied, match="STEWARD_REVISION_CONFLICT"):
        _apply_shadow(db, active, config, first_rev)

    assert sc.record_steward_config_applied(db, sc.read_steward_config(config)) is True
    acknowledged = sc.read_steward_projection(
        db, config_path=config, now_utc=NOW + timedelta(minutes=3)
    )
    assert acknowledged["scanner_ack"]["state"] == "ACKNOWLEDGED"
    assert acknowledged["scanner_ack"]["revision"] == second_rev
    assert acknowledged["scanner_ack"]["matches_revision"] is True
    assert acknowledged["applied_mode"] == "SHADOW"

    # An out-of-order old receipt after the current ACK still leaves the
    # surface fail-safe SHADOW and never marks the current revision applied.
    _seed_ack(db, first_rev)
    reordered = sc.read_steward_projection(
        db, config_path=config, now_utc=NOW + timedelta(minutes=4)
    )
    assert reordered["scanner_ack"]["matches_revision"] is False
    assert reordered["applied_mode"] == "PENDING"
    assert reordered["effective_mode"] == "SHADOW_ONLY"


def test_durable_shadow_config_fences_active_advice_with_matching_revision_ack(runtime):
    db, active, config = runtime
    applied = _apply_shadow(db, active, config, sc.DEFAULT_REVISION)
    revision = applied["applied_revision"]
    assert sc.record_steward_config_applied(db, sc.read_steward_config(config)) is True
    _seed_advisory(
        db,
        generated=NOW,
        effective="RANKING_ACTIVE",
        configured="RANKING_ACTIVE",
        revision=revision,
    )
    assert (
        load_active_steward_advisory(db, NOW + timedelta(minutes=1), config_path=config)
        is None
    )
    projection = sc.read_steward_projection(
        db, config_path=config, now_utc=NOW + timedelta(minutes=1)
    )
    assert projection["config_state"] == "VALID"
    assert projection["scanner_ack"]["state"] == "ACKNOWLEDGED"
    assert projection["advisory"]["state"] == "FENCED"
    assert projection["advisory"]["fenced"] is True
    assert projection["effective_mode"] == "SHADOW_ONLY"
    assert projection["effective_reason"] == "STEWARD_CONFIG_SHADOW"


@pytest.mark.parametrize("env_mode", [None, "SHADOW_ONLY", "INVALID"])
def test_active_preview_and_apply_denied_without_env_ceiling(
    runtime, monkeypatch, env_mode
):
    db, active, config = runtime
    if env_mode is None:
        monkeypatch.delenv("FOREX_AI_STEWARD_MODE", raising=False)
    else:
        monkeypatch.setenv("FOREX_AI_STEWARD_MODE", env_mode)
    _seed_real_outcomes(db, count=5)

    with pytest.raises(
        ControlDenied, match="STEWARD_ACTIVE_NOT_ALLOWED"
    ) as preview_err:
        _preview_active(db, active, config, sc.DEFAULT_REVISION)
    assert preview_err.value.status == 400
    with pytest.raises(ControlDenied, match="STEWARD_ACTIVE_NOT_ALLOWED") as apply_err:
        sc.apply_steward_config(
            {
                "operation": "steward_config",
                "preview": False,
                "mode": "ACTIVE",
                "revision": sc.DEFAULT_REVISION,
                "preview_fingerprint": "forged",
            },
            db_path=db,
            active_path=active,
            config_path=config,
            verify_ack=True,
            ack_timeout_seconds=0.0,
        )
    assert apply_err.value.status == 400
    assert config.exists() is False


def test_active_requires_valid_scoped_real_evidence_and_ignores_shadow_fixture(
    runtime, monkeypatch
):
    db, active, config = runtime
    monkeypatch.setenv("FOREX_AI_STEWARD_MODE", "RANKING_ACTIVE")
    plan = _preview_active(db, active, config, sc.DEFAULT_REVISION)
    assert plan["can_apply"] is False
    assert plan["blockers"] == ["STEWARD_ACTIVE_EVIDENCE_INSUFFICIENT"]
    with pytest.raises(
        ControlDenied, match="STEWARD_ACTIVE_EVIDENCE_INSUFFICIENT"
    ) as apply_err:
        sc.apply_steward_config(
            {
                "operation": "steward_config",
                "preview": False,
                "mode": "ACTIVE",
                "revision": sc.DEFAULT_REVISION,
                "preview_fingerprint": plan["preview_fingerprint"],
            },
            db_path=db,
            active_path=active,
            config_path=config,
            verify_ack=True,
            ack_verifier=_active_ack_verifier(db),
        )
    assert apply_err.value.status == 409
    assert config.exists() is False

    _seed_real_outcomes(db, count=4)
    assert sc.evaluate_activation_evidence(db, now_utc=NOW)[
        "qualifying_real_outcomes"
    ] == 4
    # Shadow/missed fixtures and unscoped rows do not qualify as real evidence.
    with sqlite3.connect(db) as con:
        for index in range(5):
            cid = f"shadow-fixture-{index}"
            stamp = (NOW - timedelta(days=1)).isoformat()
            con.execute(
                "INSERT INTO candidate_decisions VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    cid, f"c-{index}", "alpha", "1.0.0", "", "EURUSD", "BUY",
                    stamp, stamp, "e", "m", "{}",
                ),
            )
            con.execute(
                "INSERT INTO missed_setups_v1("
                "candidate_id,simulation_policy_hash,strategy_id,symbol,side,"
                "status,reason,reference_entry,stop_loss,take_profit,realized_r,"
                "generated_at_utc,expires_at_utc,cost_assumptions_json,payload_json"
                ") VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    cid, "fixture-policy", "alpha", "EURUSD", "BUY", "TP_HIT",
                    "fixture", 1, 0, 2, 1, stamp, stamp, "{}", "{}",
                ),
            )
    evidence_partial = sc.evaluate_activation_evidence(db, now_utc=NOW)
    assert evidence_partial["state"] == "INSUFFICIENT_EVIDENCE"
    assert evidence_partial["qualifying_real_outcomes"] == 4
    assert evidence_partial["ranking_activation_from_fixture_allowed"] is False

    _seed_real_outcomes(db, count=1, start_index=4)
    evidence = sc.evaluate_activation_evidence(db, now_utc=NOW)
    assert evidence["state"] == "VALID_SCOPED_REAL_EVIDENCE"
    assert evidence["qualifying_real_outcomes"] == 5
    assert evidence["qualifying_scopes"] == 1
    ready_plan = _preview_active(db, active, config, sc.DEFAULT_REVISION)
    assert ready_plan["can_apply"] is True
    assert ready_plan["blockers"] == []


def test_authorized_synthetic_active_requires_ack_fresh_snapshot_and_fences_on_gate_loss(
    runtime, monkeypatch
):
    db, active, config = runtime
    monkeypatch.setenv("FOREX_AI_STEWARD_MODE", "RANKING_ACTIVE")
    base = datetime.now(UTC).replace(microsecond=0)
    _seed_real_outcomes(db, count=5, now=base)

    plan = _preview_active(db, active, config, sc.DEFAULT_REVISION)
    assert plan["can_apply"] is True
    assert plan["internal_mode"] == "RANKING_ACTIVE"
    applied = sc.apply_steward_config(
        {
            "operation": "steward_config",
            "preview": False,
            "mode": "ACTIVE",
            "revision": sc.DEFAULT_REVISION,
            "preview_fingerprint": plan["preview_fingerprint"],
        },
        db_path=db,
        active_path=active,
        config_path=config,
        verify_ack=True,
        ack_verifier=_active_ack_verifier(db),
    )
    revision = applied["applied_revision"]
    saved = sc.read_steward_config(config, db_path=db)
    assert saved["valid"] is True
    assert saved["owner_verified"] is True
    assert saved["requested_mode"] == "ACTIVE"
    assert saved["mode"] == "RANKING_ACTIVE"
    assert saved["revision"] == revision
    assert applied["applied_mode"] == "ACTIVE"
    assert applied["scanner_ack"]["state"] == "ACKNOWLEDGED"
    assert applied["scanner_ack"]["matches_revision"] is True
    # No fresh snapshot for the new revision yet: effective stays SHADOW.
    assert applied["effective_mode"] == "SHADOW_ONLY"
    assert applied["effective_reason"] == "STEWARD_ADVISORY_UNAVAILABLE"

    snapshot = run_steward_agent(db, now_utc=base + timedelta(minutes=1), config_path=config)
    assert snapshot["configured_mode"] == "RANKING_ACTIVE"
    assert snapshot["effective_mode"] == "RANKING_ACTIVE"
    assert snapshot["requested_mode"] == "ACTIVE"
    assert snapshot["steward_config_revision"] == revision
    active_snapshot = load_active_steward_advisory(
        db, base + timedelta(minutes=2), config_path=config
    )
    assert active_snapshot is not None
    assert active_snapshot["effective_mode"] == "RANKING_ACTIVE"
    active_projection = sc.read_steward_projection(
        db, config_path=config, now_utc=base + timedelta(minutes=2)
    )
    assert active_projection["requested_mode"] == "ACTIVE"
    assert active_projection["applied_mode"] == "ACTIVE"
    assert active_projection["effective_mode"] == "RANKING_ACTIVE"
    assert active_projection["advisory"]["state"] == "RANKING_ACTIVE"
    assert active_projection["evidence"]["state"] == "VALID_SCOPED_REAL_EVIDENCE"
    assert active_projection["evidence"]["ranking_activation_from_fixture_allowed"] is False
    assert active_projection["scope"] == {
        "ranking_and_shadow_demotion_only": True,
        "intervenes_positions": False,
        "intervenes_risk": False,
    }

    def current():
        return sc.steward_generation_current(
            db, active_snapshot, now_utc=base + timedelta(minutes=2), config_path=config
        )

    assert current()
    # A late/out-of-order ACK for another revision fences the active snapshot.
    _seed_ack(db, "stale-other-revision", requested_mode="ACTIVE", mode="RANKING_ACTIVE")
    assert not current()
    assert load_active_steward_advisory(
        db, base + timedelta(minutes=3), config_path=config
    ) is None
    stale_ack_runtime = sc.resolve_runtime_mode(
        db, config_path=config, now_utc=base + timedelta(minutes=3)
    )
    assert stale_ack_runtime["effective_mode"] == "SHADOW_ONLY"
    assert stale_ack_runtime["reason"] == "STEWARD_SCANNER_ACK_REQUIRED"
    assert sc.record_steward_config_applied(
        db, sc.read_steward_config(config, db_path=db)
    ) is True
    assert load_active_steward_advisory(
        db, base + timedelta(minutes=4), config_path=config
    ) is not None

    # Losing the explicit env ceiling fences the active snapshot immediately.
    monkeypatch.delenv("FOREX_AI_STEWARD_MODE", raising=False)
    assert load_active_steward_advisory(
        db, base + timedelta(minutes=5), config_path=config
    ) is None
    ceiling_lost = sc.resolve_runtime_mode(
        db, config_path=config, now_utc=base + timedelta(minutes=5)
    )
    assert ceiling_lost["effective_mode"] == "SHADOW_ONLY"
    assert ceiling_lost["reason"] == "STEWARD_ACTIVE_CEILING_REQUIRED"
    fenced_projection = sc.read_steward_projection(
        db, config_path=config, now_utc=base + timedelta(minutes=5)
    )
    assert fenced_projection["effective_mode"] == "SHADOW_ONLY"
    assert fenced_projection["advisory"]["state"] == "FENCED"

    # Restoring the ceiling still expires the active advisory at its 6h TTL.
    monkeypatch.setenv("FOREX_AI_STEWARD_MODE", "RANKING_ACTIVE")
    expires_at = datetime.fromisoformat(snapshot["expires_at_utc"])
    assert load_active_steward_advisory(
        db, expires_at, config_path=config
    ) is None
    expired_projection = sc.read_steward_projection(
        db, config_path=config, now_utc=expires_at
    )
    assert expired_projection["advisory"]["state"] == "EXPIRED"
    assert expired_projection["effective_mode"] == "SHADOW_ONLY"
    assert expired_projection["effective_reason"] == "STEWARD_ADVISORY_EXPIRED"

    # Advancing beyond the 30-day evidence window also falls back to SHADOW.
    stale_evidence = sc.resolve_runtime_mode(
        db, config_path=config, now_utc=base + timedelta(days=31)
    )
    assert stale_evidence["effective_mode"] == "SHADOW_ONLY"
    assert stale_evidence["reason"] == "STEWARD_ACTIVE_EVIDENCE_INSUFFICIENT"


def test_active_apply_rolls_back_without_exact_persisted_scanner_ack(
    runtime, monkeypatch
):
    db, active, config = runtime
    monkeypatch.setenv("FOREX_AI_STEWARD_MODE", "RANKING_ACTIVE")
    base = datetime.now(UTC).replace(microsecond=0)
    _seed_real_outcomes(db, count=5, now=base)
    shadow = _apply_shadow(db, active, config, sc.DEFAULT_REVISION)
    previous_revision = shadow["applied_revision"]
    previous_bytes = config.read_bytes()
    assert sc.record_steward_config_applied(
        db, sc.read_steward_config(config, db_path=db)
    ) is True

    plan = _preview_active(db, active, config, previous_revision)
    assert plan["can_apply"] is True
    # Verifier claims success but no ACK for the new revision is persisted.
    with pytest.raises(
        ControlDenied, match="WORKER_ACK_MISMATCH_ROLLED_BACK"
    ) as rollback_err:
        sc.apply_steward_config(
            {
                "operation": "steward_config",
                "preview": False,
                "mode": "ACTIVE",
                "revision": previous_revision,
                "preview_fingerprint": plan["preview_fingerprint"],
            },
            db_path=db,
            active_path=active,
            config_path=config,
            verify_ack=True,
            ack_verifier=lambda _cfg, _path: (True, None),
        )
    assert rollback_err.value.status == 409
    assert config.read_bytes() == previous_bytes
    assert sc.read_steward_config(config, db_path=db)["requested_mode"] == "SHADOW"
    resolved = sc.resolve_runtime_mode(db, config_path=config, now_utc=base)
    assert resolved["effective_mode"] == "SHADOW_ONLY"


def test_forged_active_config_fails_closed_even_with_legacy_env_ceiling(
    runtime, monkeypatch
):
    db, _active, config = runtime
    monkeypatch.setenv("FOREX_AI_STEWARD_MODE", "RANKING_ACTIVE")
    _seed_real_outcomes(db, count=5)
    body = sc._canonical_revision_body(
        requested_mode="ACTIVE",
        updated_at_utc=NOW.isoformat(),
        previous_revision=None,
        actor="test",
    )
    revision = sc._revision_for(body)
    config.write_text(json.dumps({**body, "revision": revision}), encoding="utf-8")

    parsed = sc.read_steward_config(config, db_path=db)
    assert parsed["present"] is True and parsed["valid"] is False
    assert parsed["reason"] == "STEWARD_ACTIVE_OWNER_APPROVAL_MISSING"
    resolved = sc.resolve_runtime_mode(db, config_path=config, now_utc=NOW)
    assert resolved["configured_mode"] == "SHADOW_ONLY"
    assert resolved["effective_mode"] == "SHADOW_ONLY"
    assert resolved["reason"] == "STEWARD_ACTIVE_OWNER_APPROVAL_MISSING"

    _seed_advisory(
        db,
        generated=NOW,
        effective="RANKING_ACTIVE",
        configured="RANKING_ACTIVE",
        revision=revision,
    )
    assert (
        load_active_steward_advisory(db, NOW + timedelta(minutes=1), config_path=config)
        is None
    )
    projection = sc.read_steward_projection(db, config_path=config, now_utc=NOW)
    assert projection["config_state"] == "INVALID"
    assert projection["effective_mode"] == "SHADOW_ONLY"
    assert projection["effective_reason"] == "STEWARD_ACTIVE_OWNER_APPROVAL_MISSING"
    assert projection["advisory"]["state"] == "FENCED"
    assert (
        sc.record_steward_config_applied(
            db,
            {
                "present": True,
                "valid": True,
                "revision": revision,
                "requested_mode": "ACTIVE",
                "mode": "RANKING_ACTIVE",
            },
        )
        is False
    )

    snapshot = run_steward_agent(
        db, now_utc=NOW + timedelta(minutes=2), config_path=config
    )
    assert snapshot["configured_mode"] == "SHADOW_ONLY"
    assert snapshot["effective_mode"] == "SHADOW_ONLY"
    assert snapshot["reason"] == "STEWARD_ACTIVE_OWNER_APPROVAL_MISSING"
    assert snapshot["steward_config_revision"] is None


def test_activation_evidence_rejects_unscoped_unmatured_drag_and_non_finite():
    now = NOW
    base = {
        "stream": "real",
        "scope": ["acct", "EURUSD", "cfg"],
        "candidate_id": "c1",
        "classification": "STRUCTURAL",
        "realized_r": 0.5,
        "generated_at": now - timedelta(days=2),
        "known_at": now - timedelta(days=1),
    }
    assert sc._real_outcome_qualifies(base, now=now) is True
    for patch in (
        {"scope": None},
        {"scope": ["acct", "", "cfg"]},
        {"classification": "EXECUTION_OR_NEWS_DRAG"},
        {"realized_r": float("nan")},
        {"realized_r": float("inf")},
        {"realized_r": None},
        {"known_at": now + timedelta(minutes=1)},
        {"known_at": now - timedelta(days=31)},
        {"generated_at": now, "known_at": now - timedelta(days=1)},
    ):
        assert sc._real_outcome_qualifies({**base, **patch}, now=now) is False
    assert sc._real_outcome_qualifies({**base, "stream": "shadow"}, now=now) is False


def test_expired_advisory_boundary_fences_active_advice(tmp_path, monkeypatch):
    monkeypatch.setenv("FOREX_AI_STEWARD_MODE", "RANKING_ACTIVE")
    db = tmp_path / "journal.db"
    initialize(db)
    missing = tmp_path / "steward-config.json"
    snapshot = run_steward_agent(db, now_utc=NOW, config_path=missing)
    assert snapshot["effective_mode"] == "RANKING_ACTIVE"
    expires_at = datetime.fromisoformat(snapshot["expires_at_utc"])
    assert expires_at == NOW + timedelta(hours=6)
    before = expires_at - timedelta(seconds=1)

    loaded = load_active_steward_advisory(db, before, config_path=missing)
    assert loaded is not None
    assert (
        sc.advisory_is_active(db, loaded, now_utc=before, config_path=missing) is True
    )
    projection_before = sc.read_steward_projection(
        db, config_path=missing, now_utc=before
    )
    assert projection_before["advisory"]["state"] == "RANKING_ACTIVE"
    assert projection_before["advisory"]["expired"] is False
    assert projection_before["effective_mode"] == "RANKING_ACTIVE"
    assert projection_before["effective_reason"] is None

    assert load_active_steward_advisory(db, expires_at, config_path=missing) is None
    assert (
        sc.advisory_is_active(db, loaded, now_utc=expires_at, config_path=missing)
        is False
    )
    projection_at = sc.read_steward_projection(
        db, config_path=missing, now_utc=expires_at
    )
    assert projection_at["advisory"]["state"] == "EXPIRED"
    assert projection_at["advisory"]["expired"] is True
    assert projection_at["advisory"]["fenced"] is False
    assert projection_at["effective_mode"] == "SHADOW_ONLY"
    assert projection_at["effective_reason"] == "STEWARD_ADVISORY_EXPIRED"


class _FixedSpread(DynamicSpreadModel):
    def calculate_spread(self, *args, **kwargs):
        return 0.2


class _FixedSlippage(SlippageModel):
    def calculate_slippage(self, symbol, order_type, volume, **kwargs):
        return 0.0


def _strategy_config(timeframe):
    return StrategyConfig(
        StrategyVersion("synthetic_slot", "1.0.0"),
        {"decision_timeframe": timeframe},
    )


def _snapshot(timeframe, now, *, bar_time=None, high=2701.0, low=2699.0, bid=2699.9):
    bar = Candle(
        time_utc=bar_time or now,
        open=2700.0,
        high=high,
        low=low,
        close=2700.0,
        volume=100.0,
    )
    return MarketSnapshot(
        symbol="XAUUSD",
        captured_at_utc=now,
        market_time_msc=int(now.timestamp() * 1000),
        bid=bid,
        ask=bid + 0.2,
        timeframes={timeframe: TimeframeSnapshot(timeframe, (bar,), None)},
    )


def _candidate(snapshot, config, timeframe, index):
    entry_ref = snapshot.bid
    return CandidateEnvelope(
        candidate_id=f"cand-{timeframe}-{index}",
        correlation_id=f"corr-{timeframe}-{index}",
        strategy_id=config.version.strategy_id,
        strategy_version=config.version.version,
        symbol=snapshot.symbol,
        side="BUY",
        reference_entry=entry_ref,
        stop_loss=entry_ref - 10.0,
        take_profit=entry_ref + 10.0,
        generated_at_utc=snapshot.captured_at_utc,
        market_time_msc=snapshot.market_time_msc,
        expires_at_utc=snapshot.captured_at_utc + timedelta(hours=1),
        evidence_hash="evidence",
        market_snapshot_fingerprint=snapshot.fingerprint,
        decision_timeframe=timeframe,
        instance_id=config.resolved_instance_id,
    )


def _issuing_strategy(timeframe):
    issued = 0

    def strategy(snapshot, config, _now):
        nonlocal issued
        issued += 1
        return StrategyResult(
            _candidate(snapshot, config, timeframe, issued),
            None,
            DecisionEvidence(("SYNTHETIC_CANDIDATE",), {}),
            (),
        )

    return strategy


def _engine(timeframe, strategy, **kwargs):
    return RealisticEventEngine(
        strategy,
        _strategy_config(timeframe),
        initial_balance=10_000.0,
        leverage=100.0,
        spread_model=_FixedSpread(),
        slippage_model=_FixedSlippage(),
        **kwargs,
    )


@pytest.mark.parametrize("timeframe", ["M5", "M15"])
def test_slot_capacity_rejection_and_release_across_timeframes(timeframe):
    delta = TF_DELTA[timeframe]
    engine = _engine(timeframe, _issuing_strategy(timeframe), max_active_orders=1)
    engine.process_snapshot(_snapshot(timeframe, NOW), NOW)
    assert len(engine.account.positions) == 1
    assert engine.order_records[-1]["status"] == "FILLED"
    first_position = next(iter(engine.account.positions))

    t1 = NOW + delta
    engine.process_snapshot(_snapshot(timeframe, t1), t1)
    assert engine.entry_candidates == 2
    assert engine.entry_rejections == {"MAX_ORDERS_REACHED": 1}
    assert engine.order_records[-1]["status"] == "REJECTED"
    assert engine.order_records[-1]["rejection_reason"] == "MAX_ORDERS_REACHED"
    assert list(engine.account.positions) == [first_position]
    assert {record["decision_timeframe"] for record in engine.candidate_records} == {
        timeframe
    }

    t2 = t1 + delta
    t3 = t2 + delta
    closing_snapshot = _snapshot(
        timeframe,
        t3,
        bar_time=t2,
        high=2715.0,
        low=2699.0,
        bid=2711.9,
    )
    engine.process_snapshot(closing_snapshot, t3)
    assert engine.closed_trades[-1].exit_reason == "TAKE_PROFIT"
    assert len(engine.account.positions) == 1
    assert first_position not in engine.account.positions
    assert engine.order_records[-1]["status"] == "FILLED"
    assert engine.order_records[-1]["candidate_id"] == f"cand-{timeframe}-3"
    assert [record["status"] for record in engine.order_records] == [
        "FILLED",
        "REJECTED",
        "FILLED",
    ]
    assert engine.entry_rejections == {"MAX_ORDERS_REACHED": 1}


@pytest.mark.parametrize("timeframe", ["M5", "M15"])
def test_no_trade_chop_emits_no_entry_order_across_timeframes(timeframe):
    def chop_strategy(_snapshot, _config, _now):
        return StrategyResult.no_setup("NO_TRADE_CHOP")

    engine = _engine(timeframe, chop_strategy, max_active_orders=3)
    engine.process_snapshot(_snapshot(timeframe, NOW), NOW)
    assert engine.entry_candidates == 0
    assert engine.entry_rejections == {}
    assert engine.candidate_records == []
    assert engine.order_records == []
    assert engine.account.positions == {}
    assert engine.closed_trades == []


@pytest.mark.parametrize("timeframe", ["M5", "M15"])
def test_trade_risk_cap_rejects_with_explicit_reason_across_timeframes(timeframe):
    engine = _engine(
        timeframe,
        _issuing_strategy(timeframe),
        max_active_orders=1,
        max_risk_per_trade_pct=0.05,
    )
    engine.process_snapshot(_snapshot(timeframe, NOW), NOW)
    assert engine.entry_rejections == {"TRADE_RISK_CAP": 1}
    assert engine.order_records[-1]["status"] == "REJECTED"
    assert engine.order_records[-1]["rejection_reason"] == "TRADE_RISK_CAP"
    assert engine.account.positions == {}


@pytest.mark.parametrize("timeframe", ["M5", "M15"])
def test_total_open_risk_cap_rejects_second_entry_across_timeframes(timeframe):
    delta = TF_DELTA[timeframe]
    engine = _engine(
        timeframe,
        _issuing_strategy(timeframe),
        max_active_orders=2,
        max_risk_per_trade_pct=1.0,
        max_total_open_risk_pct=0.15,
    )
    engine.process_snapshot(_snapshot(timeframe, NOW), NOW)
    assert len(engine.account.positions) == 1
    assert engine.order_records[-1]["status"] == "FILLED"

    later = NOW + delta
    engine.process_snapshot(_snapshot(timeframe, later), later)
    assert engine.entry_rejections == {"TOTAL_RISK_CAP": 1}
    assert engine.order_records[-1]["status"] == "REJECTED"
    assert engine.order_records[-1]["rejection_reason"] == "TOTAL_RISK_CAP"
    assert len(engine.account.positions) == 1


@pytest.mark.parametrize("timeframe", ["M5", "M15"])
def test_portfolio_arbiter_rejects_capacity_contention_across_timeframes(timeframe):
    policy = PortfolioArbiterPolicy(
        max_active_orders=1,
        max_total_open_risk_amount=D("100"),
        max_correlated_risk_amount=D("100"),
        symbol_correlation_groups={"XAUUSD": "METALS"},
        unknown_correlation_policy=UnknownCorrelationPolicy.FAIL_CLOSED,
        max_same_side_per_symbol=3,
    )
    arbiter = PortfolioArbiter(policy)
    winner = PortfolioCandidate(
        candidate_id=f"{timeframe}-winner",
        symbol="XAUUSD",
        side="BUY",
        strategy_id="synthetic-alpha",
        risk_amount=D("10"),
        generated_at_utc=NOW,
        decision_timeframe=timeframe,
        score=D("0.90"),
    )
    loser = PortfolioCandidate(
        candidate_id=f"{timeframe}-loser",
        symbol="XAUUSD",
        side="BUY",
        strategy_id="synthetic-beta",
        risk_amount=D("10"),
        generated_at_utc=NOW,
        decision_timeframe=timeframe,
        score=D("0.70"),
    )
    result = arbiter.arbitrate((loser, winner), now_utc=NOW)
    assert [decision.candidate_id for decision in result.admitted] == [
        f"{timeframe}-winner"
    ]
    by_id = {decision.candidate_id: decision for decision in result.decisions}
    assert by_id[f"{timeframe}-winner"].admitted is True
    assert by_id[f"{timeframe}-winner"].reason_codes == ()
    assert by_id[f"{timeframe}-loser"].admitted is False
    assert "MAX_ACTIVE_ORDERS" in by_id[f"{timeframe}-loser"].reason_codes
    assert result.total_admitted_risk == D("10")


def test_missing_previous_owner_config_never_reenables_legacy_advice(runtime, monkeypatch):
    db, active, config = runtime
    monkeypatch.setenv("FOREX_AI_STEWARD_MODE", "RANKING_ACTIVE")
    snapshot = {
        "effective_mode": "RANKING_ACTIVE",
        "generated_at_utc": NOW.isoformat(),
        "expires_at_utc": (NOW + timedelta(minutes=10)).isoformat(),
    }
    assert sc.advisory_is_active(db, snapshot, now_utc=NOW, config_path=config)
    _apply_shadow(db, active, config, sc.DEFAULT_REVISION)
    assert not sc.advisory_is_active(db, snapshot, now_utc=NOW, config_path=config)
    config.unlink()
    assert not sc.advisory_is_active(db, snapshot, now_utc=NOW, config_path=config)
    status = sc.resolve_runtime_mode(db, config_path=config, now_utc=NOW)
    assert status["effective_mode"] == "SHADOW_ONLY"
    assert status["reason"] == "STEWARD_CONFIG_MISSING_AFTER_OWNER_APPLY"


def test_unknown_owner_history_cannot_authorize_legacy_active(tmp_path, monkeypatch):
    monkeypatch.setenv("FOREX_AI_STEWARD_MODE", "RANKING_ACTIVE")
    db = tmp_path / "unreadable.db"
    db.write_bytes(b"not a SQLite journal")
    status = sc.resolve_runtime_mode(db, config_path=tmp_path / "absent.json")
    assert status["effective_mode"] == "SHADOW_ONLY"
    assert status["reason"] == "STEWARD_OWNER_HISTORY_UNAVAILABLE"

def test_generation_fence_legacy_expiry_supersession_and_owner_shadow(runtime, monkeypatch):
    db, active, config = runtime
    monkeypatch.setenv("FOREX_AI_STEWARD_MODE", "RANKING_ACTIVE")
    snapshot = _seed_advisory(db, generated=NOW, effective="RANKING_ACTIVE",
                              configured="RANKING_ACTIVE", revision=None)

    def current(now=NOW):
        return sc.steward_generation_current(db, snapshot, now_utc=now, config_path=config)

    assert current()
    assert not current(NOW + timedelta(hours=6))
    monkeypatch.delenv("FOREX_AI_STEWARD_MODE")
    assert not current()
    monkeypatch.setenv("FOREX_AI_STEWARD_MODE", "RANKING_ACTIVE")
    _apply_shadow(db, active, config, sc.DEFAULT_REVISION)
    assert not current()


def test_generation_fence_db_only_rollback_and_new_snapshot(runtime, monkeypatch):
    db, active, config = runtime
    monkeypatch.setenv("FOREX_AI_STEWARD_MODE", "RANKING_ACTIVE")
    base = datetime.now(UTC).replace(microsecond=0)
    _seed_real_outcomes(db, count=5, now=base)
    plan = _preview_active(db, active, config, sc.DEFAULT_REVISION)
    revision = sc.apply_steward_config(
        {"operation": "steward_config", "preview": False, "mode": "ACTIVE",
         "revision": sc.DEFAULT_REVISION, "preview_fingerprint": plan["preview_fingerprint"]},
        db_path=db, active_path=active, config_path=config, verify_ack=True,
        ack_verifier=_active_ack_verifier(db),
    )["applied_revision"]
    snapshot = _seed_advisory(db, generated=base, effective="RANKING_ACTIVE",
                              configured="RANKING_ACTIVE", revision=revision)

    def current():
        return sc.steward_generation_current(db, snapshot, now_utc=base + timedelta(minutes=2),
                                             config_path=config)

    assert current()
    newer = _seed_advisory(db, generated=base + timedelta(minutes=1), effective="RANKING_ACTIVE",
                           configured="RANKING_ACTIVE", revision=revision)
    assert not current()
    snapshot = newer
    assert current()
    log_audit_event(db, event_type=sc.OWNER_ROLLBACK_EVENT, source=sc.OWNER_SOURCE,
                    entity_id="steward", payload={"rejected_revision": revision})
    assert not current()


def test_generation_fence_owner_change_between_snapshots(runtime, monkeypatch):
    db, active, config = runtime
    monkeypatch.setenv("FOREX_AI_STEWARD_MODE", "RANKING_ACTIVE")
    snapshot = _seed_advisory(db, generated=NOW, effective="RANKING_ACTIVE",
                              configured="RANKING_ACTIVE", revision=None)
    original = sc.read_steward_config
    checks = []

    def read_with_race(*args, **kwargs):
        if kwargs.get("latest_only"):
            checks.append(1)
            if len(checks) == 2:
                _apply_shadow(db, active, config, sc.DEFAULT_REVISION)
        return original(*args, **kwargs)

    monkeypatch.setattr(sc, "read_steward_config", read_with_race)
    assert not sc.steward_generation_current(db, snapshot, now_utc=NOW, config_path=config)
    assert len(checks) == 2
