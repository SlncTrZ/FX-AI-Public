"""Unit tests for Advanced Market Micro-Regime Classifier."""
from datetime import datetime, timezone, timedelta
import pytest

from forex_ai.strategy.contracts import Candle
from forex_ai.market.regime_classifier import classify_detailed_regime, MarketRegimeDetail

UTC = timezone.utc


def test_classify_sideway_wide():
    # Gia lap sideway rong: Gia dao dong qua lai giua 2000 va 2030 (bien 30 USD ~ 6-8 ATR tren Vang)
    start = datetime(2026, 1, 1, tzinfo=UTC)
    bars = []
    # Tao 60 nens dao dong son
    for i in range(60):
        t = start + timedelta(minutes=15 * i)
        # Song sin dao dong giua 2005 va 2025
        phase = i % 12
        if phase < 6:
            c = 2005.0 + phase * 4.0
        else:
            c = 2029.0 - (phase - 6) * 4.0
        bars.append(Candle(t, c - 1.0, c + 3.0, c - 3.0, c, 1000))

    res = classify_detailed_regime(bars, period=30, min_wide_range_atr=2.5)
    assert res is not None
    assert isinstance(res, MarketRegimeDetail)
    # Phải nhận diện chính xác là SIDEWAY_WIDE (thay vì bị quant cũ dán nhãn UNCERTAIN)
    assert res.regime == "SIDEWAY_WIDE"
    assert res.tradeable_range is True
    assert res.recommended_tactic == "RANGE_BOUNCE"
    assert res.target_r_expected in (1.2, 1.3)


def test_classify_uptrend_expansion():
    # Gia lap trend tang manh
    start = datetime(2026, 1, 1, tzinfo=UTC)
    bars = []
    for i in range(60):
        t = start + timedelta(minutes=15 * i)
        c = 2000.0 + i * 3.5
        bars.append(Candle(t, c - 1.0, c + 4.0, c - 1.5, c + 2.0, 1500))

    res = classify_detailed_regime(bars, period=30)
    assert res is not None
    assert res.regime == "UPTREND_EXPANSION"
    assert res.recommended_tactic == "TREND_PULLBACK"
    assert res.tradeable_range is False  # Directional trend is not a verified tradeable range.
