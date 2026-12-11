"""Independent audit remediation & end-to-end integration tests (2026-11-10).

Covers:
- R1 (FX-IA-002): Shared instance-aware eligibility and outcome pairing without zip(strict=True) drift.
- R2 (FX-IA-003): Instance-scoped unique scan_id and fallback scan_key across scan_records_v1 & audit_events.
- R3 (FX-IA-001): Permutation-invariant PortfolioArbiter wired into DecisionOrchestrator.scan().
- R4: End-to-end RiskReservationStore lifecycle across admission, dispatch, claim, reconcile, and reject.
"""
from __future__ import annotations

import importlib.util
import itertools
import sys
import types
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

from forex_ai.config import load_risk_profile
from forex_ai.execution.mt5 import MT5RetcodeClassifier, intent_comment
from forex_ai.integration.engine import (
    DecisionOrchestrator,
    StrategyBinding,
    instance_eligible_for_symbol,
    paired_eligible_decisions,
)
from forex_ai.integration.execution import GuardedExecutionService
from forex_ai.journal.db import initialize, session
from forex_ai.journal.integration_repository import TradingControlState, save_trading_control
from forex_ai.mt5.contracts import (
    AccountSnapshot,
    BrokerDeal,
    BrokerOrder,
    BrokerPosition,
    SafetySnapshot,
    SymbolContract,
    TickSnapshot,
)
from forex_ai.risk.broker_engine import RiskContext
from forex_ai.risk.profile import RiskProfile
from forex_ai.risk.reservations import ReservationState, RiskReservationStore
from forex_ai.strategy.config import RunMode, StrategyConfigSnapshot, StrategySpec
from forex_ai.strategy.contracts import (
    Candle,
    DecisionEvidence,
    MarketSnapshot,
    StrategyConfig,
    StrategyResult,
    StrategyVersion,
    TimeframeSnapshot,
    build_candidate,
)

UTC = timezone.utc
D = Decimal
NOW = datetime(2026, 11, 10, 14, 0, tzinfo=UTC)


def _load_scanner(monkeypatch):
    import forex_ai.runtime.strategy_worker
    monkeypatch.setattr(forex_ai.runtime.strategy_worker, "serial_invocation", lambda name: lambda fn: fn)
    monkeypatch.setitem(sys.modules, "rpyc", types.ModuleType("rpyc"))
    target = Path(__file__).resolve().parents[1] / "scripts" / "scan_candidates.py"
    spec = importlib.util.spec_from_file_location("remediation_scan_candidates", target)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _profile(*, max_active_orders: int = 1, max_total_pct: str = "2") -> RiskProfile:
    base = load_risk_profile()
    return base.model_copy(
        update={
            "max_active_orders": max_active_orders,
            "max_total_open_risk_pct": D(max_total_pct),
            "max_risk_per_trade_pct": D("1"),
            "conservative_fee_per_lot": D("0"),
        }
    )


def _account(currency: str = "USD") -> AccountSnapshot:
    return AccountSnapshot(
        login=257616251,
        server="Exness-MT5Real36",
        currency=currency,
        balance=10000,
        equity=10000,
        margin=0,
        margin_free=10000,
        leverage=100,
        captured_at_utc=NOW,
    )


def _contract(symbol: str = "XAUUSDm") -> SymbolContract:
    return SymbolContract(
        symbol=symbol,
        digits=2,
        point=0.01, trade_tick_size=0.01,
        trade_contract_size=100.0,
        volume_min=0.01,
        volume_max=100.0,
        volume_step=0.01,
    )


def _tick(symbol: str = "XAUUSDm") -> TickSnapshot:
    return TickSnapshot(
        symbol=symbol,
        bid=2750.0,
        ask=2750.3,
        time_msc=int(NOW.timestamp() * 1000),
        captured_at_utc=NOW,
    )


def _safety() -> SafetySnapshot:
    return SafetySnapshot(
        account_fingerprint="a" * 64,
        contracts_fingerprint="b" * 64,
        reconciled=True,
        captured_at_utc=NOW,
    )


def _market(symbol: str = "XAUUSDm") -> MarketSnapshot:
    c = Candle(NOW - timedelta(minutes=15), 2749.0, 2751.0, 2748.5, 2750.0, 100.0)
    return MarketSnapshot(
        symbol=symbol,
        captured_at_utc=NOW,
        market_time_msc=int(NOW.timestamp() * 1000),
        bid=2750.0,
        ask=2750.3,
        timeframes={"M15": TimeframeSnapshot("M15", (c,))},
    )


def _calc_profit(side: str, symbol: str, volume: D, open_p: D, close_p: D) -> D:
    diff = (close_p - open_p) if side == "BUY" else (open_p - close_p)
    return volume * D("100") * diff


def _calc_margin(side: str, symbol: str, volume: D, open_p: D) -> D:
    return volume * D("100")


def _make_eval(*, side: str = "BUY", score: float | None = 0.8, produce: bool = True):
    def _eval(snapshot: MarketSnapshot, config: StrategyConfig, now: datetime) -> StrategyResult:
        ev = DecisionEvidence(("TEST_SIGNAL",), {"score": score, "symbol": snapshot.symbol})
        if not produce:
            return StrategyResult(None, None, ev, ("NO_SETUP_TEST",))
        entry = snapshot.ask if side == "BUY" else snapshot.bid
        sl = entry - 5.0 if side == "BUY" else entry + 5.0
        tp = entry + 10.0 if side == "BUY" else entry - 10.0
        cand = build_candidate(
            snapshot=snapshot,
            config=config,
            side=side,
            entry=entry,
            stop_loss=sl,
            take_profit=tp,
            generated_at_utc=now,
            expires_at_utc=now + timedelta(minutes=15),
            evidence=ev,
        )
        return StrategyResult(cand, None, ev)

    return _eval


def _retcode_constants() -> dict[str, int]:
    return {
        "TRADE_RETCODE_DONE": 10009,
        "TRADE_RETCODE_PLACED": 10008,
        "TRADE_RETCODE_DONE_PARTIAL": 10010,
        "TRADE_RETCODE_TIMEOUT": 10012,
        "TRADE_RETCODE_CONNECTION": 10031,
        "TRADE_RETCODE_REQUOTE": 10004,
        "TRADE_RETCODE_PRICE_CHANGED": 10020,
        "TRADE_RETCODE_PRICE_OFF": 10021,
        "TRADE_RETCODE_TOO_MANY_REQUESTS": 10024,
        "TRADE_RETCODE_LOCKED": 10028,
    }


def test_r1_instance_aware_eligibility_and_pairing_prevents_zip_mismatch(tmp_path, monkeypatch):
    """FX-IA-002: Two instances of same strategy bound to BTCUSD vs XAUUSD never crash or misroute."""
    scanner = _load_scanner(monkeypatch)
    db = tmp_path / "r1.db"
    initialize(db)

    cfg_btc = StrategyConfig(
        StrategyVersion("supertrend_stochastic", "2.0.0"),
        {"decision_timeframe": "M15", "fast": 7},
        instance_id="stoch_btc_only",
        symbols=("BTCUSD",),
    )
    cfg_xau = StrategyConfig(
        StrategyVersion("supertrend_stochastic", "2.0.0"),
        {"decision_timeframe": "M15", "fast": 14},
        instance_id="stoch_xau_only",
        symbols=("XAUUSD",),
    )

    assert instance_eligible_for_symbol(cfg_btc, "BTCUSDm")
    assert not instance_eligible_for_symbol(cfg_btc, "XAUUSDm")
    assert instance_eligible_for_symbol(cfg_xau, "XAUUSDm")
    assert not instance_eligible_for_symbol(cfg_xau, "BTCUSDm")

    bindings = (
        StrategyBinding(_make_eval(side="BUY", score=0.9), cfg_btc, RunMode.OBSERVE),
        StrategyBinding(_make_eval(side="SELL", score=0.7), cfg_xau, RunMode.OBSERVE),
    )
    orchestrator = DecisionOrchestrator(db_path=db, risk_profile=_profile(), strategies=bindings)
    ctx = RiskContext(daily_reference_equity=D("10000"), weekly_reference_equity=D("10000"), level_reference_equity=D("10000"))

    btc_decisions = orchestrator.scan(
        _market("BTCUSDm"), account=_account(), contract=_contract("BTCUSDm"), tick=_tick("BTCUSDm"),
        safety=_safety(), risk_context=ctx, calc_profit=_calc_profit, calc_margin=_calc_margin, now_utc=NOW,
    )
    assert len(btc_decisions) == 1
    assert btc_decisions[0].instance_id == "stoch_btc_only"

    paired_btc = scanner._paired_eligible_decisions(btc_decisions, orchestrator.strategies, "BTCUSDm")
    assert len(paired_btc) == 1
    assert paired_btc[0][1].config.resolved_instance_id == "stoch_btc_only"

    xau_decisions = orchestrator.scan(
        _market("XAUUSDm"), account=_account(), contract=_contract("XAUUSDm"), tick=_tick("XAUUSDm"),
        safety=_safety(), risk_context=ctx, calc_profit=_calc_profit, calc_margin=_calc_margin, now_utc=NOW,
    )
    assert len(xau_decisions) == 1
    assert xau_decisions[0].instance_id == "stoch_xau_only"
    paired_xau = paired_eligible_decisions(xau_decisions, orchestrator.strategies, "XAUUSDm")
    assert paired_xau[0][1].config.resolved_instance_id == "stoch_xau_only"


def test_r2_same_type_same_symbol_instances_have_distinct_scan_records_and_keys(tmp_path, monkeypatch):
    """FX-IA-003: Two same-type same-symbol instances create 2 distinct immutable scan records and fallback keys."""
    scanner = _load_scanner(monkeypatch)
    db = tmp_path / "r2.db"
    initialize(db)

    cfg_fast = StrategyConfig(
        StrategyVersion("supertrend_stochastic", "2.0.0"),
        {"decision_timeframe": "M15", "period": 7},
        instance_id="xau_fast",
        symbols=("XAUUSD",),
    )
    cfg_slow = StrategyConfig(
        StrategyVersion("supertrend_stochastic", "2.0.0"),
        {"decision_timeframe": "M15", "period": 21},
        instance_id="xau_slow",
        symbols=("XAUUSD",),
    )

    bindings = (
        StrategyBinding(_make_eval(produce=False), cfg_fast, RunMode.OBSERVE),
        StrategyBinding(_make_eval(produce=True, side="BUY"), cfg_slow, RunMode.OBSERVE),
    )
    orchestrator = DecisionOrchestrator(db_path=db, risk_profile=_profile(), strategies=bindings)
    ctx = RiskContext(daily_reference_equity=D("10000"), weekly_reference_equity=D("10000"), level_reference_equity=D("10000"))

    monkeypatch.setattr(scanner, "build_risk_context", lambda *a, **k: ctx)
    monkeypatch.setattr(scanner, "_safety_with_account_binding", lambda _: _safety())
    monkeypatch.setattr(scanner, "resolve_regime", lambda *a, **k: types.SimpleNamespace(
        regime="TRENDING", reason_code="OK", feature_fingerprint="f" * 64, model_fingerprint="m" * 64,
    ))
    monkeypatch.setattr(scanner, "assess_confluence", lambda *a, **k: types.SimpleNamespace(
        candidate_id=a[0].candidate.candidate_id, score=0.8, reason_code="OK",
    ))
    monkeypatch.setattr(scanner, "new_entries_allowed", lambda *a: True)
    monkeypatch.setattr(scanner.D3DecisionSafetyGate, "from_environment", lambda: None)

    class _Client:
        def order_calc_profit(self, *a): return 100.0
        def order_calc_margin(self, *a): return 100.0

    mkt = _market("XAUUSDm")
    broker = types.SimpleNamespace(account=_account(), contracts=[_contract("XAUUSDm")], ticks=[_tick("XAUUSDm")])
    outcome = types.SimpleNamespace(
        markets={"XAUUSD": mkt},
        symbol_mapping={"XAUUSD": "XAUUSDm"},
        broker_state=broker,
        raw_account={"login": 257616251, "server": "Exness-MT5Real36", "currency": "USD"},
    )
    cfg_rt = types.SimpleNamespace(db_path=db)

    res1 = scanner._scan_symbol(
        client=_Client(), cfg=cfg_rt, outcome=outcome, base_symbol="XAUUSD",
        orchestrator=orchestrator, constants={"ORDER_TYPE_BUY": 0, "ORDER_TYPE_SELL": 1},
    )
    assert len(res1) == 2
    assert res1[0]["instance_id"] == "xau_fast"
    assert res1[0]["status"] == "REJECTED"
    assert res1[1]["instance_id"] == "xau_slow"
    assert res1[1]["status"] == "ACCEPTED"

    with session(db) as con:
        rows = con.execute("SELECT scan_id, has_setup, candidate_id, strategy_params_hash FROM scan_records_v1").fetchall()
        assert len(rows) == 2
        assert {r["strategy_params_hash"] for r in rows} == {cfg_fast.fingerprint, cfg_slow.fingerprint}
        audit_rows = con.execute("SELECT entity_id FROM audit_events WHERE source='production_v1_scanner' AND event_type IN ('V1_CANDIDATE_ACCEPTED','V1_STRATEGY_REJECTED')").fetchall()
        assert len(audit_rows) == 2
        assert len({r["entity_id"] for r in audit_rows}) == 2

    # Second scan on same bar: idempotent (both marked ALREADY_SCANNED)
    res2 = scanner._scan_symbol(
        client=_Client(), cfg=cfg_rt, outcome=outcome, base_symbol="XAUUSD",
        orchestrator=orchestrator, constants={"ORDER_TYPE_BUY": 0, "ORDER_TYPE_SELL": 1},
    )
    assert [r["status"] for r in res2] == ["ALREADY_SCANNED", "ALREADY_SCANNED"]


def test_r3_portfolio_arbiter_permutation_invariance_through_orchestrator(tmp_path):
    """FX-IA-001: Every permutation of bindings yields identical winner IDs and rejection reasons."""
    from tests.execution_fixture import certified_test_config
    seed_db = tmp_path / "perm_seed.db"
    initialize(seed_db)
    cfg_a = certified_test_config(seed_db, sid="supertrend_stochastic", version="2.0.0", symbol="XAUUSD", decision_timeframe="M15", parameters={"decision_timeframe": "M15", "p": 1, "sizing_mode": "risk_budget", "proposed_risk_pct": "1"}, instance_id="inst_low_score", now=NOW)
    cfg_b = certified_test_config(seed_db, sid="supertrend_volume", version="2.0.0", symbol="XAUUSD", decision_timeframe="M15", parameters={"decision_timeframe": "M15", "p": 2, "sizing_mode": "risk_budget", "proposed_risk_pct": "1"}, instance_id="inst_high_score", now=NOW)
    cfg_c = certified_test_config(seed_db, sid="smc_pro_fvg", version="2.0.0", symbol="XAUUSD", decision_timeframe="M15", parameters={"decision_timeframe": "M15", "p": 3, "sizing_mode": "risk_budget", "proposed_risk_pct": "1"}, instance_id="inst_mid_score", now=NOW)

    base_bindings = [
        StrategyBinding(_make_eval(side="BUY", score=0.40), cfg_a, RunMode.TRADE),
        StrategyBinding(_make_eval(side="BUY", score=0.95), cfg_b, RunMode.TRADE),
        StrategyBinding(_make_eval(side="SELL", score=0.75), cfg_c, RunMode.TRADE),
    ]

    winners: set[str] = set()
    batch_fps: set[str] = set()
    for perm_idx, perm in enumerate(itertools.permutations(base_bindings)):
        db = tmp_path / f"perm_{perm_idx}.db"
        initialize(db)
        for c_item in (cfg_a, cfg_b, cfg_c):
            certified_test_config(
                db, sid=c_item.version.strategy_id, version=c_item.version.version,
                symbol="XAUUSD", decision_timeframe="M15",
                parameters=dict(c_item.parameters), instance_id=c_item.instance_id, now=NOW,
            )
        orchestrator = DecisionOrchestrator(
            db_path=db,
            risk_profile=_profile(max_active_orders=1, max_total_pct="2"),
            strategies=tuple(perm),
        )
        ctx = RiskContext(
            daily_reference_equity=D("10000"),
            weekly_reference_equity=D("10000"),
            level_reference_equity=D("10000"),
            proposed_correlation_group="METALS_USD",
        )
        decisions = orchestrator.scan(
            _market("XAUUSDm"), account=_account(), contract=_contract("XAUUSDm"), tick=_tick("XAUUSDm"),
            safety=_safety(), risk_context=ctx, calc_profit=_calc_profit, calc_margin=_calc_margin, now_utc=NOW,
        )
        approved_insts = [
            d.instance_id for d in decisions
            if d.risk_result is not None and d.risk_result.approved and d.instance_id is not None
        ]
        assert approved_insts == ["inst_high_score"], f"Permutation {perm_idx} picked wrong winner: {approved_insts}"
        winners.add(approved_insts[0])
        assert orchestrator.last_arbitration_result is not None
        batch_fps.add(orchestrator.last_arbitration_result.batch_fingerprint)

    assert winners == {"inst_high_score"}
    assert len(batch_fps) == 1


def test_contested_entry_uses_normalized_scores_and_keeps_shadow(tmp_path):
    from forex_ai.advisory.confluence_scoring import ConfluenceDecision
    from forex_ai.advisory.regime_router import RegimeDecision
    from forex_ai.journal.integration_repository import latest_approved_risk_result
    from tests.execution_fixture import certified_test_config

    def confluence(result: StrategyResult, regime: RegimeDecision) -> ConfluenceDecision:
        candidate = result.candidate
        assert candidate is not None
        return ConfluenceDecision(candidate.candidate_id, candidate.strategy_id, candidate.symbol,
                                  regime.regime, 75, 30, 15, 15, 15, "0.5", "REDUCE",
                                  "CONFLUENCE_REDUCED", "model", "input", 0)

    for label, partner_side, expected in (
        ("same", "BUY", "alpha"), ("opposite", "SELL", None),
    ):
        db = tmp_path / f"{label}.db"
        initialize(db)
        bindings = []
        for sid, side, score in (("beta", partner_side, None), ("alpha", "BUY", 0.85)):
            config = certified_test_config(db, sid=sid, version="1.0.0", symbol="XAUUSD",
                decision_timeframe="M15", parameters={"decision_timeframe": "M15",
                    "sizing_mode": "risk_budget", "proposed_risk_pct": "1"}, instance_id=sid, now=NOW)
            bindings.append(StrategyBinding(_make_eval(side=side, score=score), config, RunMode.TRADE))
        engine = DecisionOrchestrator(db_path=db, risk_profile=_profile(), strategies=tuple(bindings))
        result = engine.scan(
            _market(), account=_account(), contract=_contract(), tick=_tick(), safety=_safety(), now_utc=NOW,
            risk_context=RiskContext(daily_reference_equity=D(10000), weekly_reference_equity=D(10000),
                                     proposed_correlation_group="METALS_USD"),
            calc_profit=_calc_profit, calc_margin=_calc_margin,
            regime_decision=RegimeDecision("XAUUSDm", "UPTREND", "UPTREND", None, None, "FIXTURE", None, "f", "m", 0),
            confluence_for=confluence,
        )
        winner = latest_approved_risk_result(db, now_utc=NOW, symbol="XAUUSDm")
        if expected:
            assert [d.instance_id for d in result if d.executable] == [expected]
            assert winner is not None and winner.composite_score == 60  # 57 + 3 same-side agreement
        else:
            assert winner is None
            assert all("CONFLICT_STAND_ASIDE" in d.blocked_reasons and d.reservation_id is None for d in result)
            with session(db) as con:
                assert con.execute("SELECT COUNT(*) FROM missed_setups_v1").fetchone()[0] == 2


def test_r4_reservations_and_broker_mocked_e2e_lifecycle(tmp_path):
    """R4 & R7: Admission reserve -> concurrent block -> send_once INFLIGHT -> reconcile OPEN."""
    from tests.execution_fixture import certified_test_config
    db = tmp_path / "e2e_lifecycle.db"
    initialize(db)

    cfg = certified_test_config(db, sid="supertrend_stochastic", version="2.0.0", symbol="XAUUSD", decision_timeframe="M15", parameters={"decision_timeframe": "M15", "p": 1, "sizing_mode": "risk_budget", "proposed_risk_pct": "1"}, instance_id="stoch_xau", now=NOW, cert_dir=tmp_path)
    bindings = (StrategyBinding(_make_eval(side="BUY", score=0.9), cfg, RunMode.TRADE),)
    orchestrator = DecisionOrchestrator(
        db_path=db,
        risk_profile=_profile(max_active_orders=1, max_total_pct="1"),
        strategies=bindings,
    )
    ctx = RiskContext(
        daily_reference_equity=D("10000"),
        weekly_reference_equity=D("10000"),
        level_reference_equity=D("10000"),
        proposed_correlation_group="METALS_USD",
    )
    acct = _account()
    decisions = orchestrator.scan(
        _market("XAUUSDm"), account=acct, contract=_contract("XAUUSDm"), tick=_tick("XAUUSDm"),
        safety=_safety(), risk_context=ctx, calc_profit=_calc_profit, calc_margin=_calc_margin, now_utc=NOW,
    )
    dec = decisions[0]
    assert dec.executable and dec.risk_result is not None
    assert dec.reservation_id is not None
    res_id = dec.reservation_id
    approved_risk = dec.risk_result

    store = RiskReservationStore(db)
    res_pending = store.get_reservation(res_id)
    assert res_pending is not None and res_pending.state is ReservationState.PENDING

    # Financial ownership does not bypass the account-wide simultaneous cap.
    cfg2 = certified_test_config(db, sid="supertrend_volume", version="2.0.0", symbol="XAUUSD", decision_timeframe="M15", parameters={"decision_timeframe": "M15", "p": 2, "sizing_mode": "risk_budget", "proposed_risk_pct": "1"}, instance_id="vol_xau", now=NOW, cert_dir=tmp_path)
    orch2 = DecisionOrchestrator(
        db_path=db,
        risk_profile=_profile(max_active_orders=1, max_total_pct="1"),
        strategies=(StrategyBinding(_make_eval(side="BUY", score=0.85), cfg2, RunMode.TRADE),),
    )
    dec2 = orch2.scan(
        _market("XAUUSDm"), account=acct, contract=_contract("XAUUSDm"), tick=_tick("XAUUSDm"),
        safety=_safety(), risk_context=ctx, calc_profit=_calc_profit, calc_margin=_calc_margin, now_utc=NOW + timedelta(seconds=1),
    )[0]
    assert not dec2.executable
    assert dec2.risk_result is not None and not dec2.risk_result.approved
    assert 'MAX_ACTIVE_ORDERS' in dec2.risk_result.reason_codes
    assert dec2.reservation_id is None

    # Enable trading control & execute via GuardedExecutionService
    save_trading_control(db, TradingControlState(True, NOW + timedelta(hours=1), False, False, "E2E_TEST"))
    snapshot = StrategyConfigSnapshot(
        schema_version=1,
        source_path=tmp_path / "strategy.yaml",
        fingerprint=cfg.fingerprint,
        loaded_from_last_good=False,
        rejected_error=None,
        strategies={"stoch_xau": StrategySpec(config=cfg, run_mode=RunMode.TRADE)},
    )
    service = GuardedExecutionService(
        db_path=db,
        execution_enabled=True,
        identity_guard=lambda: None,
        strategy_snapshot=snapshot,
    )
    intent = service.create_intent(approved_risk, now_utc=NOW + timedelta(seconds=2))
    req = {
        "symbol": intent.symbol,
        "type": 0,
        "volume": float(intent.volume),
        "price": float(intent.entry),
        "sl": float(intent.stop_loss),
        "tp": float(intent.take_profit),
        "comment": intent_comment(intent.intent_id),
    }
    intent = service.preflight(
        intent.intent_id,
        now_utc=NOW + timedelta(seconds=3),
        request=req,
        check=lambda r: {"retcode": 0},
        is_passed=lambda resp: resp is not None and resp.get("retcode") == 0,
    )

    send_calls = 0

    def fake_send(payload):
        nonlocal send_calls
        send_calls += 1
        # During send, reservation must have transitioned to INFLIGHT!
        mid_res = store.get_reservation(res_id)
        assert mid_res is not None and mid_res.state is ReservationState.INFLIGHT
        return {"retcode": 10009, "order": 7771, "deal": 8881}

    classifier = MT5RetcodeClassifier(_retcode_constants())
    sent = service.send_once(
        intent.intent_id,
        now_utc=NOW + timedelta(seconds=4),
        request=req,
        send=fake_send,
        classify=classifier.classify,
        fresh_revalidate=lambda cur: approved_risk,
        final_check=lambda r: {"retcode": 0},
        is_final_check_passed=lambda resp: resp is not None and resp.get("retcode") == 0,
    )
    assert send_calls == 1
    assert sent.state.value in ("ACCEPTED", "FILLED")

    reconciled = service.reconcile(
        sent.intent_id,
        orders=(BrokerOrder(ticket=7771, symbol=intent.symbol, volume_initial=float(intent.volume), volume_current=0.0, price_open=float(intent.entry), sl=float(intent.stop_loss), tp=float(intent.take_profit), comment=req["comment"]),),
        deals=(BrokerDeal(ticket=8881, order=7771, position_id=9991, symbol=intent.symbol, volume=float(intent.volume), price=float(intent.entry), profit=0.0, time_msc=int((NOW + timedelta(seconds=5)).timestamp() * 1000), entry=0, comment=req["comment"]),),
        positions=(BrokerPosition(ticket=9991, symbol=intent.symbol, side=intent.side, volume=float(intent.volume), price_open=float(intent.entry), price_current=float(intent.entry), sl=float(intent.stop_loss), tp=float(intent.take_profit), comment=req["comment"]),),
        contract=_contract("XAUUSDm"),
    )
    assert reconciled.intent.state.value in ("PROTECTION_VERIFIED", "RECONCILED")
    final_res = store.get_reservation(res_id)
    assert final_res is not None and final_res.state is ReservationState.OPEN


def test_r4_concurrent_owned_workers_share_atomic_order_cap(tmp_path):
    """Only one concurrent strategy-owned opportunity consumes the last slot."""
    from tests.execution_fixture import certified_test_config
    db = tmp_path / "race.db"
    initialize(db)
    worker_cfgs = {
        idx: certified_test_config(
            db, sid=f"supertrend_stochastic_w{idx}", version="2.0.0", symbol="XAUUSD", decision_timeframe="M15",
            parameters={"decision_timeframe": "M15", "p": 1, "sizing_mode": "risk_budget", "proposed_risk_pct": "1", "worker": idx},
            instance_id=f"stoch_race_{idx}", now=NOW,
        )
        for idx in (1, 2)
    }
    ctx = RiskContext(
        daily_reference_equity=D("10000"),
        weekly_reference_equity=D("10000"),
        level_reference_equity=D("10000"),
        proposed_correlation_group="METALS_USD",
    )

    def worker(idx: int):
        orch = DecisionOrchestrator(
            db_path=db,
            risk_profile=_profile(max_active_orders=1, max_total_pct="1"),
            strategies=(StrategyBinding(_make_eval(side="BUY", score=0.9), worker_cfgs[idx], RunMode.TRADE),),
        )
        return orch.scan(
            _market("XAUUSDm"), account=_account(), contract=_contract("XAUUSDm"), tick=_tick("XAUUSDm"),
            safety=_safety(), risk_context=ctx, calc_profit=_calc_profit, calc_margin=_calc_margin,
            now_utc=NOW + timedelta(milliseconds=idx),
        )[0]

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(worker, [1, 2]))

    approved_count = sum(1 for r in results if r.executable)
    assert approved_count == 1
    assert len({r.reservation_id for r in results if r.executable}) == 1
    assert all('MAX_ACTIVE_ORDERS' in r.blocked_reasons for r in results if not r.executable)


def test_r7_timeout_unknown_blocks_retry_and_observe_never_mutates(tmp_path):
    """R7: Timeout yields UNKNOWN & blocks duplicate sends; OBSERVE cannot execute; reject frees slot."""
    import pytest
    from forex_ai.integration.execution import ExecutionDisarmed

    db = tmp_path / "r7_timeout.db"
    initialize(db)
    cfg_obs = StrategyConfig(StrategyVersion("supertrend_stochastic", "2.0.0"), {"decision_timeframe": "M15", "p": 1}, instance_id="obs_xau", symbols=("XAUUSD",), package_fingerprint="d7ef9b2b5e055d1428b71174ef8731d743a3a32c7b05314bb2d18288e2f0e90f", preset_fingerprint="d7ef9b2b5e055d1428b71174ef8731d743a3a32c7b05314bb2d18288e2f0e90f")
    obs_orch = DecisionOrchestrator(
        db_path=db,
        risk_profile=_profile(max_active_orders=1, max_total_pct="1"),
        strategies=(StrategyBinding(_make_eval(side="BUY", score=0.9), cfg_obs, RunMode.OBSERVE),),
    )
    ctx = RiskContext(
        daily_reference_equity=D("10000"),
        weekly_reference_equity=D("10000"),
        level_reference_equity=D("10000"),
        proposed_correlation_group="METALS_USD",
    )
    obs_dec = obs_orch.scan(
        _market("XAUUSDm"), account=_account(), contract=_contract("XAUUSDm"), tick=_tick("XAUUSDm"),
        safety=_safety(), risk_context=ctx, calc_profit=_calc_profit, calc_margin=_calc_margin, now_utc=NOW,
    )[0]
    assert not obs_dec.executable and obs_dec.reservation_id is None

    # Now a TRADE candidate reserves slot, hits broker timeout -> UNKNOWN -> second candidate blocked
    from tests.execution_fixture import certified_test_config
    cfg_trade = certified_test_config(db, sid="supertrend_volume", version="2.0.0", symbol="XAUUSD", decision_timeframe="M15", parameters={"decision_timeframe": "M15", "p": 2, "sizing_mode": "risk_budget", "proposed_risk_pct": "1"}, instance_id="trade_xau", now=NOW, cert_dir=tmp_path)
    tr_orch = DecisionOrchestrator(
        db_path=db,
        risk_profile=_profile(max_active_orders=1, max_total_pct="1"),
        strategies=(StrategyBinding(_make_eval(side="BUY", score=0.95), cfg_trade, RunMode.TRADE),),
    )
    tr_dec = tr_orch.scan(
        _market("XAUUSDm"), account=_account(), contract=_contract("XAUUSDm"), tick=_tick("XAUUSDm"),
        safety=_safety(), risk_context=ctx, calc_profit=_calc_profit, calc_margin=_calc_margin, now_utc=NOW + timedelta(seconds=1),
    )[0]
    assert tr_dec.executable and tr_dec.risk_result is not None
    tr_risk = tr_dec.risk_result
    res_id = tr_dec.reservation_id
    assert res_id is not None

    save_trading_control(db, TradingControlState(True, NOW + timedelta(hours=1), False, False, "R7_TEST"))
    snapshot = StrategyConfigSnapshot(
        schema_version=1,
        source_path=tmp_path / "strategy.yaml",
        fingerprint=cfg_trade.fingerprint,
        loaded_from_last_good=False,
        rejected_error=None,
        strategies={"trade_xau": StrategySpec(config=cfg_trade, run_mode=RunMode.TRADE)},
    )
    service = GuardedExecutionService(
        db_path=db,
        execution_enabled=True,
        identity_guard=lambda: None,
        strategy_snapshot=snapshot,
    )
    intent = service.create_intent(tr_risk, now_utc=NOW + timedelta(seconds=2))
    req = {
        "symbol": intent.symbol,
        "type": 0,
        "volume": float(intent.volume),
        "price": float(intent.entry),
        "sl": float(intent.stop_loss),
        "tp": float(intent.take_profit),
        "comment": intent_comment(intent.intent_id),
    }
    intent = service.preflight(
        intent.intent_id,
        now_utc=NOW + timedelta(seconds=3),
        request=req,
        check=lambda r: {"retcode": 0},
        is_passed=lambda resp: resp is not None and resp.get("retcode") == 0,
    )
    classifier = MT5RetcodeClassifier(_retcode_constants())
    send_count = 0

    def timeout_send(payload):
        nonlocal send_count
        send_count += 1
        return {"retcode": 10012}

    sent = service.send_once(
        intent.intent_id,
        now_utc=NOW + timedelta(seconds=4),
        request=req,
        send=timeout_send,
        classify=classifier.classify,
        fresh_revalidate=lambda cur: tr_risk,
        final_check=lambda r: {"retcode": 0},
        is_final_check_passed=lambda resp: resp is not None and resp.get("retcode") == 0,
    )
    assert send_count == 1
    assert sent.state.value == "UNKNOWN"
    store = RiskReservationStore(db)
    mid = store.get_reservation(res_id)
    assert mid is not None and mid.state is ReservationState.INFLIGHT

    # Attempting to create another intent while UNKNOWN exists must fail-closed!
    with pytest.raises(ExecutionDisarmed, match="reconciliation"):
        service.create_intent(tr_risk, now_utc=NOW + timedelta(seconds=5))

    # Reconcile when broker actually accepted (timeout-but-accepted) -> transitions to PROTECTION_VERIFIED & OPEN
    reconciled = service.reconcile(
        sent.intent_id,
        orders=(BrokerOrder(ticket=7772, symbol=intent.symbol, volume_initial=float(intent.volume), volume_current=0.0, price_open=float(intent.entry), sl=float(intent.stop_loss), tp=float(intent.take_profit), comment=req["comment"]),),
        deals=(BrokerDeal(ticket=8882, order=7772, position_id=9992, symbol=intent.symbol, volume=float(intent.volume), price=float(intent.entry), profit=0.0, time_msc=int((NOW + timedelta(seconds=6)).timestamp() * 1000), entry=0, comment=req["comment"]),),
        positions=(BrokerPosition(ticket=9992, symbol=intent.symbol, side=intent.side, volume=float(intent.volume), price_open=float(intent.entry), price_current=float(intent.entry), sl=float(intent.stop_loss), tp=float(intent.take_profit), comment=req["comment"]),),
        contract=_contract("XAUUSDm"),
    )
    assert reconciled.intent.state.value in ("PROTECTION_VERIFIED", "RECONCILED")
    final_res = store.get_reservation(res_id)
    assert final_res is not None and final_res.state is ReservationState.OPEN


def test_r7_partial_fill_protection_mismatch_and_reject_release(tmp_path):
    """R7: Partial-fill stops at PARTIALLY_FILLED, protection mismatch blocks reconcile, reject frees slot."""
    from tests.execution_fixture import certified_test_config
    db = tmp_path / "r7_edge.db"
    initialize(db)
    cfg = certified_test_config(db, sid="supertrend_stochastic", version="2.0.0", symbol="XAUUSD", decision_timeframe="M15", parameters={"decision_timeframe": "M15", "p": 1, "sizing_mode": "risk_budget", "proposed_risk_pct": "1"}, instance_id="edge_xau", now=NOW, cert_dir=tmp_path)
    orch = DecisionOrchestrator(
        db_path=db,
        risk_profile=_profile(max_active_orders=1, max_total_pct="1"),
        strategies=(StrategyBinding(_make_eval(side="BUY", score=0.9), cfg, RunMode.TRADE),),
    )
    ctx = RiskContext(
        daily_reference_equity=D("10000"),
        weekly_reference_equity=D("10000"),
        level_reference_equity=D("10000"),
        proposed_correlation_group="METALS_USD",
    )
    dec_reject = orch.scan(
        _market("XAUUSDm"), account=_account(), contract=_contract("XAUUSDm"), tick=_tick("XAUUSDm"),
        safety=_safety(), risk_context=ctx, calc_profit=_calc_profit, calc_margin=_calc_margin, now_utc=NOW,
    )[0]
    assert dec_reject.executable and dec_reject.reservation_id is not None and dec_reject.risk_result is not None
    reject_res_id = dec_reject.reservation_id
    reject_risk = dec_reject.risk_result

    save_trading_control(db, TradingControlState(True, NOW + timedelta(hours=1), False, False, "R7_EDGE"))
    snapshot = StrategyConfigSnapshot(
        schema_version=1,
        source_path=tmp_path / "strategy.yaml",
        fingerprint=cfg.fingerprint,
        loaded_from_last_good=False,
        rejected_error=None,
        strategies={"edge_xau": StrategySpec(config=cfg, run_mode=RunMode.TRADE)},
    )
    service = GuardedExecutionService(db_path=db, execution_enabled=True, identity_guard=lambda: None, strategy_snapshot=snapshot)
    intent_rej = service.create_intent(reject_risk, now_utc=NOW + timedelta(seconds=1))
    req_rej = {
        "symbol": intent_rej.symbol,
        "type": 0,
        "volume": float(intent_rej.volume),
        "price": float(intent_rej.entry),
        "sl": float(intent_rej.stop_loss),
        "tp": float(intent_rej.take_profit),
        "comment": intent_comment(intent_rej.intent_id),
    }
    intent_rej = service.preflight(
        intent_rej.intent_id, now_utc=NOW + timedelta(seconds=2), request=req_rej,
        check=lambda r: {"retcode": 0}, is_passed=lambda resp: resp is not None and resp.get("retcode") == 0,
    )
    classifier = MT5RetcodeClassifier(_retcode_constants())
    sent_rej = service.send_once(
        intent_rej.intent_id, now_utc=NOW + timedelta(seconds=3), request=req_rej,
        send=lambda payload: {"retcode": 10014},  # TRADE_RETCODE_INVALID_VOLUME -> REJECTED
        classify=classifier.classify, fresh_revalidate=lambda cur: reject_risk,
        final_check=lambda r: {"retcode": 0}, is_final_check_passed=lambda resp: resp is not None and resp.get("retcode") == 0,
    )
    assert sent_rej.state.value == "REJECTED"
    store = RiskReservationStore(db)
    rel_res = store.get_reservation(reject_res_id)
    assert rel_res is not None and rel_res.state is ReservationState.RELEASED

    # Slot is now freed -> new candidate can reserve, test partial fill + protection mismatch!
    cfg2 = certified_test_config(db, sid="supertrend_volume", version="2.0.0", symbol="XAUUSD", decision_timeframe="M15", parameters={"decision_timeframe": "M15", "p": 2, "sizing_mode": "risk_budget", "proposed_risk_pct": "1"}, instance_id="edge_xau_2", now=NOW, cert_dir=tmp_path)
    orch2 = DecisionOrchestrator(
        db_path=db,
        risk_profile=_profile(max_active_orders=1, max_total_pct="1"),
        strategies=(StrategyBinding(_make_eval(side="BUY", score=0.95), cfg2, RunMode.TRADE),),
    )
    dec2 = orch2.scan(
        _market("XAUUSDm"), account=_account(), contract=_contract("XAUUSDm"), tick=_tick("XAUUSDm"),
        safety=_safety(), risk_context=ctx, calc_profit=_calc_profit, calc_margin=_calc_margin, now_utc=NOW + timedelta(seconds=10),
    )[0]
    assert dec2.executable and dec2.reservation_id is not None and dec2.risk_result is not None
    risk2 = dec2.risk_result
    snapshot2 = StrategyConfigSnapshot(
        schema_version=1,
        source_path=tmp_path / "strategy.yaml",
        fingerprint=cfg2.fingerprint,
        loaded_from_last_good=False,
        rejected_error=None,
        strategies={"edge_xau_2": StrategySpec(config=cfg2, run_mode=RunMode.TRADE)},
    )
    service2 = GuardedExecutionService(db_path=db, execution_enabled=True, identity_guard=lambda: None, strategy_snapshot=snapshot2)
    intent2 = service2.create_intent(dec2.risk_result, now_utc=NOW + timedelta(seconds=11))
    req2 = {
        "symbol": intent2.symbol,
        "type": 0,
        "volume": float(intent2.volume),
        "price": float(intent2.entry),
        "sl": float(intent2.stop_loss),
        "tp": float(intent2.take_profit),
        "comment": intent_comment(intent2.intent_id),
    }
    intent2 = service2.preflight(
        intent2.intent_id, now_utc=NOW + timedelta(seconds=12), request=req2,
        check=lambda r: {"retcode": 0}, is_passed=lambda resp: resp is not None and resp.get("retcode") == 0,
    )
    sent2 = service2.send_once(
        intent2.intent_id, now_utc=NOW + timedelta(seconds=13), request=req2,
        send=lambda payload: {"retcode": 10010, "order": 7773, "deal": 8883},  # PARTIAL
        classify=classifier.classify, fresh_revalidate=lambda cur: risk2,
        final_check=lambda r: {"retcode": 0}, is_final_check_passed=lambda resp: resp is not None and resp.get("retcode") == 0,
    )
    assert sent2.state.value == "PARTIALLY_FILLED"

    # Reconcile with missing SL on broker position -> must block with UNPROTECTED_POSITION
    half_vol = float(intent2.volume) / 2.0
    bad_rec = service2.reconcile(
        sent2.intent_id,
        orders=(BrokerOrder(ticket=7773, symbol=intent2.symbol, volume_initial=float(intent2.volume), volume_current=half_vol, price_open=float(intent2.entry), sl=0.0, tp=0.0, state=1, comment=req2["comment"]),),
        deals=(BrokerDeal(ticket=8883, order=7773, position_id=9993, symbol=intent2.symbol, volume=half_vol, price=float(intent2.entry), profit=0.0, time_msc=int((NOW + timedelta(seconds=14)).timestamp() * 1000), entry=0, comment=req2["comment"]),),
        positions=(BrokerPosition(ticket=9993, symbol=intent2.symbol, side=intent2.side, volume=half_vol, price_open=float(intent2.entry), price_current=float(intent2.entry), sl=0.0, tp=0.0, comment=req2["comment"]),),
        contract=_contract("XAUUSDm"),
    )
    assert "UNPROTECTED_POSITION" in bad_rec.blocking_reasons
    assert bad_rec.intent.state.value == "PARTIALLY_FILLED"
