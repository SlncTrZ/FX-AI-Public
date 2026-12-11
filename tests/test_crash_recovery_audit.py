"""Crash recovery, error visibility, and account-isolation tests (FX-AUD-05/06/08)."""
from __future__ import annotations

import importlib.util
import json
import sqlite3
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from forex_ai.execution.claims import (
    ClaimState,
    MutationOperation,
    MutationState,
    cas_transition_claim,
    cas_transition_mutation,
    claim_dispatch,
    create_mutation,
    load_claim_by_candidate,
)
from forex_ai.execution.mt5 import intent_comment
from forex_ai.execution.recovery import reconcile_account_reservations_and_claims
from forex_ai.execution.state import ExecutionState, OrderIntent
from forex_ai.journal.db import initialize, session
from forex_ai.journal.integration_repository import SQLiteIntentRepository
from forex_ai.mt5.contracts import (
    AccountSnapshot,
    BrokerDeal,
    BrokerOrder,
    BrokerPosition,
    SafetySnapshot,
    SymbolContract,
)
from forex_ai.risk.reservations import (
    CurrencyConversionSpec,
    ReservationRequest,
    ReservationState,
    RiskReservationStore,
    derive_account_fingerprint,
)

UTC = timezone.utc
D = Decimal
NOW = datetime(2026, 11, 11, 12, 0, tzinfo=UTC)


def _load_reconciler():
    path = Path(__file__).resolve().parents[1] / "scripts" / "reconcile_execution.py"
    spec = importlib.util.spec_from_file_location("test_reconcile_exec", path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _reserve(
    store: RiskReservationStore,
    *,
    acct_fp: str,
    candidate_id: str,
    opp_id: str,
    idem_key: str,
    symbol: str = "XAUUSDm",
) -> str:
    res = store.reserve(
        ReservationRequest(
            account_fingerprint=acct_fp,
            opportunity_id=opp_id,
            candidate_id=candidate_id,
            idempotency_key=idem_key,
            strategy_id="supertrend_volume",
            symbol=symbol,
            side="BUY",
            correlation_group="GOLD",
            volume=D("0.01"),
            volume_min=D("0.01"),
            volume_max=D("100.0"),
            volume_step=D("0.01"),
            risk_amount=D("10.0"),
            margin_required=D("50.0"),
            per_trade_budget=D("20.0"),
            total_risk_budget=D("100.0"),
            correlated_risk_budget=D("100.0"),
            max_active_orders=3,
            lease_seconds=300,
            conversion=CurrencyConversionSpec(
                account_currency="USD",
                equity=D("1000"),
                equity_currency="USD",
                risk_amount_currency="USD",
                budget_currency="USD",
                account_units_per_usd=D("1"),
            ),
        ),
        now_utc=NOW,
    )
    assert res.approved and res.reservation is not None
    return res.reservation.reservation_id


def _make_intent(repo: SQLiteIntentRepository, *, intent_id: str, candidate_id: str, state: ExecutionState) -> OrderIntent:
    intent = OrderIntent(
        intent_id=intent_id,
        candidate_id=candidate_id,
        idempotency_key=f"idem-{intent_id}",
        symbol="XAUUSDm",
        side="BUY",
        volume=D("0.01"),
        entry=D("2750.00"),
        stop_loss=D("2740.00"),
        take_profit=D("2770.00"),
        state=ExecutionState.INTENT_CREATED,
        created_at_utc=NOW,
    )
    repo.save(intent)
    for step in (
        ExecutionState.RISK_APPROVED,
        ExecutionState.PREFLIGHT_PASSED,
    ):
        if state is ExecutionState.INTENT_CREATED:
            return intent
        intent = intent.transition(step, reason="TEST")
        repo.save(intent)
        if state is step:
            return intent
    if state in {ExecutionState.SEND_STARTED, ExecutionState.UNKNOWN}:
        intent = intent.transition(ExecutionState.SEND_STARTED, reason="TEST_SEND")
        repo.save(intent)
        if state is ExecutionState.UNKNOWN:
            intent = intent.transition(ExecutionState.UNKNOWN, reason="TEST_UNKNOWN")
            repo.save(intent)
    return intent


def test_inflight_crash_before_send_releases_reservation_and_claim(tmp_path):
    db = tmp_path / "rec1.db"
    initialize(db)
    acct = derive_account_fingerprint(1001, "Exness-Real", "USD")
    store = RiskReservationStore(db)
    repo = SQLiteIntentRepository(db)

    rid = _reserve(store, acct_fp=acct, candidate_id="cand-unsent", opp_id="opp-1", idem_key="k1")
    store.mark_inflight(rid, account_fingerprint=acct, now_utc=NOW)
    _make_intent(repo, intent_id="intent-unsent", candidate_id="cand-unsent", state=ExecutionState.PREFLIGHT_PASSED)
    claim = claim_dispatch(
        db,
        account_fingerprint=acct,
        candidate_id="cand-unsent",
        intent_id="intent-unsent",
        idempotency_key="idem-intent-unsent",
        worker_id="w1",
        fence_digest="f1",
        now_utc=NOW,
    ).claim
    assert claim is not None

    # Advance well past lease expiry — unsent proof allows safe release
    report = reconcile_account_reservations_and_claims(
        db,
        account_fingerprint=acct,
        now_utc=NOW + timedelta(hours=2),
    )
    assert rid in report.released
    assert not report.quarantined
    saved = store.get_reservation(rid)
    assert saved is not None and saved.state is ReservationState.RELEASED
    saved_claim = load_claim_by_candidate(db, acct, "cand-unsent")
    assert saved_claim is not None and saved_claim.state is ClaimState.RELEASED


def test_inflight_crash_after_send_with_broker_position_promotes_to_open(tmp_path):
    db = tmp_path / "rec2.db"
    initialize(db)
    acct = derive_account_fingerprint(1001, "Exness-Real", "USD")
    store = RiskReservationStore(db)
    repo = SQLiteIntentRepository(db)

    rid = _reserve(store, acct_fp=acct, candidate_id="cand-live", opp_id="opp-2", idem_key="k2")
    store.mark_inflight(rid, account_fingerprint=acct, now_utc=NOW)
    _make_intent(repo, intent_id="intent-live", candidate_id="cand-live", state=ExecutionState.SEND_STARTED)
    claim = claim_dispatch(
        db,
        account_fingerprint=acct,
        candidate_id="cand-live",
        intent_id="intent-live",
        idempotency_key="idem-intent-live",
        worker_id="w1",
        fence_digest="f2",
        now_utc=NOW,
        block_on_unresolved=False,
    ).claim
    assert claim is not None
    cas_transition_claim(db, claim.claim_id, expected_states=("CLAIMED",), target_state=ClaimState.SEND_STARTED, now_utc=NOW)

    pos = BrokerPosition(
        ticket=889900,
        symbol="XAUUSDm",
        side="BUY",
        volume=0.01,
        price_open=2750.0,
        price_current=2752.0,
        sl=2740.0,
        tp=2770.0,
        comment=intent_comment("intent-live"),
    )
    contract = SymbolContract(
        symbol="XAUUSDm",
        digits=2,
        point=0.01, trade_tick_size=0.01,
        trade_contract_size=100.0,
        volume_min=0.01,
        volume_max=100.0,
        volume_step=0.01,
    )
    report = reconcile_account_reservations_and_claims(
        db,
        account_fingerprint=acct,
        positions=(pos,),
        contracts={"XAUUSDm": contract},
        now_utc=NOW + timedelta(minutes=5),
    )
    assert rid in report.promoted_open
    assert not report.quarantined
    saved_res = store.get_reservation(rid)
    assert saved_res is not None
    assert saved_res.state is ReservationState.OPEN
    assert saved_res.broker_position_ticket == 889900
    saved_intent = repo.get("intent-live")
    assert saved_intent is not None and saved_intent.state is ExecutionState.RECONCILED


def test_inflight_crash_after_send_without_broker_evidence_quarantines_never_expires_ttl(tmp_path):
    db = tmp_path / "rec3.db"
    initialize(db)
    acct = derive_account_fingerprint(1001, "Exness-Real", "USD")
    store = RiskReservationStore(db)
    repo = SQLiteIntentRepository(db)

    rid = _reserve(store, acct_fp=acct, candidate_id="cand-ambig", opp_id="opp-3", idem_key="k3")
    store.mark_inflight(rid, account_fingerprint=acct, now_utc=NOW)
    _make_intent(repo, intent_id="intent-ambig", candidate_id="cand-ambig", state=ExecutionState.SEND_STARTED)
    mut = create_mutation(
        db,
        intent_id="intent-ambig",
        account_fingerprint=acct,
        operation_type=MutationOperation.ENTRY,
        idempotency_key="mut-ambig",
        request_payload={"symbol": "XAUUSDm"},
        now_utc=NOW,
    )
    cas_transition_mutation(db, mut.mutation_id, expected_states=(MutationState.CREATED,), target_state=MutationState.PREFLIGHT_PASSED, now_utc=NOW)
    cas_transition_mutation(db, mut.mutation_id, expected_states=(MutationState.PREFLIGHT_PASSED,), target_state=MutationState.SEND_STARTED, now_utc=NOW)

    # Even 24 hours later with empty broker truth, INFLIGHT after SEND_STARTED must remain quarantined!
    report = reconcile_account_reservations_and_claims(
        db,
        account_fingerprint=acct,
        now_utc=NOW + timedelta(hours=24),
    )
    assert rid in report.quarantined
    assert rid not in report.released
    assert report.degraded is True
    saved_res = store.get_reservation(rid)
    assert saved_res is not None and saved_res.state is ReservationState.INFLIGHT

    with session(db) as con:
        ev = con.execute("SELECT event_type FROM audit_events WHERE entity_id=? AND event_type='INFLIGHT_RECOVERY_QUARANTINED'", (rid,)).fetchone()
    assert ev is not None


def test_inflight_crash_with_terminated_broker_order_releases_cleanly(tmp_path):
    db = tmp_path / "rec4.db"
    initialize(db)
    acct = derive_account_fingerprint(1001, "Exness-Real", "USD")
    store = RiskReservationStore(db)
    repo = SQLiteIntentRepository(db)

    rid = _reserve(store, acct_fp=acct, candidate_id="cand-term", opp_id="opp-4", idem_key="k4")
    store.mark_inflight(rid, account_fingerprint=acct, now_utc=NOW)
    _make_intent(repo, intent_id="intent-term", candidate_id="cand-term", state=ExecutionState.SEND_STARTED)

    cancelled_order = BrokerOrder(
        ticket=555111,
        symbol="XAUUSDm",
        volume_initial=0.01,
        volume_current=0.0,
        price_open=2750.0,
        state=2,  # MT5 ORDER_STATE_CANCELED
        comment=intent_comment("intent-term"),
    )
    report = reconcile_account_reservations_and_claims(
        db,
        account_fingerprint=acct,
        orders=(cancelled_order,),
        now_utc=NOW + timedelta(minutes=2),
    )
    assert rid in report.released
    assert not report.quarantined
    saved_res = store.get_reservation(rid)
    assert saved_res is not None and saved_res.state is ReservationState.RELEASED
    saved_intent = repo.get("intent-term")
    assert saved_intent is not None and saved_intent.state is ExecutionState.CANCELLED


@pytest.mark.parametrize('state', [ReservationState.INFLIGHT, ReservationState.OPEN])
@pytest.mark.parametrize('case', ['missing', 'partial', 'conflict', 'working', 'complete'])
def test_recovery_requires_complete_exit_before_releasing(tmp_path, state, case):
    db = tmp_path / 'exit.db'
    initialize(db)
    account = derive_account_fingerprint(1001, 'Broker', 'USD')
    store = RiskReservationStore(db)
    rid = _reserve(store, acct_fp=account, candidate_id='c', opp_id='o', idem_key='k')
    store.mark_inflight(rid, account_fingerprint=account, now_utc=NOW)
    if state is ReservationState.OPEN:
        store.mark_open(rid, account_fingerprint=account, now_utc=NOW,
                        broker_order_ticket=11, broker_position_ticket=22)
    repo = SQLiteIntentRepository(db)
    intent = _make_intent(repo, intent_id='i', candidate_id='c', state=ExecutionState.SEND_STARTED)
    accepted = intent.transition(ExecutionState.ACCEPTED, broker_order_ticket=11, reason='ACK')
    repo.save(accepted)
    entry = BrokerDeal(ticket=31, order=11, position_id=22, symbol='XAUUSDm',
                       volume=.01, price=2750, time_msc=1, entry=0)
    exit = BrokerDeal(ticket=32, order=12, position_id=22, symbol='XAUUSDm',
                      volume=.005 if case == 'partial' else .01, price=2740, time_msc=2, entry=1)
    deals = () if case == 'missing' else (entry, exit, exit)
    if case == 'conflict':
        deals += (exit.model_copy(update={'volume': .005}),)
    orders = () if case != 'working' else (BrokerOrder(ticket=11, symbol='XAUUSDm',
        volume_initial=.01, volume_current=.005, price_open=2750, state=3),)
    report = reconcile_account_reservations_and_claims(
        db, account_fingerprint=account, deals=deals, orders=orders, now_utc=NOW)
    assert (rid in report.released) == (case == 'complete')
    expected = ReservationState.RELEASED if case == 'complete' else state
    assert store.get_reservation(rid).state is expected
    if case == 'complete' and state is ReservationState.INFLIGHT:
        closed = repo.get('i')
        assert closed.state is ExecutionState.CLOSED
        assert closed.broker_position_ticket == 22
    if case in {'missing', 'partial', 'conflict'}:
        assert rid in report.quarantined


def test_account_isolation_prevents_cross_account_release_and_trace_write(tmp_path, monkeypatch, capsys):
    reconciler = _load_reconciler()
    db = tmp_path / "iso.db"
    initialize(db)

    acct_a = derive_account_fingerprint(1001, "Exness-A", "USD")
    acct_b = derive_account_fingerprint(2002, "Exness-B", "USD")
    store = RiskReservationStore(db)

    res_a = _reserve(store, acct_fp=acct_a, candidate_id="cand-a", opp_id="opp-a", idem_key="ka")
    store.mark_open(res_a, account_fingerprint=acct_a, now_utc=NOW, broker_position_ticket=777)

    res_b = _reserve(store, acct_fp=acct_b, candidate_id="cand-b", opp_id="opp-b", idem_key="kb")
    store.mark_open(res_b, account_fingerprint=acct_b, now_utc=NOW, broker_position_ticket=888)

    # Running recovery for Account B when ticket 777 is absent from B must NEVER touch Account A's OPEN reservation!
    reconcile_account_reservations_and_claims(
        db,
        account_fingerprint=acct_b,
        positions=(BrokerPosition(ticket=888, symbol="XAUUSDm", side="BUY", volume=0.01, price_open=2750, price_current=2751, sl=2740, tp=2760),),
        now_utc=NOW + timedelta(minutes=1),
    )
    saved_a = store.get_reservation(res_a)
    saved_b = store.get_reservation(res_b)
    assert saved_a is not None and saved_a.state is ReservationState.OPEN
    assert saved_b is not None and saved_b.state is ReservationState.OPEN

    # Wrong account in _trace_position_truth must fail BEFORE writing position_snapshots / external_position_state_v1!
    cfg = SimpleNamespace(db_path=db, symbols=("XAUUSD",))
    monkeypatch.setattr(reconciler, "load_runtime_config", lambda: cfg)

    class _WrongAccountClient:
        def __init__(self, _cfg): pass
        def connect(self): return True
        def close(self): pass
        def account_info(self): return {"login": 9999, "server": "Wrong-Server", "currency": "USD"}
        def positions(self): return [{"ticket": 12345, "symbol": "XAUUSDm", "type": 0, "volume": 0.01, "price_open": 2700, "price_current": 2700, "sl": 0, "tp": 0}]

    monkeypatch.setattr(reconciler, "MT5Client", _WrongAccountClient)
    monkeypatch.setattr(reconciler, "assert_account_matches", lambda raw, require_binding=True: (_ for _ in ()).throw(RuntimeError("ACCOUNT_MISMATCH")))

    rc = reconciler.main()
    assert rc == 2
    out = json.loads(capsys.readouterr().out)
    assert out["status"] == "blocked"
    with session(db) as con:
        assert con.execute("SELECT COUNT(*) FROM position_snapshots").fetchone()[0] == 0
        assert con.execute("SELECT COUNT(*) FROM external_position_state_v1").fetchone()[0] == 0


def test_reconciler_does_not_skip_orphan_inflight_and_surfaces_errors(tmp_path, monkeypatch, capsys):
    reconciler = _load_reconciler()
    db = tmp_path / "err.db"
    initialize(db)
    acct_b = derive_account_fingerprint(2002, "Exness-B", "USD")
    store = RiskReservationStore(db)

    # Reservation exists with NO OrderIntent row in order_intents_v1
    res_b = _reserve(store, acct_fp=acct_b, candidate_id="cand-orphan", opp_id="opp-orphan", idem_key="ko")
    store.mark_inflight(res_b, account_fingerprint=acct_b, now_utc=NOW)

    cfg = SimpleNamespace(db_path=db, symbols=("XAUUSD",))
    monkeypatch.setattr(reconciler, "load_runtime_config", lambda: cfg)
    monkeypatch.setattr(reconciler, "load_execution_enabled", lambda: True)
    monkeypatch.setattr(reconciler, "assert_account_matches", lambda raw, require_binding=True: None)

    class _GoodClient:
        def __init__(self, _cfg): pass
        def connect(self): return True
        def close(self): pass
        def account_info(self): return {"login": 2002, "server": "Exness-B", "currency": "USD"}
        def positions(self): return []
        def execution_constants(self): return {"DEAL_REASON_SL": 4, "DEAL_REASON_TP": 5}

    acct_snap = AccountSnapshot(login=2002, server="Exness-B", currency="USD", balance=1000, equity=1000, margin=0, margin_free=1000, leverage=100, captured_at_utc=NOW)
    broker_state = SimpleNamespace(account=acct_snap, contracts=(), pending_orders=(), recent_orders=(), recent_deals=(), positions=(), ticks=())
    outcome = SimpleNamespace(broker_state=broker_state, reason=None)

    class _FakeCoordinator:
        def __init__(self, **_kw): pass
        def sync_once(self, **_kw): return outcome
        def close(self): pass

    monkeypatch.setattr(reconciler, "MT5Client", _GoodClient)
    monkeypatch.setattr(reconciler, "MT5ResyncCoordinator", _FakeCoordinator)
    import forex_ai.runtime.grid_monitor as gm
    monkeypatch.setattr(gm, "assess_baskets", lambda *a, **k: {})
    monkeypatch.setattr(gm, "close_requested_baskets", lambda *a, **k: None)

    # First verify DB error in recovery is NOT swallowed silently (FX-AUD-06)
    with patch("forex_ai.execution.recovery.reconcile_account_reservations_and_claims", side_effect=sqlite3.OperationalError("database is locked")):
        rc_err = reconciler.main()
    assert rc_err == 5
    err_out = json.loads(capsys.readouterr().out)
    assert err_out["status"] == "degraded"
    assert "OperationalError" in err_out["reason"]

    # Now let real recovery run even though intents list is empty -> must recover the orphan unsent INFLIGHT!
    rc_ok = reconciler.main()
    assert rc_ok == 0
    ok_out = json.loads(capsys.readouterr().out)
    assert ok_out["status"] == "ok"
    assert res_b in ok_out["recovery"]["released"]
    assert store.get_reservation(res_b).state is ReservationState.RELEASED
