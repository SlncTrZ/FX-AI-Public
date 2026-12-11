"""Unit tests for Confluence Scoring Matrix."""
from datetime import datetime, timezone, timedelta
import pytest

from forex_ai.strategy.contracts import Candle
from forex_ai.market.scoring_matrix import evaluate_scoring_matrix, ScoringMatrixResult

UTC = timezone.utc


def test_scoring_matrix_bull_trap_veto():
    # Gia lap bull trap: Gia vuot VAH nhung POC tut o day
    start = datetime(2026, 1, 1, tzinfo=UTC)
    bars = []
    for i in range(40):
        t = start + timedelta(minutes=15 * i)
        # Nến bình thường quanh 2000
        bars.append(Candle(t, 2000.0, 2002.0, 1999.0, 2001.0, 1000))
    # Đẩy vọt lên 2025 volume thấp
    bars.append(Candle(start + timedelta(minutes=15 * 40), 2005.0, 2025.0, 2004.0, 2024.0, 50))

    res = evaluate_scoring_matrix(bars, entry_side="BUY", entry_price=2024.0, atr_val=2.0)
    assert isinstance(res, ScoringMatrixResult)
    assert res.veto is True
    assert res.action == "VETOED_TRAP"
    assert res.veto_reason == "BULL_TRAP_POC_LAGGING_BELOW"


def test_scoring_matrix_strong_uptrend_confirmed():
    # 50 nến tăng đều đặn, volume tăng, ADX mạnh
    start = datetime(2026, 1, 1, tzinfo=UTC)
    bars = []
    for i in range(50):
        t = start + timedelta(minutes=15 * i)
        base = 2000.0 + i * 4.0
        bars.append(Candle(t, base, base + 5.0, base - 1.0, base + 4.0, 1000 + i * 50))

    latest_close = bars[-1].close
    res = evaluate_scoring_matrix(bars, entry_side="BUY", entry_price=latest_close, atr_val=4.0)
    assert isinstance(res, ScoringMatrixResult)
    assert res.veto is False
    assert res.total_score > 0.0
    assert "volume_profile" in res.component_scores
    assert "divergence" in res.component_scores
    assert "adx_dmi" in res.component_scores


def test_scoring_matrix_sideway_wide_bounce():
    # 50 nến dao động sideway rộng từ 2000 đến 2030 (bien 30 USD)
    start = datetime(2026, 1, 1, tzinfo=UTC)
    bars = []
    for i in range(50):
        t = start + timedelta(minutes=15 * i)
        phase = i % 10
        c = 2005.0 + phase * 2.5 if phase < 5 else 2027.5 - (phase - 5) * 2.5
        bars.append(Candle(t, c - 1.0, c + 2.0, c - 2.0, c, 1000))

    # Mua tại vùng đáy hộp (2006.0)
    res = evaluate_scoring_matrix(bars, entry_side="BUY", entry_price=2006.0, atr_val=3.0)
    assert isinstance(res, ScoringMatrixResult)
    assert res.regime == "SIDEWAY_WIDE"
    # Target R cho sideway rộng là ăn nhỏ theo chỉ đạo của Anh Định (1.2R - 1.4R)
    assert res.target_r in (1.2, 1.3)
    assert res.details.get("range_bonus") == 0.20
