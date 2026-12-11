"""Unit tests for Volume Profile and Point of Control (POC) acceptance gates."""
import pytest
from datetime import datetime, timezone, timedelta
from forex_ai.strategy.contracts import Candle
from forex_ai.market.volume_profile import calculate_volume_profile, validate_poc_acceptance

UTC = timezone.utc

def test_volume_profile_poc_calculation():
    # Tao 20 nens gia lap voi volume tap trung o muc 2000.0
    start = datetime(2026, 1, 1, 0, 0, tzinfo=UTC)
    candles = []
    for i in range(20):
        t = start + timedelta(minutes=15 * i)
        # Nến bình thường quanh 2000
        candles.append(Candle(t, 1999.0, 2001.0, 1998.0, 2000.0, 1000))
    # 2 nến râu đẩy lên 2020 nhưng volume rất nhỏ
    t1 = start + timedelta(minutes=15 * 20)
    t2 = start + timedelta(minutes=15 * 21)
    candles.append(Candle(t1, 2005.0, 2018.0, 2004.0, 2015.0, 50))
    candles.append(Candle(t2, 2015.0, 2020.0, 2014.0, 2018.0, 50))

    vp = calculate_volume_profile(candles, num_bins=50)
    assert vp is not None
    # POC phai nam quanh vung 2000 (noi co 20,000 volume tap trung)
    assert 1998.0 <= vp.poc <= 2002.0
    assert vp.val <= vp.poc <= vp.vah
    assert vp.total_volume > 20000
    assert vp.skew < 0 # POC lech ve phia duoi range do volume don o 2000

def test_validate_poc_acceptance_detects_bull_trap():
    start = datetime(2026, 1, 1, 0, 0, tzinfo=UTC)
    candles = []
    for i in range(30):
        t = start + timedelta(minutes=15 * i)
        candles.append(Candle(t, 2000.0, 2002.0, 1999.0, 2001.0, 1000))
    # Đẩy lên 2015
    candles.append(Candle(start + timedelta(minutes=15*31), 2005.0, 2015.0, 2004.0, 2014.0, 100))
    vp = calculate_volume_profile(candles, num_bins=50)
    assert vp is not None

    # Mua tai 2014 khi POC o 2001 va ATR chi la 2.0 -> Bull trap
    accepted, reason, details = validate_poc_acceptance("BUY", 2014.0, vp, atr_val=2.0)
    assert not accepted
    assert reason == "BULL_TRAP_POC_LAGGING_BELOW"

def test_validate_poc_acceptance_accepts_valid_pullback():
    start = datetime(2026, 1, 1, 0, 0, tzinfo=UTC)
    candles = []
    for i in range(30):
        t = start + timedelta(minutes=15 * i)
        candles.append(Candle(t, 2000.0, 2002.0, 1999.0, 2001.0, 1000))
    vp = calculate_volume_profile(candles, num_bins=50)
    assert vp is not None

    # Mua tai 2001.5 (ngay tai POC / Value Area)
    accepted, reason, details = validate_poc_acceptance("BUY", 2001.5, vp, atr_val=2.0)
    assert accepted
    assert reason == "POC_BUY_ACCEPTED"
