"""Volume Profile & Order Flow Analytics for Forex-AI.
Calculates Point of Control (POC), Value Area (VAH/VAL), and Volume Acceptance Gates.
Wing: market | Topic: volume_profile | Updated: 2026-11-05
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Sequence
import numpy as np

from forex_ai.strategy.contracts import Candle


@dataclass(frozen=True)
class VolumeProfile:
    poc: float               # Point of Control (Mức giá tập trung khối lượng lớn nhất)
    vah: float               # Value Area High (Biên trên vùng giá trị 70%)
    val: float               # Value Area Low (Biên dưới vùng giá trị 70%)
    total_volume: float      # Tổng khối lượng trong phiên/chu kỳ
    poc_volume: float        # Khối lượng tại mức POC
    value_area_volume: float # Khối lượng tích lũy trong Value Area
    skew: float              # Độ lệch phân bổ volume (-1.0: lệch đáy, +1.0: lệch đỉnh)


def calculate_volume_profile(
    bars: Sequence[Candle],
    num_bins: int = 50,
    value_area_pct: float = 0.70,
) -> VolumeProfile | None:
    """Tính toán Hồ sơ Khối lượng (Volume Profile) từ chuỗi nến OHLCV."""
    if not bars or len(bars) < 5:
        return None

    lows = [b.low for b in bars]
    highs = [b.high for b in bars]
    min_p = min(lows)
    max_p = max(highs)

    if max_p <= min_p:
        return None

    bins = np.linspace(min_p, max_p, num_bins + 1)
    bin_centers = (bins[:-1] + bins[1:]) / 2.0
    profile = np.zeros(num_bins)
    bin_width = bins[1] - bins[0]

    for b in bars:
        b_low, b_high, vol = b.low, b.high, float(b.volume)
        span = b_high - b_low
        if span <= 0:
            idx = int(np.clip((b_low - min_p) / bin_width, 0, num_bins - 1))
            profile[idx] += vol
        else:
            start_bin = int(np.clip((b_low - min_p) / bin_width, 0, num_bins - 1))
            end_bin = int(np.clip((b_high - min_p) / bin_width, 0, num_bins - 1))
            n_covered = end_bin - start_bin + 1
            profile[start_bin : end_bin + 1] += vol / n_covered

    poc_idx = int(np.argmax(profile))
    poc_price = float(bin_centers[poc_idx])
    poc_vol = float(profile[poc_idx])
    total_vol = float(np.sum(profile))

    if total_vol <= 0:
        return None

    # Xác định Value Area (70% Volume bao quanh POC)
    target_vol = total_vol * value_area_pct
    accum_vol = poc_vol
    up_idx = poc_idx
    down_idx = poc_idx

    while accum_vol < target_vol and (up_idx < num_bins - 1 or down_idx > 0):
        next_up = profile[up_idx + 1] if up_idx < num_bins - 1 else 0.0
        next_down = profile[down_idx - 1] if down_idx > 0 else 0.0

        if next_up >= next_down and up_idx < num_bins - 1:
            up_idx += 1
            accum_vol += next_up
        elif down_idx > 0:
            down_idx -= 1
            accum_vol += next_down
        elif up_idx < num_bins - 1:
            up_idx += 1
            accum_vol += next_up
        else:
            break

    val_price = float(bin_centers[down_idx])
    vah_price = float(bin_centers[up_idx])

    # Tính độ lệch Skew của POC so với Range
    range_span = max_p - min_p
    mid_price = (max_p + min_p) / 2.0
    skew = float((poc_price - mid_price) / (range_span / 2.0)) if range_span > 0 else 0.0

    return VolumeProfile(
        poc=round(poc_price, 3),
        vah=round(vah_price, 3),
        val=round(val_price, 3),
        total_volume=round(total_vol, 1),
        poc_volume=round(poc_vol, 1),
        value_area_volume=round(accum_vol, 1),
        skew=round(skew, 2),
    )


def validate_poc_acceptance(
    side: str,
    entry_price: float,
    vp: VolumeProfile,
    atr_val: float,
) -> tuple[bool, str, dict[str, float]]:
    """Kiểm tra điều kiện chấp nhận thanh khoản (Volume Acceptance Gate) để chống bẫy nến lừa.
    
    Quy tắc phát hiện bẫy:
    1. Bẫy BUY (Bull Trap / Whipsaw):
       - Giá vào lệnh BUY nằm ở vùng rìa trên (gần hoặc vượt VAH), nhưng POC vẫn kẹt ở vùng đáy (skew < -0.20)
         và khoảng cách từ Entry tới POC quá xa (> 2.0 * ATR).
       - Đây là hiện tượng 'Cạn Cầu' (No Demand): Phe bán tổ chức đang dùng vùng giá cao để xả hàng về POC!
    2. Bẫy SELL (Bear Trap):
       - Giá vào lệnh SELL nằm ở vùng đáy (dưới VAL), nhưng POC kẹt ở đỉnh (skew > +0.20).
    """
    details = {
        "poc": vp.poc,
        "vah": vp.vah,
        "val": vp.val,
        "skew": vp.skew,
        "dist_to_poc": abs(entry_price - vp.poc),
    }

    if side == "BUY":
        # Bẫy mua đỉnh VAH khi POC không dịch chuyển lên (Chưa có Volume Acceptance)
        if entry_price >= vp.vah and vp.skew < -0.15 and (entry_price - vp.poc) > 2.0 * atr_val:
            return False, "BULL_TRAP_POC_LAGGING_BELOW", details
        # Bẫy mua ngược khi giá nằm dưới VAL
        if entry_price < vp.val and vp.skew > 0.20:
            return False, "BUY_BELOW_VALUE_AREA_DOWNTREND", details
        return True, "POC_BUY_ACCEPTED", details

    elif side == "SELL":
        # Bẫy bán đáy VAL khi POC kẹt ở đỉnh
        if entry_price <= vp.val and vp.skew > 0.15 and (vp.poc - entry_price) > 2.0 * atr_val:
            return False, "BEAR_TRAP_POC_LAGGING_ABOVE", details
        # Bẫy bán ngược khi giá nằm trên VAH trong uptrend
        if entry_price > vp.vah and vp.skew < -0.20:
            return False, "SELL_ABOVE_VALUE_AREA_UPTREND", details
        return True, "POC_SELL_ACCEPTED", details

    return True, "POC_NEUTRAL", details
