"""Actual sealed schema4 Owner lifecycle, journal and worker receipts."""
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json
import sqlite3

import pytest
import yaml

from forex_ai.dashboard.control import ControlDenied
from forex_ai.dashboard import strategy_controls as controls
from forex_ai.dashboard.owner_controls import apply_instance_config
from forex_ai.journal.db import initialize, session
from forex_ai.strategy import config as config_module
from forex_ai.strategy.config import load_strategy_snapshot
from forex_ai.strategy.contracts import Candle, MarketSnapshot, TimeframeSnapshot
from forex_ai.integration.engine import production_strategy_bindings
from forex_ai.strategy.history_planner import compute_history_requirements
from test_p0_package_release import registry, make_release, write_active


@pytest.fixture
def env(tmp_path, registry, monkeypatch):
    root, pins, bundle, _ = make_release(tmp_path, include_unconfigured=True)
    monkeypatch.setattr(config_module, "PROJECT_ROOT", root)
    monkeypatch.setattr(controls, "load_execution_enabled", lambda: False)
    registry.load_release_packages(root)
    active = tmp_path / "strategy.yaml"
    write_active(active, registry)
    db = tmp_path / "journal.db"
    initialize(db)
    from forex_ai.runtime import strategy_worker
    monkeypatch.setattr(strategy_worker, "notify_workers", lambda **kw: {"candidate_scanner":True,"execution_worker":True})
    def ack(snap, path):
        actual = load_strategy_snapshot(path, allow_last_good=False)
        assert actual.fingerprint == snap.fingerprint
        for worker in controls.WORKERS:
            controls.record_strategy_applied(db, actual, worker=worker)
        return True, {}
    return active, db, registry, ack


def body(env, action, *, sid="gold_test", kind="example_package"):
    path, db, registry, _ = env
    snap = load_strategy_snapshot(path)
    package = registry.registered_package(kind)
    req = {"operation":"package_lifecycle","action":action,"preview":True,
           "revision":snap.fingerprint,"catalog_fingerprint":snap.package_catalog_fingerprint,
           "strategy_type":kind,"package_fingerprint":package.descriptor.fingerprint}
    if action in {"add","pause","resume","remove"}:
        req["instance_id"] = sid
        req["instance_fingerprint"] = "NEW" if action == "add" else (
            snap.strategies[sid].config.fingerprint if sid in snap.strategies else
            snap.inactive_instances[sid].spec.config.fingerprint)
    return req


def preview(env, req):
    path,db,_,_ = env
    before=path.read_bytes()
    plan=apply_instance_config(req, db_path=db,path=path)
    assert path.read_bytes()==before
    assert plan["drain_status"]=="UNVERIFIED"
    assert plan["physical_uninstall_allowed"] is False
    return plan


def apply(env, req, *, ack=True):
    path,db,_,verifier=env
    plan=preview(env,req)
    result=apply_instance_config({**req,"preview":False,"preview_fingerprint":plan["preview_fingerprint"]},
        db_path=db,path=path,ack_verifier=verifier if ack else lambda *a:(False,{}))
    return result


def test_add_pause_resume_remove_retire_no_revival(env):
    path,db,reg,_=env
    origin=load_strategy_snapshot(path).config_for("gold_test")
    result=apply(env,body(env,"add",sid="btc_instance",kind="btc_test_package"))
    assert result["ack_verified"] and result["lifecycle_result"]=="APPLIED"
    snap=load_strategy_snapshot(path)
    assert snap.config_for("btc_instance").symbols==("BTCUSD",)
    btc_fp=snap.config_for("btc_instance").fingerprint
    assert snap.config_for("gold_test").fingerprint==origin.fingerprint
    apply(env,body(env,"pause"))
    snap=load_strategy_snapshot(path)
    assert set(snap.strategies)=={"btc_instance"}
    assert snap.inactive_instances["gold_test"].state=="PAUSED"
    assert snap.inactive_instances["gold_test"].spec.config.fingerprint==origin.fingerprint
    assert compute_history_requirements(snap)["M15"]>=261
    assert [b.config.resolved_instance_id for b in production_strategy_bindings(snap)]==["btc_instance"]
    apply(env,body(env,"resume"))
    assert load_strategy_snapshot(path).config_for("gold_test").fingerprint==origin.fingerprint
    apply(env,body(env,"remove"))
    snap=load_strategy_snapshot(path)
    assert snap.inactive_instances["gold_test"].state=="DRAINING"
    with pytest.raises(ControlDenied,match="PACKAGE_LIFECYCLE_TRANSITION_INVALID"):
        preview(env,body(env,"resume"))
    apply(env,body(env,"retire"))
    snap=load_strategy_snapshot(path)
    assert snap.inactive_instances["gold_test"].state=="RETIRED"
    assert snap.retired_packages["example_package"]==origin.package_fingerprint
    assert snap.config_for("btc_instance").fingerprint==btc_fp
    with pytest.raises(ControlDenied,match="PACKAGE_RETIRED"):
        preview(env,body(env,"add",sid="gold_new"))
    # No source or package registry removal, no live permission.
    assert reg.registered_package("example_package") is not None
    state=controls.read_strategy_controls(db_path=db,path=path)
    gold=next(p for p in state["package_catalog"]["packages"] if p["strategy_id"]=="example_package")
    assert gold["state"]=="RETIRED" and gold["worker_applied"]
    assert gold["instances"]==[{"instance_id":"gold_test","state":"RETIRED",
                                "instance_fingerprint":origin.fingerprint}]
    assert not gold["trade_allowed"]


@pytest.mark.parametrize("action",["upgrade","uninstall"])
def test_release_changes_are_preview_only(env,action):
    req=body(env,action)
    plan=preview(env,req)
    assert not plan["can_apply"] and "SEALED_RELEASE_CHANGE_REQUIRED" in plan["blockers"]
    path,db,_,_=env
    before=path.read_bytes()
    with pytest.raises(ControlDenied,match="PACKAGE_RELEASE_CHANGE_REQUIRED"):
        apply_instance_config({**req,"preview":False,"preview_fingerprint":plan["preview_fingerprint"]},
                              path=path,db_path=db)
    assert path.read_bytes()==before


def test_cas_preview_and_override_rejected(env):
    path,db,_,_=env
    req=body(env,"pause")
    plan=preview(env,req)
    before=path.read_bytes()
    for patch,reason in [
        ({"revision":"0"*64},"STRATEGY_REVISION_CONFLICT"),
        ({"package_fingerprint":"0"*64},"PACKAGE_PIN_CONFLICT"),
        ({"instance_fingerprint":"0"*64},"INSTANCE_FINGERPRINT_CONFLICT"),
        ({"preview":False,"preview_fingerprint":"0"*64},"PACKAGE_PREVIEW_CONFLICT"),
        ({"run_mode":"trade"},"INVALID_PACKAGE_LIFECYCLE_REQUEST"),
        ({"parameters":{"risk":999}},"INVALID_PACKAGE_LIFECYCLE_REQUEST"),
    ]:
        with pytest.raises(ControlDenied,match=reason):
            apply_instance_config({**req,**patch},path=path,db_path=db)
        assert path.read_bytes()==before
    apply(env,body(env,"pause"))
    with pytest.raises(ControlDenied,match="STRATEGY_REVISION_CONFLICT"):
        apply_instance_config({**req,"preview":False,"preview_fingerprint":plan["preview_fingerprint"]},path=path,db_path=db)
    snap=load_strategy_snapshot(path)
    with pytest.raises(ControlDenied,match="PACKAGE_LIFECYCLE_REQUIRED"):
        controls.change_strategy_mode({"strategy_id":"gold_test","run_mode":"shadow","revision":snap.fingerprint,
              "instance_fingerprint":snap.inactive_instances["gold_test"].spec.config.fingerprint},
              path=path,db_path=db)
    with pytest.raises(ControlDenied,match="PACKAGE_LIFECYCLE_REQUIRED"):
        apply_instance_config({"instance_id":"gold_test","revision":snap.fingerprint,
             "instance_fingerprint":"NEW","run_mode":"shadow"},path=path,db_path=db)


def test_ack_failure_does_not_undo_retire(env):
    path,db,_,_=env
    result=apply(env,body(env,"retire"),ack=False)
    assert result["lifecycle_result"]=="SAVED_PENDING_ACK" and not result["ack_verified"]
    snap=load_strategy_snapshot(path)
    assert not snap.strategies and snap.inactive_instances["gold_test"].state=="RETIRED"
    assert production_strategy_bindings(snap)==()


def test_add_ack_failure_rolls_back_and_id_not_reused(env):
    path,db,_,_=env
    original=path.read_bytes()
    with pytest.raises(ControlDenied,match="WORKER_ACK_MISMATCH_ROLLED_BACK"):
        apply(env,body(env,"add",sid="btc_new",kind="btc_test_package"),ack=False)
    assert path.read_bytes()==original
    with pytest.raises(ControlDenied,match="PACKAGE_INSTANCE_ID_USED"):
        preview(env,body(env,"add",sid="btc_new",kind="btc_test_package"))


def test_audit_failure_preserves_config_and_barrier(env,monkeypatch):
    from forex_ai.dashboard import package_lifecycle
    from forex_ai.strategy.config_transaction import marker_path
    path,db,_,_=env
    req=body(env,"pause")
    plan=preview(env,req)
    previous=path.read_bytes()
    def fail(*args,**kwargs): raise OSError("fixture audit failure")
    monkeypatch.setattr(package_lifecycle,"log_audit_event",fail)
    with pytest.raises(OSError,match="fixture audit failure"):
        apply_instance_config({**req,"preview":False,"preview_fingerprint":plan["preview_fingerprint"]},
                              path=path,db_path=db)
    assert path.read_bytes()==previous and not marker_path(path).exists()


def test_last_good_cannot_resurrect_paused_instance(env):
    path,db,_,_=env
    load_strategy_snapshot(path,allow_last_good=True)
    fallback=config_module.last_good_path(path)
    old=fallback.read_bytes()
    apply(env,body(env,"pause"))
    raw=yaml.safe_load(path.read_bytes())
    raw["lifecycle"]["inactive_instances"]["gold_test"]["spec"]["symbols"]=["EURUSD"]
    path.write_text(yaml.safe_dump(raw))
    assert fallback.read_bytes()==old
    with pytest.raises(ValueError,match="PACKAGE_LAST_GOOD_SCHEMA_MISMATCH|PACKAGE_LIFECYCLE_RECOVERY_REQUIRED"):
        load_strategy_snapshot(path,allow_last_good=True)
    path.write_text("[broken")
    with pytest.raises(ValueError,match="PACKAGE_LAST_GOOD_SCHEMA_MISMATCH|PACKAGE_LIFECYCLE_RECOVERY_REQUIRED"):
        load_strategy_snapshot(path,allow_last_good=True)


def test_inactive_or_retired_origin_cannot_be_inserted_as_active(env):
    path,db,_,_=env
    apply(env,body(env,"retire"))
    raw=yaml.safe_load(path.read_bytes())
    raw["strategies"]["gold_test"]=raw["lifecycle"]["inactive_instances"]["gold_test"]["spec"]
    with pytest.raises(ValueError,match="PACKAGE_INSTANCE_LIFECYCLE_CONFLICT"):
        config_module._compile(raw,source_path=path)
    raw["strategies"]["new_gold"]=raw["strategies"].pop("gold_test")
    with pytest.raises(ValueError,match="PACKAGE_RETIRED_INSTANCE_CONFLICT"):
        config_module._compile(raw,source_path=path)


def test_unknown_intent_preserved_on_remove_and_shadow_drain(env,monkeypatch):
    from forex_ai.integration.engine import DecisionOrchestrator
    from forex_ai.journal.integration_repository import SQLiteIntentRepository, persist_candidate
    from forex_ai.execution.state import OrderIntent, ExecutionState
    from forex_ai.mt5.contracts import AccountSnapshot, SymbolContract, TickSnapshot, SafetySnapshot
    from forex_ai.risk.broker_engine import RiskContext
    from forex_ai.risk.profile import RiskProfile
    from forex_ai.strategy.v3.simulator import ShadowSimulator
    path,db,registry,_=env
    snap=load_strategy_snapshot(path)
    cfg=snap.config_for("gold_test")
    opened=datetime(2026,11,25,12,tzinfo=timezone.utc)
    now=opened+timedelta(minutes=15)
    prior=Candle(opened-timedelta(minutes=15),1.1,1.2,1.0,1.1,10)
    old_market=MarketSnapshot("XAUUSDm",opened,int(opened.timestamp()*1000),1.1,1.2,
        {"M15":TimeframeSnapshot("M15",(prior,))},
        metadata={"canonical_symbol":"XAUUSD","broker_symbol":"XAUUSDm"})
    candidate=registry.registered_package("example_package").plugin().evaluate(old_market,cfg,opened).candidate
    persist_candidate(db,candidate)
    repo=SQLiteIntentRepository(db)
    intent=OrderIntent(intent_id="unknown-intent",candidate_id=candidate.candidate_id,
        idempotency_key="unknown-key",symbol="XAUUSDm",side="BUY",
        volume=Decimal(".01"),entry=Decimal("1.2"),stop_loss=Decimal("1.1"),
        take_profit=Decimal("1.4"),state=ExecutionState.UNKNOWN,created_at_utc=opened)
    repo.save(intent)
    account=AccountSnapshot(login=1,server="fixture",currency="USD",balance=10000,equity=10000,
        margin=0,margin_free=10000,leverage=100,captured_at_utc=now)
    simulator=ShadowSimulator(db,account_fingerprint=account.identity_fingerprint,
        instance_id="gold_test",config_fingerprint=cfg.fingerprint,decision_timeframe="M15")
    assert simulator.open_virtual_trade(candidate,volume=.01)
    plan=preview(env,body(env,"remove"))
    assert plan["journal_references"]["unknown_intents"]==1
    assert plan["journal_references"]["open_shadow"]==1
    apply(env,body(env,"remove"))
    assert repo.get("unknown-intent").state is ExecutionState.UNKNOWN
    after=load_strategy_snapshot(path)
    assert not after.strategies
    assert after.inactive_instances["gold_test"].spec.config.fingerprint==cfg.fingerprint
    def never(*args,**kwargs): raise AssertionError("inactive alpha must never run")
    monkeypatch.setattr(registry.registered_package("example_package").plugin,"evaluate",never)
    market=MarketSnapshot("XAUUSDm",now,int(now.timestamp()*1000),1.1,1.2,
        {"M15":TimeframeSnapshot("M15",(Candle(opened,1.2,1.5,1.0,1.2,12),))},
        metadata={"canonical_symbol":"XAUUSD","broker_symbol":"XAUUSDm"})
    contract=SymbolContract(symbol="XAUUSDm",digits=2,point=.01,trade_tick_size=.01,
        trade_contract_size=100,volume_min=.01,volume_max=100,volume_step=.01,trade_stops_level=1)
    tick=TickSnapshot(symbol="XAUUSDm",bid=1.1,ask=1.2,time_msc=int(now.timestamp()*1000),captured_at_utc=now)
    safety=SafetySnapshot(account_fingerprint="a"*64,contracts_fingerprint="b"*64,reconciled=True,captured_at_utc=now)
    profile=RiskProfile(max_risk_per_trade_pct=Decimal("1"),max_total_open_risk_pct=Decimal("3"),
        daily_loss_limit_pct=Decimal("3"),weekly_loss_limit_pct=Decimal("5"),max_active_orders=3,min_margin_reserve_pct=Decimal("0"))
    orchestrator=DecisionOrchestrator(db_path=db,risk_profile=profile,
        strategies=production_strategy_bindings(after),inactive_shadow_configs=(cfg,))
    decisions=orchestrator.scan(market,account=account,contract=contract,tick=tick,safety=safety,
        risk_context=RiskContext(),calc_profit=lambda *a:Decimal("0"),calc_margin=never,now_utc=now)
    assert decisions==()
    assert repo.get("unknown-intent").state is ExecutionState.UNKNOWN
    with session(db) as con:
        assert con.execute("SELECT count(*) FROM candidate_decisions").fetchone()[0]==1
        assert con.execute("SELECT count(*) FROM order_intents_v1").fetchone()[0]==1
        status=con.execute("SELECT status FROM shadow_simulated_trades_v1 WHERE candidate_id=?",
            (candidate.candidate_id,)).fetchone()[0]
        assert status=="EXPIRED"


def test_missing_active_never_seeds_bundled_in_package_release(env,monkeypatch):
    path,db,registry,_=env
    apply(env,body(env,"retire"))
    # The next process must not mistake missing active config for initial install.
    monkeypatch.setenv("FOREX_AI_STRATEGY_CONFIG",str(path))
    path.unlink()
    registry.clear()
    with pytest.raises(ValueError,match="PACKAGE_ACTIVE_CONFIG_MISSING"):
        load_strategy_snapshot()
    assert not path.exists()


def test_corrupt_active_with_legacy_backup_fails_closed_in_package_release(env):
    path,db,registry,_=env
    registry.clear()
    config_module.last_good_path(path).write_text("schema_version: 3\\nstrategies: {}\\n".replace("\\n","\n"))
    path.write_text("[invalid")
    with pytest.raises(ValueError,match="PACKAGE_LAST_GOOD_SCHEMA_MISMATCH|PACKAGE_LIFECYCLE_RECOVERY_REQUIRED"):
        load_strategy_snapshot(path,allow_last_good=True)


def test_preexisting_owner_preview_cannot_commit_during_cutover(env, monkeypatch, tmp_path):
    from forex_ai import release_identity
    path,db,_,_=env
    req=body(env,"retire")
    plan=preview(env,req)
    before=path.read_bytes()
    marker=tmp_path/"release-maintenance"
    marker.write_text("{}")
    monkeypatch.setattr(release_identity,"cutover_marker",lambda:marker)
    with pytest.raises(ControlDenied,match="RELEASE_CUTOVER_IN_PROGRESS"):
        apply_instance_config({**req,"preview":False,"preview_fingerprint":plan["preview_fingerprint"]},
                              path=path,db_path=db)
    assert path.read_bytes()==before


@pytest.mark.parametrize('missing_executor', [False, True])
def test_install_cli_reuses_durable_host_lifecycle_and_observes_worker_receipts(env, missing_executor):
    from scripts.install_shadow_package import PackageInstallError, add_shadow

    path, db, reg, ack = env
    start = load_strategy_snapshot(path, allow_last_good=False)
    old = start.strategies['gold_test']
    before = path.read_bytes()
    package = reg.registered_package('btc_test_package')
    assert package is not None

    def receive(snap, config_path):
        if not missing_executor:
            return ack(snap, config_path)
        actual = load_strategy_snapshot(config_path, allow_last_good=False)
        controls.record_strategy_applied(db, actual, worker='candidate_scanner')
        return False, {}

    class Backend:
        def request(self, method, route, request_body=None, *, release_id=None):
            if route == '/api/release':
                return {'release_id': 'v0.2.38:'+'a'*40, 'bundle_fingerprint': 'b'*64}
            if route == '/api/strategies':
                return controls.read_strategy_controls(db_path=db, path=path)
            assert method == 'POST' and request_body is not None
            try:
                outcome = apply_instance_config(request_body, path=path, db_path=db, ack_verifier=receive)
            except ControlDenied as exc:
                raise PackageInstallError(exc.reason) from exc
            return {'ok': True, 'result': outcome}

    parameters = {'strategy_type': 'btc_test_package', 'instance_id': 'btc_cli_shadow',
                  'expected_pin': package.descriptor.fingerprint}
    assert add_shadow(Backend(), **parameters)['status'] == 'PREVIEW_ONLY'
    assert path.read_bytes() == before
    if missing_executor:
        with pytest.raises(PackageInstallError, match='WORKER_ACK_MISMATCH_ROLLED_BACK'):
            add_shadow(Backend(), **parameters, confirm=lambda _: True)
        assert path.read_bytes() == before
    else:
        assert add_shadow(Backend(), **parameters, confirm=lambda _: True)['status'] == 'APPLIED_SHADOW'
        after = load_strategy_snapshot(path, allow_last_good=False)
        assert after.strategies['btc_cli_shadow'].run_mode.value == 'shadow'
        assert after.strategies['gold_test'] == old
    from forex_ai.journal.db import session
    with session(db) as con:
        receipts = [row[0] for row in con.execute('SELECT event_type FROM audit_events WHERE entity_id=? ORDER BY id',
                                                  ('btc_cli_shadow',))]
    assert receipts == ['OPERATOR_INSTANCE_CONFIG'] + (['OPERATOR_INSTANCE_CONFIG_ROLLBACK'] if missing_executor else [])
