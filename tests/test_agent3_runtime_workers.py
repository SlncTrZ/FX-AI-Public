"""Agent 3 Runtime Workers Consistency & Lifecycle Test Suite.
Covers:
- Competing workers claiming jobs
- Lease expiration, stale worker fencing token rejection
- Crash & restart recovery
- Heartbeat lease extension
- Same-millisecond ticks with different vs duplicate quotes
- Terminal status CAS (no terminal state overwriting)
- Auditable corrections in missed_corrections_v1
- D3 timeout, invalid response, fail-closed VETO fallback
- D3 client UNAVAILABLE handling & nullable cost
- Caching preventing inference re-evaluation
- Outbox primitive & periodic deduplication
- Durable quote cursor replay & gap handling to AMBIGUOUS
- No DB lock held across inference calls
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from forex_ai.advisory.d3_history import (
    D3EvaluationQueue,
    D3EvaluationResult,
    FencingError,
    enqueue_d3_outbox,
)
from forex_ai.journal.db import initialize, session
from forex_ai.journal.integration_repository import persist_candidate
from forex_ai.journal.missed_tracker import (
    MissedSetup,
    MissedSetupStatus,
    MissedSetupTracker,
    SimulationPolicy,
    get_quote_cursor,
    load_active_missed_setups,
    load_missed_setup,
    persist_missed_setup,
    set_quote_cursor,
    update_missed_setup,
)
from forex_ai.runtime.observation_worker import ObservationWorker
from forex_ai.strategy.contracts import CandidateEnvelope

UTC = timezone.utc
T0 = datetime(2026, 11, 2, 12, 0, 0, tzinfo=UTC)


def _make_candidate(
    candidate_id: str = "cand-001",
    symbol: str = "XAUUSDm",
    side: str = "BUY",
    entry: float = 2750.0,
    sl: float = 2740.0,
    tp: float = 2765.0,
    gen_time: datetime = T0,
    expires_in_hours: int = 1,
) -> CandidateEnvelope:
    return CandidateEnvelope(
        candidate_id=candidate_id,
        correlation_id=f"corr-{candidate_id}",
        strategy_id="supertrend_volume_m5",
        strategy_version="2.0.0",
        symbol=symbol,
        side=side,
        reference_entry=entry,
        stop_loss=sl,
        take_profit=tp,
        generated_at_utc=gen_time,
        market_time_msc=int(gen_time.timestamp() * 1000),
        expires_at_utc=gen_time + timedelta(hours=expires_in_hours),
        evidence_hash="ev-hash-123",
        market_snapshot_fingerprint="mkt-fp-123",
        strategy_config_fingerprint="cfg-fp-123",
    )


def _seed_history_and_cand(db_path: Path, cand_id: str = "cand-main"):
    cand = _make_candidate(cand_id)
    persist_candidate(db_path, cand)
    policy = SimulationPolicy()
    pol_hash = policy.policy_hash()
    past_time = T0 - timedelta(hours=2)

    with session(db_path) as con:
        for cid, r in (("past-w1", 1.5), ("past-l1", -1.0)):
            con.execute(
                """INSERT INTO candidate_decisions(
                    candidate_id, correlation_id, strategy_id, strategy_version,
                    strategy_config_fingerprint, symbol, side, generated_at_utc,
                    expires_at_utc, evidence_hash, market_snapshot_fingerprint, payload_json
                ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(candidate_id) DO NOTHING""",
                (cid, f"corr-{cid}", "supertrend_volume_m5", "2.0.0", cand.strategy_config_fingerprint, "XAUUSDm", "BUY",
                 past_time.isoformat(), past_time.isoformat(), "ev", "mkt", "{}"),
            )
    for cid, r in (("past-w1", 1.5), ("past-l1", -1.0)):
        persist_missed_setup(db_path, MissedSetup(
            candidate_id=cid, simulation_policy_hash=pol_hash, strategy_id="supertrend_volume_m5",
            symbol="XAUUSDm", side="BUY", status=MissedSetupStatus.TP_HIT if r > 0 else MissedSetupStatus.SL_HIT,
            reason="OBSERVE_MODE", reference_entry=2740.0, stop_loss=2730.0, take_profit=2755.0,
            generated_at_utc=past_time, expires_at_utc=past_time + timedelta(hours=1),
            outcome_known_at_utc=past_time + timedelta(minutes=30), realized_r=r, pnl_net=r * 10,
        ))
    return cand


# =========================================================================
# 1. Competing Workers & Claims
# =========================================================================

def test_two_workers_competing_for_job(tmp_path: Path):
    """Two workers race for the same queued job: exactly one wins the claim."""
    db = tmp_path / "journal.db"
    initialize(db)
    cand = _seed_history_and_cand(db, "cand-compete")
    queue = D3EvaluationQueue(db, model_id="d3-model")
    rid = queue.enqueue(cand, evaluation_window="W1", policy_hash="p1", now_utc=T0)

    worker_a = ObservationWorker(db, client=None, model_id="d3-model")
    worker_b = ObservationWorker(db, client=None, model_id="d3-model")

    claim_a = worker_a.claim(T0)
    claim_b = worker_b.claim(T0)

    assert claim_a is not None
    assert claim_a[0] == rid
    assert claim_b is None, "Worker B must not get claim when Worker A already holds lease"


# =========================================================================
# 2. Lease Expiration and Stale Worker Fencing
# =========================================================================

def test_worker_lease_expiry_and_fencing(tmp_path: Path):
    """When Worker A stalls past its lease, Worker B claims & completes.
    Worker A resumes late, attempts completion, but is rejected by fencing token."""
    db = tmp_path / "journal.db"
    initialize(db)
    cand = _seed_history_and_cand(db, "cand-fence")
    queue = D3EvaluationQueue(db, model_id="d3-model")
    rid = queue.enqueue(cand, evaluation_window="W1", policy_hash="p1", now_utc=T0)

    def mock_client_b(payload):
        return {"action": "NO_CHANGE", "risk_multiplier": 1.0, "confidence": 0.9, "reason": "WORKER_B_SUCCESS"}

    def mock_client_a(payload):
        return {"action": "VETO", "risk_multiplier": 0.0, "confidence": 0.1, "reason": "STALE_A_SHOULD_NOT_WRITE"}

    worker_a = ObservationWorker(db, client=mock_client_a, model_id="d3-model", lease_seconds=60)
    worker_b = ObservationWorker(db, client=mock_client_b, model_id="d3-model", lease_seconds=60)

    # Worker A claims at T0
    claim_a = worker_a.claim(T0)
    assert claim_a is not None
    rid_a, token_a = claim_a

    # Time advances by 65s (lease of 60s expires)
    t_after_lease = T0 + timedelta(seconds=65)

    # Worker B claims expired job at T0 + 65s and runs to completion
    res_b = worker_b.run_once(t_after_lease)
    assert res_b == rid

    # Verify Worker B wrote completion to DB
    with session(db) as con:
        q_row = con.execute("SELECT status, response_json FROM d3_requests_queue_v1 WHERE request_id=?", (rid,)).fetchone()
        assert q_row["status"] == "COMPLETED"
        assert "WORKER_B_SUCCESS" in q_row["response_json"]
        j_row = con.execute("SELECT status, owner FROM observation_jobs_v1 WHERE request_id=?", (rid,)).fetchone()
        assert j_row["status"] == "DONE"
        assert j_row["owner"] is None

    # Now Worker A wakes up at T0 + 70s and attempts completion with stale token_a
    # Direct process_request with stale fencing token must raise FencingError
    with pytest.raises(FencingError):
        queue.process_request(
            rid,
            cand,
            now_utc=T0 + timedelta(seconds=70),
            client_fn=mock_client_a,
            fencing_token=token_a,
        )

    # Worker A run_once handles FencingError gracefully and does NOT overwrite Worker B's result
    # We simulate Worker A in run_once:
    # Worker B's data remains untouched
    with session(db) as con:
        q_row_after = con.execute("SELECT response_json FROM d3_requests_queue_v1 WHERE request_id=?", (rid,)).fetchone()
        assert "WORKER_B_SUCCESS" in q_row_after["response_json"]
        assert "STALE_A_SHOULD_NOT_WRITE" not in q_row_after["response_json"]


def test_lease_expiry_without_competing_claim_fenced_out(tmp_path: Path):
    """Worker A whose lease expired cannot write completion even if no other worker has claimed yet."""
    db = tmp_path / "journal.db"
    initialize(db)
    cand = _seed_history_and_cand(db, "cand-lease-alone")
    queue = D3EvaluationQueue(db, model_id="d3-model")
    rid = queue.enqueue(cand, evaluation_window="W1", policy_hash="p1", now_utc=T0)

    worker = ObservationWorker(db, client=lambda p: {"action": "NO_CHANGE", "confidence": 0.8, "risk_multiplier": 1.0},
                               model_id="d3-model", lease_seconds=60)
    claim = worker.claim(T0)
    assert claim is not None
    _, token = claim

    # Attempt to complete 61s later (lease expired)
    with pytest.raises(FencingError, match="Fencing lease expired"):
        queue.process_request(
            rid,
            cand,
            now_utc=T0 + timedelta(seconds=61),
            client_fn=lambda p: {"action": "NO_CHANGE", "confidence": 0.8, "risk_multiplier": 1.0},
            fencing_token=token,
        )


# =========================================================================
# 3. Crash and Restart Recovery
# =========================================================================

def test_worker_crash_and_restart_recovery(tmp_path: Path):
    """Worker crashes mid-flight. After lease expires, restarted worker picks up and completes."""
    db = tmp_path / "journal.db"
    initialize(db)
    cand = _seed_history_and_cand(db, "cand-crash")
    queue = D3EvaluationQueue(db, model_id="d3-model")
    rid = queue.enqueue(cand, evaluation_window="W1", policy_hash="p1", now_utc=T0)

    # Worker 1 claims but crashes
    w1 = ObservationWorker(db, client=None, model_id="d3-model", lease_seconds=40)
    claim1 = w1.claim(T0)
    assert claim1 is not None

    # Time advances 45s (crash recovery window)
    t_restart = T0 + timedelta(seconds=45)

    def success_client(p):
        return {"action": "NO_CHANGE", "confidence": 0.95, "risk_multiplier": 1.0, "reason": "RESTART_SUCCESS"}

    # Restarted worker process
    w2 = ObservationWorker(db, client=success_client, model_id="d3-model", lease_seconds=40)
    res = w2.run_once(t_restart)
    assert res == rid

    with session(db) as con:
        j = con.execute("SELECT status, attempts FROM observation_jobs_v1 WHERE request_id=?", (rid,)).fetchone()
        assert j["status"] == "DONE"
        assert j["attempts"] == 2  # 1 from crashed attempt + 1 from successful recovery


def test_deadletter_after_max_attempts(tmp_path: Path):
    """Job failing repeatedly transitions to DEAD after max_attempts and is not re-claimed."""
    db = tmp_path / "journal.db"
    initialize(db)
    cand = _seed_history_and_cand(db, "cand-dead")
    queue = D3EvaluationQueue(db, model_id="d3-model")
    rid = queue.enqueue(cand, evaluation_window="W1", policy_hash="p1", now_utc=T0)

    def failing_client(p):
        raise ConnectionResetError("D3_GATEWAY_DOWN")

    worker = ObservationWorker(
        db, client=failing_client, model_id="d3-model",
        lease_seconds=30, max_attempts=2, retry_seconds=5,
    )

    # Attempt 1
    w1 = worker.run_once(T0)
    assert w1 == rid

    with session(db) as con:
        j1 = con.execute("SELECT status, attempts FROM observation_jobs_v1 WHERE request_id=?", (rid,)).fetchone()
        assert j1["status"] == "READY"
        assert j1["attempts"] == 1

    # Attempt 2 at retry time (T0 + 10s)
    t_retry = T0 + timedelta(seconds=10)
    w2 = worker.run_once(t_retry)
    assert w2 == rid

    # Now attempts reached max_attempts (2) -> DEAD
    with session(db) as con:
        j2 = con.execute("SELECT status, attempts, last_error FROM observation_jobs_v1 WHERE request_id=?", (rid,)).fetchone()
        assert j2["status"] == "DEAD"
        assert j2["attempts"] == 2

    # Attempt 3: Worker will find nothing to claim
    t_future = T0 + timedelta(seconds=100)
    assert worker.claim(t_future) is None


# =========================================================================
# 4. Heartbeat Extension
# =========================================================================

def test_heartbeat_extends_lease(tmp_path: Path):
    """Worker in-flight calls heartbeat to extend lease, preventing premature stealing."""
    db = tmp_path / "journal.db"
    initialize(db)
    cand = _seed_history_and_cand(db, "cand-hb")
    queue = D3EvaluationQueue(db, model_id="d3-model")
    rid = queue.enqueue(cand, evaluation_window="W1", policy_hash="p1", now_utc=T0)

    worker = ObservationWorker(db, client=None, model_id="d3-model", lease_seconds=60)
    claim = worker.claim(T0)
    assert claim is not None
    _, token = claim

    # At T0 + 50s, lease would expire in 10s. Send heartbeat extending for 60s.
    t_hb = T0 + timedelta(seconds=50)
    extended = worker.heartbeat(rid, token, now=t_hb, extension_seconds=60)
    assert extended is True

    # At T0 + 70s (which was past original lease of 60s), competing worker still cannot claim
    worker_competing = ObservationWorker(db, client=None, model_id="d3-model", lease_seconds=60)
    assert worker_competing.claim(T0 + timedelta(seconds=70)) is None


# =========================================================================
# 5. Same-Millisecond Ticks & Duplicate Filtering
# =========================================================================

def test_same_millisecond_different_quotes_processed(tmp_path: Path):
    """Ticks occurring in the same millisecond but with different quotes must both be processed."""
    db = tmp_path / "journal.db"
    initialize(db)
    tracker = MissedSetupTracker(db)
    cand = _make_candidate("cand-samems", entry=2750.0, sl=2740.0, tp=2765.0, gen_time=T0)
    tracker.register_missed_candidate(cand, reason="OBSERVE_MODE")

    # Tick 1 at T0: ask=2745.0 (diff 5.0 > max slippage 1.375, does not fill)
    t_tick = T0 + timedelta(seconds=5)
    tracker.on_tick("XAUUSDm", bid=2744.70, ask=2745.00, time_utc=t_tick, quote_id=1)
    s1 = load_missed_setup(db, "cand-samems", tracker.policy_hash)
    assert s1 is not None
    assert s1.status == MissedSetupStatus.WAITING_ENTRY

    # Tick 2 at exact same millisecond: ask=2750.0 (entry price reached -> fills to OPEN_SIMULATED)
    tracker.on_tick("XAUUSDm", bid=2749.70, ask=2750.00, time_utc=t_tick, quote_id=2)
    s2 = load_missed_setup(db, "cand-samems", tracker.policy_hash)
    assert s2 is not None
    assert s2.status == MissedSetupStatus.OPEN_SIMULATED
    assert s2.hypothetical_entry == 2750.0

    # Tick 3 at exact same millisecond: bid=2765.0 (TP hit -> transitions to TP_HIT)
    tracker.on_tick("XAUUSDm", bid=2765.00, ask=2765.30, time_utc=t_tick, quote_id=3)
    s3 = load_missed_setup(db, "cand-samems", tracker.policy_hash)
    assert s3 is not None
    assert s3.status == MissedSetupStatus.TP_HIT
    assert s3.realized_r == 1.5


def test_same_millisecond_duplicate_quote_ignored(tmp_path: Path):
    """Exact identical duplicate quote arriving at same millisecond is filtered out as duplicate."""
    db = tmp_path / "journal.db"
    initialize(db)
    tracker = MissedSetupTracker(db)
    cand = _make_candidate("cand-dup", entry=2750.0, sl=2740.0, tp=2765.0, gen_time=T0)
    tracker.register_missed_candidate(cand, reason="OBSERVE_MODE")

    t_tick = T0 + timedelta(seconds=5)
    # First tick
    up1 = tracker.on_tick("XAUUSDm", bid=2749.70, ask=2750.00, time_utc=t_tick, quote_id=100)
    assert len(up1) == 1
    assert up1[0].status == MissedSetupStatus.OPEN_SIMULATED

    # Replay of identical tick (same time, same quote_id/prices)
    up2 = tracker.on_tick("XAUUSDm", bid=2749.70, ask=2750.00, time_utc=t_tick, quote_id=100)
    assert len(up2) == 0, "Duplicate tick must be ignored without mutation"


# =========================================================================
# 6. Terminal Status CAS (No Overwrite Race)
# =========================================================================

def test_terminal_race_no_overwrite(tmp_path: Path):
    """Once a missed setup hits a terminal state (TP_HIT), delayed or competing ticks
    cannot overwrite it with SL_HIT or any other status."""
    db = tmp_path / "journal.db"
    initialize(db)
    tracker = MissedSetupTracker(db)
    cand = _make_candidate("cand-cas", entry=2750.0, sl=2740.0, tp=2760.0, gen_time=T0)
    tracker.register_missed_candidate(cand, reason="OBSERVE_MODE")

    # Fill
    tracker.on_tick("XAUUSDm", bid=2749.70, ask=2750.00, time_utc=T0 + timedelta(seconds=1))

    # Worker 1: Tick hits TP
    t_tp = T0 + timedelta(seconds=10)
    tracker.on_tick("XAUUSDm", bid=2760.50, ask=2760.80, time_utc=t_tp, quote_id=1)
    setup = load_missed_setup(db, "cand-cas", tracker.policy_hash)
    assert setup.status == MissedSetupStatus.TP_HIT

    # Worker 2: Concurrent/delayed tick claiming SL hit (bid=2739.0)
    t_sl = T0 + timedelta(seconds=11)
    tracker.on_tick("XAUUSDm", bid=2739.00, ask=2739.30, time_utc=t_sl, quote_id=2)

    # Must STILL be TP_HIT, not overwritten!
    setup_after = load_missed_setup(db, "cand-cas", tracker.policy_hash)
    assert setup_after.status == MissedSetupStatus.TP_HIT
    assert setup_after.realized_r == 1.0


def test_correction_is_distinct_auditable_event(tmp_path: Path):
    """Terminal setups can only be updated via apply_correction, which writes to missed_corrections_v1."""
    db = tmp_path / "journal.db"
    initialize(db)
    tracker = MissedSetupTracker(db)
    cand = _make_candidate("cand-corr", entry=2750.0, sl=2740.0, tp=2760.0, gen_time=T0)
    tracker.register_missed_candidate(cand, reason="OBSERVE_MODE")

    # Put into terminal AMBIGUOUS state
    setup = load_missed_setup(db, "cand-corr", tracker.policy_hash)
    setup.status = MissedSetupStatus.AMBIGUOUS
    update_missed_setup(db, setup, allow_terminal_override=True)

    # Standard update fails
    setup.status = MissedSetupStatus.TP_HIT
    assert update_missed_setup(db, setup) is False, "Standard update must not override terminal state"

    # Explicit correction succeeds and writes to audit table
    t_corr = T0 + timedelta(hours=1)
    corrected = tracker.apply_correction(
        candidate_id="cand-corr",
        policy_hash=tracker.policy_hash,
        new_status=MissedSetupStatus.TP_HIT,
        reason="HIGH_RES_M1_TICK_CONFIRMED_TP_FIRST",
        details={"hypothetical_exit": 2760.0},
        time_utc=t_corr,
    )

    assert corrected.status == MissedSetupStatus.TP_HIT
    with session(db) as con:
        corr_row = con.execute("SELECT * FROM missed_corrections_v1 WHERE candidate_id='cand-corr'").fetchone()
        assert corr_row is not None
        assert corr_row["previous_status"] == "AMBIGUOUS"
        assert corr_row["new_status"] == "TP_HIT"
        assert "CONFIRMED_TP_FIRST" in corr_row["reason"]


# =========================================================================
# 7. D3 Client Fail-Closed, Timeout, Invalid, and Nullable Cost
# =========================================================================

def test_d3_timeout_fails_closed_with_veto(tmp_path: Path):
    """Inference timeout triggers fail-closed VETO, multiplier 0.0, sanitized error."""
    db = tmp_path / "journal.db"
    initialize(db)
    cand = _seed_history_and_cand(db, "cand-timeout")
    queue = D3EvaluationQueue(db, model_id="d3-model")
    rid = queue.enqueue(cand, evaluation_window="W1", policy_hash="p1", now_utc=T0)

    def timeout_client(payload):
        raise TimeoutError("SecretURL: https://internal.llm:8000/token=SECRET123")

    res = queue.process_request(rid, cand, now_utc=T0, client_fn=timeout_client)

    assert res.status == "FALLBACK"
    assert res.suggested_action == "VETO"
    assert res.suggested_multiplier == 0.0
    assert res.cost_usd is None  # Nullable cost
    assert res.fallback_used is True
    # Verify no credential or URL leakage in fallback_reason
    assert res.fallback_reason == "TimeoutError"
    assert "SECRET123" not in res.fallback_reason


def test_d3_invalid_action_or_numeric_fails_closed(tmp_path: Path):
    """Client returning invalid action or out-of-range numeric falls back to VETO."""
    db = tmp_path / "journal.db"
    initialize(db)
    cand = _seed_history_and_cand(db, "cand-invalid")
    queue = D3EvaluationQueue(db, model_id="d3-model")

    # Invalid action
    rid1 = queue.enqueue(cand, evaluation_window="W1", policy_hash="p1", now_utc=T0)
    res1 = queue.process_request(rid1, cand, now_utc=T0, client_fn=lambda p: {"action": "BUY_MAX", "confidence": 0.5, "risk_multiplier": 1.0})
    assert res1.status == "FALLBACK"
    assert res1.suggested_action == "VETO"

    # Out of range confidence (> 1.0)
    rid2 = queue.enqueue(cand, evaluation_window="W2", policy_hash="p1", now_utc=T0)
    res2 = queue.process_request(rid2, cand, now_utc=T0, client_fn=lambda p: {"action": "NO_CHANGE", "confidence": 1.5, "risk_multiplier": 1.0})
    assert res2.status == "FALLBACK"
    assert res2.suggested_action == "VETO"


def test_d3_client_unavailable_returns_nullable_cost(tmp_path: Path):
    """When client_fn is None, status is UNAVAILABLE and cost is None (nullable)."""
    db = tmp_path / "journal.db"
    initialize(db)
    cand = _seed_history_and_cand(db, "cand-unavail")
    queue = D3EvaluationQueue(db, model_id="d3-model")
    rid = queue.enqueue(cand, evaluation_window="W1", policy_hash="p1", now_utc=T0)

    res = queue.process_request(rid, cand, now_utc=T0, client_fn=None)
    assert res.status == "UNAVAILABLE"
    assert res.cost_usd is None
    assert res.fallback_used is True


# =========================================================================
# 8. Outbox Primitive & Periodic Deduplication
# =========================================================================

def test_outbox_primitive_and_periodic_dedup(tmp_path: Path):
    """Outbox primitive enqueues atomically into queue and jobs; periodic window dedup works."""
    db = tmp_path / "journal.db"
    initialize(db)
    cand = _seed_history_and_cand(db, "cand-outbox")

    # Enqueue in window M5_w1
    rid1 = enqueue_d3_outbox(db, cand, evaluation_window="M5_w1", policy_hash="p1", model_id="d3-m", now_utc=T0)

    with session(db) as con:
        j1 = con.execute("SELECT status FROM observation_jobs_v1 WHERE request_id=?", (rid1,)).fetchone()
        assert j1["status"] == "READY"
        q1 = con.execute("SELECT status FROM d3_requests_queue_v1 WHERE request_id=?", (rid1,)).fetchone()
        assert q1["status"] == "QUEUED"

    # Duplicate enqueue in same window -> deduped, same rid returned
    rid1_dup = enqueue_d3_outbox(db, cand, evaluation_window="M5_w1", policy_hash="p1", model_id="d3-m", now_utc=T0)
    assert rid1_dup == rid1

    # Next periodic window M5_w2 -> creates distinct request
    t_w2 = T0 + timedelta(minutes=5)
    rid2 = enqueue_d3_outbox(db, cand, evaluation_window="M5_w2", policy_hash="p1", model_id="d3-m", now_utc=t_w2)
    assert rid2 != rid1


# =========================================================================
# 9. Durable Quote Cursor & Unrecoverable Gaps
# =========================================================================

def test_durable_quote_cursor_persistence_and_restart(tmp_path: Path):
    """Quote cursor survives restarts across worker sessions."""
    db = tmp_path / "journal.db"
    initialize(db)

    # Initial cursor is 0
    assert get_quote_cursor(db) == 0

    # Worker consumes up to cursor 42
    set_quote_cursor(db, 42)
    assert get_quote_cursor(db) == 42

    # Restart worker instance -> retrieves persisted cursor 42
    restarted_cursor = get_quote_cursor(db)
    assert restarted_cursor == 42


def test_unrecoverable_quote_gap_marks_setup_ambiguous(tmp_path: Path):
    """An unrecoverable tick gap while setup is OPEN_SIMULATED transitions it to AMBIGUOUS with evidence."""
    db = tmp_path / "journal.db"
    initialize(db)
    tracker = MissedSetupTracker(db)
    cand = _make_candidate("cand-gap", entry=2750.0, sl=2740.0, tp=2765.0, gen_time=T0)
    tracker.register_missed_candidate(cand, reason="OBSERVE_MODE")

    # Enter position
    tracker.on_tick("XAUUSDm", bid=2749.70, ask=2750.00, time_utc=T0 + timedelta(seconds=2))
    assert load_missed_setup(db, "cand-gap", tracker.policy_hash).status == MissedSetupStatus.OPEN_SIMULATED

    # Unrecoverable gap occurs
    t_gap = T0 + timedelta(seconds=30)
    updated = tracker.on_gap(
        "XAUUSDm",
        start_time_utc=T0 + timedelta(seconds=10),
        end_time_utc=t_gap,
        reason="RING_OVERFLOW",
        evidence={"lost_ticks": 120, "last_known_bid": 2750.0},
    )

    assert len(updated) == 1
    setup = load_missed_setup(db, "cand-gap", tracker.policy_hash)
    assert setup.status == MissedSetupStatus.AMBIGUOUS
    assert "DATA_GAP: RING_OVERFLOW" in setup.reason
    assert setup.ambiguity_details is not None
    assert setup.ambiguity_details["gap_reason"] == "RING_OVERFLOW"
    assert setup.ambiguity_details["evidence"]["lost_ticks"] == 120


# =========================================================================
# 10. No DB Lock Held During Inference
# =========================================================================

def test_no_db_lock_held_during_inference(tmp_path: Path):
    """Client function can query/write to the database while inference runs, proving no lock is held."""
    db = tmp_path / "journal.db"
    initialize(db)
    cand = _seed_history_and_cand(db, "cand-nolock")
    queue = D3EvaluationQueue(db, model_id="d3-model")
    rid = queue.enqueue(cand, evaluation_window="W1", policy_hash="p1", now_utc=T0)

    def db_accessing_client(payload):
        # Access DB during inference - this would deadlock if worker held a lock!
        with session(db) as con:
            con.execute("CREATE TABLE IF NOT EXISTS probe_test (id INT PRIMARY KEY)")
            con.execute("INSERT OR REPLACE INTO probe_test VALUES(1)")
        return {"action": "NO_CHANGE", "confidence": 0.88, "risk_multiplier": 1.0, "reason": "NO_LOCK_PROVED"}

    worker = ObservationWorker(db, client=db_accessing_client, model_id="d3-model")
    result_id = worker.run_once(T0)
    assert result_id == rid

    with session(db) as con:
        probe = con.execute("SELECT id FROM probe_test").fetchone()
        assert probe[0] == 1
