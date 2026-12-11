"""Native broker + reservation capacity on the known-unsent boundary."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from decimal import Decimal as D

import pytest

from forex_ai.execution.mt5 import MT5RetcodeClassifier, order_check_passed
from forex_ai.execution.state import ExecutionState
from forex_ai.integration.adapters import candidate_input
from forex_ai.journal.integration_repository import load_candidate
from forex_ai.mt5.contracts import BrokerPosition, SafetySnapshot
from forex_ai.risk.broker_engine import BrokerAwareRiskEngine, ExistingPosition, RiskContext
from forex_ai.risk.capital_profile import resolve_instance_capital_policy
from forex_ai.risk.exposure_capacity import build_capacity_evidence
from forex_ai.risk.reservations import CurrencyConversionSpec, ReservationRequest, RiskReservationStore
from test_capital_profile_sizing import NOW, _account, _calc_profit_gold, _contract_gold, _profile, _tick_gold
from test_ssot_fresh_exposure import approved_entry
from tests.test_gate3_execution import constants


def evidence(*, position_risk=None, profile=None, equity=D("1000")):
    account=_account(equity=equity,balance=equity)
    context=RiskContext()
    if position_risk is not None:
        pos=BrokerPosition(ticket=101,symbol="XAUUSD",side="BUY",volume=0.01,
            price_open=2700,price_current=2700,sl=2690,tp=2720)
        context=RiskContext(active_intent_ids=("broker-position:101",),
            existing_positions=(ExistingPosition("broker-position:101",pos),))
    return build_capacity_evidence(account=account,profile=profile or _profile(
        max_risk_per_trade_pct=D("3"),max_total_open_risk_pct=D("5"),max_correlated_risk_pct=D("5")),
        context=context,calc_profit=lambda *args:-D(position_risk or 0))


def request(key,amount):
    account=_account()
    return ReservationRequest(account_fingerprint=account.identity_fingerprint,
        opportunity_id="opp-"+key,candidate_id="cand-"+key,idempotency_key=key,
        strategy_id="gold",symbol="XAUUSD",side="BUY",correlation_group="METALS_USD",
        volume=D("0.01"),volume_min=D("0.01"),volume_max=D("10"),volume_step=D("0.01"),
        risk_amount=D(amount),margin_required=D("5"),per_trade_budget=D("100"),
        total_risk_budget=D("50"),correlated_risk_budget=D("50"),max_active_orders=5,
        lease_seconds=120,conversion=CurrencyConversionSpec(account_currency="USD",
            equity=D("1000"),equity_currency="USD",risk_amount_currency="USD",
            budget_currency="USD",account_units_per_usd=D("1")))


def test_manual_exposure_plus_pending_reservation_shares_one_cap(tmp_path):
    store=RiskReservationStore(tmp_path/"risk.db")
    assert store.reserve(request("a","20"),now_utc=NOW).approved
    denied=store.reserve(replace(request("b","15"),capacity_evidence=evidence(position_risk=20)),now_utc=NOW)
    assert not denied.approved
    assert "TOTAL_OPEN_RISK_LIMIT" in denied.reason_codes


def test_linked_open_ticket_counted_once_at_max_broker_or_reserved_loss(tmp_path):
    store=RiskReservationStore(tmp_path/"risk.db")
    req=request("a","20")
    res=store.reserve(req,now_utc=NOW).reservation
    store.mark_inflight(res.reservation_id,account_fingerprint=req.account_fingerprint,now_utc=NOW)
    store.mark_open(res.reservation_id,account_fingerprint=req.account_fingerprint,
        now_utc=NOW,broker_position_ticket=101)
    allowed=store.reserve(replace(request("b","25"),capacity_evidence=evidence(position_risk=22)),now_utc=NOW)
    assert allowed.approved,allowed.reason_codes
    denied=store.reserve(replace(request("c","4"),capacity_evidence=evidence(position_risk=22)),now_utc=NOW)
    assert not denied.approved and "TOTAL_OPEN_RISK_LIMIT" in denied.reason_codes


def test_unlinked_inflight_retains_capacity_even_if_broker_position_exists(tmp_path):
    store=RiskReservationStore(tmp_path/"risk.db")
    req=request("a","20")
    res=store.reserve(req,now_utc=NOW).reservation
    store.mark_inflight(res.reservation_id,account_fingerprint=req.account_fingerprint,now_utc=NOW)
    denied=store.reserve(replace(request("b","10"),capacity_evidence=evidence(position_risk=22)),now_utc=NOW)
    assert not denied.approved and "TOTAL_OPEN_RISK_LIMIT" in denied.reason_codes
    assert store.get_reservation(res.reservation_id).state.value=="INFLIGHT"


def test_instance_caps_scope_linked_exposure_and_recheck_at_dispatch(tmp_path):
    store = RiskReservationStore(tmp_path / "risk.db")
    first = replace(request("a", "15"), instance_id="gold-a")
    opened = store.reserve(first, now_utc=NOW).reservation
    store.mark_inflight(opened.reservation_id, account_fingerprint=first.account_fingerprint, now_utc=NOW)
    store.mark_open(opened.reservation_id, account_fingerprint=first.account_fingerprint,
                    now_utc=NOW, broker_position_ticket=101)
    cap = evidence(position_risk=22)
    second = replace(request("b", "5"), instance_id="gold-a", capacity_evidence=cap,
                     strategy_max_orders=1, strategy_max_risk_amount=D("26"))
    denied = store.reserve(second, now_utc=NOW)
    assert set(denied.reason_codes) >= {"STRATEGY_ORDER_QUOTA_EXCEEDED", "STRATEGY_RISK_QUOTA_EXCEEDED"}

    other = replace(second, instance_id="gold-b")
    pending = store.reserve(other, now_utc=NOW).reservation
    assert pending is not None
    with pytest.raises(ValueError, match="STRATEGY_RISK_QUOTA_EXCEEDED"):
        store.mark_inflight(pending.reservation_id, account_fingerprint=other.account_fingerprint,
                            now_utc=NOW, dispatch_volume=pending.volume, dispatch_risk=D("6"),
                            dispatch_margin=D("5"), capacity_evidence=cap, instance_open_risk_budget=D("5"))
    unchanged = store.get_reservation(pending.reservation_id)
    assert unchanged.state.value == "PENDING" and unchanged.risk_amount == D("5")


def test_two_fresh_deltas_contend_for_same_capacity(tmp_path):
    store=RiskReservationStore(tmp_path/"risk.db")
    reqs=[request(k,"20") for k in ("a","b")]
    reservations=[store.reserve(req,now_utc=NOW).reservation for req in reqs]
    cap=evidence()
    def promote(res):
        try:
            store.mark_inflight(res.reservation_id,account_fingerprint=res.account_fingerprint,
                now_utc=NOW,dispatch_volume=res.volume,dispatch_risk=D("26"),dispatch_margin=D("6"),
                capacity_evidence=cap)
            return "OK"
        except ValueError as exc:
            return str(exc)
    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes=list(pool.map(promote,reservations))
    assert sorted(outcomes)==["OK","TOTAL_OPEN_RISK_LIMIT"]
    remaining=[store.get_reservation(r.reservation_id) for r in reservations]
    assert sorted(r.risk_amount for r in remaining)==[D("20"),D("26")]
    assert sorted(r.state.value for r in remaining)==["INFLIGHT","PENDING"]


@pytest.mark.parametrize("case,expected", [
    ("headroom","ACCEPTED"),("exhausted","REJECTED"),("wrong_account","REJECTED"),
    ("stale","REJECTED"),("no_evidence","REJECTED"),("instance_cap","REJECTED"),
])
def test_guarded_fresh_delta_uses_verified_capacity(approved_entry,case,expected):
    from datetime import timedelta
    service,db,item,risk,request,rid=approved_entry
    profile=_profile(max_correlated_risk_pct=D("10"))
    cap=evidence(profile=profile,equity=D("10000"))
    if case=="exhausted": cap=replace(cap,total_budget=D("50"))
    if case=="wrong_account": cap=replace(cap,account_fingerprint="wrong")
    if case=="stale": cap=replace(cap,expires_at=NOW-timedelta(seconds=1))
    if case=="no_evidence": cap=None
    account = _account(equity=D("10000"), balance=D("10000"))
    snapshot = service.strategy_snapshot
    instance_id, spec = next(iter(snapshot.strategies.items()))
    effective = resolve_instance_capital_policy(spec.config, snapshot.operating_profile_for(instance_id),
        account_fingerprint=account.identity_fingerprint, risk_profile=profile)
    if case == "instance_cap":
        effective = replace(effective,
            declared_caps=effective.declared_caps.model_copy(update={"max_total_open_risk_pct": D("0.5")}))
    contract = _contract_gold()
    candidate = candidate_input(load_candidate(db, item.candidate_id), now_utc=NOW,
        contract=contract, effective_capital_policy=effective, config_revision=snapshot.fingerprint)
    fresh = BrokerAwareRiskEngine(profile).evaluate(candidate, account=account, contract=contract,
        tick=_tick_gold().model_copy(update={"bid": 2701.09, "ask": 2701.10}),
        safety=SafetySnapshot(account_fingerprint=account.identity_fingerprint,
            contracts_fingerprint="b" * 64, reconciled=True, captured_at_utc=NOW),
        context=RiskContext(daily_reference_equity=D("10000"), weekly_reference_equity=D("10000")),
        calc_profit=_calc_profit_gold, calc_margin=lambda *args: D("6"), now_utc=NOW,
        run_mode="trade", approved_volume=item.volume)
    assert fresh.approved, fresh.reason_codes
    assert fresh.projected_loss_account_currency == D("50.50") > fresh.risk_budget
    sends=[]
    result=service.send_once(item.intent_id,now_utc=NOW,request=dict(request),
        send=lambda req:(sends.append(dict(req)) or {"retcode":10009,"order":701}),
        classify=MT5RetcodeClassifier(constants()).classify,
        fresh_revalidate=lambda _:fresh,final_check=lambda req:{"retcode":0},
        is_final_check_passed=order_check_passed,is_market_request=True,
        fresh_capacity=lambda:cap)
    assert result.state.value==expected,result.last_reason
    if case == "instance_cap":
        assert "STRATEGY_RISK_QUOTA_EXCEEDED" in result.last_reason
    row=RiskReservationStore(db).get_reservation(rid)
    if expected=="ACCEPTED":
        assert len(sends)==1
        assert row.risk_amount==D("50.50") and row.margin_required==D("6")
        assert row.volume==risk.normalized_volume and row.state.value=="INFLIGHT"
    else:
        assert not sends
        assert row.state.value=="RELEASED"
        assert row.risk_amount==risk.projected_loss_account_currency


def test_inflight_revalidation_never_skips_fresh_capacity_or_expands(tmp_path):
    from datetime import timedelta
    store=RiskReservationStore(tmp_path/"risk.db")
    req=request("a","20")
    row=store.reserve(req,now_utc=NOW).reservation
    store.mark_inflight(row.reservation_id,account_fingerprint=req.account_fingerprint,now_utc=NOW)
    params=dict(account_fingerprint=req.account_fingerprint,now_utc=NOW,
        dispatch_volume=row.volume,dispatch_risk=D("20"),dispatch_margin=D("5"))
    with pytest.raises(ValueError,match="CAPACITY_EVIDENCE_STALE"):
        store.mark_inflight(row.reservation_id,**params,
            capacity_evidence=replace(evidence(),expires_at=NOW-timedelta(seconds=1)))
    with pytest.raises(ValueError,match="TOTAL_OPEN_RISK_LIMIT"):
        store.mark_inflight(row.reservation_id,**params,capacity_evidence=evidence(position_risk=31))
    with pytest.raises(ValueError,match="FRESH_RESERVATION_RISK_EXCEEDED"):
        store.mark_inflight(row.reservation_id,**{**params,"dispatch_risk":D("21")},capacity_evidence=evidence())
    assert store.get_reservation(row.reservation_id).state.value=="INFLIGHT"
    assert store.get_reservation(row.reservation_id).risk_amount==D("20")
