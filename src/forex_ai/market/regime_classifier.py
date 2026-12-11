"""Advanced Market Micro-Regime Classifier for Forex-AI.
Specifically detects SIDEWAY_WIDE (tradeable wide ranges for high-cadence 1.2R-1.6R trades),
SIDEWAY_TIGHT (compression squeeze), TREND_EXPANSION, ACCUMULATION and DISTRIBUTION.
Replaces simplistic, naive quant 'UNCERTAIN' black holes.
Wing: market | Topic: regime_classifier | Updated: 2026-11-07
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Sequence
import math

from forex_ai.market.indicators import (
    OHLCV,
    atr,
    dmi_adx,
    ema,
    bollinger_bands,
    choppiness_index,
    linear_regression,
    kama,
)


@dataclass(frozen=True)
class MarketRegimeDetail:
    regime: str  # "SIDEWAY_WIDE" | "SIDEWAY_TIGHT" | "UPTREND_EXPANSION" | "DOWNTREND_EXPANSION" | "TREND_PULLBACK" | "ACCUMULATION" | "DISTRIBUTION" | "TRANSITION"
    tradeable_range: bool  # True neu vung sideway co bien do du rong de an 1.2R - 1.6R
    range_high: float
    range_low: float
    range_span_atr: float  # Bien do hop tinh theo so lan ATR
    bb_width_atr: float
    adx: float
    ema_slope_atr: float
    recommended_tactic: str  # "RANGE_BOUNCE" | "TREND_PULLBACK" | "BREAKOUT_WATCH" | "DEFENSIVE_HOLD"
    target_r_expected: float  # Ky vong R toi uu (1.2 - 1.6 cho sideway rong, 1.5 - 2.0 cho trend)
    details: dict[str, float | str | bool]
    chop_index: float | None = None
    linreg_r2: float | None = None
    kama_val: float | None = None
    linreg_slope_atr: float | None = None
    kama_direction: str | None = None

    def to_evidence_dict(self) -> dict[str, object]:
        return {
            "regime": self.regime,
            "tradeable_range": self.tradeable_range,
            "recommended_tactic": self.recommended_tactic,
            "range_high": self.range_high,
            "range_low": self.range_low,
            "range_span_atr": self.range_span_atr,
            "bb_width_atr": self.bb_width_atr,
            "adx": self.adx,
            "ema_slope_atr": self.ema_slope_atr,
            "chop_index": self.chop_index,
            "linreg_r2": self.linreg_r2,
            "kama_val": self.kama_val,
            "linreg_slope_atr": self.linreg_slope_atr,
            "kama_direction": self.kama_direction,
            "target_r_expected": self.target_r_expected,
            "details": dict(self.details),
        }


def _independent_edge_rejections(
    bars: Sequence[OHLCV], high: float, low: float, volatility: float
) -> tuple[int, int]:
    """Count distinct touch-and-rejection events on *closed* bars.

    A window's global high/low is always touched once by construction; neither
    counts as a confirmed range boundary until price subsequently moves away.
    Repeated adjacent candles at the same extreme count as one test.
    """
    span = high - low
    edge_buffer = min(0.4 * volatility, 0.12 * span)
    departure = max(0.55 * volatility, 0.20 * span)
    min_spacing = 4
    upper = lower = 0
    last_upper = last_lower = -min_spacing
    for i in range(len(bars) - 2):
        bar = bars[i]
        next_closes = [float(z.close) for z in bars[i + 1:i + 4]]
        if (float(bar.high) >= high - edge_buffer
                and min(next_closes) <= high - departure
                and i - last_upper >= min_spacing):
            upper += 1
            last_upper = i
        if (float(bar.low) <= low + edge_buffer
                and max(next_closes) >= low + departure
                and i - last_lower >= min_spacing):
            lower += 1
            last_lower = i
    return upper, lower


def classify_detailed_regime(
    bars: Sequence[OHLCV],
    period: int = 30,
    min_wide_range_atr: float = 2.0,
    *,
    verified_macro_minutes: float | None = None,
) -> MarketRegimeDetail | None:
    """Causal advisory taxonomy; never an authority to change risk or SL/TP.

    verified_macro_minutes must originate from a trusted, time-stamped macro
    calendar. Absence of such evidence NEVER implies that an event is absent;
    the independent deterministic macro execution fence remains authoritative.
    """
    if period < 20 or len(bars) < max(50, period + 20) or min_wide_range_atr <= 0:
        return None
    recent = bars[-period:]
    all_closes = [float(b.close) for b in bars]
    prices = [float(v) for b in bars for v in (b.high, b.low, b.close)]
    if not all(math.isfinite(v) and v > 0 for v in prices):
        return None
    volatility = atr(bars, 14)
    if not math.isfinite(volatility) or volatility <= 0:
        return None
    dmi = dmi_adx(bars, 14)
    if dmi is None:
        return None
    range_high = max(float(z.high) for z in recent)
    range_low = min(float(z.low) for z in recent)
    range_span = range_high - range_low
    range_span_atr = range_span / volatility
    fast = ema(all_closes, 20)
    slow = ema(all_closes, 50)
    previous = ema(all_closes[:-4], 20)
    slope = (fast - previous) / volatility
    gap = (fast - slow) / volatility
    bb = bollinger_bands(all_closes, 20, 2.0)
    width_atr = (bb.upper - bb.lower) / volatility if bb else float("inf")
    chop = choppiness_index(bars, 14)
    lr = linear_regression(all_closes, 20, atr_value=volatility)
    kama_now = kama(all_closes, 10)
    kama_prior = kama(all_closes[:-3], 10)
    kama_delta = (kama_now - kama_prior) / volatility if kama_now is not None and kama_prior is not None else None
    kama_direction = ("UP" if kama_delta is not None and kama_delta > 0.1
                      else "DOWN" if kama_delta is not None and kama_delta < -0.1
                      else "FLAT" if kama_delta is not None else None)

    high_rejections, low_rejections = _independent_edge_rejections(
        recent, range_high, range_low, volatility,
    )
    # Broker tick volume is an activity proxy, not exchange traded volume.
    # Never infer Wyckoff absorption from missing, zero or synthetic volume.
    volumes = [float(b.volume) for b in recent]
    valid_volume = all(math.isfinite(v) and v > 0 for v in volumes)
    baseline_volume = sorted(volumes[:-8])[len(volumes[:-8]) // 2] if valid_volume else 0.0
    relative_volume = (max(volumes[-8:]) / baseline_volume
                       if baseline_volume > 0 else None)
    last_8 = recent[-8:]
    bullish_absorption = (
        valid_volume and relative_volume is not None and relative_volume >= 1.5
        and low_rejections >= 2 and abs(slope) <= 0.15
        and any(b.low <= range_low + 0.2 * range_span and
                b.close > b.open and b.volume >= 1.5 * baseline_volume for b in last_8)
        and all_closes[-1] >= range_low + 0.35 * range_span
    )
    bearish_absorption = (
        valid_volume and relative_volume is not None and relative_volume >= 1.5
        and high_rejections >= 2 and abs(slope) <= 0.15
        and any(b.high >= range_high - 0.2 * range_span and
                b.close < b.open and b.volume >= 1.5 * baseline_volume for b in last_8)
        and all_closes[-1] <= range_high - 0.35 * range_span
    )
    # A confirmed range needs at least two *independent* rebounds at each
    # boundary plus non-directional structure; range width alone never passes.
    is_wide = (
        range_span_atr >= min_wide_range_atr
        and high_rejections >= 2 and low_rejections >= 2
        and dmi.adx < 25.0 and abs(slope) <= 0.30
        and (chop is None or chop >= 38.2)
    )
    is_tight = width_atr <= 1.8 or range_span_atr < 2.0
    event_imminent = (
        verified_macro_minutes is not None
        and isinstance(verified_macro_minutes, (int, float))
        and math.isfinite(verified_macro_minutes)
        and 0 <= verified_macro_minutes <= 30
    )
    if event_imminent:
        regime, tactic, tradable, target_r = "PRE_EVENT_COMPRESSION", "DEFENSIVE_HOLD", False, 1.0
    elif dmi.adx >= 25.0 and gap >= 0.3 and dmi.plus_di > dmi.minus_di:
        regime = "TREND_PULLBACK" if all_closes[-1] < fast or slope < 0.04 else "UPTREND_EXPANSION"
        tactic, tradable, target_r = "TREND_PULLBACK", False, 1.4 if regime == "TREND_PULLBACK" else 1.5
    elif dmi.adx >= 25.0 and gap <= -0.3 and dmi.minus_di > dmi.plus_di:
        regime = "TREND_PULLBACK" if all_closes[-1] > fast or slope > -0.04 else "DOWNTREND_EXPANSION"
        tactic, tradable, target_r = "TREND_PULLBACK", False, 1.4 if regime == "TREND_PULLBACK" else 1.5
    elif is_tight:
        regime, tactic, tradable, target_r = "SIDEWAY_TIGHT", "BREAKOUT_WATCH", False, 1.8
    elif bullish_absorption and not bearish_absorption:
        regime, tactic, tradable, target_r = "ACCUMULATION", "RANGE_BOUNCE", True, 1.4
    elif bearish_absorption and not bullish_absorption:
        regime, tactic, tradable, target_r = "DISTRIBUTION", "RANGE_BOUNCE", True, 1.4
    elif is_wide:
        regime, tactic, tradable, target_r = "SIDEWAY_WIDE", "RANGE_BOUNCE", True, 1.3
    else:
        regime, tactic, tradable, target_r = "TRANSITION", "DEFENSIVE_HOLD", False, 1.0

    return MarketRegimeDetail(
        regime=regime,
        tradeable_range=tradable,
        range_high=round(range_high, 3),
        range_low=round(range_low, 3),
        range_span_atr=round(range_span_atr, 2),
        bb_width_atr=round(width_atr, 2),
        adx=round(dmi.adx, 2),
        ema_slope_atr=round(slope, 3),
        recommended_tactic=tactic,
        target_r_expected=target_r,
        chop_index=chop,
        linreg_r2=lr.r_squared if lr else None,
        kama_val=kama_now,
        linreg_slope_atr=lr.slope_atr if lr else None,
        kama_direction=kama_direction,
        details={
            "touches_high": high_rejections,
            "touches_low": low_rejections,
            "confirmed_range": is_wide,
            "volume_available": valid_volume,
            "volume_source": "broker_ohlcv_tick_volume_proxy" if valid_volume else "UNAVAILABLE",
            "relative_volume_peak": round(relative_volume, 3) if relative_volume is not None else -1.0,
            "absorption_bullish_supported": bool(bullish_absorption),
            "absorption_bearish_supported": bool(bearish_absorption),
            "verified_macro_minutes": float(verified_macro_minutes) if event_imminent else -1.0,
            "ema_gap": round(gap, 3),
            "fast_ema": round(fast, 3),
            "slow_ema": round(slow, 3),
            "plus_di": round(dmi.plus_di, 3),
            "minus_di": round(dmi.minus_di, 3),
            "linreg_slope_atr": lr.slope_atr if lr else 0.0,
            "kama_direction": kama_direction or "UNAVAILABLE",
        },
    )
