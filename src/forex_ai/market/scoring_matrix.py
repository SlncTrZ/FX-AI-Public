"""Confluence Scoring Matrix for Forex-AI (XAUUSD & BTCUSD).
Evaluates eight weighted components; their independence is not established.
Volume Profile, RSI/MACD divergence, Supertrend, Stochastic, MFI,
ADX/DMI, CCI and Parabolic SAR. Missing divergence history is not neutral.
Wing: market | Topic: scoring_matrix | Updated: 2026-11-07 17:15
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Sequence, Any, Mapping

from forex_ai.strategy.contracts import Candle
from forex_ai.market.indicators import (
    OHLCV,
    cci,
    dmi_adx,
    mfi,
    parabolic_sar,
    stochastic,
    supertrend,
)
from forex_ai.market.volume_profile import (
    calculate_volume_profile,
    validate_poc_acceptance,
)
from forex_ai.market.divergence import (
    detect_rsi_divergence,
    detect_macd_divergence,
)
from forex_ai.market.regime_classifier import (
    classify_detailed_regime,
    MarketRegimeDetail,
)

RSI_PERIOD = 14
MACD_FAST = 12
MACD_SLOW = 26
MACD_SIGNAL = 9
DIVERGENCE_LOOKBACK = 40
SCORING_MIN_BARS = max(
    RSI_PERIOD + DIVERGENCE_LOOKBACK,
    MACD_SLOW + MACD_SIGNAL + DIVERGENCE_LOOKBACK,
)


@dataclass(frozen=True)
class ScoringMatrixResult:
    total_score: float  # -1.0 to +1.0
    action: str  # "CONFIRMED_BUY" | "CONFIRMED_SELL" | "FILTERED_DEAD_ZONE" | "VETOED_TRAP"
    component_scores: dict[str, float]
    veto: bool
    veto_reason: str | None
    regime: str  # "SIDEWAY_WIDE" | "UPTREND_EXPANSION" | "DOWNTREND_EXPANSION" etc.
    target_r: float  # Dynamic target R (e.g. 1.2R - 1.4R for sideway wide)
    details: Mapping[str, Any] = field(default_factory=dict)


def evaluate_scoring_matrix(
    bars: Sequence[Any],
    entry_side: str,  # "BUY" | "SELL"
    entry_price: float,
    atr_val: float,
    threshold: float = 0.65,
) -> ScoringMatrixResult:
    """Score closed as-of input; caller owns bar availability and execution."""
    rsi_div = detect_rsi_divergence(bars, rsi_period=RSI_PERIOD, lookback=DIVERGENCE_LOOKBACK)
    macd_div = detect_macd_divergence(
        bars, fast=MACD_FAST, slow=MACD_SLOW, signal=MACD_SIGNAL,
        lookback=DIVERGENCE_LOOKBACK,
    )
    data_availability = {
        name: {
            "available": result.details.get("reason") != "INSUFFICIENT_BARS",
            "required_bars": required,
            "observed_bars": len(bars),
            "reason": result.details.get("reason", result.signal),
        }
        for name, result, required in (
            ("rsi_divergence", rsi_div, RSI_PERIOD + DIVERGENCE_LOOKBACK),
            ("macd_divergence", macd_div, MACD_SLOW + MACD_SIGNAL + DIVERGENCE_LOOKBACK),
        )
    }
    data_complete = all(item["available"] for item in data_availability.values())
    if len(bars) < 30:
        return ScoringMatrixResult(
            total_score=0.0,
            action="FILTERED_DATA_UNAVAILABLE",
            component_scores={},
            veto=False,
            veto_reason=None,
            regime="TRANSITION",
            target_r=1.0,
            details={"error": "INSUFFICIENT_BARS", "data_complete": data_complete,
                     "data_availability": data_availability},
        )

    # 0. Phân loại cấu trúc vi thể (Bóc tách Sideway rộng)
    regime_res = classify_detailed_regime(bars, period=30)
    current_regime = regime_res.regime if regime_res else "TRANSITION"
    dynamic_target_r = regime_res.target_r_expected if regime_res else 1.5
    effective_threshold = threshold

    # Tối ưu chiến thuật cho SIDEWAY_WIDE & TREND_EXPANSION theo chỉ đạo của Anh Định
    # Bổ sung cơ chế Trend_Pullback_Bonus thuận xu hướng gia tốc
    range_bonus = 0.0
    if regime_res and regime_res.regime == "SIDEWAY_WIDE":
        span = regime_res.range_high - regime_res.range_low
        if span > 0:
            pos_ratio = (entry_price - regime_res.range_low) / span
            if entry_side == "BUY" and pos_ratio <= 0.40:
                # Giá ở vùng đáy hộp sideway rộng -> Thưởng điểm bắt nhịp nảy
                range_bonus = 0.20
                effective_threshold = max(0.48, threshold - 0.10)
            elif entry_side == "SELL" and pos_ratio >= 0.60:
                # Giá ở vùng đỉnh hộp sideway rộng -> Thưởng điểm bắt nhịp xả
                range_bonus = -0.20
                effective_threshold = max(0.48, threshold - 0.10)
    elif regime_res and regime_res.regime == "UPTREND_EXPANSION" and entry_side == "BUY":
        # Xu hướng tăng mạnh: thưởng điểm cho nhịp hồi quy mua thuận xu hướng
        range_bonus = 0.15
        effective_threshold = max(0.48, threshold - 0.08)
    elif regime_res and regime_res.regime == "DOWNTREND_EXPANSION" and entry_side == "SELL":
        # Xu hướng giảm mạnh: thưởng điểm cho nhịp hồi quy bán thuận xu hướng
        range_bonus = -0.15
        effective_threshold = max(0.48, threshold - 0.08)

    # 1. Trụ cột 1: Volume Profile (w=0.25)
    vp = calculate_volume_profile(bars[-40:], num_bins=50)
    vp_score = 0.0
    is_vetoed = False
    veto_reason = None
    vp_details: Mapping[str, Any] = {}

    if vp is not None:
        accepted, reason, details = validate_poc_acceptance(entry_side, entry_price, vp, atr_val)
        vp_details = details
        if not accepted:
            # Phat hien bay thanh khoan -> Veto ngay lap tuc!
            is_vetoed = True
            veto_reason = reason
            vp_score = -0.8 if entry_side == "BUY" else 0.8
        else:
            # Cham diem theo vi the gia voi POC/VAH/VAL
            if entry_side == "BUY":
                if abs(entry_price - vp.poc) <= 0.8 * atr_val:
                    vp_score = 1.0  # Retest POC rat dep
                elif entry_price > vp.vah and vp.skew >= 0.0:
                    vp_score = 0.7  # Breakout VAH co volume dong thuan
                else:
                    vp_score = 0.3
            else:  # SELL
                if abs(entry_price - vp.poc) <= 0.8 * atr_val:
                    vp_score = -1.0  # Retest POC tu duoi len
                elif entry_price < vp.val and vp.skew <= 0.0:
                    vp_score = -0.7  # Thung VAL co volume dong thuan
                else:
                    vp_score = -0.3

    # 2. Trụ cột 2: Phân kỳ Động lượng RSI & MACD (w=0.20)

    # Ket hop diem phan ky: uu tien regular divergence
    div_score = (rsi_div.score * 0.6) + (macd_div.score * 0.4)

    # 3. Trụ cột 3: Dòng tiền thực MFI (w=0.15)
    mfi_val = mfi(bars, period=14)
    mfi_score = 0.0
    if mfi_val is not None:
        if mfi_val <= 25.0:
            mfi_score = 1.0  # Vung gom hang cuc dai
        elif mfi_val >= 75.0:
            mfi_score = -1.0  # Vung xa hang cuc dai
        elif mfi_val < 45.0:
            mfi_score = 0.3
        elif mfi_val > 55.0:
            mfi_score = -0.3

    # 4. Trụ cột 4: Độ mạnh xu hướng ADX & DMI (w=0.15)
    adx_res = dmi_adx(bars, period=14)
    adx_score = 0.0
    if adx_res is not None:
        if adx_res.adx >= 25.0:
            # Trend ro rang
            if adx_res.plus_di > adx_res.minus_di:
                adx_score = 1.0
            else:
                adx_score = -1.0
        elif adx_res.adx < 20.0:
            # Thi truong sideway / khong xu huong
            adx_score = 0.0
        else:
            # Trend moi chom no
            diff = adx_res.plus_di - adx_res.minus_di
            adx_score = 0.5 if diff > 0 else -0.5

    # 5. Trụ cột 5: Chu kỳ biến độ CCI (w=0.15)
    cci_val = cci(bars, period=14)
    cci_score = 0.0
    if cci_val is not None:
        if cci_val <= -100.0:
            cci_score = 1.0  # Qua ban, bat hoi phuc
        elif cci_val >= 100.0:
            cci_score = -1.0  # Qua mua, bat dao chieu
        elif cci_val > 0.0:
            cci_score = 0.4
        else:
            cci_score = -0.4

    # 6. Trụ cột 6: Đảo chiều động Parabolic SAR (w=0.10)
    sar_res = parabolic_sar(bars)
    sar_score = 0.0
    if sar_res is not None:
        if sar_res.trend == "BULLISH":
            sar_score = 1.0 if sar_res.flipped else 0.5
        else:
            sar_score = -1.0 if sar_res.flipped else -0.5

    # 7. Trụ cột 7: Supertrend Trend & Bounce (w=0.15)
    st_res = supertrend(bars, period=10, multiplier=3.0)
    st_score = 0.0
    if st_res is not None:
        cur_c = bars[-1]
        if st_res.trend == "UP":
            # Nếu có nhịp chạm nảy tại đường Supertrend -> Điểm tối đa
            if float(cur_c.low) <= st_res.value <= float(cur_c.high):
                st_score = 1.0
            else:
                st_score = 0.6
        else:
            if float(cur_c.low) <= st_res.value <= float(cur_c.high):
                st_score = -1.0
            else:
                st_score = -0.6

    # 8. Trụ cột 8: Stochastic Oscillator (w=0.10)
    stoch_res = stochastic(bars, k_period=9, d_period=3)
    stoch_score = 0.0
    if stoch_res is not None:
        if stoch_res.percent_k <= 25.0 and stoch_res.percent_k >= stoch_res.percent_d:
            stoch_score = 1.0  # Quá bán cắt lên
        elif stoch_res.percent_k >= 75.0 and stoch_res.percent_k <= stoch_res.percent_d:
            stoch_score = -1.0  # Quá mua cắt xuống
        elif stoch_res.percent_k < 40.0:
            stoch_score = 0.4
        elif stoch_res.percent_k > 60.0:
            stoch_score = -0.4

    # Tổng hợp 8 trụ cột toàn diện
    weights = {
        "volume_profile": 0.20,
        "divergence": 0.15,
        "supertrend": 0.15,
        "stochastic": 0.10,
        "mfi": 0.10,
        "adx_dmi": 0.10,
        "cci": 0.10,
        "parabolic_sar": 0.10,
    }

    scores = {
        "volume_profile": round(vp_score, 2),
        "divergence": round(div_score, 2),
        "supertrend": round(st_score, 2),
        "stochastic": round(stoch_score, 2),
        "mfi": round(mfi_score, 2),
        "adx_dmi": round(adx_score, 2),
        "cci": round(cci_score, 2),
        "parabolic_sar": round(sar_score, 2),
    }

    total_score = sum(weights[k] * scores[k] for k in weights) + range_bonus
    total_score = round(max(-1.0, min(1.0, total_score)), 3)

    # Đưa ra Action
    if is_vetoed:
        action = "VETOED_TRAP"
    elif not data_complete:
        action = "FILTERED_DATA_UNAVAILABLE"
    elif entry_side == "BUY" and total_score >= effective_threshold:
        action = "CONFIRMED_BUY"
    elif entry_side == "SELL" and total_score <= -effective_threshold:
        action = "CONFIRMED_SELL"
    else:
        action = "FILTERED_DEAD_ZONE"

    return ScoringMatrixResult(
        total_score=total_score,
        action=action,
        component_scores=scores,
        veto=is_vetoed,
        veto_reason=veto_reason,
        regime=current_regime,
        target_r=dynamic_target_r,
        details={
            "data_complete": data_complete,
            "data_availability": data_availability,
            "vp": vp_details,
            "rsi_div": rsi_div.signal,
            "macd_div": macd_div.signal,
            "mfi": mfi_val,
            "adx": adx_res.adx if adx_res else None,
            "cci": cci_val,
            "sar_trend": sar_res.trend if sar_res else None,
            "range_bonus": range_bonus,
            "effective_threshold": effective_threshold,
        },
    )
