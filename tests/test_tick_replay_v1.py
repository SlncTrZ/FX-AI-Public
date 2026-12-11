"""Research-only regression fixtures; synthetic quotes are NEVER performance data."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
from hashlib import sha256
import json

import pytest

from forex_ai.research.replay import ReplayEvent
from forex_ai.research.tick_replay import (
    BrokerAssumptions, HistoricalSignal, HistoricalTick, TickReplayBlocked,
    TickReplayPolicy, run_tick_replay, signals_from_frozen_snapshots,
)
from forex_ai.research.tick_replay_dataset import (
    preflight_exness_archive, iter_exness_archive_ticks,
)
from forex_ai.strategy.contracts import (
    Candle, DecisionEvidence, MarketSnapshot, StrategyConfig, StrategyResult,
    StrategyVersion, TimeframeSnapshot, build_candidate,
)

UTC = timezone.utc
S = 1_000_000


def tick(ms: int, bid: float, ask: float, sequence: int = 0) -> HistoricalTick:
    return HistoricalTick("XAUUSDm", ms, round(bid * S), round(ask * S), sequence)


def signal(side="BUY", *, candidate_id="c1", decision=1000, expiry=9999,
           stop=95, target=110, allowed=True, position_exit=None):
    return HistoricalSignal(
        candidate_id, "fixture_strategy", "XAUUSDm", side, decision, expiry,
        round(stop * S), round(target * S),
        "source-config-fingerprint", "frozen-closed-snapshot-fingerprint",
        allowed, "REGIME_SIDEWAY_VETO" if not allowed else None,
        position_exit,
        "a"*64 if not allowed else None,
        decision if not allowed else None,
        "FROZEN_CAUSAL_ROUTER_V4" if not allowed else None,
    )


def broker(**changes):
    v = {
        "symbol": "XAUUSDm", "account_currency": "USD", "profit_currency": "USD",
        "contract_units_per_lot": Decimal("1"),
        "profit_to_account_rate": Decimal("1"),
        "min_lot": Decimal("0.01"), "max_lot": Decimal("10"),
        "lot_step": Decimal("0.01"), "margin_account_per_lot": Decimal("1"),
        "commission_account_per_lot_per_side": Decimal("0.01"),
        "swap_account_per_lot_per_day": Decimal("0"),
        "provenance": "SYNTHETIC_UNIT_TEST_NEVER_HISTORICAL_BROKER",
    }
    v.update(changes)
    return BrokerAssumptions(**v)


def policy(**changes):
    v = {
        "starting_equity": Decimal("1000"),
        "risk_fraction": Decimal("0.01"),
        "latency_ms": 0, "slippage_u6": 0,
        "max_tick_gap_ms": 5000, "allow_research_only_source": True,
    }
    v.update(changes)
    return TickReplayPolicy(**v)


def run(ticks, signals, *, contract=None, settings=None, arm=False, status="STRUCTURAL_QA_RESEARCH_ONLY"):
    return run_tick_replay(
        ticks, signals, broker=contract or broker(), policy=settings or policy(),
        source_status=status, source_provenance="synthetic-unit-test",
        source_fingerprint="sha256-test-fixture", regime_arm=arm,
    )


def test_buy_entry_ask_stop_exit_bid_gap_at_executable_quote():
    r = run([
        tick(1000, 99, 100),
        tick(1001, 100, 101),
        tick(1002, 94, 94.5),
    ], [signal()])
    assert r.state == "ENGINE_PROVISIONAL_NOT_BACKTEST_ACCEPTED"
    assert r.trade_count == 1
    tr = r.trades[0]
    assert tr.entry_u6 == 101 * S
    assert tr.exit_u6 == 94 * S  # Not the prettier stop at 95.
    assert tr.reason == "STOP"
    assert Decimal(tr.net_account) < 0
    assert Decimal(tr.net_r) < -1
    assert r.max_floating_drawdown_fraction != "0"


def test_sell_entry_bid_and_stop_exits_at_ask_not_bid():
    r = run([
        tick(1000, 100, 101),
        tick(1001, 99, 100),
        tick(1002, 104, 106),
    ], [signal("SELL", stop=105, target=90)])
    assert r.trade_count == 1
    tr = r.trades[0]
    assert tr.entry_u6 == 99 * S
    assert tr.exit_u6 == 106 * S
    assert tr.reason == "STOP"


def test_target_hit_first_within_same_barlike_interval():
    r = run([
        tick(1000, 99, 100),
        tick(1001, 100, 101),
        tick(1002, 110, 111),
        tick(1003, 94, 95),
    ], [signal()])
    assert r.trade_count == 1
    assert r.trades[0].reason == "TARGET"
    assert r.trades[0].exit_u6 == 110 * S


def test_stop_hit_first_within_same_barlike_interval():
    r = run([
        tick(1000, 99, 100),
        tick(1001, 100, 101),
        tick(1002, 94, 95),
        tick(1003, 110, 111),
    ], [signal()])
    assert r.trades[0].reason == "STOP"


def test_same_millisecond_source_order_retained():
    r = run([
        tick(1000, 99, 100, 0),
        tick(1001, 100, 101, 1),
        tick(1001, 94, 95, 2),
    ], [signal()])
    assert r.tick_count == 3
    assert r.trades[0].open_msc == r.trades[0].close_msc == 1001


def test_same_millisecond_ambiguous_duplicate_sequence_is_blocked():
    with pytest.raises(TickReplayBlocked, match="AMBIGUOUS_SAME_MILLISECOND_SOURCE_ORDER"):
        run([
            tick(1000, 99, 100, 0),
            tick(1001, 100, 101, 1),
            tick(1001, 94, 95, 1),
        ], [signal()])


def test_tick_time_reversal_is_rejected():
    with pytest.raises(TickReplayBlocked, match="TICK_TIME_REVERSED"):
        run([tick(1000, 99, 100), tick(1001, 100, 101), tick(990, 94, 95)], [signal()])


def test_decision_not_filled_at_same_tick_or_same_millisecond():
    r = run([
        tick(1000, 99, 100, 0),
        tick(1000, 99, 101, 1),
        tick(1001, 100, 102, 2),
        tick(1002, 110, 111, 3),
    ], [signal()])
    assert r.trades[0].entry_u6 == 102 * S
    assert r.trades[0].open_msc == 1001


def test_latency_delays_eligible_fill():
    r = run([
        tick(1000, 99, 100),
        tick(1001, 100, 101),
        tick(1002, 102, 103),
        tick(1003, 104, 105),
        tick(1004, 110, 111),
    ], [signal()], settings=policy(latency_ms=2))
    assert r.trades[0].open_msc == 1003
    assert r.trades[0].entry_u6 == 105 * S


def test_regime_arms_run_same_signal_with_only_veto_difference():
    samples = [tick(1000, 99, 100), tick(1001, 100, 101), tick(1002, 110, 111)]
    sig = signal(allowed=False)
    baseline = run(samples, [sig], arm=False)
    filtered = run(samples, [sig], arm=True)
    assert baseline.trade_count == 1
    assert filtered.trade_count == 0
    assert filtered.rejected == (("c1", "REGIME_SIDEWAY_VETO"),)
    assert baseline.source_fingerprint == filtered.source_fingerprint


def test_missing_eligible_tick_cannot_be_invented():
    r = run([tick(1000, 99, 100)], [signal()])
    assert r.trade_count == 0
    assert r.rejected == (("c1", "NO_EXECUTABLE_TICK_BEFORE_STREAM_END"),)


def test_open_position_without_exit_tick_remains_unresolved():
    r = run([tick(1000, 99, 100), tick(1001, 100, 101)], [signal()])
    assert r.state == "INCOMPLETE_OPEN_POSITION_NO_SYNTHETIC_CLOSE"
    assert r.unresolved_candidate == "c1"
    assert r.trade_count == 0


def test_expiry_protective_quote_and_no_forced_favorable_fill():
    r = run([
        tick(1000, 99, 100), tick(1001, 100, 101), tick(1002, 99, 100),
    ], [signal(expiry=5000, position_exit=1002)])
    assert r.trade_count == 1
    assert r.trades[0].reason == "EXPIRY"
    assert r.trades[0].exit_u6 == 99 * S


def test_gap_while_position_open_blocks_without_claiming_exit():
    r = run([
        tick(1000, 99, 100), tick(1001, 100, 101), tick(9000, 94, 95),
    ], [signal()])
    assert r.state == "BLOCKED_DATA_TICK_GAP_WHILE_POSITION_OPEN"
    assert r.trade_count == 0
    assert r.unresolved_candidate == "c1"


def test_min_lot_over_risk_budget_is_rejected():
    r = run([
        tick(1000, 99, 100), tick(1001, 100, 101), tick(1002, 110, 111),
    ], [signal()], contract=broker(min_lot=Decimal("3")))
    assert r.rejected == (("c1", "MIN_LOT_OVER_RISK_BUDGET"),)
    assert r.trade_count == 0


def test_margin_over_available_cash_is_rejected():
    r = run([
        tick(1000, 99, 100), tick(1001, 100, 101), tick(1002, 110, 111),
    ], [signal()], contract=broker(margin_account_per_lot=Decimal("2000")))
    assert r.rejected == (("c1", "INSUFFICIENT_MARGIN"),)


def test_no_same_tick_reentry_after_stop():
    r = run([
        tick(1000, 99, 100), tick(1001, 100, 101),
        tick(1002, 94, 95), tick(1003, 110, 111),
    ], [signal(), signal(candidate_id="c2", decision=1001)])
    assert r.trade_count == 1
    assert ("c2", "ONE_POSITION_OR_SAME_TICK_REENTRY") in r.rejected


def test_replay_trace_is_deterministic():
    rows = [tick(1000, 99, 100), tick(1001, 100, 101), tick(1002, 110, 111)]
    sigs = [signal()]
    one = run(iter(rows), sigs)
    two = run(iter(rows), sigs)
    assert one == two
    assert one.trace_fingerprint == two.trace_fingerprint


def test_default_policy_refuses_structural_only_and_unverified_parity():
    with pytest.raises(TickReplayBlocked, match="BROKER_PARITY_UNVERIFIED"):
        run([tick(1000, 99, 100)], [signal()], settings=policy(allow_research_only_source=False))
    with pytest.raises(TickReplayBlocked, match="BROKER_PARITY_UNVERIFIED"):
        run([tick(1000, 99, 100)], [signal()], status="BROKER_UNVERIFIED_OTHER")


def test_invalid_bid_ask_raises_before_replay():
    with pytest.raises(TickReplayBlocked, match="INVALID_REAL_TICK_FIELDS"):
        tick(1000, 101, 100)


def test_snapshot_adapter_rejects_unclosed_bar():
    event_time = datetime(2026, 11, 11, 10, 0, tzinfo=UTC)
    bar = Candle(event_time - timedelta(minutes=1), 100, 101, 99, 100, 100)
    snap = MarketSnapshot(
        "XAUUSDm", event_time, int(event_time.timestamp() * 1000),
        99, 100, {"M5": TimeframeSnapshot("M5", (bar,))},
    )
    cfg = StrategyConfig(StrategyVersion("fixture_strategy", "v1"), {})
    def evaluator(_snap, _cfg, _clock):
        raise AssertionError("Evaluator must never be invoked with unclosed bar")
    with pytest.raises(TickReplayBlocked, match="LOOKAHEAD_UNCLOSED_BAR"):
        signals_from_frozen_snapshots([ReplayEvent(event_time, snap)], evaluator, cfg)


def test_snapshot_adapter_reuses_real_candidate_contract():
    event_time = datetime(2026, 11, 11, 10, 0, tzinfo=UTC)
    bar = Candle(event_time - timedelta(minutes=5), 100, 101, 99, 100, 100)
    snap = MarketSnapshot(
        "XAUUSDm", event_time, int(event_time.timestamp() * 1000),
        99, 100, {"M5": TimeframeSnapshot("M5", (bar,))},
    )
    cfg = StrategyConfig(StrategyVersion("fixture_strategy", "v1"), {})
    evidence = DecisionEvidence(("FIXTURE",), {})
    def evaluator(snapshot, config, clock):
        c = build_candidate(
            snapshot=snapshot, config=config, side="BUY",
            entry=100, stop_loss=95, take_profit=110,
            generated_at_utc=clock, expires_at_utc=clock+timedelta(minutes=5),
            evidence=evidence, decision_timeframe="M5",
        )
        return StrategyResult(c, None, evidence)
    out = signals_from_frozen_snapshots([ReplayEvent(event_time, snap)], evaluator, cfg)
    assert len(out) == 1
    assert out[0].strategy_config_fingerprint == cfg.fingerprint
    assert out[0].market_snapshot_fingerprint == snap.decision_fingerprint


def test_exness_archive_preflight_blocks_unverified_broker_parity(tmp_path):
    root = tmp_path / "archive"
    p = root/"manifests"
    p.mkdir(parents=True)
    (p/"all_qa_v1.json").write_text(json.dumps({
        "acceptance_status": "STRUCTURAL_QA_ONLY_NOT_TICK_BACKTEST_READY",
        "broker_parity_status": "NOT_VERIFIED",
        "files": [],
    }), encoding="utf-8")
    with pytest.raises(TickReplayBlocked, match="BROKER_PARITY_UNVERIFIED"):
        preflight_exness_archive(root, "XAUUSDm", 1704067200000, 1706745600000)


def test_exness_archive_month_missing_qa_is_blocked_even_for_engineering(tmp_path):
    root = tmp_path / "archive"
    p = root/"manifests"
    p.mkdir(parents=True)
    (p/"all_qa_v1.json").write_text(json.dumps({
        "acceptance_status": "STRUCTURAL_QA_ONLY_NOT_TICK_BACKTEST_READY",
        "broker_parity_status": "NOT_VERIFIED",
        "files": [],
    }), encoding="utf-8")
    with pytest.raises(TickReplayBlocked, match="MONTHLY_QA_OR_PARQUET_MISSING"):
        preflight_exness_archive(root, "BTCUSDm", 1704067200000, 1706745600000, engineering_only=True)

def test_candidate_entry_expiry_is_not_position_time_exit():
    r = run([
        tick(1000, 99, 100), tick(1001, 100, 101),
        tick(1002, 100, 101), tick(1003, 110, 111),
    ], [signal(expiry=1002)])
    assert r.trade_count == 1
    assert r.trades[0].reason == "TARGET"
    assert r.trades[0].close_msc == 1003


def test_unverified_gap_during_flat_period_blocks_full_result():
    r = run([
        tick(1000, 99, 100), tick(8000, 100, 101),
        tick(8001, 110, 111),
    ], [signal(decision=9000)])
    assert r.state == "BLOCKED_DATA_UNVERIFIED_TICK_GAPS"
    assert r.unverified_gap_count == 1

def test_replay_result_preserves_explicit_source_and_cost_fingerprints():
    rows = [tick(1000, 99, 100), tick(1001, 100, 101), tick(1002, 110, 111)]
    first = run(rows, [signal()])
    second = run(rows, [signal()], contract=broker(
        commission_account_per_lot_per_side=Decimal("0.05"),
    ))
    assert first.source_status == "STRUCTURAL_QA_RESEARCH_ONLY"
    assert first.broker_assumptions_fingerprint != second.broker_assumptions_fingerprint
    assert first.trace_fingerprint != second.trace_fingerprint
    assert len(first.replay_policy_fingerprint) == 64

def test_take_profit_limit_never_fills_worse_than_limit():
    settings=policy(slippage_u6=500_000)
    r=run([
        tick(1000, 99, 100), tick(1001, 100, 101),
        tick(1002, 110, 111),
    ],[signal()],settings=settings)
    assert r.trades[0].reason=="TARGET"
    assert r.trades[0].exit_u6==110*S
    assert r.trades[0].entry_u6==101*S+500_000

def test_regime_comparison_refuses_ungrounded_router_allowance():
    samples = [tick(1000, 99, 100), tick(1001, 100, 101), tick(1002, 110, 111)]
    with pytest.raises(TickReplayBlocked, match="BLOCKED_HISTORICAL_REGIME_EVIDENCE"):
        run(samples, [signal(allowed=True)], arm=True)


def test_regime_comparison_refuses_future_router_evidence():
    samples = [tick(1000, 99, 100), tick(1001, 100, 101)]
    sig = signal(allowed=False)
    from dataclasses import replace
    future = replace(sig, regime_decided_msc=sig.decision_msc + 1)
    with pytest.raises(TickReplayBlocked, match="BLOCKED_HISTORICAL_REGIME_EVIDENCE"):
        run(samples, [future], arm=True)
