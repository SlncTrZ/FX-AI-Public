"""P7a & P7b TDD tests: Atomic dispatch, generic final fences, and durable lifecycle.

Updated: 2026-11-10 10:00
"""
from __future__ import annotations

import multiprocessing
import os
import sys
import threading
import time
from pathlib import Path

import pytest


# ---------------------------------------------------------------------------
# Helpers for multiprocessing lock & race tests (must be module-level picklable)
# ---------------------------------------------------------------------------

def _mp_hold_lock(lock_path_str: str, ready_q, release_evt) -> None:
    from forex_ai.execution.locking import file_lock

    with file_lock(Path(lock_path_str), exclusive=True, timeout_seconds=5.0):
        ready_q.put("LOCKED")
        release_evt.wait(timeout=5.0)


def _mp_crash_with_lock(lock_path_str: str, ready_evt) -> None:
    from forex_ai.execution.locking import CrossOSFileLock

    lock = CrossOSFileLock(Path(lock_path_str), exclusive=True, timeout_seconds=5.0)
    lock.acquire()
    ready_evt.set()
    os._exit(1)  # Simulate hard crash without calling release()


# ---------------------------------------------------------------------------
# Slice 1: Cross-OS File Locking (locking.py)
# ---------------------------------------------------------------------------

def test_p7a_locking_thread_exclusion_and_timeout(tmp_path):
    from forex_ai.execution.locking import LockTimeoutError, file_lock

    lock_path = tmp_path / "dispatch.lock"
    entered = threading.Event()
    release = threading.Event()
    errors: list[BaseException] = []

    def holder():
        try:
            with file_lock(lock_path, exclusive=True, timeout_seconds=2.0):
                entered.set()
                assert release.wait(timeout=3.0)
        except BaseException as exc:
            errors.append(exc)

    t = threading.Thread(target=holder)
    t.start()
    assert entered.wait(timeout=2.0)

    with pytest.raises(LockTimeoutError):
        with file_lock(lock_path, exclusive=True, timeout_seconds=0.05):
            pass

    release.set()
    t.join(timeout=3.0)
    assert not errors

    # Re-acquiring after clean release succeeds immediately
    with file_lock(lock_path, exclusive=True, timeout_seconds=0.5):
        pass


def test_p7a_locking_process_exclusion_and_crash_release(tmp_path):
    from forex_ai.execution.locking import LockTimeoutError, file_lock

    ctx = multiprocessing.get_context("spawn")
    lock_path = tmp_path / "proc.lock"

    # 1. Cross-process exclusion while held
    ready_q = ctx.Queue()
    release_evt = ctx.Event()
    proc = ctx.Process(target=_mp_hold_lock, args=(str(lock_path), ready_q, release_evt))
    proc.start()
    try:
        assert ready_q.get(timeout=10.0) == "LOCKED"
        with pytest.raises(LockTimeoutError):
            with file_lock(lock_path, exclusive=True, timeout_seconds=0.1):
                pass
    finally:
        release_evt.set()
        proc.join(timeout=10.0)
    assert proc.exitcode == 0

    # 2. Sudden crash (os._exit) releases OS handle lock so next acquirer succeeds
    crash_evt = ctx.Event()
    crash_proc = ctx.Process(target=_mp_crash_with_lock, args=(str(lock_path), crash_evt))
    crash_proc.start()
    assert crash_evt.wait(timeout=10.0)
    crash_proc.join(timeout=10.0)
    assert crash_proc.exitcode == 1

    with file_lock(lock_path, exclusive=True, timeout_seconds=1.0):
        pass


def test_p7a_controller_lock_waits_out_a_full_dispatch(tmp_path):
    """Regression: p7 flake -- a controller lock held longer than the 5.0s
    every call site passes must NOT time out a racing worker.

    On loaded Windows CI one dispatch_entry (which holds
    <db>.controller.lock for the whole claim -> fence -> send -> readback
    sequence) can exceed 5s, so the second mp worker raised LockTimeoutError
    and p7 failed 2 of 3 Windows runs on 75474e0. The controller lock waits
    at least CONTROLLER_LOCK_TIMEOUT_SECONDS (locking.py).
    """
    from forex_ai.execution.locking import (
        CONTROLLER_LOCK_TIMEOUT_SECONDS,
        CrossOSFileLock,
        file_lock,
    )

    lock_path = tmp_path / "mp_race.db.controller.lock"
    # The floor applies even though the caller asked for 5.0s.
    assert CONTROLLER_LOCK_TIMEOUT_SECONDS > 5.0
    assert CrossOSFileLock(lock_path, exclusive=True, timeout_seconds=5.0).timeout_seconds == CONTROLLER_LOCK_TIMEOUT_SECONDS

    entered = threading.Event()
    release = threading.Event()
    outcomes: list[float] = []
    errors: list[BaseException] = []

    def holder():
        with file_lock(lock_path, exclusive=True, timeout_seconds=5.0):
            entered.set()
            assert release.wait(timeout=10.0)

    def contender():
        t0 = time.monotonic()
        try:
            with file_lock(lock_path, exclusive=True, timeout_seconds=5.0):
                outcomes.append(time.monotonic() - t0)
        except BaseException as exc:  # must not raise LockTimeoutError
            errors.append(exc)

    t = threading.Thread(target=holder)
    t.start()
    assert entered.wait(timeout=10.0)
    c = threading.Thread(target=contender)
    c.start()
    time.sleep(6.0)  # holder now held the lock past the old 5.0s timeout
    release.set()
    c.join(timeout=30.0)
    t.join(timeout=10.0)
    assert not errors
    assert len(outcomes) == 1
    assert outcomes[0] >= 5.0, "contender must have waited out the old 5s timeout"


def test_p7a_locking_rejects_symlinks_directories_and_unsupported_configs(tmp_path, monkeypatch):
    from forex_ai.execution import locking
    from forex_ai.execution.locking import UnsupportedLockError, file_lock

    # Directory as lock path -> UnsupportedLockError
    with pytest.raises(UnsupportedLockError):
        with file_lock(tmp_path):
            pass

    # Symlink lock target (or broken symlink) -> UnsupportedLockError
    target = tmp_path / "real.lock"
    target.write_text("x", encoding="utf-8")
    link = tmp_path / "sym.lock"
    try:
        link.symlink_to(target)
    except OSError:
        # Fallback: simulate symlink check via monkeypatch if Windows privilege disabled
        monkeypatch.setattr(Path, "is_symlink", lambda self: self.name == "sym.lock")

    with pytest.raises(UnsupportedLockError):
        with file_lock(link):
            pass

    # Unsupported OS / missing backend fails closed
    monkeypatch.setattr(locking, "_platform_name", lambda: "plan9")
    with pytest.raises(UnsupportedLockError):
        with file_lock(tmp_path / "unsupported_os.lock"):
            pass
    monkeypatch.undo()

    if sys.platform == "win32":
        monkeypatch.setattr(locking, "msvcrt", None)
        with pytest.raises(UnsupportedLockError):
            with file_lock(tmp_path / "no_msvcrt.lock"):
                pass
        monkeypatch.undo()
        # Strict shared lock unsupported on Windows msvcrt
        with pytest.raises(UnsupportedLockError):
            with file_lock(tmp_path / "strict_shared.lock", exclusive=False, allow_exclusive_fallback=False):
                pass
    else:
        monkeypatch.setattr(locking, "fcntl", None)
        with pytest.raises(UnsupportedLockError):
            with file_lock(tmp_path / "no_fcntl.lock"):
                pass


# ---------------------------------------------------------------------------
# Slice 2: SQLite BEGIN IMMEDIATE CAS Claims, Reservations & Mutations (claims.py)
# ---------------------------------------------------------------------------

def _mp_claim_worker(db_path_str: str, worker_id: str, barrier_q, out_q) -> None:
    from datetime import datetime, timezone
    from forex_ai.execution.claims import claim_dispatch, ensure_claims_schema

    db = Path(db_path_str)
    ensure_claims_schema(db)
    barrier_q.put(worker_id)
    now = datetime(2026, 11, 10, 12, 0, tzinfo=timezone.utc)
    outcome = claim_dispatch(
        db,
        account_fingerprint="a" * 64,
        candidate_id="cand-race-1",
        intent_id=f"intent-{worker_id}",
        idempotency_key=f"idem-{worker_id}",
        worker_id=worker_id,
        fence_digest="f" * 64,
        now_utc=now,
    )
    out_q.put((worker_id, outcome.acquired, outcome.reason))


def test_p7a_claims_two_thread_and_two_process_unique_race(tmp_path):
    from datetime import datetime, timezone
    from forex_ai.execution.claims import ClaimState, cas_transition_claim, claim_dispatch, ensure_claims_schema

    now = datetime(2026, 11, 10, 12, 0, tzinfo=timezone.utc)
    db_threads = tmp_path / "threads.db"
    ensure_claims_schema(db_threads)

    barrier = threading.Barrier(2)
    results: list[tuple[str, bool, str | None]] = []
    lock = threading.Lock()

    def thread_worker(wid: str):
        barrier.wait(timeout=3.0)
        res = claim_dispatch(
            db_threads,
            account_fingerprint="a" * 64,
            candidate_id="cand-thread-race",
            intent_id=f"intent-{wid}",
            idempotency_key=f"idem-{wid}",
            worker_id=wid,
            fence_digest="f" * 64,
            now_utc=now,
        )
        with lock:
            results.append((wid, res.acquired, res.reason))

    t1 = threading.Thread(target=thread_worker, args=("w1",))
    t2 = threading.Thread(target=thread_worker, args=("w2",))
    t1.start()
    t2.start()
    t1.join(timeout=5.0)
    t2.join(timeout=5.0)

    assert len(results) == 2
    assert sum(1 for _, ok, _ in results if ok) == 1
    assert sum(1 for _, ok, reason in results if not ok and reason == "CLAIM_ALREADY_EXISTS") == 1

    # CAS stale-state rejection and non-release of SEND_STARTED
    winner_id = next(wid for wid, ok, _ in results if ok)
    claim_id = f"claim-{winner_id}"
    # Fetch actual claim via load_claim_by_candidate
    from forex_ai.execution.claims import load_claim_by_candidate, release_unsent_claim, ClaimConflictError

    winner = load_claim_by_candidate(db_threads, "a" * 64, "cand-thread-race")
    assert winner is not None
    assert winner.intent_id == f"intent-{winner_id}"
    started = cas_transition_claim(
        db_threads,
        winner.claim_id,
        expected_states=(ClaimState.CLAIMED,),
        target_state=ClaimState.SEND_STARTED,
        now_utc=now,
        reason="DISPATCH",
    )
    assert started.state is ClaimState.SEND_STARTED
    with pytest.raises(ClaimConflictError):
        cas_transition_claim(
            db_threads,
            winner.claim_id,
            expected_states=(ClaimState.CLAIMED,),
            target_state=ClaimState.SEND_STARTED,
            now_utc=now,
        )
    with pytest.raises(ClaimConflictError):
        release_unsent_claim(db_threads, winner.claim_id, now_utc=now)

    # 2-process race
    db_procs = tmp_path / "procs.db"
    ensure_claims_schema(db_procs)
    ctx = multiprocessing.get_context("spawn")
    bq = ctx.Queue()
    oq = ctx.Queue()
    p1 = ctx.Process(target=_mp_claim_worker, args=(str(db_procs), "p1", bq, oq))
    p2 = ctx.Process(target=_mp_claim_worker, args=(str(db_procs), "p2", bq, oq))
    p1.start()
    p2.start()
    p1.join(timeout=10.0)
    p2.join(timeout=10.0)
    assert p1.exitcode == 0 and p2.exitcode == 0
    proc_outcomes = [oq.get(timeout=2.0), oq.get(timeout=2.0)]
    assert sum(1 for _, ok, _ in proc_outcomes if ok) == 1
    assert sum(1 for _, ok, _ in proc_outcomes if not ok) == 1


def test_p7a_risk_reservations_and_mutations_enforce_atomic_invariants(tmp_path):
    from datetime import datetime, timedelta, timezone
    from decimal import Decimal
    from forex_ai.execution.claims import (
        MutationConflictError,
        MutationOperation,
        MutationState,
        RiskReservationError,
        cas_transition_mutation,
        create_mutation,
        ensure_claims_schema,
        release_risk_reservation,
        reserve_risk,
    )

    now = datetime(2026, 11, 10, 12, 0, tzinfo=timezone.utc)
    db = tmp_path / "claims.db"
    ensure_claims_schema(db)

    r1 = reserve_risk(
        db,
        reservation_id="res-1",
        account_fingerprint="a" * 64,
        candidate_id="cand-1",
        intent_id="intent-1",
        symbol="EURUSD",
        side="BUY",
        reserved_volume=Decimal("0.10"),
        reserved_risk_amount=Decimal("10.00"),
        reserved_margin=Decimal("20.00"),
        expires_at_utc=now + timedelta(minutes=5),
        now_utc=now,
        max_active_orders=1,
        max_total_risk=Decimal("15.00"),
    )
    assert r1.status.value == "RESERVED"

    # Second candidate exceeds max_active_orders=1
    with pytest.raises(RiskReservationError, match="MAX_ACTIVE_ORDERS_RESERVED"):
        reserve_risk(
            db,
            reservation_id="res-2",
            account_fingerprint="a" * 64,
            candidate_id="cand-2",
            intent_id="intent-2",
            symbol="EURUSD",
            side="BUY",
            reserved_volume=Decimal("0.05"),
            reserved_risk_amount=Decimal("4.00"),
            reserved_margin=Decimal("10.00"),
            expires_at_utc=now + timedelta(minutes=5),
            now_utc=now,
            max_active_orders=1,
            max_total_risk=Decimal("15.00"),
        )

    release_risk_reservation(db, "intent-1", now_utc=now)
    # After release, cand-2 can reserve slot
    r2 = reserve_risk(
        db,
        reservation_id="res-2",
        account_fingerprint="a" * 64,
        candidate_id="cand-2",
        intent_id="intent-2",
        symbol="EURUSD",
        side="BUY",
        reserved_volume=Decimal("0.05"),
        reserved_risk_amount=Decimal("4.00"),
        reserved_margin=Decimal("10.00"),
        expires_at_utc=now + timedelta(minutes=5),
        now_utc=now,
        max_active_orders=1,
        max_total_risk=Decimal("15.00"),
    )
    assert r2.status.value == "RESERVED"

    # Mutation table: in-flight MODIFY blocks concurrent MODIFY until reconciled
    m1 = create_mutation(
        db,
        mutation_id="mut-1",
        intent_id="intent-2",
        account_fingerprint="a" * 64,
        operation_type=MutationOperation.MODIFY,
        idempotency_key="mut-key-1",
        request_payload={"sl": 1.095},
        expected_sl=Decimal("1.095"),
        expected_tp=Decimal("1.120"),
        now_utc=now,
    )
    with pytest.raises(MutationConflictError, match="IN_FLIGHT_MUTATION_EXISTS"):
        create_mutation(
            db,
            mutation_id="mut-2",
            intent_id="intent-2",
            account_fingerprint="a" * 64,
            operation_type=MutationOperation.MODIFY,
            idempotency_key="mut-key-2",
            request_payload={"sl": 1.098},
            expected_sl=Decimal("1.098"),
            expected_tp=Decimal("1.120"),
            now_utc=now,
        )
    cas_transition_mutation(
        db,
        "mut-1",
        expected_states=(MutationState.CREATED,),
        target_state=MutationState.SEND_STARTED,
        now_utc=now,
    )
    cas_transition_mutation(
        db,
        "mut-1",
        expected_states=(MutationState.SEND_STARTED,),
        target_state=MutationState.UNKNOWN,
        now_utc=now,
    )
    # UNKNOWN still blocks second MODIFY!
    with pytest.raises(MutationConflictError, match="IN_FLIGHT_MUTATION_EXISTS"):
        create_mutation(
            db,
            mutation_id="mut-2",
            intent_id="intent-2",
            account_fingerprint="a" * 64,
            operation_type=MutationOperation.MODIFY,
            idempotency_key="mut-key-2",
            request_payload={"sl": 1.098},
            expected_sl=Decimal("1.098"),
            expected_tp=Decimal("1.120"),
            now_utc=now,
        )
    cas_transition_mutation(
        db,
        "mut-1",
        expected_states=(MutationState.UNKNOWN,),
        target_state=MutationState.RECONCILED,
        now_utc=now,
    )
    # Once RECONCILED, a subsequent MODIFY is allowed
    m2 = create_mutation(
        db,
        mutation_id="mut-2",
        intent_id="intent-2",
        account_fingerprint="a" * 64,
        operation_type=MutationOperation.MODIFY,
        idempotency_key="mut-key-2",
        request_payload={"sl": 1.098},
        expected_sl=Decimal("1.098"),
        expected_tp=Decimal("1.120"),
        now_utc=now,
    )
    assert m2.state is MutationState.CREATED


# ---------------------------------------------------------------------------
# Slice 3: Generic Final Safety Fences (fences.py)
# ---------------------------------------------------------------------------

def _valid_fence_fixture(tmp_path):
    from datetime import datetime, timedelta, timezone
    from decimal import Decimal
    from forex_ai.execution.claims import MutationOperation, ensure_claims_schema, reserve_risk
    from forex_ai.journal.db import initialize
    from forex_ai.journal.integration_repository import TradingControlState, save_trading_control
    from forex_ai.macro.models import FreshnessPolicy, MacroRegime, MacroSnapshot
    from forex_ai.mt5.contracts import SafetySnapshot, SymbolContract
    from forex_ai.mt5.symbols import account_mapping_fingerprint
    from forex_ai.release_identity import bundle_fingerprint
    from forex_ai.risk.account_guard import account_fingerprint, bind_account
    from forex_ai.risk.broker_engine import BrokerRiskResult

    now = datetime(2026, 11, 10, 12, 0, tzinfo=timezone.utc)
    db = tmp_path / "fences.db"
    initialize(db)
    ensure_claims_schema(db)
    save_trading_control(db, TradingControlState(armed=True, arm_expires_at_utc=now + timedelta(hours=1), kill_switch=False, maintenance_mode=False, reason="TEST_ARM"))

    acct = {"login": 12345, "server": "Broker-Demo", "currency": "USD", "trade_allowed": True, "trade_expert": True, "trade_mode": 0}
    term = {"connected": True, "trade_allowed": True, "tradeapi_disabled": False}
    bind_path = tmp_path / "account_fingerprint"
    bound_fp = bind_account(acct, path=bind_path)
    assert bound_fp == account_fingerprint(acct)

    cfg_path = tmp_path / "strategy.yaml"
    cfg_bytes = b"schema_version: 1\nstrategies: {}\n"
    cfg_path.write_bytes(cfg_bytes)
    import hashlib
    cfg_sha = hashlib.sha256(cfg_bytes).hexdigest()

    contract = SymbolContract(
        symbol="EURUSDm", digits=5, point=0.00001, trade_tick_size=0.00001, trade_contract_size=100000,
        volume_min=0.01, volume_max=100.0, volume_step=0.01, filling_mode=3,
    )
    mapping = {"EURUSD": "EURUSDm"}
    mapping_fp = account_mapping_fingerprint(mapping)

    safety = SafetySnapshot(
        account_fingerprint="a" * 64, contracts_fingerprint="b" * 64,
        reconciled=True, blocking_reasons=(), captured_at_utc=now - timedelta(seconds=2),
    )
    risk = BrokerRiskResult(
        candidate_id="cand-fence-1", side="BUY", approved=True, reason_codes=(),
        normalized_symbol="EURUSDm", normalized_volume=Decimal("0.10"),
        executable_entry=Decimal("1.1000"), stop_loss=Decimal("1.0900"), take_profit=Decimal("1.1200"),
        projected_loss_account_currency=Decimal("10.00"), margin_required=Decimal("20.00"),
        risk_profile_fingerprint="rp" * 32, safety_snapshot_fingerprint=safety.fingerprint,
        expires_at_utc=now + timedelta(minutes=5),
    )
    reserve_risk(
        db,
        account_fingerprint=bound_fp,
        candidate_id="cand-fence-1",
        intent_id="intent-fence-1",
        symbol="EURUSDm",
        side="BUY",
        reserved_volume=Decimal("0.10"),
        reserved_risk_amount=Decimal("10.00"),
        reserved_margin=Decimal("20.00"),
        expires_at_utc=now + timedelta(minutes=5),
        now_utc=now,
    )
    macro = MacroSnapshot(
        snapshot_id="macro-1", captured_at_utc=now - timedelta(seconds=10),
        regime=MacroRegime.RISK_ON, sources=(), scheduled_events=(),
    )
    macro_policy = FreshnessPolicy(ttl_seconds=300)
    bundle_body = {"release_id": "v0.1.12", "frontend_sha256": "x" * 64}
    bundle = {**bundle_body, "bundle_fingerprint": bundle_fingerprint(bundle_body)}
    cutover_home = tmp_path / "cutover_home"
    cutover_home.mkdir(parents=True, exist_ok=True)

    return {
        "now": now,
        "db": db,
        "acct": acct,
        "term": term,
        "bind_path": bind_path,
        "bound_fp": bound_fp,
        "cfg_path": cfg_path,
        "cfg_sha": cfg_sha,
        "contract": contract,
        "mapping": mapping,
        "mapping_fp": mapping_fp,
        "safety": safety,
        "risk": risk,
        "macro": macro,
        "macro_policy": macro_policy,
        "bundle": bundle,
        "cutover_home": cutover_home,
    }


def test_p7a_final_fences_pass_and_audit_when_all_valid(tmp_path):
    from decimal import Decimal
    from forex_ai.execution.claims import MutationOperation
    from forex_ai.execution.fences import FenceContext, enforce_final_fences
    from forex_ai.journal.db import session

    f = _valid_fence_fixture(tmp_path)
    ctx = FenceContext(
        db_path=f["db"],
        operation=MutationOperation.ENTRY,
        intent_id="intent-fence-1",
        candidate_id="cand-fence-1",
        symbol="EURUSDm",
        side="BUY",
        volume=Decimal("0.10"),
        now_utc=f["now"],
        execution_enabled=True,
        strategy_id="supertrend_volume",
        expected_config_fingerprint="cfg" + "0" * 61,
        live_config_fingerprint="cfg" + "0" * 61,
        strategy_can_trade=True,
        config_path=f["cfg_path"],
        pre_send_config_sha256=f["cfg_sha"],
        expected_risk_profile_fingerprint="rp" * 32,
        live_risk_profile_fingerprint="rp" * 32,
        cutover_home=f["cutover_home"],
        expected_release_id="v0.1.12",
        live_release_id="v0.1.12",
        release_bundle=f["bundle"],
        require_release_identity=True,
        account_info=f["acct"],
        terminal_info=f["term"],
        expected_account_fingerprint=f["bound_fp"],
        account_binding_path=f["bind_path"],
        expected_trade_mode=0,
        contract=f["contract"],
        expected_contract_fingerprint=f["contract"].contract_fingerprint,
        symbol_mapping=f["mapping"],
        expected_mapping_fingerprint=f["mapping_fp"],
        candidate_expires_at_utc=f["now"] + __import__("datetime").timedelta(minutes=5),
        fresh_risk_result=f["risk"],
        expected_entry=Decimal("1.1000"),
        expected_stop_loss=Decimal("1.0900"),
        expected_take_profit=Decimal("1.1200"),
        macro_snapshot=f["macro"],
        macro_policy=f["macro_policy"],
        safety_snapshot=f["safety"],
        expected_safety_snapshot_fingerprint=f["safety"].fingerprint,
        expected_decision_snapshot_digest="d" * 64,
        live_decision_snapshot_digest="d" * 64,
    )
    report = enforce_final_fences(ctx)
    assert report.passed
    assert report.blocking_reasons == ()
    assert len(report.fence_digest) == 64

    with session(f["db"]) as con:
        row = con.execute(
            "SELECT event_type, entity_id, payload_json FROM audit_events WHERE event_type='EXECUTION_FINAL_FENCE' ORDER BY id DESC LIMIT 1"
        ).fetchone()
    assert row is not None
    import json
    payload = json.loads(row["payload_json"])
    assert payload["passed"] is True
    assert payload["reasons"] == []


@pytest.mark.parametrize(
    ("case_name", "expected_reason"),
    [
        ("execution_disabled", "EXECUTION_DISABLED"),
        ("control_disarmed", "CONTROL_DISARMED"),
        ("kill_switch", "KILL_SWITCH_ACTIVE"),
        ("unresolved_unknown_claim", "UNRESOLVED_UNKNOWN"),
        ("config_fingerprint_mismatch", "CONFIG_FINGERPRINT_MISMATCH"),
        ("edit_before_send", "CONFIG_EDITED_BEFORE_SEND"),
        ("strategy_observe", "STRATEGY_NOT_IN_TRADE_MODE"),
        ("cutover_marker", "RELEASE_CUTOVER_IN_PROGRESS"),
        ("release_mismatch", "RELEASE_IDENTITY_MISMATCH"),
        ("account_mismatch", "ACCOUNT_IDENTITY_MISMATCH"),
        ("terminal_disconnected", "TERMINAL_DISCONNECTED"),
        ("terminal_trade_disabled", "TERMINAL_TRADE_DISABLED"),
        ("contract_fingerprint_mismatch", "CONTRACT_FINGERPRINT_MISMATCH"),
        ("mapping_fingerprint_mismatch", "SYMBOL_MAPPING_FINGERPRINT_MISMATCH"),
        ("risk_reservation_missing", "RISK_RESERVATION_MISSING"),
        ("fresh_risk_drifted", "FRESH_VOLUME_CHANGED"),
        ("macro_unavailable", "MACRO_STATUS_UNAVAILABLE"),
        ("macro_stale", "MACRO_STATUS_STALE"),
        ("macro_blackout", "MACRO_EVENT_BLACKOUT"),
        ("snapshot_mutated", "IMMUTABLE_SNAPSHOT_MISMATCH"),
        ("safety_unreconciled", "SAFETY_SNAPSHOT_BLOCKED"),
        ("audit_failure", "AUDIT_LOG_FAILED"),
    ],
)
def test_p7a_every_final_fence_blocks_with_zero_sends(tmp_path, monkeypatch, case_name, expected_reason):
    from dataclasses import replace
    from datetime import timedelta
    from decimal import Decimal
    from forex_ai.execution import fences
    from forex_ai.execution.claims import ClaimState, MutationOperation, cas_transition_claim, claim_dispatch, release_risk_reservation
    from forex_ai.execution.fences import FenceBlockedError, FenceContext, enforce_final_fences
    from forex_ai.journal.integration_repository import TradingControlState, save_trading_control
    from forex_ai.macro.models import MacroRegime, ScheduledEvent
    from forex_ai.release_identity import cutover_marker

    f = _valid_fence_fixture(tmp_path)
    now = f["now"]
    base = FenceContext(
        db_path=f["db"],
        operation=MutationOperation.ENTRY,
        intent_id="intent-fence-1",
        candidate_id="cand-fence-1",
        symbol="EURUSDm",
        side="BUY",
        volume=Decimal("0.10"),
        now_utc=now,
        execution_enabled=True,
        strategy_id="supertrend_volume",
        expected_config_fingerprint="cfg" + "0" * 61,
        live_config_fingerprint="cfg" + "0" * 61,
        strategy_can_trade=True,
        config_path=f["cfg_path"],
        pre_send_config_sha256=f["cfg_sha"],
        expected_risk_profile_fingerprint="rp" * 32,
        live_risk_profile_fingerprint="rp" * 32,
        cutover_home=f["cutover_home"],
        expected_release_id="v0.1.12",
        live_release_id="v0.1.12",
        release_bundle=f["bundle"],
        require_release_identity=True,
        account_info=f["acct"],
        terminal_info=f["term"],
        expected_account_fingerprint=f["bound_fp"],
        account_binding_path=f["bind_path"],
        expected_trade_mode=0,
        contract=f["contract"],
        expected_contract_fingerprint=f["contract"].contract_fingerprint,
        symbol_mapping=f["mapping"],
        expected_mapping_fingerprint=f["mapping_fp"],
        candidate_expires_at_utc=now + timedelta(minutes=5),
        fresh_risk_result=f["risk"],
        expected_entry=Decimal("1.1000"),
        expected_stop_loss=Decimal("1.0900"),
        expected_take_profit=Decimal("1.1200"),
        macro_snapshot=f["macro"],
        macro_policy=f["macro_policy"],
        safety_snapshot=f["safety"],
        expected_safety_snapshot_fingerprint=f["safety"].fingerprint,
        expected_decision_snapshot_digest="d" * 64,
        live_decision_snapshot_digest="d" * 64,
    )

    if case_name == "execution_disabled":
        ctx = replace(base, execution_enabled=False)
    elif case_name == "control_disarmed":
        save_trading_control(f["db"], TradingControlState(armed=False, kill_switch=False, reason="disarm"))
        ctx = base
    elif case_name == "kill_switch":
        save_trading_control(f["db"], TradingControlState(armed=True, kill_switch=True, reason="kill"))
        ctx = base
    elif case_name == "unresolved_unknown_claim":
        out = claim_dispatch(
            f["db"], account_fingerprint=f["bound_fp"], candidate_id="other-cand",
            intent_id="other-intent", idempotency_key="other-key", worker_id="w1",
            fence_digest="0" * 64, now_utc=now,
        )
        assert out.claim is not None
        cas_transition_claim(f["db"], out.claim.claim_id, expected_states=(ClaimState.CLAIMED,), target_state=ClaimState.UNKNOWN, now_utc=now)
        ctx = base
    elif case_name == "config_fingerprint_mismatch":
        ctx = replace(base, live_config_fingerprint="changed" + "0" * 57)
    elif case_name == "edit_before_send":
        f["cfg_path"].write_bytes(b"schema_version: 1\nstrategies:\n  edited: true\n")
        ctx = base
    elif case_name == "strategy_observe":
        ctx = replace(base, strategy_can_trade=False)
    elif case_name == "cutover_marker":
        marker = cutover_marker(f["cutover_home"])
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text("cutover", encoding="utf-8")
        ctx = base
    elif case_name == "release_mismatch":
        ctx = replace(base, live_release_id="v0.1.99")
    elif case_name == "account_mismatch":
        ctx = replace(base, account_info={**f["acct"], "login": 99999})
    elif case_name == "terminal_disconnected":
        ctx = replace(base, terminal_info={**f["term"], "connected": False})
    elif case_name == "terminal_trade_disabled":
        ctx = replace(base, terminal_info={**f["term"], "trade_allowed": False})
    elif case_name == "contract_fingerprint_mismatch":
        ctx = replace(base, expected_contract_fingerprint="z" * 64)
    elif case_name == "mapping_fingerprint_mismatch":
        ctx = replace(base, expected_mapping_fingerprint="m" * 64)
    elif case_name == "risk_reservation_missing":
        release_risk_reservation(f["db"], "intent-fence-1", now_utc=now)
        ctx = base
    elif case_name == "fresh_risk_drifted":
        ctx = replace(base, fresh_risk_result=replace(f["risk"], normalized_volume=Decimal("0.20")))
    elif case_name == "macro_unavailable":
        ctx = replace(base, macro_snapshot=replace(f["macro"], regime=MacroRegime.UNAVAILABLE))
    elif case_name == "macro_stale":
        ctx = replace(base, macro_snapshot=replace(f["macro"], captured_at_utc=now - timedelta(hours=2)))
    elif case_name == "macro_blackout":
        ev = ScheduledEvent("cpi", "US CPI", now + timedelta(minutes=2), "HIGH", ("USD",))
        ctx = replace(base, macro_snapshot=replace(f["macro"], scheduled_events=(ev,)))
    elif case_name == "snapshot_mutated":
        ctx = replace(base, live_decision_snapshot_digest="mutated" + "0" * 57)
    elif case_name == "safety_unreconciled":
        ctx = replace(base, safety_snapshot=f["safety"].model_copy(update={"reconciled": False}))
    elif case_name == "audit_failure":
        def boom(*_args, **_kwargs):
            raise RuntimeError("audit disk full")
        monkeypatch.setattr(fences, "log_audit_event", boom)
        ctx = base
    else:
        raise AssertionError(case_name)

    sends = 0
    with pytest.raises(FenceBlockedError) as exc_info:
        enforce_final_fences(ctx)
        sends += 1  # pragma: no cover

    assert sends == 0
    assert expected_reason in exc_info.value.reasons


# ---------------------------------------------------------------------------
# Slice 4: State Original-R, MT5 Cancel, Reconcile Stronger-Stop, Readiness
# ---------------------------------------------------------------------------

def test_p7b_order_intent_immutable_original_r_and_tightening():
    from datetime import datetime, timezone
    from decimal import Decimal
    from forex_ai.execution.state import ExecutionState, OrderIntent

    now = datetime(2026, 11, 10, 12, 0, tzinfo=timezone.utc)
    intent = OrderIntent(
        intent_id="intent-r-1",
        candidate_id="cand-r-1",
        idempotency_key="key-r-1",
        symbol="EURUSD",
        side="BUY",
        volume=Decimal("0.10"),
        entry=Decimal("1.1000"),
        stop_loss=Decimal("1.0900"),
        take_profit=Decimal("1.1200"),
        state=ExecutionState.RECONCILED,
        created_at_utc=now,
    ).anchor_original_r()

    assert intent.original_entry == Decimal("1.1000")
    assert intent.original_stop_loss == Decimal("1.0900")
    assert intent.original_risk_distance == Decimal("0.0100")

    tightened = intent.with_tightened_protection(
        stop_loss=Decimal("1.1000"),
        take_profit=Decimal("1.1200"),
        reason="BREAKEVEN",
    )
    assert tightened.stop_loss == Decimal("1.1000")
    assert tightened.original_entry == Decimal("1.1000")
    assert tightened.original_stop_loss == Decimal("1.0900")
    assert tightened.original_risk_distance == Decimal("0.0100")

    # Loosening SL must be rejected
    with pytest.raises(ValueError, match="SL_LOOSENING_FORBIDDEN"):
        tightened.with_tightened_protection(stop_loss=Decimal("1.0950"))

    # Mutating original R in transition must be rejected
    with pytest.raises(ValueError, match="ORIGINAL_R_IS_IMMUTABLE"):
        tightened.transition(ExecutionState.CLOSED, original_risk_distance=Decimal("0.0050"))


def test_p7b_build_cancel_request_and_stronger_stop_reconcile():
    from datetime import datetime, timezone
    from decimal import Decimal
    from forex_ai.execution.mt5 import MT5MarketRequestPolicy, MT5RequestError, build_cancel_request
    from forex_ai.execution.reconcile import reconcile_intent
    from forex_ai.execution.state import ExecutionState, OrderIntent
    from forex_ai.mt5.contracts import BrokerOrder, BrokerPosition, SymbolContract

    now = datetime(2026, 11, 10, 12, 0, tzinfo=timezone.utc)
    consts = {"TRADE_ACTION_REMOVE": 8}
    pol = MT5MarketRequestPolicy(deviation_points=20, magic=260904)
    order = BrokerOrder(ticket=5001, symbol="EURUSD", volume_initial=0.1, volume_current=0.1, price_open=1.095)

    req = build_cancel_request(order, constants=consts, policy=pol)
    assert req["action"] == 8
    assert req["order"] == 5001
    assert req["symbol"] == "EURUSD"
    assert req["magic"] == 260904

    with pytest.raises(MT5RequestError):
        build_cancel_request(0, symbol="EURUSD", constants=consts)
    with pytest.raises(MT5RequestError):
        build_cancel_request(order, constants={})

    contract = SymbolContract(
        symbol="EURUSD", digits=5, point=0.00001, trade_tick_size=0.00001,
        trade_contract_size=100000, volume_min=0.01, volume_max=100, volume_step=0.01,
    )
    buy_intent = OrderIntent(
        "i-buy", "c-buy", "k-buy", "EURUSD", "BUY",
        Decimal("0.10"), Decimal("1.1000"), Decimal("1.0900"), Decimal("1.1200"),
        ExecutionState.FILLED, now, broker_position_ticket=701, filled_volume=Decimal("0.10"),
    )
    stronger_buy_pos = BrokerPosition(
        ticket=701, symbol="EURUSD", side="BUY", volume=0.10,
        price_open=1.1000, price_current=1.1050, sl=1.0950, tp=1.1200,
    )
    looser_buy_pos = stronger_buy_pos.model_copy(update={"sl": 1.0850})

    # Default allow_stronger_stop=False preserves strict match requirement
    strict_res = reconcile_intent(buy_intent, positions=(stronger_buy_pos,), contract=contract)
    assert "PROTECTION_MISMATCH" in strict_res.blocking_reasons
    assert strict_res.intent.state is ExecutionState.FILLED

    # allow_stronger_stop=True accepts stronger SL (higher for BUY) and rejects looser SL
    stronger_res = reconcile_intent(buy_intent, positions=(stronger_buy_pos,), contract=contract, allow_stronger_stop=True)
    assert stronger_res.intent.state is ExecutionState.RECONCILED
    assert not stronger_res.blocking_reasons

    looser_res = reconcile_intent(buy_intent, positions=(looser_buy_pos,), contract=contract, allow_stronger_stop=True)
    assert "PROTECTION_MISMATCH" in looser_res.blocking_reasons
    assert looser_res.intent.state is ExecutionState.FILLED

    # SELL stronger stop = lower SL
    sell_intent = OrderIntent(
        "i-sell", "c-sell", "k-sell", "EURUSD", "SELL",
        Decimal("0.10"), Decimal("1.1000"), Decimal("1.1100"), Decimal("1.0800"),
        ExecutionState.FILLED, now, broker_position_ticket=702, filled_volume=Decimal("0.10"),
    )
    stronger_sell_pos = BrokerPosition(
        ticket=702, symbol="EURUSD", side="SELL", volume=0.10,
        price_open=1.1000, price_current=1.0950, sl=1.1050, tp=1.0800,
    )
    looser_sell_pos = stronger_sell_pos.model_copy(update={"sl": 1.1150})
    assert reconcile_intent(sell_intent, positions=(stronger_sell_pos,), contract=contract, allow_stronger_stop=True).intent.state is ExecutionState.RECONCILED
    assert "PROTECTION_MISMATCH" in reconcile_intent(sell_intent, positions=(looser_sell_pos,), contract=contract, allow_stronger_stop=True).blocking_reasons


def test_p7b_readiness_granular_permissions_and_unresolved_claims(tmp_path, monkeypatch):
    from datetime import datetime, timedelta, timezone
    from types import SimpleNamespace
    from forex_ai.execution.claims import ClaimState, cas_transition_claim, claim_dispatch
    from forex_ai.execution.readiness import assess_execution_readiness, detailed_broker_trade_permissions
    from forex_ai.journal.db import initialize
    from forex_ai.journal.integration_repository import TradingControlState, save_trading_control
    from forex_ai.runtime import ops

    now = datetime(2026, 11, 10, 12, 0, tzinfo=timezone.utc)
    db = tmp_path / "ready.db"
    initialize(db)
    import sqlite3
    from contextlib import closing
    with closing(sqlite3.connect(db)) as con:
        con.execute("INSERT INTO runtime_heartbeats(timestamp_utc,health_state,reason,payload_json) VALUES(?,?,?,?)", (now.isoformat(), "HEALTHY", "ok", "{}"))
        con.commit()
    save_trading_control(db, TradingControlState(True, now + timedelta(hours=1), False, False, "arm"))
    monkeypatch.setattr(ops.shutil, "disk_usage", lambda _: SimpleNamespace(free=10**12))

    assert detailed_broker_trade_permissions(
        {"trade_allowed": False, "trade_expert": True},
        {"connected": False, "trade_allowed": True, "tradeapi_disabled": True},
    ) == ("TERMINAL_DISCONNECTED", "TERMINAL_TRADEAPI_DISABLED", "ACCOUNT_TRADE_DISABLED")

    out = claim_dispatch(
        db, account_fingerprint="a" * 64, candidate_id="c1", intent_id="i1",
        idempotency_key="k1", worker_id="w1", fence_digest="f" * 64, now_utc=now,
    )
    assert out.claim is not None
    cas_transition_claim(db, out.claim.claim_id, expected_states=(ClaimState.CLAIMED,), target_state=ClaimState.UNKNOWN, now_utc=now)
    blockers = assess_execution_readiness(
        db, execution_enabled=True, account_identity_bound=True, now_utc=now,
    )
    assert "UNRESOLVED_CLAIM_OR_MUTATION" in blockers


# ---------------------------------------------------------------------------
# Slice 5: Unified Durable Lifecycle, EmergencyReduceOnlyAuthority, Crash/Race/Readback
# ---------------------------------------------------------------------------

def _mp_lifecycle_race_worker(
    db_path_str: str,
    cfg_path_str: str,
    bind_path_str: str,
    cutover_home_str: str,
    send_log_path_str: str,
    worker_id: str,
    barrier_evt,
    out_q,
) -> None:
    import hashlib
    from datetime import datetime, timedelta, timezone
    from decimal import Decimal
    from forex_ai.execution.claims import MutationOperation, ensure_claims_schema
    from forex_ai.execution.fences import FenceContext
    from forex_ai.execution.lifecycle import BrokerReadbackSnapshot, DurableExecutionLifecycle
    from forex_ai.execution.mt5 import MT5RetcodeClassifier, order_check_passed
    from forex_ai.execution.state import ExecutionState, OrderIntent
    from forex_ai.macro.models import FreshnessPolicy, MacroRegime, MacroSnapshot
    from forex_ai.mt5.contracts import BrokerDeal, BrokerOrder, BrokerPosition, SafetySnapshot, SymbolContract
    from forex_ai.mt5.symbols import account_mapping_fingerprint
    from forex_ai.release_identity import bundle_fingerprint
    from forex_ai.risk.account_guard import account_fingerprint
    from forex_ai.risk.broker_engine import BrokerRiskResult

    db = Path(db_path_str)
    ensure_claims_schema(db)
    now = datetime(2026, 11, 10, 12, 0, tzinfo=timezone.utc)
    acct = {"login": 12345, "server": "Broker-Demo", "currency": "USD", "trade_allowed": True, "trade_expert": True, "trade_mode": 0}
    term = {"connected": True, "trade_allowed": True, "tradeapi_disabled": False}
    acct_fp = account_fingerprint(acct)
    cfg_sha = hashlib.sha256(Path(cfg_path_str).read_bytes()).hexdigest()
    contract = SymbolContract(
        symbol="EURUSDm", digits=5, point=0.00001, trade_tick_size=0.00001, trade_contract_size=100000,
        volume_min=0.01, volume_max=100.0, volume_step=0.01, filling_mode=3,
    )
    mapping = {"EURUSD": "EURUSDm"}
    safety = SafetySnapshot(
        account_fingerprint="a" * 64, contracts_fingerprint="b" * 64,
        reconciled=True, blocking_reasons=(), captured_at_utc=now - timedelta(seconds=1),
    )
    risk = BrokerRiskResult(
        candidate_id="cand-mp-race", side="BUY", approved=True, reason_codes=(),
        normalized_symbol="EURUSDm", normalized_volume=Decimal("0.10"),
        executable_entry=Decimal("1.1000"), stop_loss=Decimal("1.0900"), take_profit=Decimal("1.1200"),
        projected_loss_account_currency=Decimal("10.00"), margin_required=Decimal("20.00"),
        risk_profile_fingerprint="rp" * 32, safety_snapshot_fingerprint=safety.fingerprint,
        expires_at_utc=now + timedelta(minutes=5),
    )
    bundle_body = {"release_id": "v0.1.12", "frontend_sha256": "x" * 64}
    bundle = {**bundle_body, "bundle_fingerprint": bundle_fingerprint(bundle_body)}
    macro = MacroSnapshot("m1", now - timedelta(seconds=5), MacroRegime.RISK_ON, (), ())
    macro_policy = FreshnessPolicy(ttl_seconds=300)

    intent = OrderIntent(
        intent_id=f"intent-mp-{worker_id}",
        candidate_id="cand-mp-race",
        idempotency_key=f"idem-mp-{worker_id}",
        symbol="EURUSDm",
        side="BUY",
        volume=Decimal("0.10"),
        entry=Decimal("1.1000"),
        stop_loss=Decimal("1.0900"),
        take_profit=Decimal("1.1200"),
        state=ExecutionState.INTENT_CREATED,
        created_at_utc=now,
    )
    consts = {
        "TRADE_RETCODE_DONE": 10009, "TRADE_RETCODE_PLACED": 10008, "TRADE_RETCODE_DONE_PARTIAL": 10010,
        "TRADE_RETCODE_TIMEOUT": 10012, "TRADE_RETCODE_CONNECTION": 10031,
        "TRADE_RETCODE_REQUOTE": 10004, "TRADE_RETCODE_PRICE_CHANGED": 10020,
        "TRADE_RETCODE_PRICE_OFF": 10021, "TRADE_RETCODE_TOO_MANY_REQUESTS": 10024,
    }
    classifier = MT5RetcodeClassifier(consts)

    def build_fence(cur_intent: OrderIntent) -> FenceContext:
        return FenceContext(
            db_path=db, operation=MutationOperation.ENTRY, intent_id=cur_intent.intent_id,
            candidate_id=cur_intent.candidate_id, symbol=cur_intent.symbol, side=cur_intent.side,
            volume=cur_intent.volume, now_utc=now, execution_enabled=True,
            strategy_id="supertrend_volume", expected_config_fingerprint="c" * 64,
            live_config_fingerprint="c" * 64, strategy_can_trade=True,
            config_path=Path(cfg_path_str), pre_send_config_sha256=cfg_sha,
            expected_risk_profile_fingerprint="rp" * 32, live_risk_profile_fingerprint="rp" * 32,
            cutover_home=Path(cutover_home_str), expected_release_id="v0.1.12",
            live_release_id="v0.1.12", release_bundle=bundle, require_release_identity=True,
            account_info=acct, terminal_info=term, expected_account_fingerprint=acct_fp,
            account_binding_path=Path(bind_path_str), expected_trade_mode=0,
            contract=contract, expected_contract_fingerprint=contract.contract_fingerprint,
            symbol_mapping=mapping, expected_mapping_fingerprint=account_mapping_fingerprint(mapping),
            candidate_expires_at_utc=now + timedelta(minutes=5), fresh_risk_result=risk,
            expected_entry=Decimal("1.1000"), expected_stop_loss=Decimal("1.0900"),
            expected_take_profit=Decimal("1.1200"), macro_snapshot=macro, macro_policy=macro_policy,
            safety_snapshot=safety, expected_safety_snapshot_fingerprint=safety.fingerprint,
        )

    def fake_send(_req):
        with open(send_log_path_str, "a", encoding="utf-8") as fh:
            fh.write(worker_id + "\n")
        return {"retcode": 10009, "order": 7001, "deal": 8001, "volume": 0.10}

    def readback() -> BrokerReadbackSnapshot:
        return BrokerReadbackSnapshot(
            orders=(BrokerOrder(ticket=7001, symbol="EURUSDm", volume_initial=0.10, volume_current=0.0, price_open=1.1000),),
            deals=(BrokerDeal(ticket=8001, order=7001, position_id=9001, symbol="EURUSDm", volume=0.10, price=1.1000, time_msc=1, entry=0),),
            positions=(BrokerPosition(ticket=9001, symbol="EURUSDm", side="BUY", volume=0.10, price_open=1.1000, price_current=1.1005, sl=1.0900, tp=1.1200),),
            contract=contract,
        )

    lifecycle = DurableExecutionLifecycle(db_path=db, account_fingerprint=acct_fp, worker_id=worker_id)
    barrier_evt.wait(timeout=10.0)
    res = lifecycle.dispatch_entry(
        intent=intent,
        request={"action": 1, "symbol": "EURUSDm", "volume": 0.10, "sl": 1.09, "tp": 1.12},
        fence_context=build_fence,
        order_check=lambda _: {"retcode": 0},
        order_send=fake_send,
        classify=classifier.classify,
        now_utc=now,
        risk_result=risk,
        readback_provider=readback,
    )
    out_q.put((worker_id, res.broker_send_attempted, res.intent.state.value, res.blocking_reasons))


class _FakeBroker:
    """In-memory deterministic fake MT5 broker supporting full readback & fault injection."""

    def __init__(self, *, contract):
        self.contract = contract
        self.orders: dict[int, object] = {}
        self.deals: list[object] = []
        self.positions: dict[int, object] = {}
        self.send_calls: list[dict] = []
        self.check_calls: list[dict] = []
        self.next_order_ticket = 1000
        self.next_deal_ticket = 2000
        self.next_position_ticket = 3000
        self.mode = "NORMAL"  # NORMAL, TIMEOUT_BUT_ACCEPTED, TIMEOUT_REJECTED, PARTIAL, UNPROTECTED_FILL, MISMATCH_READBACK, NO_APPLY_MODIFY, NO_APPLY_CLOSE, FILL_BEFORE_CANCEL, NO_APPLY_CANCEL
        self.crash_after_network = False

    def snapshot(self):
        from forex_ai.execution.lifecycle import BrokerReadbackSnapshot
        return BrokerReadbackSnapshot(
            orders=tuple(self.orders.values()),
            deals=tuple(self.deals),
            positions=tuple(self.positions.values()),
            contract=self.contract,
        )

    def order_check(self, req: dict) -> dict:
        self.check_calls.append(dict(req))
        return {"retcode": 0}

    def order_send(self, req: dict) -> dict:
        from forex_ai.mt5.contracts import BrokerDeal, BrokerOrder, BrokerPosition
        self.send_calls.append(dict(req))
        action = int(req.get("action", 1))
        if action == 6:  # SLTP modify
            pos_ticket = int(req["position"])
            pos = self.positions[pos_ticket]
            if self.mode == "NO_APPLY_MODIFY":
                # Broker ACKs 10009, but fails to apply SL on broker side!
                return {"retcode": 10009}
            if self.mode == "LOOSER_READBACK":
                self.positions[pos_ticket] = pos.model_copy(update={"sl": pos.sl - 0.0020 if pos.side == "BUY" else pos.sl + 0.0020, "tp": float(req["tp"])})
                return {"retcode": 10009}
            self.positions[pos_ticket] = pos.model_copy(update={"sl": float(req["sl"]), "tp": float(req["tp"])})
            return {"retcode": 10009}
        if action == 8:  # TRADE_ACTION_REMOVE cancel
            order_ticket = int(req["order"])
            if self.mode == "FILL_BEFORE_CANCEL":
                old = self.orders.pop(order_ticket)
                pos_ticket = self.next_position_ticket
                self.next_position_ticket += 1
                deal_ticket = self.next_deal_ticket
                self.next_deal_ticket += 1
                self.deals.append(BrokerDeal(ticket=deal_ticket, order=order_ticket, position_id=pos_ticket, symbol=old.symbol, volume=old.volume_initial, price=old.price_open, time_msc=10, entry=0, comment=old.comment))
                self.positions[pos_ticket] = BrokerPosition(ticket=pos_ticket, symbol=old.symbol, side="BUY", volume=old.volume_initial, price_open=old.price_open, price_current=old.price_open, sl=old.sl, tp=old.tp, comment=old.comment)
                return {"retcode": 10009, "order": order_ticket}
            if self.mode == "NO_APPLY_CANCEL":
                return {"retcode": 10009, "order": order_ticket}
            old = self.orders.pop(order_ticket)
            self.orders[order_ticket] = old.model_copy(update={"state": 2, "volume_current": 0.0})
            return {"retcode": 10009, "order": order_ticket}
        if "position" in req and action == 1:  # CLOSE position
            pos_ticket = int(req["position"])
            if self.mode == "NO_APPLY_CLOSE":
                return {"retcode": 10009, "order": 9991}
            pos = self.positions.pop(pos_ticket)
            deal_ticket = self.next_deal_ticket
            self.next_deal_ticket += 1
            order_ticket = self.next_order_ticket
            self.next_order_ticket += 1
            self.deals.append(BrokerDeal(ticket=deal_ticket, order=order_ticket, position_id=pos_ticket, symbol=pos.symbol, volume=float(req["volume"]), price=float(req["price"]), profit=5.0, time_msc=20, entry=1, comment=str(req.get("comment", ""))))
            return {"retcode": 10009, "order": order_ticket, "deal": deal_ticket}

        # ENTRY
        order_ticket = self.next_order_ticket
        self.next_order_ticket += 1
        comment = str(req.get("comment", ""))
        vol = float(req["volume"])
        price = float(req.get("price", 1.1000))
        sl = float(req.get("sl", 1.0900))
        tp = float(req.get("tp", 1.1200))
        side = "BUY" if int(req.get("type", 0)) in (0, 2) else "SELL"

        if action == 5:  # PENDING LIMIT
            self.orders[order_ticket] = BrokerOrder(ticket=order_ticket, symbol=req["symbol"], volume_initial=vol, volume_current=vol, price_open=price, sl=sl, tp=tp, state=1, comment=comment)
            return {"retcode": 10008, "order": order_ticket}

        if self.mode == "TIMEOUT_NO_FILL":
            raise TimeoutError("network timeout")
        if self.mode == "PARTIAL":
            half = round(vol / 2, 2)
            pos_ticket = self.next_position_ticket
            self.next_position_ticket += 1
            deal_ticket = self.next_deal_ticket
            self.next_deal_ticket += 1
            self.orders[order_ticket] = BrokerOrder(ticket=order_ticket, symbol=req["symbol"], volume_initial=vol, volume_current=half, price_open=price, sl=sl, tp=tp, state=1, comment=comment)
            self.deals.append(BrokerDeal(ticket=deal_ticket, order=order_ticket, position_id=pos_ticket, symbol=req["symbol"], volume=half, price=price, time_msc=5, entry=0, comment=comment))
            self.positions[pos_ticket] = BrokerPosition(ticket=pos_ticket, symbol=req["symbol"], side=side, volume=half, price_open=price, price_current=price, sl=sl, tp=tp, comment=comment)
            return {"retcode": 10010, "order": order_ticket, "deal": deal_ticket, "volume": half}

        # Accepted / filled on broker (even if we simulate timeout/crash right after!)
        pos_ticket = self.next_position_ticket
        self.next_position_ticket += 1
        deal_ticket = self.next_deal_ticket
        self.next_deal_ticket += 1
        actual_sl = 0.0 if self.mode == "UNPROTECTED_FILL" else sl
        actual_tp = 0.0 if self.mode == "UNPROTECTED_FILL" else tp
        self.orders[order_ticket] = BrokerOrder(ticket=order_ticket, symbol=req["symbol"], volume_initial=vol, volume_current=0.0, price_open=price, sl=actual_sl, tp=actual_tp, state=4, comment=comment)
        self.deals.append(BrokerDeal(ticket=deal_ticket, order=order_ticket, position_id=pos_ticket, symbol=req["symbol"], volume=vol, price=price, time_msc=5, entry=0, comment=comment))
        self.positions[pos_ticket] = BrokerPosition(ticket=pos_ticket, symbol=req["symbol"], side=side, volume=vol, price_open=price, price_current=price, sl=actual_sl, tp=actual_tp, comment=comment)

        if self.mode == "TIMEOUT_BUT_ACCEPTED":
            raise TimeoutError("socket dropped after broker filled")
        if self.mode == "RETCODE_TIMEOUT_ACCEPTED":
            return {"retcode": 10012}
        return {"retcode": 10009, "order": order_ticket, "deal": deal_ticket, "volume": vol}


def _lifecycle_env(tmp_path):
    from datetime import timedelta
    from decimal import Decimal
    from forex_ai.execution.claims import MutationOperation
    from forex_ai.execution.fences import FenceContext
    from forex_ai.execution.mt5 import MT5MarketRequestPolicy, MT5RetcodeClassifier, intent_comment
    from forex_ai.execution.state import ExecutionState, OrderIntent

    f = _valid_fence_fixture(tmp_path)
    # Remove pre-seeded reservation from _valid_fence_fixture so lifecycle reserves atomically if needed, or keep intent-specific helper
    consts = {
        "TRADE_ACTION_DEAL": 1, "TRADE_ACTION_PENDING": 5, "TRADE_ACTION_SLTP": 6, "TRADE_ACTION_REMOVE": 8,
        "ORDER_TYPE_BUY": 0, "ORDER_TYPE_SELL": 1, "ORDER_TYPE_BUY_LIMIT": 2, "ORDER_TYPE_SELL_LIMIT": 3,
        "ORDER_FILLING_FOK": 0, "ORDER_FILLING_IOC": 1, "ORDER_TIME_GTC": 0,
        "TRADE_RETCODE_DONE": 10009, "TRADE_RETCODE_PLACED": 10008, "TRADE_RETCODE_DONE_PARTIAL": 10010,
        "TRADE_RETCODE_TIMEOUT": 10012, "TRADE_RETCODE_CONNECTION": 10031,
        "TRADE_RETCODE_REQUOTE": 10004, "TRADE_RETCODE_PRICE_CHANGED": 10020,
        "TRADE_RETCODE_PRICE_OFF": 10021, "TRADE_RETCODE_TOO_MANY_REQUESTS": 10024,
    }
    policy = MT5MarketRequestPolicy(deviation_points=20, magic=260904)
    classifier = MT5RetcodeClassifier(consts)
    broker = _FakeBroker(contract=f["contract"])

    def make_intent(intent_id="intent-lc-1", candidate_id="cand-lc-1", side="BUY"):
        sl = Decimal("1.0900") if side == "BUY" else Decimal("1.1100")
        tp = Decimal("1.1200") if side == "BUY" else Decimal("1.0800")
        return OrderIntent(
            intent_id=intent_id, candidate_id=candidate_id, idempotency_key=f"idem-{intent_id}",
            symbol="EURUSDm", side=side, volume=Decimal("0.10"), entry=Decimal("1.1000"),
            stop_loss=sl, take_profit=tp, state=ExecutionState.INTENT_CREATED, created_at_utc=f["now"],
        )

    def make_risk(candidate_id="cand-lc-1", side="BUY"):
        from dataclasses import replace
        sl = Decimal("1.0900") if side == "BUY" else Decimal("1.1100")
        tp = Decimal("1.1200") if side == "BUY" else Decimal("1.0800")
        return replace(f["risk"], candidate_id=candidate_id, side=side, stop_loss=sl, take_profit=tp)

    def make_fence(cur_intent: OrderIntent, *, op=MutationOperation.ENTRY, risk_res=None, emergency=False, is_sl_tightening=False):
        return FenceContext(
            db_path=f["db"], operation=op, intent_id=cur_intent.intent_id,
            candidate_id=cur_intent.candidate_id, symbol=cur_intent.symbol, side=cur_intent.side,
            volume=cur_intent.volume, now_utc=f["now"], execution_enabled=True,
            emergency_reduce_only=emergency, is_sl_tightening=is_sl_tightening,
            strategy_id="supertrend_volume", expected_config_fingerprint="cfg" + "0" * 61,
            live_config_fingerprint="cfg" + "0" * 61, strategy_can_trade=True,
            config_path=f["cfg_path"], pre_send_config_sha256=f["cfg_sha"],
            expected_risk_profile_fingerprint="rp" * 32, live_risk_profile_fingerprint="rp" * 32,
            cutover_home=f["cutover_home"], expected_release_id="v0.1.12",
            live_release_id="v0.1.12", release_bundle=f["bundle"], require_release_identity=True,
            account_info=f["acct"], terminal_info=f["term"], expected_account_fingerprint=f["bound_fp"],
            account_binding_path=f["bind_path"], expected_trade_mode=0,
            contract=f["contract"], expected_contract_fingerprint=f["contract"].contract_fingerprint,
            symbol_mapping=f["mapping"], expected_mapping_fingerprint=f["mapping_fp"],
            candidate_expires_at_utc=f["now"] + timedelta(minutes=5),
            fresh_risk_result=risk_res,
            expected_entry=cur_intent.entry, expected_stop_loss=cur_intent.stop_loss,
            expected_take_profit=cur_intent.take_profit,
            macro_snapshot=f["macro"], macro_policy=f["macro_policy"],
            safety_snapshot=f["safety"], expected_safety_snapshot_fingerprint=f["safety"].fingerprint,
        )

    return {**f, "consts": consts, "policy": policy, "classifier": classifier, "broker": broker,
            "make_intent": make_intent, "make_risk": make_risk, "make_fence": make_fence, "comment_fn": intent_comment}


def test_p7_two_worker_thread_and_process_dispatch_sends_at_most_once(tmp_path):
    from datetime import timedelta
    from forex_ai.execution.claims import MutationOperation, ensure_claims_schema
    from forex_ai.execution.lifecycle import DurableExecutionLifecycle

    env = _lifecycle_env(tmp_path)
    barrier = threading.Barrier(2)
    outcomes = []
    lock = threading.Lock()
    risk = env["make_risk"]("cand-thread-race")

    def run_worker(wid: str):
        lc = DurableExecutionLifecycle(db_path=env["db"], account_fingerprint=env["bound_fp"], worker_id=wid)
        intent = env["make_intent"](intent_id=f"intent-{wid}", candidate_id="cand-thread-race")
        req = {"action": 1, "symbol": "EURUSDm", "type": 0, "volume": 0.10, "price": 1.1000, "sl": 1.0900, "tp": 1.1200, "comment": env["comment_fn"](intent.intent_id)}
        barrier.wait(timeout=20.0)
        res = lc.dispatch_entry(
            intent=intent,
            request=req,
            fence_context=lambda cur: env["make_fence"](cur, op=MutationOperation.ENTRY, risk_res=risk),
            order_check=env["broker"].order_check,
            order_send=env["broker"].order_send,
            classify=env["classifier"].classify,
            now_utc=env["now"],
            risk_result=risk,
            readback_provider=env["broker"].snapshot,
        )
        with lock:
            outcomes.append(res)

    t1 = threading.Thread(target=run_worker, args=("w1",))
    t2 = threading.Thread(target=run_worker, args=("w2",))
    t1.start(); t2.start()
    t1.join(timeout=20.0); t2.join(timeout=20.0)
    assert not t1.is_alive() and not t2.is_alive(), "Worker threads did not finish in time"

    assert len(env["broker"].send_calls) == 1
    assert sum(1 for r in outcomes if r.reconciled) == 1
    assert sum(1 for r in outcomes if not r.broker_send_attempted) == 1

    # 2-process dispatch race
    db_mp = tmp_path / "mp_race.db"
    from forex_ai.journal.db import initialize
    from forex_ai.journal.integration_repository import TradingControlState, save_trading_control
    initialize(db_mp)
    ensure_claims_schema(db_mp)
    save_trading_control(db_mp, TradingControlState(True, env["now"] + timedelta(hours=1), False, False, "arm"))
    send_log = tmp_path / "mp_sends.log"
    ctx = multiprocessing.get_context("spawn")
    evt = ctx.Event()
    oq = ctx.Queue()
    p1 = ctx.Process(target=_mp_lifecycle_race_worker, args=(str(db_mp), str(env["cfg_path"]), str(env["bind_path"]), str(env["cutover_home"]), str(send_log), "pw1", evt, oq))
    p2 = ctx.Process(target=_mp_lifecycle_race_worker, args=(str(db_mp), str(env["cfg_path"]), str(env["bind_path"]), str(env["cutover_home"]), str(send_log), "pw2", evt, oq))
    p1.start(); p2.start()
    evt.set()
    # Join budget must cover a full dispatch under load plus the loser's
    # wait: the controller lock now waits up to 30s (locking.py floor).
    p1.join(timeout=30.0); p2.join(timeout=30.0)
    assert p1.exitcode == 0 and p2.exitcode == 0
    lines = send_log.read_text(encoding="utf-8").strip().splitlines()
    assert len(lines) == 1


@pytest.mark.parametrize("crash_at", ["CLAIMED", "PREFLIGHT_PASSED", "SEND_STARTED", "NETWORK_SENT", "ACK_PERSISTED"])
def test_p7b_crash_before_and_after_every_boundary_never_double_sends(tmp_path, crash_at):
    from forex_ai.execution.claims import ClaimState, MutationOperation, load_claim_by_intent, load_lifecycle_record, release_unsent_claim
    from forex_ai.execution.lifecycle import DurableExecutionLifecycle
    from forex_ai.execution.state import ExecutionState

    class _Crash(RuntimeError):
        pass

    env = _lifecycle_env(tmp_path)
    lc = DurableExecutionLifecycle(db_path=env["db"], account_fingerprint=env["bound_fp"], worker_id="w1")
    intent = env["make_intent"]("intent-crash-1", "cand-crash-1")
    risk = env["make_risk"]("cand-crash-1")
    req = {"action": 1, "symbol": "EURUSDm", "type": 0, "volume": 0.10, "price": 1.1000, "sl": 1.0900, "tp": 1.1200, "comment": env["comment_fn"](intent.intent_id)}

    def boundary_hook(stage: str):
        if stage == crash_at:
            raise _Crash(f"crash_at_{stage}")

    with pytest.raises(_Crash):
        lc.dispatch_entry(
            intent=intent,
            request=req,
            fence_context=lambda cur: env["make_fence"](cur, op=MutationOperation.ENTRY, risk_res=risk),
            order_check=env["broker"].order_check,
            order_send=env["broker"].order_send,
            classify=env["classifier"].classify,
            now_utc=env["now"],
            risk_result=risk,
            on_boundary=boundary_hook,
        )

    sends_after_crash = len(env["broker"].send_calls)
    expected_sends = 1 if crash_at in {"NETWORK_SENT", "ACK_PERSISTED"} else 0
    assert sends_after_crash == expected_sends

    # Restarting worker cannot double-send
    lc_restarted = DurableExecutionLifecycle(db_path=env["db"], account_fingerprint=env["bound_fp"], worker_id="w2")
    second = lc_restarted.dispatch_entry(
        intent=intent,
        request=req,
        fence_context=lambda cur: env["make_fence"](cur, op=MutationOperation.ENTRY, risk_res=risk),
        order_check=env["broker"].order_check,
        order_send=env["broker"].order_send,
        classify=env["classifier"].classify,
        now_utc=env["now"],
        risk_result=risk,
    )
    assert not second.broker_send_attempted
    assert len(env["broker"].send_calls) == expected_sends

    if crash_at in {"NETWORK_SENT", "ACK_PERSISTED"}:
        # Reconciliation verifies broker position and reaches RECONCILED without any new send
        rec = lc_restarted.reconcile_entry(intent.intent_id, readback=env["broker"].snapshot(), now_utc=env["now"])
        assert rec.intent.state is ExecutionState.RECONCILED
        assert rec.protection_verified is True
        assert len(env["broker"].send_calls) == 1
    elif crash_at == "SEND_STARTED":
        # No broker evidence -> remains unresolved blocking
        rec = lc_restarted.reconcile_entry(intent.intent_id, readback=env["broker"].snapshot(), now_utc=env["now"])
        assert "UNRESOLVED_UNKNOWN" in rec.blocking_reasons
        assert rec.protection_verified is False
    else:
        # Unsent pre-send crash can inspect broker absence and cleanly release unsent claim
        claim = load_claim_by_intent(env["db"], intent.intent_id)
        assert claim is not None and claim.state is ClaimState.CLAIMED
        released = release_unsent_claim(env["db"], claim.claim_id, now_utc=env["now"])
        assert released.state is ClaimState.RELEASED


def test_p7b_timeout_but_accepted_duplicate_ack_and_partial_fill(tmp_path):
    from decimal import Decimal
    from forex_ai.execution.claims import MutationConflictError, MutationOperation, load_lifecycle_record
    from forex_ai.execution.controller import SendOutcome
    from forex_ai.execution.lifecycle import DurableExecutionLifecycle
    from forex_ai.execution.state import ExecutionState
    from forex_ai.mt5.contracts import BrokerDeal

    # 1. Timeout-but-accepted -> UNKNOWN -> reconciles without duplicate send, duplicate ACK replay safe
    env = _lifecycle_env(tmp_path / "t1")
    env["broker"].mode = "TIMEOUT_BUT_ACCEPTED"
    lc = DurableExecutionLifecycle(db_path=env["db"], account_fingerprint=env["bound_fp"], worker_id="w1")
    intent = env["make_intent"]("intent-to-1", "cand-to-1")
    risk = env["make_risk"]("cand-to-1")
    req = {"action": 1, "symbol": "EURUSDm", "type": 0, "volume": 0.10, "price": 1.1000, "sl": 1.0900, "tp": 1.1200, "comment": env["comment_fn"](intent.intent_id)}

    res = lc.dispatch_entry(
        intent=intent, request=req,
        fence_context=lambda cur: env["make_fence"](cur, op=MutationOperation.ENTRY, risk_res=risk),
        order_check=env["broker"].order_check, order_send=env["broker"].order_send,
        classify=env["classifier"].classify, now_utc=env["now"], risk_result=risk,
    )
    assert res.intent.state is ExecutionState.UNKNOWN
    assert res.protection_verified is False
    assert len(env["broker"].send_calls) == 1

    # Reconcile via broker readback
    rec = lc.reconcile_entry(intent.intent_id, readback=env["broker"].snapshot(), now_utc=env["now"])
    assert rec.intent.state is ExecutionState.RECONCILED
    assert rec.protection_verified is True

    # Duplicate ACK replay with matching ticket is idempotent; conflicting ticket raises
    dup = lc.reconcile_entry(
        intent.intent_id,
        readback=env["broker"].snapshot(),
        now_utc=env["now"],
        duplicate_ack=SendOutcome(True, broker_order_ticket=rec.intent.broker_order_ticket),
    )
    assert dup.intent.state is ExecutionState.RECONCILED
    assert len(env["broker"].send_calls) == 1

    with pytest.raises(MutationConflictError, match="DUPLICATE_ACK_CONFLICT"):
        lc.reconcile_entry(
            intent.intent_id,
            readback=env["broker"].snapshot(),
            now_utc=env["now"],
            duplicate_ack=SendOutcome(True, broker_order_ticket=999999),
        )

    # 2. ACK alone is NEVER verified protection (when readback shows sl=0 -> unverified!)
    env2 = _lifecycle_env(tmp_path / "t2")
    env2["broker"].mode = "UNPROTECTED_FILL"
    lc2 = DurableExecutionLifecycle(db_path=env2["db"], account_fingerprint=env2["bound_fp"], worker_id="w1")
    intent2 = env2["make_intent"]("intent-unprot-1", "cand-unprot-1")
    risk2 = env2["make_risk"]("cand-unprot-1")
    req2 = {"action": 1, "symbol": "EURUSDm", "type": 0, "volume": 0.10, "price": 1.1000, "sl": 1.0900, "tp": 1.1200, "comment": env2["comment_fn"](intent2.intent_id)}

    ack_only = lc2.dispatch_entry(
        intent=intent2, request=req2,
        fence_context=lambda cur: env2["make_fence"](cur, op=MutationOperation.ENTRY, risk_res=risk2),
        order_check=env2["broker"].order_check, order_send=env2["broker"].order_send,
        classify=env2["classifier"].classify, now_utc=env2["now"], risk_result=risk2,
        readback_provider=None,
    )
    assert ack_only.intent.state is ExecutionState.ACCEPTED
    assert ack_only.protection_verified is False
    assert load_lifecycle_record(env2["db"], intent2.intent_id).protection_verified is False

    unprot_rec = lc2.reconcile_entry(intent2.intent_id, readback=env2["broker"].snapshot(), now_utc=env2["now"])
    assert unprot_rec.protection_verified is False
    assert "UNPROTECTED_POSITION" in unprot_rec.blocking_reasons
    assert unprot_rec.intent.state is ExecutionState.FILLED

    # 3. Partial fill -> PARTIALLY_FILLED -> second fill deal -> RECONCILED
    env3 = _lifecycle_env(tmp_path / "t3")
    env3["broker"].mode = "PARTIAL"
    lc3 = DurableExecutionLifecycle(db_path=env3["db"], account_fingerprint=env3["bound_fp"], worker_id="w1")
    intent3 = env3["make_intent"]("intent-part-1", "cand-part-1")
    risk3 = env3["make_risk"]("cand-part-1")
    req3 = {"action": 1, "symbol": "EURUSDm", "type": 0, "volume": 0.10, "price": 1.1000, "sl": 1.0900, "tp": 1.1200, "comment": env3["comment_fn"](intent3.intent_id)}

    partial_res = lc3.dispatch_entry(
        intent=intent3, request=req3,
        fence_context=lambda cur: env3["make_fence"](cur, op=MutationOperation.ENTRY, risk_res=risk3),
        order_check=env3["broker"].order_check, order_send=env3["broker"].order_send,
        classify=env3["classifier"].classify, now_utc=env3["now"], risk_result=risk3,
    )
    assert partial_res.intent.state is ExecutionState.PARTIALLY_FILLED
    assert partial_res.intent.filled_volume == Decimal("0.05")
    assert partial_res.protection_verified is False

    # Simulate remaining 0.05 fill arriving on broker
    order_ticket = partial_res.intent.broker_order_ticket
    pos_ticket = next(iter(env3["broker"].positions.keys()))
    env3["broker"].deals.append(
        BrokerDeal(ticket=9992, order=order_ticket, position_id=pos_ticket, symbol="EURUSDm", volume=0.05, price=1.1000, time_msc=6, entry=0)
    )
    env3["broker"].positions[pos_ticket] = env3["broker"].positions[pos_ticket].model_copy(update={"volume": 0.10})
    env3["broker"].orders[order_ticket] = env3["broker"].orders[order_ticket].model_copy(update={"state": 4, "volume_current": 0.0})
    full_rec = lc3.reconcile_entry(intent3.intent_id, readback=env3["broker"].snapshot(), now_utc=env3["now"])
    assert full_rec.intent.state is ExecutionState.RECONCILED
    assert full_rec.intent.filled_volume == Decimal("0.10")
    assert full_rec.protection_verified is True


def test_p7b_tighter_vs_looser_sl_readback_mismatch_and_emergency_reduce_only(tmp_path):
    from decimal import Decimal
    from forex_ai.execution.claims import MutationOperation, load_lifecycle_record
    from forex_ai.execution.lifecycle import (
        DurableExecutionLifecycle,
        EmergencyReduceOnlyAuthority,
        OriginalRiskAnchor,
    )
    from forex_ai.execution.state import ExecutionState
    from forex_ai.journal.integration_repository import TradingControlState, save_trading_control
    from forex_ai.mt5.contracts import BrokerOrder

    env = _lifecycle_env(tmp_path)
    lc = DurableExecutionLifecycle(db_path=env["db"], account_fingerprint=env["bound_fp"], worker_id="w1")
    intent = env["make_intent"]("intent-mod-1", "cand-mod-1")
    risk = env["make_risk"]("cand-mod-1")
    req = {"action": 1, "symbol": "EURUSDm", "type": 0, "volume": 0.10, "price": 1.1000, "sl": 1.0900, "tp": 1.1200, "comment": env["comment_fn"](intent.intent_id)}

    entry_res = lc.dispatch_entry(
        intent=intent, request=req,
        fence_context=lambda cur: env["make_fence"](cur, op=MutationOperation.ENTRY, risk_res=risk),
        order_check=env["broker"].order_check, order_send=env["broker"].order_send,
        classify=env["classifier"].classify, now_utc=env["now"], risk_result=risk,
        readback_provider=env["broker"].snapshot,
    )
    assert entry_res.intent.state is ExecutionState.RECONCILED
    pos = next(iter(env["broker"].positions.values()))
    pos_ticket = pos.ticket

    # 1. Loosening SL (1.0850 < 1.0900 for BUY) MUST fail closed with 0 sends
    sends_before = len(env["broker"].send_calls)
    looser_res = lc.submit_modify_protection(
        intent_id=intent.intent_id,
        new_stop_loss=Decimal("1.0850"),
        new_take_profit=Decimal("1.1200"),
        position=pos,
        contract=env["contract"],
        constants=env["consts"],
        fence_context=lambda cur: env["make_fence"](cur, op=MutationOperation.MODIFY, is_sl_tightening=False),
        order_check=env["broker"].order_check,
        order_send=env["broker"].order_send,
        classify=env["classifier"].classify,
        now_utc=env["now"],
    )
    assert not looser_res.broker_send_attempted
    assert "SL_LOOSENING_FORBIDDEN" in looser_res.blocking_reasons
    assert len(env["broker"].send_calls) == sends_before

    # 2. Tightening SL when broker ACKs 10009 but readback STILL has old SL -> FAILED_READBACK!
    env["broker"].mode = "NO_APPLY_MODIFY"
    mod_ack = lc.submit_modify_protection(
        intent_id=intent.intent_id,
        new_stop_loss=Decimal("1.0950"),
        new_take_profit=Decimal("1.1200"),
        position=pos,
        contract=env["contract"],
        constants=env["consts"],
        fence_context=lambda cur: env["make_fence"](cur, op=MutationOperation.MODIFY, is_sl_tightening=True),
        order_check=env["broker"].order_check,
        order_send=env["broker"].order_send,
        classify=env["classifier"].classify,
        now_utc=env["now"],
        readback_provider=env["broker"].snapshot,
    )
    assert mod_ack.broker_send_attempted
    assert mod_ack.protection_verified is False
    failed_rb = lc.reconcile_modify(mod_ack.mutation.mutation_id, readback=env["broker"].snapshot(), now_utc=env["now"])
    assert failed_rb.reconciled is False
    assert failed_rb.protection_verified is False
    assert "PROTECTION_READBACK_MISMATCH" in failed_rb.blocking_reasons

    # 3. Now DISARM + KILL_SWITCH active!
    #    - New ENTRY blocked (0 sends)
    #    - EmergencyReduceOnlyAuthority allows SL tightening (1.0960), CLOSE, and CANCEL!
    save_trading_control(env["db"], TradingControlState(armed=False, kill_switch=True, reason="EMERGENCY_KILL"))
    auth = EmergencyReduceOnlyAuthority()
    intent_blocked = env["make_intent"]("intent-entry-kill", "cand-entry-kill")
    risk_blocked = env["make_risk"]("cand-entry-kill")
    sends_before = len(env["broker"].send_calls)
    blocked_entry = lc.dispatch_entry(
        intent=intent_blocked,
        request={"action": 1, "symbol": "EURUSDm", "type": 0, "volume": 0.10, "price": 1.1000, "sl": 1.0900, "tp": 1.1200},
        fence_context=lambda cur: env["make_fence"](cur, op=MutationOperation.ENTRY, risk_res=risk_blocked, emergency=True),
        order_check=env["broker"].order_check, order_send=env["broker"].order_send,
        classify=env["classifier"].classify, now_utc=env["now"], risk_result=risk_blocked,
    )
    assert not blocked_entry.broker_send_attempted
    assert len(env["broker"].send_calls) == sends_before

    # Emergency SL tightening under DISARM/KILL succeeds & preserves immutable original R!
    env["broker"].mode = "NORMAL"
    tight_res = lc.submit_modify_protection(
        intent_id=intent.intent_id,
        new_stop_loss=Decimal("1.0960"),
        new_take_profit=Decimal("1.1200"),
        position=env["broker"].positions[pos_ticket],
        contract=env["contract"],
        constants=env["consts"],
        fence_context=lambda cur: env["make_fence"](cur, op=MutationOperation.MODIFY, emergency=True, is_sl_tightening=True),
        order_check=env["broker"].order_check,
        order_send=env["broker"].order_send,
        classify=env["classifier"].classify,
        now_utc=env["now"],
        emergency_authority=auth,
        readback_provider=env["broker"].snapshot,
    )
    assert tight_res.reconciled is True
    assert tight_res.protection_verified is True
    rec = load_lifecycle_record(env["db"], intent.intent_id)
    assert rec is not None
    assert rec.current_stop_loss == Decimal("1.0960")
    # Original R remains strictly immutable!
    assert rec.original_entry == Decimal("1.1000")
    assert rec.original_stop_loss == Decimal("1.0900")
    assert rec.original_risk_distance == Decimal("0.0100")
    anchor = OriginalRiskAnchor(
        intent_id=rec.intent_id, side=rec.side, original_entry=rec.original_entry,
        original_stop_loss=rec.original_stop_loss, original_take_profit=rec.original_take_profit,
        original_risk_distance=rec.original_risk_distance,
    )
    assert anchor.r_multiple(Decimal("1.1200")) == Decimal("2")

    # Emergency CLOSE under DISARM/KILL: first NO_APPLY_CLOSE fails readback, then real close succeeds
    env["broker"].mode = "NO_APPLY_CLOSE"
    close_ack = lc.submit_close(
        intent_id=intent.intent_id,
        position=env["broker"].positions[pos_ticket],
        tick=None,
        request={"action": 1, "position": pos_ticket, "symbol": "EURUSDm", "type": 1, "volume": 0.10, "price": 1.1050},
        fence_context=lambda cur: env["make_fence"](cur, op=MutationOperation.CLOSE, emergency=True),
        order_check=env["broker"].order_check,
        order_send=env["broker"].order_send,
        classify=env["classifier"].classify,
        now_utc=env["now"],
        emergency_authority=auth,
    )
    assert close_ack.reconciled is False
    close_fail_rb = lc.reconcile_close(close_ack.mutation.mutation_id, readback=env["broker"].snapshot(), now_utc=env["now"])
    assert close_fail_rb.reconciled is False
    assert "CLOSE_READBACK_POSITION_STILL_OPEN" in close_fail_rb.blocking_reasons

    env["broker"].mode = "NORMAL"
    close_ok = lc.submit_close(
        intent_id=intent.intent_id,
        position=env["broker"].positions[pos_ticket],
        tick=None,
        request={"action": 1, "position": pos_ticket, "symbol": "EURUSDm", "type": 1, "volume": 0.10, "price": 1.1050},
        fence_context=lambda cur: env["make_fence"](cur, op=MutationOperation.CLOSE, emergency=True),
        order_check=env["broker"].order_check,
        order_send=env["broker"].order_send,
        classify=env["classifier"].classify,
        now_utc=env["now"],
        emergency_authority=auth,
        readback_provider=env["broker"].snapshot,
    )
    assert close_ok.reconciled is True
    assert close_ok.intent.state is ExecutionState.CLOSED

    # Emergency CANCEL under DISARM/KILL: normal cancel + race where order filled before cancel
    pending_intent = env["make_intent"]("intent-pend-1", "cand-pend-1")
    pend_order = BrokerOrder(ticket=5555, symbol="EURUSDm", volume_initial=0.10, volume_current=0.10, price_open=1.0950, sl=1.0900, tp=1.1200, state=1, comment=env["comment_fn"](pending_intent.intent_id))
    env["broker"].orders[5555] = pend_order
    # Seed pending intent directly via repository/lifecycle as ACCEPTED
    from forex_ai.execution.claims import upsert_lifecycle_anchor
    from forex_ai.journal.integration_repository import SQLiteIntentRepository
    accepted_pend = pending_intent.anchor_original_r().transition(ExecutionState.RISK_APPROVED).transition(ExecutionState.PREFLIGHT_PASSED).transition(ExecutionState.SEND_STARTED).transition(ExecutionState.ACCEPTED, broker_order_ticket=5555)
    SQLiteIntentRepository(env["db"]).save(accepted_pend)
    upsert_lifecycle_anchor(
        env["db"], intent_id=accepted_pend.intent_id, account_fingerprint=env["bound_fp"],
        candidate_id=accepted_pend.candidate_id, symbol=accepted_pend.symbol, side=accepted_pend.side,
        original_entry=accepted_pend.entry, original_stop_loss=accepted_pend.stop_loss,
        original_take_profit=accepted_pend.take_profit, expected_volume=accepted_pend.volume,
        lifecycle_state="ACCEPTED", now_utc=env["now"],
    )
    cancel_ok = lc.submit_cancel(
        intent_id=accepted_pend.intent_id,
        order=pend_order,
        constants=env["consts"],
        policy=env["policy"],
        fence_context=lambda cur: env["make_fence"](cur, op=MutationOperation.CANCEL, emergency=True),
        order_check=env["broker"].order_check,
        order_send=env["broker"].order_send,
        classify=env["classifier"].classify,
        now_utc=env["now"],
        emergency_authority=auth,
        readback_provider=env["broker"].snapshot,
    )
    assert cancel_ok.reconciled is True
    assert cancel_ok.intent.state is ExecutionState.CANCELLED

    # Cancel race where order actually filled before cancel arrived!
    race_intent = env["make_intent"]("intent-cancel-fill", "cand-cancel-fill")
    race_order = BrokerOrder(ticket=5556, symbol="EURUSDm", volume_initial=0.10, volume_current=0.10, price_open=1.0950, sl=1.0900, tp=1.1200, state=1, comment=env["comment_fn"](race_intent.intent_id))
    env["broker"].orders[5556] = race_order
    accepted_race = race_intent.anchor_original_r().transition(ExecutionState.RISK_APPROVED).transition(ExecutionState.PREFLIGHT_PASSED).transition(ExecutionState.SEND_STARTED).transition(ExecutionState.ACCEPTED, broker_order_ticket=5556)
    SQLiteIntentRepository(env["db"]).save(accepted_race)
    upsert_lifecycle_anchor(
        env["db"], intent_id=accepted_race.intent_id, account_fingerprint=env["bound_fp"],
        candidate_id=accepted_race.candidate_id, symbol=accepted_race.symbol, side=accepted_race.side,
        original_entry=accepted_race.entry, original_stop_loss=accepted_race.stop_loss,
        original_take_profit=accepted_race.take_profit, expected_volume=accepted_race.volume,
        lifecycle_state="ACCEPTED", now_utc=env["now"],
    )
    env["broker"].mode = "FILL_BEFORE_CANCEL"
    cancel_race = lc.submit_cancel(
        intent_id=accepted_race.intent_id,
        order=race_order,
        constants=env["consts"],
        policy=env["policy"],
        fence_context=lambda cur: env["make_fence"](cur, op=MutationOperation.CANCEL, emergency=True),
        order_check=env["broker"].order_check,
        order_send=env["broker"].order_send,
        classify=env["classifier"].classify,
        now_utc=env["now"],
        emergency_authority=auth,
        readback_provider=env["broker"].snapshot,
    )
    assert cancel_race.reconciled is False
    assert "ORDER_FILLED_BEFORE_CANCEL" in cancel_race.blocking_reasons
    assert cancel_race.intent.state is ExecutionState.RECONCILED  # Reconciled the fill rather than falsely cancelling!


def test_p7b_controller_close_service_and_package_exports(tmp_path):
    from datetime import timedelta
    from decimal import Decimal
    import forex_ai.execution as exec_pkg
    from forex_ai.execution import (
        CrossOSFileLock,
        DurableExecutionLifecycle,
        EmergencyReduceOnlyAuthority,
        FenceBlockedError,
        GuardedCloseService,
        UnsupportedLockError,
        build_cancel_request,
        claim_dispatch,
        enforce_final_fences,
        file_lock,
    )
    from forex_ai.execution.controller import ExecutionController, SendOutcome
    from forex_ai.execution.state import ExecutionState, InMemoryIntentRepository, OrderIntent
    from forex_ai.journal.db import initialize
    from forex_ai.journal.integration_repository import SQLiteIntentRepository, TradingControlState, save_trading_control
    from forex_ai.mt5.contracts import BrokerPosition

    assert hasattr(exec_pkg, "DurableExecutionLifecycle")
    assert CrossOSFileLock and EmergencyReduceOnlyAuthority and FenceBlockedError and UnsupportedLockError
    assert build_cancel_request and claim_dispatch and enforce_final_fences and file_lock

    now = __import__("datetime").datetime(2026, 11, 10, 12, 0, tzinfo=__import__("datetime").timezone.utc)
    repo = InMemoryIntentRepository()
    ctl = ExecutionController(repo)
    it = OrderIntent("ic-1", "cc-1", "kc-1", "EURUSD", "BUY", Decimal("0.1"), Decimal("1.1"), Decimal("1.09"), Decimal("1.12"), ExecutionState.INTENT_CREATED, now)
    ctl.register(it)
    ctl.approve_risk(it.intent_id)
    ctl.preflight(it.intent_id, {}, lambda _: {"retcode": 0}, lambda r: bool(r and r["retcode"] == 0))
    ack = ctl.send_once(it.intent_id, {}, lambda _: {"retcode": 10009, "order": 444}, lambda r: SendOutcome(True, broker_order_ticket=444))
    assert ack.state is ExecutionState.ACCEPTED
    # Duplicate ACK replay is idempotent; conflicting ACK raises
    replayed = ctl.apply_broker_outcome(it.intent_id, SendOutcome(True, broker_order_ticket=444))
    assert replayed.state is ExecutionState.ACCEPTED
    with pytest.raises(ValueError, match="DUPLICATE_ACK_CONFLICT"):
        ctl.apply_broker_outcome(it.intent_id, SendOutcome(True, broker_order_ticket=555))

    # GuardedCloseService with EmergencyReduceOnlyAuthority & readback guard (position still present cannot close!)
    db = tmp_path / "close_p7.db"
    initialize(db)
    save_trading_control(db, TradingControlState(False, None, True, False, "kill"))
    SQLiteIntentRepository(db).save(
        OrderIntent("i-close", "c-close", "k-close", "EURUSD", "BUY", Decimal("0.1"), Decimal("1.1"), Decimal("1.09"), Decimal("1.12"), ExecutionState.RECONCILED, now, broker_position_ticket=888, filled_volume=Decimal("0.1"))
    )
    cs = GuardedCloseService(
        db_path=db,
        execution_enabled=True,
        identity_guard=lambda: None,
        emergency_authority=EmergencyReduceOnlyAuthority(),
    )
    cs.submit_close_once(
        "i-close", now_utc=now, exit_reason="KILL_CLOSE", request={"position": 888},
        final_check=lambda _: {"retcode": 0}, is_final_check_passed=lambda _: True,
        send=lambda _: {"retcode": 10009, "order": 999}, classify=lambda _: SendOutcome(True, broker_order_ticket=999),
    )
    still_open = cs.reconcile_close(
        "i-close", now_utc=now + timedelta(seconds=1),
        positions=(BrokerPosition(ticket=888, symbol="EURUSD", side="BUY", volume=0.1, price_open=1.1, price_current=1.1, sl=1.09, tp=1.12),),
        deals=(),
    )
    assert still_open.state is ExecutionState.RECONCILED





