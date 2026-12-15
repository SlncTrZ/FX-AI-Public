"""P0 shadow integration: REAL Strategy -> REAL Risk -> Portfolio -> Reservation.

All broker facts, account, order_calc_profit and order_calc_margin here are
explicit SYNTHETIC FIXTURES, not reconstructed historical broker receipts.
No MT5 client or order_send exists in this test. Historical risk reconstruction
requires time-matched contracts and broker calculation receipts.
"""
from datetime import datetime, timedelta, timezone
from decimal import Decimal as D

import pytest

from forex_ai.integration.engine import DecisionOrchestrator, StrategyBinding
from forex_ai.journal.db import initialize, session
from forex_ai.macro.news_ingest import ingest_news
from forex_ai.macro.pass1 import run_cycle
from forex_ai.macro.two_pass import MacroFlowStore
from forex_ai.mt5.contracts import (
    AccountSnapshot, SafetySnapshot, SymbolContract, TickSnapshot,
)
from forex_ai.risk.broker_engine import RiskContext
from forex_ai.risk.profile import RiskProfile
from forex_ai.strategy.config import RunMode
from forex_ai.strategy.contracts import (
    DecisionEvidence, MarketSnapshot, StrategyConfig, StrategyResult,
    StrategyVersion, TimeframeSnapshot, build_candidate,
)
from tests.test_macro_v2_e2e import _closed_m5_bars, macro_fundamental_event_v1

UTC = timezone.utc
T = datetime(2026, 11, 11, 10, 0, tzinfo=UTC)
BROKER_DATA_PROVENANCE = "SYNTHETIC_FIXTURE_NOT_HISTORICAL"


class _PoisonD3:
    fingerprint = "d3-test"

    def decide_questions(self, **kwargs):
        raise AssertionError("D3_INFERENCE_ON_SCANNER_PATH")


def _build(tmp_path, *, mode=RunMode.TRADE, kill_switch=False, second_strategy=False, legacy=False):
    db = tmp_path / "macro-shadow-p0.db"
    initialize(db)
    if legacy:
        MacroFlowStore(db).record_pass1_asset(
            news_id="synthetic-replay-event", asset="XAUUSD",
            published_at_utc=T - timedelta(minutes=10),
            ingested_at_utc=T - timedelta(minutes=9),
            headline="Synthetic monetary-policy surprise", source_title="TEST_SOURCE",
            direction="BUY", impact_score=.92, direction_confidence=.95,
            status="REVIEWED", passed=True, reason="PASS1_APPROVED",
            model_fingerprint="test", latency_ms=0,
        )
    else:
        class SyntheticProvider:
            fingerprint = "test"

            def decide_questions(self, **kwargs):
                return {"answers": {"xau_relevance": {"impact_score": .92},
                                    "xau_bias": {"choice": "BUY", "confidence": .95}}}

        received = T - timedelta(minutes=9)
        ingest_news(db, {
            "source_id": "test_source", "external_id": "synthetic-replay-event",
            "published_at_utc": (T - timedelta(minutes=10)).isoformat(),
            "title": "Synthetic monetary-policy surprise", "text": "Synthetic monetary-policy surprise",
        }, now=received)
        assert run_cycle(db, SyntheticProvider(), now=received) == 1
    market = MarketSnapshot(
        symbol="XAUUSDm", captured_at_utc=T, market_time_msc=int(T.timestamp()*1000),
        bid=2705.00, ask=2705.50,
        timeframes={"M5": TimeframeSnapshot(
            "M5", tuple(_closed_m5_bars(20, end_time=T)), None,
        )},
        spread_cost=.50, context={"db_path": db},
    )
    account = AccountSnapshot(
        login=1, server="SYNTHETIC", currency="USD", balance=10000.0,
        equity=10000.0, margin=0, margin_free=10000,
        leverage=100, captured_at_utc=T,
    )
    contract = SymbolContract(
        symbol="XAUUSDm", digits=2, point=.01, trade_tick_size=.01,
        trade_contract_size=100, volume_min=.01, volume_max=10,
        volume_step=.01, trade_stops_level=0,
    )
    tick = TickSnapshot(
        symbol="XAUUSDm", bid=2705.00, ask=2705.50,
        time_msc=int(T.timestamp()*1000), captured_at_utc=T,
    )
    safety = SafetySnapshot(
        account_fingerprint=account.identity_fingerprint,
        contracts_fingerprint="b"*64,
        reconciled=True, captured_at_utc=T,
    )
    profile = RiskProfile(
        max_risk_per_trade_pct=D("1"), max_total_open_risk_pct=D("3"),
        daily_loss_limit_pct=D("3"), weekly_loss_limit_pct=D("5"),
        max_active_orders=3, min_margin_reserve_pct=D("0"),
        kill_switch=kill_switch,
    )
    from forex_ai.strategy.config import bundled_strategy_snapshot
    macro_base = bundled_strategy_snapshot().config_for("xauusd_m5_macro_fundamental_event")
    cfg = macro_base
    bindings = [StrategyBinding(macro_fundamental_event_v1.evaluate, cfg, mode)]

    if second_strategy:
        def companion(snapshot, config, now):
            evidence = DecisionEvidence(("SYNTHETIC_COMPANION",), {"kind": "test"})
            candidate = build_candidate(
                snapshot=snapshot, config=config, side="BUY",
                entry=snapshot.ask, stop_loss=snapshot.ask-10,
                take_profit=snapshot.ask+20, generated_at_utc=now,
                expires_at_utc=now + timedelta(minutes=10),
                evidence=evidence,
                decision_timeframe="M5",
            )
            return StrategyResult(candidate, None, evidence)
        from tests.execution_fixture import certified_test_config
        other = certified_test_config(
            db, sid="synthetic_companion", version="1.0", symbol="XAUUSD", decision_timeframe="M5",
            parameters={"sizing_mode": "risk_budget", "proposed_risk_pct": "1", "decision_timeframe": "M5"},
            now=T,
        )
        bindings.append(StrategyBinding(companion, other, RunMode.TRADE))

    def profit(side, symbol, volume, entry, stop):
        # Synthetic spot XAU quote: 1 lot = 100oz, USD PnL/contract.
        assert symbol == contract.symbol
        pnl = (D(str(stop)) - D(str(entry))) * D(str(contract.trade_contract_size)) * D(str(volume))
        return pnl if side == "BUY" else -pnl

    def margin(side, symbol, volume, entry):
        assert symbol == contract.symbol
        return D(str(entry)) * D(str(contract.trade_contract_size)) * D(str(volume)) / D("100")

    orch = DecisionOrchestrator(
        db_path=db, risk_profile=profile, strategies=tuple(bindings),
    )
    inputs = {
        "account": account, "contract": contract, "tick": tick,
        "safety": safety,
        "risk_context": RiskContext(
            daily_reference_equity=D("10000"),
            weekly_reference_equity=D("10000"),
        ),
        "calc_profit": profit, "calc_margin": margin,
        "now_utc": T, "provider": _PoisonD3(),
    }
    return db, orch, market, inputs


def _read_admissions(db):
    with session(db) as con:
        return [dict(row) for row in con.execute(
            "SELECT candidate_id,run_mode,admissible,reason,arbitration_status "
            "FROM admissibility_decisions_v1 ORDER BY candidate_id"
        )]


def test_macro_full_shadow_trade_path_is_not_model_veto(tmp_path):
    db, orch, market, params = _build(tmp_path)
    decisions = orch.scan(market, **params)
    assert len(decisions) == 1
    result = decisions[0]
    assert result.strategy_result.candidate is not None
    assert result.risk_result is not None and result.risk_result.approved
    assert result.arbitration is not None and result.arbitration.admitted
    assert result.executable
    assert result.reservation_id is not None
    assert BROKER_DATA_PROVENANCE == "SYNTHETIC_FIXTURE_NOT_HISTORICAL"
    admission = _read_admissions(db)
    assert len(admission) == 1 and admission[0]["admissible"] == 1
    with session(db) as con:
        assert con.execute("SELECT COUNT(*) FROM macro_pass2_advisory_queue_v1").fetchone()[0] == 1
        assert con.execute("SELECT COUNT(*) FROM risk_decisions_v1").fetchone()[0] == 1
        assert con.execute("SELECT COUNT(*) FROM order_intents_v1").fetchone()[0] == 0
        assert con.execute("SELECT COUNT(*) FROM execution_broker_events_v1").fetchone()[0] == 0


@pytest.mark.parametrize("situation,blocked_code", [
    ("shadow_mode", "NOT_EXECUTED_RUN_MODE"),
    ("weekend", "WEEKEND_ENTRY_CUTOFF"),
    ("calendar", "MACRO_EVENT_BLACKOUT"),
    ("kill_switch", "KILL_SWITCH_ACTIVE"),
])
def test_macro_real_deterministic_hard_gates_still_reject(tmp_path,situation,blocked_code):
    db, orch, market, params = _build(
        tmp_path,
        mode=RunMode.SHADOW if situation == "shadow_mode" else RunMode.TRADE,
        kill_switch=situation == "kill_switch",
    )
    if situation in {"weekend", "calendar"}:
        params["deterministic_gate_ok"] = False
        params["deterministic_gate_reason"] = blocked_code
    rows = orch.scan(market, **params)
    assert len(rows) == 1
    decision = rows[0]
    assert not decision.executable
    reasons = (*decision.blocked_reasons,
               *(decision.risk_result.reason_codes if decision.risk_result else ()))
    assert blocked_code in reasons
    assert _read_admissions(db)[0]["admissible"] == 0
    with session(db) as con:
        if situation == "calendar":
            assert con.execute("SELECT COUNT(*) FROM missed_setups_v1").fetchone()[0] == 1
        assert con.execute("SELECT COUNT(*) FROM order_intents_v1").fetchone()[0] == 0
        assert con.execute("SELECT COUNT(*) FROM execution_broker_events_v1").fetchone()[0] == 0


def test_macro_portfolio_two_way_same_side_collision_admitted_up_to_cap(tmp_path):
    # W6 (2026-11-21): max_same_side_per_symbol 1 -> 3, so a two-way
    # same-side collision no longer rejects -- both strategies execute.
    # The cap-boundary rejection (same-side count reaching 3) is covered
    # at arbiter level in test_w6_gate_downgrade.
    db, orch, market, params = _build(tmp_path, second_strategy=True)
    decisions = orch.scan(market, **params)
    assert len(decisions) == 2
    assert sum(d.executable for d in decisions) == 2
    for d in decisions:
        assert d.risk_result is not None and d.risk_result.approved
        assert "SAME_SIDE_CONFLICT" not in d.risk_result.reason_codes
    admissions = _read_admissions(db)
    assert sum(r["admissible"] for r in admissions) == 2
    with session(db) as con:
        assert con.execute("SELECT COUNT(*) FROM risk_decisions_v1").fetchone()[0] == 2
        assert con.execute("SELECT COUNT(*) FROM execution_broker_events_v1").fetchone()[0] == 0


@pytest.mark.parametrize("legacy", [False, True])
def test_shadow_full_chain_through_fake_broker_check_and_send(tmp_path, legacy):
    """End-to-end synthetic broker boundary with no network or real trading."""
    from forex_ai.strategy.config import StrategyConfigSnapshot, StrategySpec
    from forex_ai.journal.integration_repository import TradingControlState, save_trading_control
    from forex_ai.integration.execution import GuardedExecutionService
    from forex_ai.execution.mt5 import MT5RetcodeClassifier, order_check_passed
    from forex_ai.execution.state import ExecutionState
    from tests.test_gate3_execution import constants

    db, orch, market, data = _build(tmp_path, legacy=legacy)
    proposed = orch.scan(market, **data)
    assert len(proposed) == 1 and proposed[0].executable
    approved = proposed[0].risk_result
    assert approved is not None and approved.approved
    assert proposed[0].arbitration is not None and proposed[0].arbitration.admitted
    assert proposed[0].reservation_id

    spec = orch.strategies[0].config
    snapshot = StrategyConfigSnapshot(
        schema_version=2,
        strategies={spec.resolved_instance_id: StrategySpec(config=spec, run_mode=RunMode.TRADE)},
        fingerprint="s"*64, source_path=tmp_path/"synthetic-strategy.yaml",
    )
    # This is a disposable SQLite ARM record, never the runtime owner control.
    save_trading_control(db, TradingControlState(
        armed=True, arm_expires_at_utc=T + timedelta(minutes=90),
        kill_switch=False, maintenance_mode=False,
        reason="SYNTHETIC_TEST_ARM_ONLY",
    ))
    service = GuardedExecutionService(
        db_path=db, execution_enabled=True, identity_guard=lambda: None,
        require_safety_gate=False, strategy_snapshot=snapshot,
        bound_account_fingerprint=data["account"].identity_fingerprint,
    )
    if legacy:
        from forex_ai.integration.execution import MACRO_SOURCE_REFUSED, ExecutionDisarmed

        with pytest.raises(ExecutionDisarmed, match=MACRO_SOURCE_REFUSED):
            service.create_intent(approved, now_utc=T)
        with session(db) as con:
            assert con.execute("SELECT COUNT(*) FROM order_intents_v1").fetchone()[0] == 0
            assert con.execute("SELECT COUNT(*) FROM execution_broker_events_v1").fetchone()[0] == 0
        return
    intent = service.create_intent(approved, now_utc=T)
    events = []
    request = {"action": 1, "symbol": approved.normalized_symbol}
    ready = service.preflight(
        intent.intent_id, now_utc=T, request=request,
        check=lambda _req: (events.append("STUB_PREFLIGHT") or {"retcode": 0}),
        is_passed=order_check_passed,
    )
    assert ready.state is ExecutionState.PREFLIGHT_PASSED
    after = service.send_once(
        intent.intent_id, now_utc=T, request=request,
        send=lambda _req: (events.append("STUB_SEND") or {"retcode": 10009, "order": 123}),
        classify=MT5RetcodeClassifier(constants()).classify,
        fresh_revalidate=lambda _intent: (events.append("FRESH_RISK") or approved),
        final_check=lambda _req: (events.append("STUB_FINAL_CHECK") or {"retcode": 0}),
        is_final_check_passed=order_check_passed,
    )
    assert after.state is ExecutionState.ACCEPTED
    assert events == ["STUB_PREFLIGHT", "FRESH_RISK", "STUB_FINAL_CHECK", "STUB_SEND"]
    with session(db) as con:
        phases = [row[0] for row in con.execute(
            "SELECT phase FROM execution_broker_events_v1 WHERE intent_id=? ORDER BY id",
            (intent.intent_id,),
        )]
        assert phases == ["PREFLIGHT", "FINAL_PREFLIGHT", "SEND"]
        assert con.execute(
            "SELECT status FROM macro_pass2_advisory_queue_v1 LIMIT 1"
        ).fetchone()[0] == "PENDING"
        assert con.execute(
            "SELECT COUNT(*) FROM audit_events WHERE event_type='AI_SAFETY_GATE_DECISION'"
        ).fetchone()[0] == 0
    assert BROKER_DATA_PROVENANCE == "SYNTHETIC_FIXTURE_NOT_HISTORICAL"


    # Model results or later M5 bars cannot roll a sent macro flow
    # backwards to CANDIDATE_PREPARED or queue a new obsolete review.
    from forex_ai.macro.pass2_advisory_queue import MacroPass2AdvisoryQueue
    advanced = T + timedelta(minutes=6)
    newer_market = MarketSnapshot(
        symbol="XAUUSDm", captured_at_utc=advanced,
        market_time_msc=int(advanced.timestamp()*1000),
        bid=2706.0, ask=2706.5,
        timeframes={"M5": TimeframeSnapshot(
            "M5", tuple(_closed_m5_bars(20,end_time=T+timedelta(minutes=5))), None
        )},
        spread_cost=.50, context={"db_path": db},
    )
    spec = orch.strategies[0].config
    next_setup = macro_fundamental_event_v1.evaluate(newer_market, spec, advanced)
    assert next_setup.candidate is not None
    assert not MacroPass2AdvisoryQueue(db).enqueue(
        candidate=next_setup.candidate,evidence=next_setup.evidence.values,
        now_utc=advanced,provider_fingerprint="d3-test",
    )
    with session(db) as con:
        assert con.execute(
            "SELECT stage FROM macro_flows_v2 WHERE candidate_id=?",
            (after.candidate_id,)
        ).fetchone()[0] == "SENT"
        assert con.execute(
            "SELECT COUNT(*) FROM macro_pass2_advisory_queue_v1"
        ).fetchone()[0] == 1
