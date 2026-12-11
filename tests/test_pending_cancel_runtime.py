"""Production expiry adapter exercised with deterministic broker fault injection."""
from dataclasses import replace
from datetime import timedelta
from typing import Any

import pytest

from tests.test_audit_closure_20261112 import D, NOW, make_intent
from forex_ai.execution.claims import claim_dispatch, cas_transition_claim, list_mutations_for_intent
from forex_ai.execution.mt5 import intent_comment
from forex_ai.execution.state import ExecutionState
from forex_ai.journal.db import initialize
from forex_ai.journal.integration_repository import SQLiteIntentRepository, persist_candidate
from forex_ai.risk.account_guard import bind_account
from forex_ai.risk import account_guard
from forex_ai.risk.reservations import (
    CurrencyConversionSpec, ReservationRequest, ReservationState, RiskReservationStore, derive_account_fingerprint,
)
from forex_ai.runtime.pending_cancellation import cancel_expired_pending
from forex_ai.strategy.contracts import CandidateEnvelope

CONSTANTS = {
    "TRADE_ACTION_REMOVE":8,"POSITION_TYPE_BUY":0,"POSITION_TYPE_SELL":1,
    "TRADE_RETCODE_DONE":10009,"TRADE_RETCODE_PLACED":10008,"TRADE_RETCODE_DONE_PARTIAL":10010,
    "TRADE_RETCODE_TIMEOUT":10012,"TRADE_RETCODE_CONNECTION":10031,"TRADE_RETCODE_REQUOTE":10004,
    "TRADE_RETCODE_PRICE_CHANGED":10020,"TRADE_RETCODE_PRICE_OFF":10021,
    "TRADE_RETCODE_TOO_MANY_REQUESTS":10024,
}


class Broker:
    def __init__(self, intent, mode):
        self.mode=mode; self.sent=0; self.cancelled=False; self.filled=False
        self.account={"login":42,"server":"AuditFixture","currency":"USD","trade_mode":0,
                      "trade_allowed":True,"trade_expert":True}
        self.order={"ticket":123,"symbol":intent.symbol,"type":2,"volume_initial":0.1,
            "volume_current":0.1,"price_open":1.1,"sl":1.09,"tp":1.12,"state":1,
            "comment":intent_comment(intent.intent_id)}
    def account_info(self): return dict(self.account)
    def terminal_info(self): return {"connected":True,"trade_allowed":True,"tradeapi_disabled":False}
    def active_orders(self): return [] if self.cancelled or self.filled else [dict(self.order)]
    def history_orders(self,*_):
        if self.mode=="ABSENT_HISTORY" and self.cancelled:return []
        return [{**self.order,"state":4 if self.filled else 2,"volume_current":0.0}] if self.cancelled or self.filled else []
    def history_deals(self,*_):
        if not self.filled:return []
        return [{"ticket":456,"order":123,"position_id":789,"symbol":"EURUSD","volume":0.1,
                 "price":1.1,"profit":0,"time_msc":int(NOW.timestamp()*1000),"entry":0,"comment":self.order["comment"]}]
    def positions(self):
        if not self.filled:return []
        return [{"ticket":789,"symbol":"EURUSD","type":0,"volume":0.1,"price_open":1.1,
                 "price_current":1.1,"sl":1.09,"tp":1.12,"comment":self.order["comment"]}]
    def order_check(self,request):
        if self.mode=="ACCOUNT_SWITCH":self.account["login"]=43
        return {"retcode":0}
    def cancel_order(self,request):
        self.sent+=1
        assert request["order"]==123 and request["action"]==8
        if self.mode=="TIMEOUT":raise TimeoutError("fixture timeout")
        if self.mode=="ACK_STILL_ACTIVE":return {"retcode":10008,"order":123}
        if self.mode=="FILL":self.filled=True
        else:self.cancelled=True
        return {"retcode":10009,"order":123}


@pytest.fixture
def setup_cancel(tmp_path):
    def build(mode="NORMAL"):
        db=tmp_path/(mode+".db");initialize(db)
        intent=replace(make_intent(),created_at_utc=NOW-timedelta(minutes=5))
        candidate=CandidateEnvelope(candidate_id=intent.candidate_id,correlation_id="audit",
            strategy_id="supertrend_volume",strategy_version="2",symbol="EURUSD",side="BUY",
            reference_entry=1.1,stop_loss=1.09,take_profit=1.12,generated_at_utc=intent.created_at_utc,
            market_time_msc=int(intent.created_at_utc.timestamp()*1000),expires_at_utc=NOW-timedelta(seconds=1),
            evidence_hash="audit",market_snapshot_fingerprint="audit",strategy_config_fingerprint="audit")
        persist_candidate(db,candidate);SQLiteIntentRepository(db).save(intent)
        broker=Broker(intent,mode);bind_account(broker.account, path=account_guard.DEFAULT_FINGERPRINT_PATH)
        fp=derive_account_fingerprint(42,"AuditFixture","USD")
        store=RiskReservationStore(db)
        req=ReservationRequest(account_fingerprint=fp,opportunity_id="audit-opportunity",candidate_id=intent.candidate_id,
            idempotency_key="audit-reservation",strategy_id="supertrend_volume",symbol="EURUSD",side="BUY",
            correlation_group="USD_MAJOR",volume=D("0.1"),volume_min=D("0.01"),volume_max=D("100"),volume_step=D("0.01"),
            risk_amount=D("100"),margin_required=D("10"),per_trade_budget=D("100"),total_risk_budget=D("200"),
            correlated_risk_budget=D("200"),max_active_orders=2,lease_seconds=1800,
            conversion=CurrencyConversionSpec(account_currency="USD",equity=D("10000"),equity_currency="USD",
                risk_amount_currency="USD",budget_currency="USD",account_units_per_usd=D("1")))
        reservation=store.reserve(req,now_utc=intent.created_at_utc).reservation
        assert reservation is not None
        store.mark_inflight(reservation.reservation_id,account_fingerprint=fp,now_utc=intent.created_at_utc)
        store.mark_open(reservation.reservation_id,account_fingerprint=fp,now_utc=intent.created_at_utc,broker_order_ticket=123)
        claim=claim_dispatch(db,account_fingerprint=fp,candidate_id=intent.candidate_id,intent_id=intent.intent_id,
            idempotency_key=intent.idempotency_key,worker_id="fixture",fence_digest="audit",now_utc=intent.created_at_utc).claim
        assert claim is not None
        cas_transition_claim(db,claim.claim_id,expected_states=("CLAIMED",),target_state="SEND_STARTED",now_utc=intent.created_at_utc)
        cas_transition_claim(db,claim.claim_id,expected_states=("SEND_STARTED",),target_state="ACCEPTED",now_utc=intent.created_at_utc)
        args=dict(db_path=db,intent=intent,client=broker,constants=CONSTANTS,expected_account_fingerprint=fp,
                  execution_enabled=True,clock=lambda:NOW)
        return db,intent,broker,store,reservation,args
    return build


def test_cancel_verified_history_releases_only_after_readback(setup_cancel):
    db,intent,broker,store,res,args=setup_cancel()
    result=cancel_expired_pending(**args)
    assert result.reconciled and result.intent.state is ExecutionState.CANCELLED
    assert broker.sent==1
    assert store.get_reservation(res.reservation_id).state is ReservationState.RELEASED


def test_ack_without_cancellation_preserves_capacity(setup_cancel):
    db,intent,broker,store,res,args=setup_cancel("ACK_STILL_ACTIVE")
    result=cancel_expired_pending(**args)
    assert not result.reconciled
    assert result.intent.state is ExecutionState.ACCEPTED
    assert store.get_reservation(res.reservation_id).state is ReservationState.OPEN


def test_timeout_is_durable_and_not_blindly_resent(setup_cancel):
    db,intent,broker,store,res,args=setup_cancel("TIMEOUT")
    result=cancel_expired_pending(**args)
    assert not result.reconciled
    assert list_mutations_for_intent(db,intent.intent_id)[0].state.value=="UNKNOWN"
    cancel_expired_pending(**args)
    assert broker.sent==1
    assert store.get_reservation(res.reservation_id).state is ReservationState.OPEN


def test_account_change_after_check_sends_nothing(setup_cancel):
    db,intent,broker,store,res,args=setup_cancel("ACCOUNT_SWITCH")
    with pytest.raises(Exception):cancel_expired_pending(**args)
    assert broker.sent==0
    assert store.get_reservation(res.reservation_id).state is ReservationState.OPEN


def test_missing_history_does_not_turn_absence_into_cancellation(setup_cancel):
    db,intent,broker,store,res,args=setup_cancel("ABSENT_HISTORY")
    with pytest.raises(ValueError,match="UNCONFIRMED"):cancel_expired_pending(**args)
    assert SQLiteIntentRepository(db).get(intent.intent_id).state is ExecutionState.ACCEPTED
    assert store.get_reservation(res.reservation_id).state is ReservationState.OPEN


def test_fill_before_cancel_remains_exposure(setup_cancel):
    db,intent,broker,store,res,args=setup_cancel("FILL")
    result=cancel_expired_pending(**args)
    assert not result.reconciled
    assert result.intent.state is not ExecutionState.CANCELLED
    assert store.get_reservation(res.reservation_id).state is ReservationState.OPEN


def test_reduce_only_is_explicit_and_does_not_enable_entries(setup_cancel,monkeypatch,tmp_path):
    from forex_ai.config import load_execution_enabled,load_reduce_only_enabled
    db,intent,broker,store,res,args=setup_cancel()
    args["execution_enabled"]=False
    assert cancel_expired_pending(**args) is None and broker.sent==0
    (tmp_path/"risk.yaml").write_text("execution_enabled: false\n",encoding="utf-8")
    monkeypatch.setenv("FOREX_AI_CONFIG_DIR",str(tmp_path))
    monkeypatch.setenv("FOREX_AI_EXECUTION_ENABLED","0")
    monkeypatch.setenv("FOREX_AI_REDUCE_ONLY_ENABLED","1")
    assert load_reduce_only_enabled() and not load_execution_enabled()
    args["reduce_only_enabled"]=True
    assert cancel_expired_pending(**args).reconciled


def test_partial_fill_seen_before_cancel_requires_entry_reconciliation(setup_cancel):
    db,intent,broker,store,res,args=setup_cancel()
    broker.order["volume_current"]=0.05
    with pytest.raises(ValueError,match="PARTIAL_FILL_RECONCILIATION_REQUIRED"):
        cancel_expired_pending(**args)
    assert broker.sent==0
    assert store.get_reservation(res.reservation_id).state is ReservationState.OPEN


def test_durable_cancel_recovery_requires_positive_terminal_order_evidence(setup_cancel):
    from forex_ai.execution.lifecycle import BrokerReadbackSnapshot, DurableExecutionLifecycle
    db,intent,broker,store,res,args=setup_cancel("TIMEOUT")
    initial = cancel_expired_pending(**args)
    assert initial is not None and initial.mutation is not None
    lifecycle = DurableExecutionLifecycle(db_path=db,
        account_fingerprint=args["expected_account_fingerprint"], worker_id="restart")
    result = lifecycle.reconcile_cancel(initial.mutation.mutation_id,
        readback=BrokerReadbackSnapshot(), now_utc=NOW)
    assert not result.reconciled
    assert result.intent.state is not ExecutionState.CANCELLED
    assert "CANCEL_READBACK_UNCONFIRMED" in result.blocking_reasons
    assert store.get_reservation(res.reservation_id).state is ReservationState.OPEN


def test_durable_cancel_recovery_rejects_foreign_symbol_terminal_order(setup_cancel):
    from forex_ai.execution.lifecycle import BrokerReadbackSnapshot, DurableExecutionLifecycle
    from forex_ai.runtime.resilience import _order
    db,intent,broker,store,res,args=setup_cancel("TIMEOUT")
    initial = cancel_expired_pending(**args)
    assert initial is not None and initial.mutation is not None
    lifecycle = DurableExecutionLifecycle(db_path=db,
        account_fingerprint=args["expected_account_fingerprint"], worker_id="restart")
    foreign = _order({**broker.order, "symbol": "GBPUSD", "state": 2, "volume_current": 0})
    result = lifecycle.reconcile_cancel(initial.mutation.mutation_id,
        readback=BrokerReadbackSnapshot(orders=(foreign,)), now_utc=NOW)
    assert not result.reconciled
    assert result.intent.state is not ExecutionState.CANCELLED
    assert "CANCEL_READBACK_SYMBOL_MISMATCH" in result.blocking_reasons
    assert store.get_reservation(res.reservation_id).state is ReservationState.OPEN


def test_durable_cancel_recovery_does_not_choose_terminal_over_conflicting_active_order(setup_cancel):
    from forex_ai.execution.lifecycle import BrokerReadbackSnapshot, DurableExecutionLifecycle
    from forex_ai.runtime.resilience import _order
    db,intent,broker,store,res,args=setup_cancel("TIMEOUT")
    initial = cancel_expired_pending(**args)
    assert initial is not None and initial.mutation is not None
    lifecycle = DurableExecutionLifecycle(db_path=db,
        account_fingerprint=args["expected_account_fingerprint"], worker_id="restart")
    terminal = _order({**broker.order, "state": 2, "volume_current": 0})
    active = _order(broker.order)
    result = lifecycle.reconcile_cancel(initial.mutation.mutation_id,
        readback=BrokerReadbackSnapshot(orders=(terminal, active)), now_utc=NOW)
    assert not result.reconciled
    assert result.intent.state is not ExecutionState.CANCELLED
    assert "CANCEL_READBACK_EVIDENCE_CONFLICT" in result.blocking_reasons
    assert store.get_reservation(res.reservation_id).state is ReservationState.OPEN


def test_durable_cancel_recovery_cannot_mutate_another_accounts_claim(setup_cancel):
    from forex_ai.execution.lifecycle import BrokerReadbackSnapshot, DurableExecutionLifecycle
    from forex_ai.runtime.resilience import _order
    db,intent,broker,store,res,args=setup_cancel("TIMEOUT")
    initial = cancel_expired_pending(**args)
    assert initial is not None and initial.mutation is not None
    lifecycle = DurableExecutionLifecycle(db_path=db,
        account_fingerprint="foreign-account", worker_id="restart")
    terminal = _order({**broker.order, "state": 2, "volume_current": 0})
    with pytest.raises(ValueError, match="CANCEL_ACCOUNT_OWNERSHIP_UNPROVEN"):
        lifecycle.reconcile_cancel(initial.mutation.mutation_id,
            readback=BrokerReadbackSnapshot(orders=(terminal,)), now_utc=NOW)
    saved = SQLiteIntentRepository(db).get(intent.intent_id)
    assert saved is not None and saved.state is not ExecutionState.CANCELLED
    assert store.get_reservation(res.reservation_id).state is ReservationState.OPEN


@pytest.mark.parametrize("method", ["reconcile_close", "reconcile_modify"])
def test_cancel_mutation_cannot_be_reconciled_as_another_operation(setup_cancel, method):
    from forex_ai.execution.lifecycle import BrokerReadbackSnapshot, DurableExecutionLifecycle
    db,intent,broker,store,res,args=setup_cancel("TIMEOUT")
    initial = cancel_expired_pending(**args)
    assert initial is not None and initial.mutation is not None
    lifecycle = DurableExecutionLifecycle(db_path=db,
        account_fingerprint=args["expected_account_fingerprint"], worker_id="restart")
    with pytest.raises(ValueError, match="MUTATION_OPERATION_MISMATCH"):
        getattr(lifecycle, method)(initial.mutation.mutation_id,
            readback=BrokerReadbackSnapshot(), now_utc=NOW)
    assert list_mutations_for_intent(db,intent.intent_id)[0].state.value == "UNKNOWN"
    assert store.get_reservation(res.reservation_id).state is ReservationState.OPEN


@pytest.mark.parametrize("operation,method", [("CLOSE", "reconcile_close"), ("MODIFY", "reconcile_modify")])
def test_recovery_mutation_account_guard_is_shared_by_close_and_modify(setup_cancel, operation, method):
    from forex_ai.execution.claims import create_mutation, load_mutation
    from forex_ai.execution.lifecycle import BrokerReadbackSnapshot, DurableExecutionLifecycle
    db,intent,broker,store,res,args=setup_cancel()
    mutation = create_mutation(db, intent_id=intent.intent_id,
        account_fingerprint=args["expected_account_fingerprint"], operation_type=operation,
        idempotency_key="account-recovery-" + operation, request_payload={}, now_utc=NOW)
    lifecycle = DurableExecutionLifecycle(db_path=db,
        account_fingerprint="foreign-account", worker_id="restart")
    with pytest.raises(ValueError, match="MUTATION_ACCOUNT_OWNERSHIP_UNPROVEN"):
        getattr(lifecycle, method)(mutation.mutation_id,
            readback=BrokerReadbackSnapshot(), now_utc=NOW)
    saved = load_mutation(db, mutation.mutation_id)
    assert saved is not None and saved.state.value == "CREATED"


@pytest.mark.parametrize("changed", [{"account_fingerprint": "foreign-account"},
    {"request_payload": {"order": 999}}, {"broker_order_ticket": 999}])
def test_mutation_idempotency_replay_rejects_changed_dispatch_identity(setup_cancel, changed):
    from forex_ai.execution.claims import create_mutation, MutationConflictError
    db,intent,broker,store,res,args=setup_cancel()
    payload: dict[str, Any] = dict(intent_id=intent.intent_id,
        account_fingerprint=args["expected_account_fingerprint"], operation_type="CANCEL",
        idempotency_key="immutable-replay", request_payload={"order": 123},
        broker_order_ticket=123, now_utc=NOW)
    original = create_mutation(db, **payload)
    assert create_mutation(db, **payload) == original
    with pytest.raises(MutationConflictError, match="IDEMPOTENCY_KEY_MISMATCH"):
        create_mutation(db, **{**payload, **changed})
