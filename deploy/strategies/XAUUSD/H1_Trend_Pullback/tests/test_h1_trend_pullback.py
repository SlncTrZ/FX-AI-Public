"""Verify the sealed evaluator denies a mismatched decision clock."""
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

from forex_ai.strategy.config import bundled_strategy_snapshot
from forex_ai.strategy.contracts import MarketSnapshot
from forex_ai.strategy.v3.registry import REGISTRY


def test_wrong_timeframe_does_not_emit_candidate():
    strategy_id = "xauusd_h1_trend_pullback"
    config = bundled_strategy_snapshot().config_for(strategy_id)
    package = REGISTRY.bound_package(config)
    assert package.descriptor.directory == Path(__file__).resolve().parents[1]
    now = datetime(2026, 1, 1, tzinfo=UTC)
    market = MarketSnapshot("XAUUSD", now, int(now.timestamp() * 1000), 2400.0, 2400.1, {})
    bad = replace(config, parameters={**config.parameters, "decision_timeframe": "M5"})
    result = package.plugin().evaluate(market, bad, now)
    assert result.candidate is None and result.no_setup_reason_codes == ("PACKAGE_BINDING_MISMATCH",)
