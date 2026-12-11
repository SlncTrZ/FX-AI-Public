"""Tests for Strategy V3 Core: Base, Registry, Session, and History Aggregator."""
from __future__ import annotations

from datetime import datetime, time, timedelta, timezone
from pydantic import BaseModel, Field
import pytest

from forex_ai.strategy.contracts import Candle, MarketSnapshot, StrategyConfig, StrategyResult
from forex_ai.strategy.v3 import (
    BaseStrategy,
    PluginMetadata,
    StrategyRegistry,
    StrategyRegistryError,
    register_strategy,
    is_session_open,
    HistoryRequirement,
    aggregate_history_requirements,
    slice_closed_bars,
    CompositeIndicatorCache,
)

UTC = timezone.utc


class MockParams(BaseModel):
    decision_timeframe: str = "M15"
    multiplier: float = Field(default=3.0, ge=1.0)


@register_strategy(
    strategy_id="test_gold_breakout",
    version="3.0.0",
    parameter_model=MockParams,
    symbols=("XAUUSD",),
    description="Test strategy plugin",
)
class MockGoldBreakout(BaseStrategy):
    def history_requirements(self, params: MockParams) -> dict[str, int]:
        return {params.decision_timeframe: 100}

    def evaluate(self, snapshot: MarketSnapshot, config: StrategyConfig, now_utc: datetime) -> StrategyResult:
        return StrategyResult.no_setup("TEST_EVAL")


def test_base_strategy_decorator_and_metadata():
    assert hasattr(MockGoldBreakout, "metadata")
    meta: PluginMetadata = MockGoldBreakout.metadata
    assert meta.strategy_id == "test_gold_breakout"
    assert meta.version == "3.0.0"
    assert meta.symbols == ("XAUUSD",)
    assert meta.parameter_model is MockParams


def test_registry_registration_and_lookup():
    reg = StrategyRegistry()
    reg.register(MockGoldBreakout)

    plugin = reg.get_plugin("test_gold_breakout")
    assert plugin is MockGoldBreakout
    assert reg.get_metadata("test_gold_breakout").version == "3.0.0"

    # Parameter validation
    validated = reg.validate_parameters("test_gold_breakout", {"multiplier": 4.5})
    assert isinstance(validated, MockParams)
    assert validated.multiplier == 4.5

    # Parameter validation failure
    with pytest.raises(StrategyRegistryError, match="INVALID_STRATEGY_PARAMETERS"):
        reg.validate_parameters("test_gold_breakout", {"multiplier": 0.5})  # ge=1.0


def test_registry_duplicate_registration_rejection():
    reg = StrategyRegistry()
    reg.register(MockGoldBreakout)

    # Attempt to register duplicate with different class
    class DuplicateBreakout(BaseStrategy):
        def history_requirements(self, params): return {}
        def evaluate(self, snapshot, config, now_utc): return StrategyResult.no_setup("DUP")

    setattr(DuplicateBreakout, "metadata", MockGoldBreakout.metadata)
    with pytest.raises(StrategyRegistryError, match="STRATEGY_DUPLICATE_REGISTRATION"):
        reg.register(DuplicateBreakout)


def test_session_evaluator_iana_timezone_and_windows():
    # London time: Winter UTC+0, Summer UTC+1
    # Test on a Wednesday at 09:30 UTC
    # 2026-11-18 is a Wednesday
    wed_0930_utc = datetime(2026, 11, 18, 9, 30, tzinfo=UTC)
    session_london = {
        "timezone": "Europe/London",
        "days": ["mon", "wed", "fri"],
        "windows": [{"start": "08:00", "end": "11:30"}],
    }

    # Wednesday 09:30 is inside window
    open_ok, meta = is_session_open(wed_0930_utc, session_london, "XAUUSD")
    assert open_ok is True
    assert meta["day"] == "wed"

    # Tuesday at 09:30 is outside allowed days
    tue_0930_utc = datetime(2026, 11, 17, 9, 30, tzinfo=UTC)
    open_tue, meta_tue = is_session_open(tue_0930_utc, session_london, "XAUUSD")
    assert open_tue is False
    assert meta_tue["reason"] == "OUTSIDE_SESSION_DAY"

    # Wednesday at 14:00 is outside window
    wed_1400_utc = datetime(2026, 11, 18, 14, 0, tzinfo=UTC)
    open_late, meta_late = is_session_open(wed_1400_utc, session_london, "XAUUSD")
    assert open_late is False
    assert meta_late["reason"] == "OUTSIDE_SESSION_WINDOW"


def test_session_evaluator_overnight_window():
    # Window from 22:00 to 02:00
    session_overnight = {
        "timezone": "UTC",
        "days": ["mon", "tue", "wed", "thu"],
        "windows": [{"start": "22:00", "end": "02:00"}],
    }

    # Mon 23:00 -> in window
    mon_2300 = datetime(2026, 11, 16, 23, 0, tzinfo=UTC)
    assert is_session_open(mon_2300, session_overnight, "EURUSD")[0] is True

    # Tue 01:30 -> in window (morning part of Mon night)
    tue_0130 = datetime(2026, 11, 17, 1, 30, tzinfo=UTC)
    assert is_session_open(tue_0130, session_overnight, "EURUSD")[0] is True

    # Tue 03:00 -> outside window
    tue_0300 = datetime(2026, 11, 17, 3, 0, tzinfo=UTC)
    assert is_session_open(tue_0300, session_overnight, "EURUSD")[0] is False


def test_history_aggregation_and_slicing():
    reqs = [
        HistoryRequirement("inst_1", "XAUUSD", "M15", 100),
        HistoryRequirement("inst_2", "XAUUSD", "M15", 250),
        HistoryRequirement("inst_3", "BTCUSD", "H1", 50),
    ]
    grouped = aggregate_history_requirements(reqs)
    assert grouped[("XAUUSD", "M15")] == 250
    assert grouped[("BTCUSD", "H1")] == 50

    # Slicing
    now = datetime(2026, 11, 14, 12, 0, tzinfo=UTC)
    bars = [Candle(now + timedelta(minutes=i), open=100, high=105, low=95, close=100) for i in range(100)]
    sliced = slice_closed_bars(bars, 20)
    assert len(sliced) == 20
    assert sliced[-1] == bars[-1]

    with pytest.raises(ValueError, match="INSUFFICIENT_HISTORY_BARS"):
        slice_closed_bars(bars, 150)


def test_composite_indicator_cache():
    cache = CompositeIndicatorCache()
    now = datetime(2026, 11, 14, 12, 0, tzinfo=UTC)
    bars = [Candle(now + timedelta(minutes=i), open=100 + i, high=105 + i, low=95 + i, close=100 + i) for i in range(50)]

    computations = 0

    def calculate_dummy():
        nonlocal computations
        computations += 1
        return sum(b.close for b in bars) / len(bars)

    # First call: computes
    res1 = cache.get_or_compute(bars, "dummy_avg", "1.0", calculate_dummy, period=50)
    assert computations == 1

    # Second call with same bars and params: hits cache
    res2 = cache.get_or_compute(bars, "dummy_avg", "1.0", calculate_dummy, period=50)
    assert computations == 1
    assert res1 == res2

    # Call with different params (period=20): re-computes
    cache.get_or_compute(bars, "dummy_avg", "1.0", calculate_dummy, period=20)
    assert computations == 2
