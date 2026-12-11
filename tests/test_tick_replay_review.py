"""Synthetic causal/accounting regressions; not historical performance evidence."""
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest

from forex_ai.research.replay import ReplayEvent
from forex_ai.research.tick_replay import TickReplayBlocked, signals_from_frozen_snapshots
from forex_ai.strategy.contracts import (
    Candle, DecisionEvidence, MarketSnapshot, StrategyConfig, StrategyResult,
    StrategyVersion, TimeframeSnapshot, build_candidate,
)
from test_tick_replay_v1 import broker, policy, run, signal, tick
from test_tick_replay_dataset_v4 import fixture_archive
from forex_ai.research.tick_replay_dataset import preflight_exness_archive


def test_backdated_candidate_cannot_fill_before_assessment():
    clock = datetime(2026, 11, 11, 10, 0, 1, tzinfo=timezone.utc)
    captured = clock - timedelta(seconds=1)
    bar = Candle(captured - timedelta(minutes=5), 100, 101, 99, 100, 100)
    snapshot = MarketSnapshot(
        "XAUUSDm", captured, int(captured.timestamp() * 1000),
        99, 100, {"M5": TimeframeSnapshot("M5", (bar,))},
    )
    config = StrategyConfig(StrategyVersion("fixture_strategy", "v1"), {})
    evidence = DecisionEvidence(("SYNTHETIC",), {})

    def evaluator(snap, cfg, _clock):
        candidate = build_candidate(
            snapshot=snap, config=cfg, side="BUY", entry=100,
            stop_loss=95, take_profit=110, generated_at_utc=captured,
            expires_at_utc=clock + timedelta(minutes=5),
            evidence=evidence, decision_timeframe="M5",
        )
        return StrategyResult(candidate, None, evidence)

    with pytest.raises(TickReplayBlocked, match="CANDIDATE_LINEAGE_OR_CLOCK_MISMATCH"):
        signals_from_frozen_snapshots([ReplayEvent(clock, snapshot)], evaluator, config)


@pytest.mark.parametrize("side,stop,target,bid,ask", [
    ("BUY", 95, 110, 100, 101), ("SELL", 105, 90, 99, 100),
])
def test_terminal_entry_drawdown_includes_spread_and_open_commission(side, stop, target, bid, ask):
    result = run([tick(1001, bid, ask)], [signal(side, stop=stop, target=target)])
    lots = (Decimal("1000") - Decimal(result.final_cash_account)) / Decimal("0.01")
    expected_equity = Decimal(result.final_cash_account) - lots
    assert Decimal(result.max_floating_drawdown_fraction) == (Decimal("1000") - expected_equity) / Decimal("1000")
    assert result.unresolved_candidate == "c1"


@pytest.mark.parametrize("side,stop,target,exit_bid,exit_ask", [
    ("BUY", 95, 110, 95, 96), ("SELL", 105, 90, 104, 105),
])
def test_stop_at_trigger_including_configured_slippage_respects_budget(side, stop, target, exit_bid, exit_ask):
    result = run(
        [tick(1001, 100, 101), tick(1002, exit_bid, exit_ask)],
        [signal(side, stop=stop, target=target)],
        settings=policy(slippage_u6=500_000),
    )
    assert result.trade_count == 1
    assert Decimal(result.trades[0].net_account) >= Decimal("-10")


@pytest.mark.parametrize("margin,commission", [("602.4", "0.01"), ("602", "0")])
def test_margin_admission_uses_post_entry_marked_equity(margin, commission):
    result = run(
        [tick(1001, 100, 101)], [signal()],
        contract=broker(margin_account_per_lot=Decimal(margin),
                        commission_account_per_lot_per_side=Decimal(commission)),
    )
    assert result.rejected == (("c1", "INSUFFICIENT_MARGIN"),)
    assert result.final_cash_account == "1000"
    assert result.unresolved_candidate is None


def test_archive_accepts_external_posix_manifest_path_on_every_os(tmp_path):
    import json
    base, start, end = fixture_archive(tmp_path, blocked=False)
    qa = base / "qa/monthly-v1/BTCUSDm/2025/08.json"
    manifest = json.loads(qa.read_text())
    manifest["stored_parquet_relpath"] = "parquet-v1/BTCUSDm/2025/08.parquet"
    qa.write_text(json.dumps(manifest))
    assert len(preflight_exness_archive(base, "BTCUSDm", start, end, engineering_only=True)) == 1
