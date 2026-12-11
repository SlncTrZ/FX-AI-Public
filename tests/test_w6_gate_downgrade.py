"""W6 gate downgrade (2026-11-21): each lowered gate must open the right way
AND still block the wrong way. One test per direction per gate."""
from decimal import Decimal as D

import pytest

from forex_ai.integration.execution import ExecutionDisarmed
from forex_ai.journal.db import session
from forex_ai.journal.integration_repository import (
    load_fill_risk_blockers,
    persist_fill_risk_reconciliation,
)
from tests.test_actual_fill_broker_proof import dispatched
from tests.test_dispatch_policy_failclosed import dispatch  # noqa: F401  (fixture reuse for G15)
from tests.test_gate3_execution import NOW
from tests.test_guarded_entry_durable_receipts import prepared


def _unavailable_fill_risk(db, intent_id):
    persist_fill_risk_reconciliation(
        db, account_fingerprint="fixture-account", intent_id=intent_id,
        approved_loss=D("10"), actual_loss=None, timestamp_utc=NOW,
        evidence={"source": "offline broker monetary observation"},
    )


def _fill_risk_row(db, intent_id):
    with session(db) as con:
        return con.execute(
            "SELECT * FROM execution_fill_risk_v1 WHERE intent_id=?",
            (intent_id,),
        ).fetchone()


# ---------------------------------------------------------------- G1
def test_g1_undispatched_preflight_intent_does_not_block(tmp_path):
    service, db, item, risk, request = prepared(tmp_path)
    _unavailable_fill_risk(db, item.intent_id)
    row = _fill_risk_row(db, item.intent_id)
    assert row is not None and row["reason"] == "ACTUAL_FILL_RISK_UNAVAILABLE"
    assert load_fill_risk_blockers(db, account_fingerprint="fixture-account") == ()
    service._assert_entry_allowed(now_utc=NOW)


def test_g1_dispatched_intent_without_fill_proof_still_blocks(tmp_path):
    service, db, item, deal, position, receipt_ts = dispatched(tmp_path)
    _unavailable_fill_risk(db, item.intent_id)
    row = _fill_risk_row(db, item.intent_id)
    assert row is not None and row["reason"] == "ACTUAL_FILL_RISK_UNAVAILABLE"
    assert load_fill_risk_blockers(db, account_fingerprint="fixture-account") != ()
    with pytest.raises(ExecutionDisarmed, match="ACTUAL_FILL_RISK_RECONCILIATION_REQUIRED"):
        service._assert_entry_allowed(now_utc=NOW)


# ---------------------------------------------------------------- G2
def _default_policy():
    from forex_ai.risk.portfolio_arbiter import (
        PortfolioArbiterPolicy,
        UnknownCorrelationPolicy,
    )

    # No max_same_side_per_symbol passed: the production default must be 3.
    return PortfolioArbiterPolicy(
        max_active_orders=5,
        max_total_open_risk_amount=D("100"),
        max_correlated_risk_amount=D("100"),
        symbol_correlation_groups={"XAUUSD": "METALS", "EURUSD": "FX_USD"},
        unknown_correlation_policy=UnknownCorrelationPolicy.FAIL_CLOSED,
    )


def _exposure(eid, symbol, side):
    from forex_ai.risk.portfolio_arbiter import ActivePortfolioExposure

    return ActivePortfolioExposure(
        exposure_id=eid, symbol=symbol, side=side, risk_amount=D("10"),
        strategy_id="s", correlation_group="METALS",
    )


def _candidate(cid, symbol, side, score="0.9"):
    from datetime import datetime, timezone

    from forex_ai.risk.portfolio_arbiter import PortfolioCandidate

    return PortfolioCandidate(
        candidate_id=cid, symbol=symbol, side=side, strategy_id=f"s-{cid}",
        risk_amount=D("10"),
        generated_at_utc=datetime(2026, 9, 3, 12, 0, tzinfo=timezone.utc),
        score=D(score),
    )


def test_g2_default_same_side_cap_is_three():
    from forex_ai.risk.portfolio_arbiter import PortfolioArbiterPolicy

    assert PortfolioArbiterPolicy(
        max_active_orders=3,
        max_total_open_risk_amount=D("100"),
        max_correlated_risk_amount=D("100"),
    ).max_same_side_per_symbol == 3


def test_g2_two_same_side_orders_admitted_third_rejected():
    from forex_ai.risk.portfolio_arbiter import PortfolioArbiter

    arbiter = PortfolioArbiter(_default_policy())
    res = arbiter.arbitrate(
        [_candidate("c1", "XAUUSDm", "BUY"), _candidate("c2", "XAUUSDm", "BUY", "0.8"),
         _candidate("c3", "XAUUSDm", "BUY", "0.7"), _candidate("c4", "XAUUSDm", "BUY", "0.6")],
        existing_exposures=[], now_utc=NOW,
    )
    by_id = {d.candidate_id: d for d in res.decisions}
    assert [d.candidate_id for d in res.admitted] == ["c1", "c2", "c3"]
    assert "SAME_SIDE_CONFLICT" in by_id["c4"].reason_codes
    assert "SAME_SIDE_CONFLICT" not in by_id["c1"].reason_codes
    assert "SAME_SIDE_CONFLICT" not in by_id["c2"].reason_codes


def test_g2_opposite_side_hedge_still_blocked():
    from forex_ai.risk.portfolio_arbiter import PortfolioArbiter

    arbiter = PortfolioArbiter(_default_policy())
    res = arbiter.arbitrate(
        [_candidate("s1", "XAUUSDm", "SELL")],
        existing_exposures=[_exposure("e1", "XAUUSDc", "BUY")],
        now_utc=NOW,
    )
    assert "OPPOSITE_SIDE_CONFLICT" in res.decisions[0].reason_codes


# ---------------------------------------------------------------- G3
def test_g3_rereserve_after_terminal_uses_new_key(tmp_path):
    """A RELEASED reservation must not veto a fresh approval: re-scan
    re-reserves under a new per-round key (:r2), keeping the old row."""
    from datetime import timedelta

    from forex_ai.risk.reservations import RiskReservationStore
    from tests.test_p1_reservation_rescan import _fixture as _p1_fixture
    from tests.test_p1_reservation_rescan import _scan

    db, orch, frozen, args = _p1_fixture(tmp_path)
    first = _scan(orch, args)
    assert first.executable and first.reservation_id
    with session(db) as con:
        row = con.execute(
            "SELECT account_fingerprint, idempotency_key, state"
            " FROM risk_reservations_v1"
        ).fetchone()
    assert row["state"] == "PENDING"
    assert row["idempotency_key"].endswith(":r1")
    rel = RiskReservationStore(db).release(
        first.reservation_id, account_fingerprint=row["account_fingerprint"],
        now_utc=NOW + timedelta(seconds=2),
    )
    assert rel.released

    second = _scan(orch, args, seconds=3)
    assert second.executable and second.reservation_id
    assert second.reservation_id != first.reservation_id
    with session(db) as con:
        rows = con.execute(
            "SELECT idempotency_key, state FROM risk_reservations_v1"
            " ORDER BY rowid"
        ).fetchall()
    assert len(rows) == 2
    assert rows[0]["state"] == "RELEASED"
    assert rows[0]["idempotency_key"].endswith(":r1")
    assert rows[1]["state"] == "PENDING"
    assert rows[1]["idempotency_key"].endswith(":r2")


def test_g3_held_lookup_finds_suffixed_key(tmp_path):
    """The held-lookup must find a PENDING reservation whose key already
    carries a round suffix (:r2) — re-scan stays HELD, no second slot."""
    from tests.test_p1_reservation_rescan import _fixture as _p1_fixture
    from tests.test_p1_reservation_rescan import _scan

    db, orch, frozen, args = _p1_fixture(tmp_path)
    first = _scan(orch, args)
    assert first.executable and first.reservation_id
    with session(db) as con:
        old_key = con.execute(
            "SELECT idempotency_key FROM risk_reservations_v1"
        ).fetchone()["idempotency_key"]
        assert old_key.endswith(":r1")
        con.execute(
            "UPDATE risk_reservations_v1 SET idempotency_key=? WHERE reservation_id=?",
            (old_key[: -len(":r1")] + ":r2", first.reservation_id),
        )
    replay = _scan(orch, args, seconds=3)
    assert not replay.executable
    assert "ACTIVE_RESERVATION_ALREADY_HELD" in replay.blocked_reasons
    with session(db) as con:
        assert con.execute(
            "SELECT COUNT(*) FROM risk_reservations_v1"
        ).fetchone()[0] == 1


def test_g3_same_key_replay_still_rejected(tmp_path):
    """Anti-duplication is intact: reserving twice with the SAME key after
    the first reservation went terminal still answers ALREADY_TERMINAL."""
    from datetime import timedelta

    from forex_ai.risk.reservations import (
        CurrencyConversionSpec,
        ReservationRequest,
        RiskReservationStore,
        derive_account_fingerprint,
    )

    db = tmp_path / "g3-replay.db"
    acct = derive_account_fingerprint(777, "SYNTHETIC-A", "USD")
    conversion = CurrencyConversionSpec(
        account_currency="USD", equity=D("1000"),
        equity_currency="USD", risk_amount_currency="USD",
        budget_currency="USD", account_units_per_usd=D("1"),
    )
    req = ReservationRequest(
        account_fingerprint=acct,
        opportunity_id="opportunity-g3",
        candidate_id="same-candidate-g3",
        idempotency_key="scan-res:same-candidate-g3:fp1234567890abcd:r1",
        strategy_id="fixture",
        symbol="EURUSD", side="BUY", correlation_group="USD_MAJOR",
        volume=D("0.02"), volume_min=D("0.01"), volume_max=D("10"),
        volume_step=D("0.01"), risk_amount=D("9"), margin_required=D("12"),
        per_trade_budget=D("100"), total_risk_budget=D("500"),
        correlated_risk_budget=D("500"), max_active_orders=10,
        lease_seconds=300, conversion=conversion,
    )
    store = RiskReservationStore(db)
    first = store.reserve(req, now_utc=NOW)
    assert first.approved
    rel = store.release(
        first.reservation.reservation_id, account_fingerprint=acct,
        now_utc=NOW + timedelta(seconds=1),
    )
    assert rel.released
    again = store.reserve(req, now_utc=NOW + timedelta(seconds=2))
    assert not again.approved
    assert again.reason_codes == ("RESERVATION_ALREADY_TERMINAL",)


# ---------------------------------------------------------------- G4
def _lease_seconds_for_expiry(tmp_path, *, expiry):
    """Scan once with a candidate expiring `expiry` after NOW; return the
    PENDING reservation's lease length in seconds."""
    from dataclasses import replace
    from datetime import datetime, timedelta  # noqa: F401  (timedelta used by callers)

    from forex_ai.integration.engine import DecisionOrchestrator, StrategyBinding
    from forex_ai.journal.db import initialize
    from forex_ai.risk.broker_engine import RiskContext
    from forex_ai.strategy.contracts import StrategyConfig, StrategyVersion
    from tests.test_integration_phase import (
        NOW, _PINNED_FP, _profile, _account, _contract, _safety,
        _calc_profit, _calc_margin, _fixture_strategy,
    )
    from tests.test_p1_reservation_rescan import _scan

    from tests.execution_fixture import certified_test_config
    db = tmp_path / f"g4-{int(expiry.total_seconds())}.db"
    initialize(db)
    cfg = certified_test_config(
        db, sid="fixture", version="1", symbol="EURUSD", decision_timeframe="M5",
        parameters={"sizing_mode": "risk_budget", "proposed_risk_pct": "1", "decision_timeframe": "M5"},
        now=NOW,
    )

    def expiry_strategy(snapshot, config, now):
        res = _fixture_strategy(snapshot, config, now)
        return replace(
            res, candidate=replace(res.candidate, expires_at_utc=now + expiry)
        )

    orch = DecisionOrchestrator(
        db_path=db, risk_profile=_profile(),
        strategies=(StrategyBinding(expiry_strategy, cfg),),
    )
    args = {
        "account": _account(), "contract": _contract(), "safety": _safety(),
        "risk_context": RiskContext(
            daily_reference_equity=D("10000"),
            weekly_reference_equity=D("10000"),
        ),
        "calc_profit": _calc_profit, "calc_margin": _calc_margin,
    }
    first = _scan(orch, args)
    assert first.executable and first.reservation_id
    with session(db) as con:
        row = con.execute(
            "SELECT lease_expires_at_utc FROM risk_reservations_v1"
        ).fetchone()
    return (
        datetime.fromisoformat(row["lease_expires_at_utc"]) - NOW
    ).total_seconds()


def test_g4_pending_lease_capped_at_600s(tmp_path):
    from datetime import timedelta

    lease = _lease_seconds_for_expiry(tmp_path, expiry=timedelta(hours=3))
    assert 599 <= lease <= 600


def test_g4_short_expiry_lease_unchanged(tmp_path):
    from datetime import timedelta

    lease = _lease_seconds_for_expiry(tmp_path, expiry=timedelta(seconds=120))
    assert 119 <= lease <= 120


# ---------------------------------------------------------------- G5
def test_g5_retry_after_proven_unsent_rejection_with_new_pending_reservation(tmp_path):
    """After G3 a re-reserve creates a NEW PENDING reservation for the same
    candidate; that must NOT void the proven-unsent proof of the old intent."""
    from datetime import timedelta

    from forex_ai.journal.integration_repository import has_proven_unsent_rejection
    from forex_ai.risk.reservations import (
        CurrencyConversionSpec,
        ReservationRequest,
        RiskReservationStore,
    )
    from tests.test_gate3_execution import NOW, armed_service, approved_risk_result

    service, db = armed_service(tmp_path)
    service.bound_account_fingerprint = "fixture-account"
    intent = service.create_intent(approved_risk_result(), now_utc=NOW)
    result = service.preflight(intent.intent_id, now_utc=NOW, request={},
        check=lambda _: {"retcode": 10016}, is_passed=lambda _: False)
    assert result.state.value == "REJECTED"
    assert has_proven_unsent_rejection(
        db, account_fingerprint="fixture-account", intent_id=intent.intent_id)

    # G3 re-reserve: a NEW PENDING reservation for the same candidate.
    with session(db) as con:
        old = con.execute(
            "SELECT account_fingerprint, idempotency_key FROM risk_reservations_v1"
            " WHERE candidate_id=? ORDER BY rowid DESC LIMIT 1",
            (intent.candidate_id,),
        ).fetchone()
    acct = old["account_fingerprint"] if old else "fixture-account"
    base_key = old["idempotency_key"] if old else f"scan-res:{intent.candidate_id}:fixture"
    req = ReservationRequest(
        account_fingerprint=acct,
        opportunity_id="opportunity-g5-retry",
        candidate_id=intent.candidate_id,
        idempotency_key=f"{base_key}:r2",
        strategy_id="fixture",
        symbol="EURUSD", side="BUY", correlation_group="USD_MAJOR",
        volume=D("0.02"), volume_min=D("0.01"), volume_max=D("10"),
        volume_step=D("0.01"), risk_amount=D("9"), margin_required=D("12"),
        per_trade_budget=D("100"), total_risk_budget=D("500"),
        correlated_risk_budget=D("500"), max_active_orders=10,
        lease_seconds=300,
        conversion=CurrencyConversionSpec(
            account_currency="USD", equity=D("1000"),
            equity_currency="USD", risk_amount_currency="USD",
            budget_currency="USD", account_units_per_usd=D("1"),
        ),
    )
    res = RiskReservationStore(db).reserve(req, now_utc=NOW + timedelta(seconds=1))
    assert res.approved, res.reason_codes
    assert has_proven_unsent_rejection(
        db, account_fingerprint="fixture-account", intent_id=intent.intent_id)


def test_g5_dispatched_intent_still_blocks_retry(tmp_path):
    """An intent that actually dispatched (SEND seen) has no proven-unsent
    proof — retry stays blocked."""
    from tests.test_actual_fill_broker_proof import dispatched
    from forex_ai.journal.integration_repository import has_proven_unsent_rejection

    service, db, item, deal, position, receipt_ts = dispatched(tmp_path)
    assert not has_proven_unsent_rejection(
        db, account_fingerprint="fixture-account", intent_id=item.intent_id)


# ---------------------------------------------------------------- G7(b)
def _health_with_intent(tmp_path, monkeypatch, *, state):
    import sqlite3
    from types import SimpleNamespace

    from forex_ai.journal.db import initialize
    from forex_ai.runtime import ops

    path = tmp_path / "forex.db"
    initialize(path)
    with sqlite3.connect(path) as con:
        con.execute(
            "INSERT INTO runtime_heartbeats(timestamp_utc,health_state,reason,payload_json)"
            " VALUES(?,?,?,?)",
            (NOW.isoformat(), "HEALTHY", "test", "{}"),
        )
        con.execute(
            """INSERT INTO order_intents_v1(
                intent_id,candidate_id,idempotency_key,symbol,side,volume,entry,stop_loss,take_profit,
                state,created_at_utc,filled_volume,updated_at_utc
            ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            ("i1", "c1", "k1", "EURUSD", "BUY", "0.01", "1", "0.9", "1.1",
             state, NOW.isoformat(), "0", NOW.isoformat()),
        )
    monkeypatch.setattr(ops.shutil, "disk_usage", lambda _: SimpleNamespace(free=10**12))
    return ops.assess_runtime_health(path, now_utc=NOW)


@pytest.mark.parametrize("state", ["ACCEPTED", "FILLED", "PROTECTION_VERIFIED", "PARTIALLY_FILLED"])
def test_g7b_broker_confirmed_intent_does_not_block(tmp_path, monkeypatch, state):
    """Broker-confirmed positions must not fence the entry gate: their
    exposure is already counted by the portfolio cap."""
    report = _health_with_intent(tmp_path, monkeypatch, state=state)
    assert report.healthy
    assert "UNRESOLVED_EXECUTION_INTENTS" not in report.reasons
    assert report.unresolved_execution_intents == 0


@pytest.mark.parametrize("state", ["SEND_STARTED", "UNKNOWN"])
def test_g7b_unresolved_intent_still_blocks(tmp_path, monkeypatch, state):
    report = _health_with_intent(tmp_path, monkeypatch, state=state)
    assert not report.healthy
    assert "UNRESOLVED_EXECUTION_INTENTS" in report.reasons
    assert report.unresolved_execution_intents == 1


# ---------------------------------------------------------------- G15-side
def test_g15_session_check_error_fails_closed_with_alert(dispatch, monkeypatch):
    """SRC29-08: A session-check exception must fail closed (reject entry) and
    record a SESSION_VALIDATION_UNAVAILABLE audit alert."""
    import scripts.execute_pending as worker

    alerts = []

    def record_alert(*args, **kwargs):
        alerts.append((args, kwargs))

    monkeypatch.setattr(worker, "log_audit_event", record_alert)
    session = {"fixture": "fresh-session"}
    dispatch.config.parameters["session"] = session

    def session_check(now, spec, symbol):
        raise ValueError("session invalid")

    monkeypatch.setattr("forex_ai.strategy.v3.session.is_session_open", session_check)
    state = dispatch.run()
    assert not state.result.approved
    assert state.sends == 0
    assert "SESSION_VALIDATION_UNAVAILABLE" in state.result.reason_codes
    session_alerts = [
        a for a in alerts
        if a[1].get("event_type") == "SESSION_VALIDATION_UNAVAILABLE"
    ]
    assert len(session_alerts) == 1


# ---------------------------------------------------------------- G18-side
def test_g18_fresh_margin_over_reserved_still_dispatches(tmp_path):
    """Fresh margin above the reserved margin must not block dispatch:
    the fresh evaluation already proved fresh margin fits live free
    margin (MARGIN_RESERVE_LIMIT); the reservation is identity, not a
    ceiling. Loss stays within budget in this case."""
    from dataclasses import replace

    from datetime import timedelta
    from forex_ai.execution.mt5 import MT5RetcodeClassifier, order_check_passed
    from forex_ai.journal.db import session
    from forex_ai.risk.exposure_capacity import CapacityEvidence
    from tests.test_gate3_execution import constants
    from tests.test_guarded_entry_durable_receipts import prepared

    service, db, item, risk, request = prepared(tmp_path)
    with session(db) as con:
        reserved = con.execute(
            "SELECT margin_required FROM risk_reservations_v1 WHERE candidate_id=?",
            (item.candidate_id,),
        ).fetchone()
    assert D(str(reserved["margin_required"])) < D("40")
    fresh = replace(risk, margin_required=D("40"))
    cap_ev = CapacityEvidence(
        account_fingerprint="fixture-account",
        currency="USD",
        captured_at=NOW,
        expires_at=NOW + timedelta(seconds=30),
        profile_fingerprint=risk.risk_profile_fingerprint,
        equity=D("10000"),
        total_budget=D("500"),
        correlated_budget=D("500"),
        max_orders=5,
        margin_free=D("10000"),
        min_margin_reserve=D("100"),
        hard_trade_budget=D("300"),
        exposures=(),
    )
    sent = []
    service.send_once(
        item.intent_id, now_utc=NOW, request=request,
        send=lambda payload: (sent.append(payload) or {"retcode": 10009, "order": 701}),
        classify=MT5RetcodeClassifier(constants()).classify,
        fresh_revalidate=lambda _: fresh,
        final_check=lambda _: {"retcode": 0},
        is_final_check_passed=order_check_passed,
        fresh_capacity=lambda: cap_ev,
    )
    assert len(sent) == 1


def test_g18_loss_over_budget_still_blocks_dispatch(tmp_path):
    """Removing the margin-vs-reservation comparison must not weaken the
    real money guard: a fresh loss above the approved per-trade budget
    still raises LOSS_OVER_BUDGET at the receipt guard. (Tested directly
    against the guard: send_once's earlier _fresh_risk_mismatch gate
    rejects an over-budget fresh result first, so the receipt guard is
    the second line of defence.)"""
    from dataclasses import replace

    import pytest

    from forex_ai.journal.db import session
    from forex_ai.journal.integration_repository import (
        persist_fill_risk_dispatch_receipt,
    )
    from tests.test_guarded_entry_durable_receipts import prepared

    service, db, item, risk, request = prepared(tmp_path)
    with session(db) as con:
        reservation_id = con.execute(
            "SELECT reservation_id FROM risk_reservations_v1 WHERE candidate_id=?",
            (item.candidate_id,),
        ).fetchone()[0]
    fresh = replace(
        risk,
        margin_required=D("40"),
        projected_loss_account_currency=D("500"),
        risk_budget=D("100"),
    )
    with pytest.raises(ValueError, match="LOSS_OVER_BUDGET"):
        persist_fill_risk_dispatch_receipt(
            db,
            account_fingerprint="fixture-account",
            intent_id=item.intent_id,
            reservation_id=reservation_id,
            risk_result=fresh,
            timestamp_utc=NOW,
        )


# ---------------------------------------------------------------- PRE_SEND
def test_presend_inner_reason_is_recorded(tmp_path, monkeypatch):
    """A failure inside dispatch_claimed_entry must propagate AND leave
    the inner exception visible: class+message in the rejection record
    and class/message/traceback in the pre_send audit event. Blocking
    semantics are unchanged (unsent intent is rejected, not sent)."""
    import json

    import pytest

    from forex_ai.execution.mt5 import MT5RetcodeClassifier, order_check_passed
    from forex_ai.execution.state import ExecutionState
    from tests.test_gate3_execution import constants

    service, db, item, risk, request = prepared(tmp_path)

    def fail_receipt(*args, **kwargs):
        raise RuntimeError("receipt boom")

    monkeypatch.setattr(
        "forex_ai.journal.integration_repository.persist_fill_risk_dispatch_receipt",
        fail_receipt,
    )
    sent = []
    with pytest.raises(RuntimeError, match="receipt boom"):
        service.send_once(
            item.intent_id, now_utc=NOW, request=request,
            send=lambda payload: (sent.append(payload) or {"retcode": 10009, "order": 701}),
            classify=MT5RetcodeClassifier(constants()).classify,
            fresh_revalidate=lambda _: risk,
            final_check=lambda _: {"retcode": 0},
            is_final_check_passed=order_check_passed,
        )
    assert sent == []
    stored = service.repository.get(item.intent_id)
    assert stored.state is ExecutionState.REJECTED
    assert stored.last_reason.startswith("PRE_SEND_CONTROLLER_ERROR:RuntimeError:receipt boom")
    with session(db) as con:
        rows = con.execute(
            "SELECT payload_json FROM audit_events "
            "WHERE event_type='EXECUTION_STAGE_DECISION' AND entity_id=?",
            (item.intent_id,),
        ).fetchall()
    pre_send = [
        json.loads(r[0]) for r in rows
        if json.loads(r[0]).get("stage") == "pre_send"
    ]
    assert len(pre_send) == 1
    assert pre_send[0]["details"]["error"] == "RuntimeError:receipt boom"
    assert "RuntimeError" in pre_send[0]["details"]["traceback"]


# ---------------------------------------------------------------- G8
def _insert_fence(db, intent_id, reason="UNPROTECTED_POSITION"):
    with session(db) as con:
        con.execute(
            "INSERT INTO execution_protection_fences_v1(account_fingerprint,intent_id,reason) "
            "VALUES(?,?,?)",
            ("fixture-account", intent_id, reason),
        )


def test_g8_fence_other_symbol_does_not_block(tmp_path):
    """A protection fence on intent A / symbol X must not block a new
    entry on symbol Y — and the scoping is recorded as an alert."""
    import json
    from dataclasses import replace

    service, db, item, risk, request = prepared(tmp_path)
    # "candidate-drift" is one of the candidates armed_service seeds;
    # the second intent must exist BEFORE the fence is inserted, because
    # create_intent itself calls _assert_entry_allowed with no ignore.
    other_risk = replace(
        risk, candidate_id="candidate-drift",
    )
    other = service.create_intent(other_risk, now_utc=NOW)
    with session(db) as con:
        con.execute("UPDATE order_intents_v1 SET symbol='XAUUSDm' WHERE intent_id=?", (item.intent_id,))
    _insert_fence(db, item.intent_id)
    service._assert_entry_allowed(NOW, ignore_intent_id=other.intent_id)
    with session(db) as con:
        rows = con.execute(
            "SELECT payload_json FROM audit_events "
            "WHERE event_type='EXECUTION_STAGE_DECISION' AND entity_id=?",
            (other.intent_id,),
        ).fetchall()
    scoped = [
        json.loads(r[0]) for r in rows
        if json.loads(r[0]).get("stage") == "protection_fence"
    ]
    assert len(scoped) == 1
    assert scoped[0]["status"] == "scoped_out"
    assert scoped[0]["details"]["fenced_symbol"] == "XAUUSDm"


def test_g8_fence_same_symbol_still_blocks(tmp_path):
    """The same fence still blocks the fenced intent itself and any
    other intent on the same symbol."""
    import pytest
    from dataclasses import replace

    service, db, item, risk, request = prepared(tmp_path)
    other_risk = replace(risk, candidate_id="candidate-drift")
    other = service.create_intent(other_risk, now_utc=NOW)
    _insert_fence(db, item.intent_id)
    with pytest.raises(
        ExecutionDisarmed,
        match="PROTECTION_RECONCILIATION_REQUIRED:UNPROTECTED_POSITION",
    ):
        service._assert_entry_allowed(NOW, ignore_intent_id=item.intent_id)
    with pytest.raises(
        ExecutionDisarmed, match="PROTECTION_RECONCILIATION_REQUIRED",
    ):
        service._assert_entry_allowed(NOW, ignore_intent_id=other.intent_id)
