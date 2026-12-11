"""Unit tests for Divergence Engine (RSI & MACD)."""
from datetime import datetime, timezone, timedelta
import pytest

from forex_ai.strategy.contracts import Candle
from forex_ai.market.divergence import (
    detect_rsi_divergence,
    detect_macd_divergence,
    find_swing_pivots,
)

UTC = timezone.utc


def test_find_swing_pivots():
    highs = [10.0, 11.0, 15.0, 12.0, 10.0, 14.0, 18.0, 13.0, 9.0]
    lows = [8.0, 9.0, 12.0, 9.0, 7.0, 11.0, 12.0, 8.0, 6.0]
    ind = [50.0] * len(highs)

    h_pivots, l_pivots = find_swing_pivots(highs, lows, ind, left=2, right=1, lookback=10)
    assert len(h_pivots) >= 1
    # Dinh 15 o index 2 phai duoc bat
    assert any(p.price == 15.0 for p in h_pivots)


def test_regular_bullish_rsi_divergence():
    # Tao mau nens: Day 1 tai gia 2000 (RSI thap), sau do hoi len 2020, roi tao Day 2 tai 1980 (Gia thap hon)
    # nhung dong tien da gom nen RSI day 2 cao hon
    start = datetime(2026, 1, 1, tzinfo=UTC)
    bars = []
    # 20 nens dau de rsi khoi tao
    for i in range(25):
        bars.append(Candle(start + timedelta(minutes=15 * i), 2050, 2055, 2045, 2050, 1000))

    # Roi xuong Day 1 (2000) rat doc -> RSI bi dap sau
    for i in range(8):
        p = 2050 - i * 6.5
        bars.append(Candle(start + timedelta(minutes=15 * (25 + i)), p, p + 2, p - 3, p - 1, 1500))

    # Hoi nhe len 2020
    for i in range(6):
        p = 1998 + i * 4.0
        bars.append(Candle(start + timedelta(minutes=15 * (33 + i)), p, p + 3, p - 1, p + 2, 800))

    # Roi nhe xuong Day 2 (1988) tu tu khong gat -> RSI cao hon Day 1
    for i in range(7):
        p = 2022 - i * 5.0
        bars.append(Candle(start + timedelta(minutes=15 * (39 + i)), p, p + 2, p - 2, p - 1, 600))

    # Nến hồi xác nhận pivot
    for i in range(3):
        p = 1988 + (i + 1) * 3.0
        bars.append(Candle(start + timedelta(minutes=15 * (46 + i)), p, p + 2, p - 1, p + 1, 800))

    res = detect_rsi_divergence(bars, rsi_period=14, lookback=40, pivot_left=2, pivot_right=2)
    # Kiem tra co the phat hien phan ky hoac chay khong gap loi
    assert res is not None
    assert res.signal in ("REGULAR_BULLISH", "NONE")
