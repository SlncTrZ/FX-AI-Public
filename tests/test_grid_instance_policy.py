"""Frozen per-instance grid policies reuse schema v17 and enforce configured quotas."""
from datetime import timedelta
from decimal import Decimal

import pytest

from tests.test_audit_closure_20261112 import NOW
from forex_ai.journal.db import initialize
from forex_ai.journal.grid_baskets import GridBasketLedger
from forex_ai.journal.integration_repository import persist_candidate
from forex_ai.risk.reservations import RiskReservationStore
from forex_ai.execution.claims import ensure_claims_schema
from forex_ai.strategy.contracts import CandidateEnvelope

D = Decimal


def seed(db, cid, instance):
    persist_candidate(db,CandidateEnvelope(candidate_id=cid,correlation_id=cid,
        strategy_id="adaptive_grid_dca",strategy_version="1",symbol="XAUUSD",side="BUY",
        reference_entry=2700,stop_loss=2690,take_profit=2720,generated_at_utc=NOW,
        market_time_msc=int(NOW.timestamp()*1000),expires_at_utc=NOW+timedelta(minutes=10),
        evidence_hash="fixture",market_snapshot_fingerprint="fixture",
        strategy_config_fingerprint="policy-"+instance,instance_id=instance))


def reserve(ledger,db,cid,instance,quota=3,fp=None):
    seed(db,cid,instance)
    return ledger.reserve_candidate("account-fixture","XAUUSD",cid,D("10000"),
        instance_id=instance,max_orders=quota,loss_fraction=D("0.05"),
        config_fingerprint=fp or "policy-"+instance,seed_atr=D("5"),side="BUY",
        timeframe="M5",now_utc=NOW)


def test_configured_quota_blocks_fourth_without_global_risk_interference(tmp_path):
    db=tmp_path/"grid.db";initialize(db);RiskReservationStore(db);ensure_claims_schema(db);ledger=GridBasketLedger(db)
    first=reserve(ledger,db,"a1","grid_a")
    assert first.max_orders==3 and first.instance_id=="grid_a"
    assert reserve(ledger,db,"a2","grid_a").basket_id==first.basket_id
    assert reserve(ledger,db,"a3","grid_a").basket_id==first.basket_id
    assert reserve(ledger,db,"a4","grid_a") is None
    assert first.loss_budget==D("500")


def test_same_account_symbol_different_instances_never_share_basket(tmp_path):
    db=tmp_path/"grid.db";initialize(db);RiskReservationStore(db);ensure_claims_schema(db);ledger=GridBasketLedger(db)
    a=reserve(ledger,db,"a1","grid_a")
    b=reserve(ledger,db,"b1","grid_b")
    assert a.basket_id != b.basket_id
    assert a.cohort==b.cohort=="account-fixture"
    assert ledger.active_basket(a.cohort,a.symbol,instance_id="grid_a").basket_id==a.basket_id
    assert ledger.active_basket(b.cohort,b.symbol,instance_id="grid_b").basket_id==b.basket_id
    ledger.request_close(a.basket_id)
    assert reserve(ledger,db,"b2","grid_b") is not None
    assert reserve(ledger,db,"a2","grid_a") is None


def test_open_basket_policy_cannot_be_silently_increased(tmp_path):
    db=tmp_path/"grid.db";initialize(db);RiskReservationStore(db);ensure_claims_schema(db);ledger=GridBasketLedger(db)
    reserve(ledger,db,"a1","grid_a")
    with pytest.raises(ValueError,match="POLICY_CHANGED"):
        reserve(ledger,db,"a2","grid_a",quota=20)
    with pytest.raises(ValueError,match="POLICY_CHANGED"):
        reserve(ledger,db,"a3","grid_a",fp="different-policy")


def test_legacy_unscoped_basket_requires_drain_not_silent_adoption(tmp_path):
    db=tmp_path/"grid.db";initialize(db);RiskReservationStore(db);ensure_claims_schema(db);ledger=GridBasketLedger(db)
    ledger.open_basket("legacy","account-fixture","XAUUSD",D("10000"))
    with pytest.raises(ValueError,match="LEGACY_GRID"):
        reserve(ledger,db,"a1","grid_a")
    assert ledger.active_basket("account-fixture","XAUUSD").basket_id=="legacy"


def test_rejected_unadmitted_candidate_frees_only_its_provisional_grid_slot(tmp_path):
    db=tmp_path/"grid.db";initialize(db);RiskReservationStore(db);ensure_claims_schema(db);ledger=GridBasketLedger(db)
    first=reserve(ledger,db,"a1","grid_a")
    assert ledger.resolve_unadmitted_candidate("a1",cohort="wrong-account") is False
    assert ledger.unresolved_count(first.basket_id)==1
    assert ledger.resolve_unadmitted_candidate("a1",cohort="account-fixture") is True
    assert ledger.active_basket("account-fixture","XAUUSD",instance_id="grid_a") is None
    next_basket=reserve(ledger,db,"a2","grid_a")
    assert next_basket.basket_id!=first.basket_id


def test_unresolved_dispatch_claim_prevents_grid_compensation(tmp_path):
    from forex_ai.execution.claims import claim_dispatch
    db=tmp_path/"grid.db";initialize(db);RiskReservationStore(db);ensure_claims_schema(db);ledger=GridBasketLedger(db)
    basket=reserve(ledger,db,"a1","grid_a")
    claim_dispatch(db,account_fingerprint="account-fixture",candidate_id="a1",intent_id="pending-intent",
        idempotency_key="a1",worker_id="fixture",fence_digest="fixture",now_utc=NOW)
    assert ledger.resolve_unadmitted_candidate("a1",cohort="account-fixture") is False
    assert ledger.unresolved_count(basket.basket_id)==1


def test_expired_provisional_crash_gap_recovers_without_releasing_unknown_dispatch(tmp_path):
    from forex_ai.execution.claims import claim_dispatch
    db=tmp_path/"grid.db";initialize(db);RiskReservationStore(db);ensure_claims_schema(db);ledger=GridBasketLedger(db)
    reserve(ledger,db,"unsent","grid_a")
    assert ledger.recover_expired_provisional("account-fixture",now_utc=NOW)==()
    assert ledger.recover_expired_provisional("other-account",now_utc=NOW+timedelta(hours=1))==()
    assert ledger.recover_expired_provisional("account-fixture",now_utc=NOW+timedelta(hours=1))==("unsent",)
    reserve(ledger,db,"claimed","grid_b")
    claim_dispatch(db,account_fingerprint="account-fixture",candidate_id="claimed",intent_id="reserved-intent",
        idempotency_key="claim",worker_id="fixture",fence_digest="fixture",now_utc=NOW)
    assert ledger.recover_expired_provisional("account-fixture",now_utc=NOW+timedelta(hours=1))==()
    assert ledger.active_basket("account-fixture","XAUUSD",instance_id="grid_b") is not None


def test_missing_dispatch_tables_are_not_proof_of_safe_compensation(tmp_path):
    db=tmp_path/"legacy.db";initialize(db);ledger=GridBasketLedger(db)
    reserve(ledger,db,"unproven","grid_a")
    from forex_ai.journal.db import session
    with session(db) as con:
        con.execute('DROP TABLE execution_claims_v1')
    assert ledger.resolve_unadmitted_candidate("unproven",cohort="account-fixture") is False


def test_reconciler_does_not_skip_provisional_grid_without_active_intents(tmp_path,monkeypatch):
    from types import SimpleNamespace
    from datetime import datetime
    from tests.test_crash_recovery_audit import _load_reconciler
    from tests.test_integration_phase import _account
    runner=_load_reconciler()
    db=tmp_path/"worker.db";initialize(db);RiskReservationStore(db);ensure_claims_schema(db)
    account=_account();stamp=NOW+timedelta(hours=1)
    seed(db,"orphan","grid_a")
    ledger=GridBasketLedger(db)
    basket=ledger.reserve_candidate(account.identity_fingerprint,"XAUUSD","orphan",D("10000"),
        instance_id="grid_a",max_orders=3,loss_fraction=D("0.05"),config_fingerprint="policy-grid_a",
        seed_atr=D("5"),side="BUY",timeframe="M5",now_utc=NOW)
    calls=[]
    class Clock:
        @staticmethod
        def now(tz):return stamp
    class Client:
        def __init__(self,cfg):pass
        def execution_constants(self):return {}
        def account_info(self):return {"login":account.login,"server":account.server,"currency":account.currency}
        def close(self):calls.append("closed")
    class Coordinator:
        def __init__(self,**kw):pass
        def close(self):calls.append("closed")
        def sync_once(self,**kw):
            calls.append("sync")
            broker=SimpleNamespace(account=account,reconciled_at_utc=stamp,positions=(),pending_orders=(),
                                   recent_orders=(),recent_deals=(),contracts=(),ticks=())
            return SimpleNamespace(broker_state=broker,raw_account={"login":account.login,"server":account.server,"currency":account.currency},
                raw_deals=(),raw_positions=(),history_window=(0,int(stamp.timestamp())),ready=True)
    monkeypatch.setattr(runner,"datetime",Clock)
    monkeypatch.setattr(runner,"load_runtime_config",lambda:SimpleNamespace(db_path=db,symbols=("XAUUSD",)))
    monkeypatch.setattr(runner,"_trace_position_truth",lambda cfg:((),account.identity_fingerprint))
    monkeypatch.setattr(runner,"MT5Client",Client)
    monkeypatch.setattr(runner,"MT5ResyncCoordinator",Coordinator)
    monkeypatch.setattr(runner,"load_execution_enabled",lambda:False)
    monkeypatch.setattr(runner,"load_reduce_only_enabled",lambda:False)
    assert runner.main()==0
    assert calls==["sync","closed"]
    assert ledger.active_basket(account.identity_fingerprint,"XAUUSD",instance_id="grid_a") is None
    assert ledger.unresolved_count(basket.basket_id)==0
