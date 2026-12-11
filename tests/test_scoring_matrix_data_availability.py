"""Research scoring warm-up regressions, 2026-11-07 17:15."""
from datetime import datetime, timedelta, timezone

import pytest

from forex_ai.market.scoring_matrix import evaluate_scoring_matrix
from forex_ai.strategy.contracts import Candle


def _bars(count):
    start = datetime(2026, 1, 1, tzinfo=timezone.utc)
    return [
        Candle(start + timedelta(minutes=15 * i), 100, 102, 98, 100, 1000)
        for i in range(count)
    ]


@pytest.mark.parametrize("count,rsi_available,macd_available", [
    (29, False, False), (46, False, False), (51, False, False),
    (53, False, False), (54, True, False), (74, True, False),
    (75, True, True), (76, True, True),
])
def test_divergence_availability_is_not_neutral(count, rsi_available, macd_available):
    result = evaluate_scoring_matrix(_bars(count), "BUY", 100, 4, threshold=0)
    availability = result.details["data_availability"]
    assert availability["rsi_divergence"]["available"] is rsi_available
    assert availability["macd_divergence"]["available"] is macd_available
    assert availability["rsi_divergence"]["required_bars"] == 54
    assert availability["macd_divergence"]["required_bars"] == 75
    assert result.details["data_complete"] is (rsi_available and macd_available)
    if not macd_available:
        assert result.action not in {"CONFIRMED_BUY", "CONFIRMED_SELL"}
    else:
        assert availability["rsi_divergence"]["reason"] == "NO_DIVERGENCE"
        assert availability["macd_divergence"]["reason"] == "NO_DIVERGENCE"


def test_complete_history_is_not_replaced_by_future_bars():
    prefix = _bars(75)
    before = evaluate_scoring_matrix(prefix, "BUY", 100, 4)
    future = _bars(76)
    future[-1] = Candle(future[-1].time_utc, 100, 10000, 1, 9999, 1000000)
    after = evaluate_scoring_matrix(future[:75], "BUY", 100, 4)
    assert before == after
