"""Unit tests for extended indicators: MFI, MACD, Parabolic SAR."""
from datetime import datetime, timezone, timedelta
import pytest

from forex_ai.strategy.contracts import Candle
from forex_ai.market.indicators import (
    mfi,
    macd,
    parabolic_sar,
    MACDValue,
    ParabolicSARValue,
)

UTC = timezone.utc


def test_mfi_calculation():
    # 20 nến tăng giá và tăng volume -> MFI phải rất cao (> 70)
    start = datetime(2026, 1, 1, tzinfo=UTC)
    bars = []
    for i in range(20):
        t = start + timedelta(minutes=15 * i)
        base = 2000.0 + i * 5.0
        bars.append(Candle(t, base, base + 4.0, base - 1.0, base + 3.0, 1000 + i * 100))

    val = mfi(bars, period=14)
    assert val is not None
    assert val > 70.0

    # Test insufficient bars
    assert mfi(bars[:10], period=14) is None


def test_macd_calculation():
    # Chuỗi giá tăng mạnh
    prices = [100.0 + i * 2.0 for i in range(50)]
    res = macd(prices, fast=12, slow=26, signal=9)
    assert res is not None
    assert isinstance(res, MACDValue)
    # Trong chuỗi tăng mạnh: fast EMA > slow EMA -> MACD line > 0
    assert res.macd > 0.0
    assert res.signal > 0.0

    # Test insufficient prices
    assert macd(prices[:20], fast=12, slow=26, signal=9) is None


def test_parabolic_sar():
    start = datetime(2026, 1, 1, tzinfo=UTC)
    # Uptrend
    bars = []
    for i in range(25):
        t = start + timedelta(minutes=15 * i)
        base = 2000.0 + i * 3.0
        bars.append(Candle(t, base, base + 5.0, base - 1.0, base + 4.0, 1000))

    res = parabolic_sar(bars)
    assert res is not None
    assert isinstance(res, ParabolicSARValue)
    assert res.trend == "BULLISH"
    # SAR trong uptrend phải nằm dưới giá thấp nhất của các nến gần nhất
    assert res.sar < bars[-1].close
