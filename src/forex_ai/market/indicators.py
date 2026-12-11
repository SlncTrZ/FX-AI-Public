from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from zoneinfo import ZoneInfo
from math import atan, degrees, isfinite as math_isfinite, log10, sqrt
from statistics import mean
from typing import Protocol, Sequence


class OHLCV(Protocol):
    @property
    def high(self) -> float: ...

    @property
    def low(self) -> float: ...

    @property
    def close(self) -> float: ...

    @property
    def volume(self) -> float: ...


@dataclass(frozen=True)
class BollingerBands:
    middle: float
    upper: float
    lower: float
    bandwidth: float
    percent_b: float | None


@dataclass(frozen=True)
class StochasticValue:
    percent_k: float
    percent_d: float


@dataclass(frozen=True)
class DMIADX:
    plus_di: float
    minus_di: float
    adx: float


@dataclass(frozen=True)
class SupertrendValue:
    trend: str  # "UP" | "DOWN"
    value: float  # Current Supertrend stop level
    upper_band: float
    lower_band: float
    changed: bool  # True if trend flipped on this bar


@dataclass(frozen=True)
class KeltnerChannel:
    middle: float
    upper: float
    lower: float


@dataclass(frozen=True)
class SqueezeState:
    squeeze_on: bool
    momentum_direction: str  # "UP" | "DOWN" | "NEUTRAL"
    bandwidth: float


@dataclass(frozen=True)
class IchimokuCloud:
    tenkan_sen: float
    kijun_sen: float
    senkou_span_a: float
    senkou_span_b: float
    chikou_span: float
    cloud_color: str  # "BULLISH" if span_a > span_b else "BEARISH"
    price_relative_to_cloud: str  # "ABOVE" | "BELOW" | "INSIDE"
    tenkan_kijun_cross: str  # "BULLISH_CROSS" | "BEARISH_CROSS" | "NEUTRAL"


@dataclass(frozen=True)
class MACDValue:
    macd: float
    signal: float
    histogram: float


@dataclass(frozen=True)
class ParabolicSARValue:
    sar: float
    trend: str  # "BULLISH" | "BEARISH"
    flipped: bool  # True if trend flipped on this bar


@dataclass(frozen=True)
class LinearRegressionResult:
    slope: float  # Price units per bar; retained for compatibility.
    intercept: float
    r_squared: float
    angle_deg: float  # Legacy raw-price angle; NOT comparable across instruments.
    slope_atr: float | None = None  # Dimensionless ATRs per bar.
    angle_atr_deg: float | None = None


@dataclass(frozen=True)
class SessionVWAP:
    vwap: float
    upper_band_1: float
    lower_band_1: float
    upper_band_2: float
    lower_band_2: float
    total_volume: float
    session_name: str = ""
    anchor_utc: str = ""
    volume_source: str = "provided_ohlcv_volume"


def _require_period(period: int) -> None:
    if period <= 0:
        raise ValueError("period must be positive")


def sma(values: Sequence[float], period: int) -> float:
    _require_period(period)
    if len(values) < period:
        raise ValueError(f"need at least {period} values")
    window = [float(value) for value in values[-period:]]
    return sum(window) / period


def ema(values: Sequence[float], period: int) -> float:
    _require_period(period)
    if not values:
        raise ValueError("no values")
    alpha = 2.0 / (period + 1.0)
    out = float(values[0])
    for value in values[1:]:
        out = alpha * float(value) + (1.0 - alpha) * out
    return out


def atr(bars: Sequence[OHLCV], period: int, smoothing: str = "sma") -> float:
    """Calculate Average True Range.

    Modes:
      - 'sma' (default, legacy backward-compatible): simple moving average of last N true ranges.
      - 'wilder': Wilder's recursive moving average (RMA) — NOT the MT5 iATR convention (see note below).

    Canonical convention (V3 cutover, 2026-11-16): the 16 ported V3 plugins
    use the SMA default, because protocol 10.1 step 2 requires identical
    reviewed V2 semantics and the parity evidence asserts v3 == v2 exactly
    (signal-authority tests for 10 plugins, plus
    test_v3_matches_v2_for_remaining_plugins for the other 6);
    switching the smoothing would change every reviewed signal.
    MT5 iATR is the SMA of true ranges, NOT Wilder RMA — probe-verified
    2026-11-19 (pullback_fortress / pullback_alpha parity: SMA max err 0.0000,
    Wilder rejects setups). Likewise MT5 ADX (MQL5/Indicators/Examples/ADX.mq5)
    smooths per-bar DI ratios with ExponentialMA, not Wilder RMA (see dmi_adx
    note below). Use atr_wilder() only when a model explicitly specifies
    Wilder smoothing, and record the choice in the plugin's parity contract. See
    docs/STRATEGY_PROTOCOL.md section 3.2.
    """
    _require_period(period)
    if len(bars) < 2:
        return 0.0
    true_ranges = [
        max(cur.high - cur.low, abs(cur.high - prev.close), abs(cur.low - prev.close))
        for prev, cur in zip(bars[:-1], bars[1:])
    ]
    if not true_ranges:
        return 0.0
    if smoothing == "sma":
        window = true_ranges[-period:]
        return sum(window) / len(window) if window else 0.0
    elif smoothing == "wilder":
        if len(true_ranges) < period:
            return sum(true_ranges) / len(true_ranges)
        # Seed with initial simple average of first `period` true ranges
        rma = sum(true_ranges[:period]) / period
        for tr in true_ranges[period:]:
            rma = (rma * (period - 1) + tr) / period
        return rma
    else:
        raise ValueError(f"unsupported atr smoothing mode: {smoothing}; must be 'sma' or 'wilder'")


def atr_wilder(bars: Sequence[OHLCV], period: int) -> float:
    """Calculate Average True Range using Wilder's recursive smoothing.

    NOTE: this is NOT the MT5 iATR convention — MT5 iATR is the SMA of true
    ranges (probe-verified 2026-11-19); use atr() with the SMA default for
    MT5-faithful ATR.
    """
    return atr(bars, period, smoothing="wilder")


def trend_state(bars: Sequence[OHLCV], fast: int, slow: int) -> str:
    _require_period(fast)
    _require_period(slow)
    if fast >= slow:
        raise ValueError("fast period must be smaller than slow period")
    if len(bars) < slow:
        return "UNAVAILABLE"
    closes = [float(bar.close) for bar in bars]
    fast_ema = ema(closes, fast)
    slow_ema = ema(closes, slow)
    close = closes[-1]
    if close > fast_ema > slow_ema:
        return "UP"
    if close < fast_ema < slow_ema:
        return "DOWN"
    return "MIXED"


def efficiency(bars: Sequence[OHLCV], window: int) -> float:
    _require_period(window)
    if len(bars) < window + 1:
        return 0.0
    closes = [float(bar.close) for bar in bars[-(window + 1):]]
    gross = sum(abs(right - left) for left, right in zip(closes[:-1], closes[1:]))
    return 0.0 if gross == 0 else abs(closes[-1] - closes[0]) / gross


def rsi(values: Sequence[float], period: int) -> float | None:
    """Return Wilder RSI for the latest value."""
    _require_period(period)
    if len(values) < period + 1:
        return None
    deltas = [float(right) - float(left) for left, right in zip(values[:-1], values[1:])]
    gains = [max(delta, 0.0) for delta in deltas]
    losses = [max(-delta, 0.0) for delta in deltas]
    avg_gain = sum(gains[:period]) / period
    avg_loss = sum(losses[:period]) / period
    for gain, loss in zip(gains[period:], losses[period:]):
        avg_gain = ((period - 1) * avg_gain + gain) / period
        avg_loss = ((period - 1) * avg_loss + loss) / period
    if avg_loss == 0:
        return 100.0 if avg_gain > 0 else 50.0
    rs = avg_gain / avg_loss
    return 100.0 - (100.0 / (1.0 + rs))


def bollinger_bands(values: Sequence[float], period: int, stddev_multiplier: float) -> BollingerBands | None:
    _require_period(period)
    if stddev_multiplier <= 0:
        raise ValueError("stddev_multiplier must be positive")
    if len(values) < period:
        return None
    window = [float(value) for value in values[-period:]]
    middle = mean(window)
    variance = sum((value - middle) ** 2 for value in window) / period
    deviation = sqrt(variance)
    upper = middle + stddev_multiplier * deviation
    lower = middle - stddev_multiplier * deviation
    bandwidth = 0.0 if middle == 0 else (upper - lower) / abs(middle)
    width = upper - lower
    percent_b = None if width == 0 else (window[-1] - lower) / width
    return BollingerBands(middle, upper, lower, bandwidth, percent_b)


def stochastic(bars: Sequence[OHLCV], k_period: int, d_period: int) -> StochasticValue | None:
    _require_period(k_period)
    _require_period(d_period)
    required = k_period + d_period - 1
    if len(bars) < required:
        return None
    k_values: list[float] = []
    start = len(bars) - d_period
    for end_index in range(start, len(bars)):
        window_start = end_index - k_period + 1
        window = bars[window_start:end_index + 1]
        highest = max(float(bar.high) for bar in window)
        lowest = min(float(bar.low) for bar in window)
        close = float(bars[end_index].close)
        width = highest - lowest
        k_values.append(50.0 if width == 0 else 100.0 * (close - lowest) / width)
    return StochasticValue(k_values[-1], sum(k_values) / len(k_values))


def dmi_adx(bars: Sequence[OHLCV], period: int) -> DMIADX | None:
    """Return Wilder +DI, -DI and ADX for the latest bar.

    NOTE: textbook Wilder RMA — NOT the MT5 ADX convention. MT5 ADX
    (MQL5/Indicators/Examples/ADX.mq5) applies ExponentialMA to per-bar DI
    ratios (probe-verified 2026-11-19); adapters needing MT5-faithful DMI
    implement it locally (see pullback_alpha / pullback_fortress).
    """
    _require_period(period)
    if len(bars) < (period * 2):
        return None

    trs: list[float] = []
    plus_dm: list[float] = []
    minus_dm: list[float] = []
    for prev, cur in zip(bars[:-1], bars[1:]):
        up_move = float(cur.high) - float(prev.high)
        down_move = float(prev.low) - float(cur.low)
        plus_dm.append(up_move if up_move > down_move and up_move > 0 else 0.0)
        minus_dm.append(down_move if down_move > up_move and down_move > 0 else 0.0)
        trs.append(max(float(cur.high) - float(cur.low), abs(float(cur.high) - float(prev.close)), abs(float(cur.low) - float(prev.close))))

    tr_smooth = sum(trs[:period])
    plus_smooth = sum(plus_dm[:period])
    minus_smooth = sum(minus_dm[:period])
    dx_values: list[float] = []
    latest_plus_di = latest_minus_di = 0.0

    for index in range(period - 1, len(trs)):
        if index >= period:
            tr_smooth = tr_smooth - (tr_smooth / period) + trs[index]
            plus_smooth = plus_smooth - (plus_smooth / period) + plus_dm[index]
            minus_smooth = minus_smooth - (minus_smooth / period) + minus_dm[index]
        if tr_smooth <= 0:
            latest_plus_di = latest_minus_di = 0.0
            dx = 0.0
        else:
            latest_plus_di = 100.0 * plus_smooth / tr_smooth
            latest_minus_di = 100.0 * minus_smooth / tr_smooth
            denominator = latest_plus_di + latest_minus_di
            dx = 0.0 if denominator == 0 else 100.0 * abs(latest_plus_di - latest_minus_di) / denominator
        dx_values.append(dx)

    if len(dx_values) < period:
        return None
    adx_value = sum(dx_values[:period]) / period
    for dx in dx_values[period:]:
        adx_value = ((period - 1) * adx_value + dx) / period
    return DMIADX(latest_plus_di, latest_minus_di, adx_value)


def volume_zscore(bars: Sequence[OHLCV], period: int) -> float | None:
    """Z-score of the latest bar volume; for MT5 Forex this is a tick-volume proxy."""
    _require_period(period)
    if len(bars) < period:
        return None
    values = [float(bar.volume) for bar in bars[-period:]]
    avg = mean(values)
    variance = sum((value - avg) ** 2 for value in values) / period
    deviation = sqrt(variance)
    return 0.0 if deviation == 0 else (values[-1] - avg) / deviation


def keltner_channels(bars: Sequence[OHLCV], ema_period: int = 20, atr_period: int = 14, multiplier: float = 1.5) -> KeltnerChannel | None:
    _require_period(ema_period)
    _require_period(atr_period)
    if len(bars) < max(ema_period, atr_period + 1):
        return None
    closes = [float(b.close) for b in bars]
    mid = ema(closes, ema_period)
    atr_val = atr(bars, atr_period)
    return KeltnerChannel(middle=mid, upper=mid + multiplier * atr_val, lower=mid - multiplier * atr_val)


def bollinger_squeeze(bars: Sequence[OHLCV], bb_period: int = 20, bb_mult: float = 2.0, kc_mult: float = 1.5) -> SqueezeState | None:
    """John Carter Squeeze: Bollinger Bands nằm gọn trong Keltner Channel -> Nén biến động cực đại."""
    if len(bars) < bb_period + 2:
        return None
    closes = [float(b.close) for b in bars]
    bb = bollinger_bands(closes, bb_period, bb_mult)
    kc = keltner_channels(bars, ema_period=bb_period, atr_period=bb_period, multiplier=kc_mult)
    if not bb or not kc:
        return None

    squeeze_on = (bb.upper <= kc.upper) and (bb.lower >= kc.lower)
    # Linear regression momentum proxy of delta (close - (highest + lowest)/2 + ema)/2
    recent = closes[-5:]
    momentum = "UP" if recent[-1] > recent[0] else ("DOWN" if recent[-1] < recent[0] else "NEUTRAL")
    return SqueezeState(squeeze_on=squeeze_on, momentum_direction=momentum, bandwidth=bb.bandwidth)


def supertrend(bars: Sequence[OHLCV], period: int = 10, multiplier: float = 3.0) -> SupertrendValue | None:
    """Tính toán Supertrend (Olivier Seban) nhân quả theo chuỗi nến lịch sử."""
    _require_period(period)
    if len(bars) < period + 2:
        return None

    # Tính ATR chuỗi
    true_ranges = [
        max(float(cur.high) - float(cur.low), abs(float(cur.high) - float(prev.close)), abs(float(cur.low) - float(prev.close)))
        for prev, cur in zip(bars[:-1], bars[1:])
    ]

    # Khởi tạo ATR RMA
    atr_val = sum(true_ranges[:period]) / period
    atrs: list[float] = [atr_val]
    for tr in true_ranges[period:]:
        atr_val = ((period - 1) * atr_val + tr) / period
        atrs.append(atr_val)

    # Offset của bars tương ứng với atrs (bắt đầu từ bar index = period)
    offset = len(bars) - len(atrs)

    trend = "UP"
    final_upper = 0.0
    final_lower = 0.0
    st_val = 0.0
    changed = False

    for i in range(len(atrs)):
        bar = bars[offset + i]
        prev_bar = bars[offset + i - 1] if (offset + i - 1) >= 0 else bar
        a = atrs[i]

        hl2 = (float(bar.high) + float(bar.low)) / 2.0
        basic_upper = hl2 + multiplier * a
        basic_lower = hl2 - multiplier * a

        if i == 0:
            final_upper = basic_upper
            final_lower = basic_lower
            st_val = final_lower
            trend = "UP"
            continue

        prev_final_upper = final_upper
        prev_final_lower = final_lower
        prev_close = float(prev_bar.close)

        # Update Final Upper
        if basic_upper < prev_final_upper or prev_close > prev_final_upper:
            final_upper = basic_upper
        else:
            final_upper = prev_final_upper

        # Update Final Lower
        if basic_lower > prev_final_lower or prev_close < prev_final_lower:
            final_lower = basic_lower
        else:
            final_lower = prev_final_lower

        prev_trend = trend
        cur_close = float(bar.close)

        # Update Trend Direction
        if prev_trend == "DOWN" and cur_close > prev_final_upper:
            trend = "UP"
            st_val = final_lower
            changed = True
        elif prev_trend == "UP" and cur_close < prev_final_lower:
            trend = "DOWN"
            st_val = final_upper
            changed = True
        else:
            trend = prev_trend
            st_val = final_lower if trend == "UP" else final_upper
            changed = False

    return SupertrendValue(
        trend=trend,
        value=round(st_val, 5),
        upper_band=round(final_upper, 5),
        lower_band=round(final_lower, 5),
        changed=changed,
    )


def ichimoku(
    bars: Sequence[OHLCV],
    conversion_period: int = 9,
    base_period: int = 26,
    span_b_period: int = 52,
    displacement: int = 26,
) -> IchimokuCloud | None:
    """Tính toán Ichimoku Kinko Hyo (Tenkan, Kijun, Senkou Span A/B, Chikou) chuẩn nhân quả."""
    min_required = max(conversion_period, base_period, span_b_period) + displacement + 1
    if len(bars) < min_required:
        return None

    def _hl2(slice_bars: Sequence[OHLCV]) -> float:
        return (max(float(b.high) for b in slice_bars) + min(float(b.low) for b in slice_bars)) / 2.0

    # Current bar components
    tenkan = _hl2(bars[-conversion_period:])
    kijun = _hl2(bars[-base_period:])

    # Current cloud value (derived from components calculated displacement bars ago)
    past_idx = len(bars) - displacement
    past_tenkan = _hl2(bars[past_idx - conversion_period : past_idx])
    past_kijun = _hl2(bars[past_idx - base_period : past_idx])
    span_a = (past_tenkan + past_kijun) / 2.0
    span_b = _hl2(bars[past_idx - span_b_period : past_idx])

    # Chikou Span: Current close compared to price displacement bars ago
    chikou = float(bars[-1].close)

    cloud_color = "BULLISH" if span_a >= span_b else "BEARISH"
    cur_close = float(bars[-1].close)
    cloud_top = max(span_a, span_b)
    cloud_bottom = min(span_a, span_b)

    if cur_close > cloud_top:
        price_pos = "ABOVE"
    elif cur_close < cloud_bottom:
        price_pos = "BELOW"
    else:
        price_pos = "INSIDE"

    # Cross analysis of Tenkan vs Kijun
    prev_tenkan = _hl2(bars[-(conversion_period + 1) : -1])
    prev_kijun = _hl2(bars[-(base_period + 1) : -1])
    if prev_tenkan <= prev_kijun and tenkan > kijun:
        cross = "BULLISH_CROSS"
    elif prev_tenkan >= prev_kijun and tenkan < kijun:
        cross = "BEARISH_CROSS"
    else:
        cross = "NEUTRAL"

    return IchimokuCloud(
        tenkan_sen=round(tenkan, 5),
        kijun_sen=round(kijun, 5),
        senkou_span_a=round(span_a, 5),
        senkou_span_b=round(span_b, 5),
        chikou_span=round(chikou, 5),
        cloud_color=cloud_color,
        price_relative_to_cloud=price_pos,
        tenkan_kijun_cross=cross,
    )


def cci(bars: Sequence[OHLCV], period: int = 14) -> float | None:
    """Return Commodity Channel Index (CCI) for the latest bar."""
    _require_period(period)
    if len(bars) < period:
        return None
    typical_prices = [(float(b.high) + float(b.low) + float(b.close)) / 3.0 for b in bars[-period:]]
    sma = sum(typical_prices) / period
    mad = sum(abs(tp - sma) for tp in typical_prices) / period
    if mad == 0:
        return 0.0
    return (typical_prices[-1] - sma) / (0.015 * mad)


def stoch_rsi(
    values: Sequence[float],
    rsi_period: int = 14,
    stoch_period: int = 14,
    k_smooth: int = 3,
    d_smooth: int = 3,
) -> StochasticValue | None:
    """Return Stochastic RSI (StochRSI) for the sequence."""
    _require_period(rsi_period)
    _require_period(stoch_period)
    total_needed = rsi_period + stoch_period + k_smooth + d_smooth
    if len(values) < total_needed:
        return None

    rsi_series: list[float] = []
    deltas = [float(r) - float(l) for l, r in zip(values[:-1], values[1:])]
    gains = [max(d, 0.0) for d in deltas]
    losses = [max(-d, 0.0) for d in deltas]

    avg_gain = sum(gains[:rsi_period]) / rsi_period
    avg_loss = sum(losses[:rsi_period]) / rsi_period
    r = 100.0 if avg_loss == 0 else 100.0 - (100.0 / (1.0 + (avg_gain / avg_loss)))
    rsi_series.append(r)

    for g, l in zip(gains[rsi_period:], losses[rsi_period:]):
        avg_gain = ((rsi_period - 1) * avg_gain + g) / rsi_period
        avg_loss = ((rsi_period - 1) * avg_loss + l) / rsi_period
        r = 100.0 if avg_loss == 0 else 100.0 - (100.0 / (1.0 + (avg_gain / avg_loss)))
        rsi_series.append(r)

    if len(rsi_series) < stoch_period + k_smooth + d_smooth - 2:
        return None

    raw_k: list[float] = []
    for idx in range(stoch_period - 1, len(rsi_series)):
        window = rsi_series[idx - stoch_period + 1 : idx + 1]
        min_r = min(window)
        max_r = max(window)
        diff = max_r - min_r
        val = 50.0 if diff == 0 else 100.0 * (rsi_series[idx] - min_r) / diff
        raw_k.append(val)

    if len(raw_k) < k_smooth:
        return None

    smoothed_k: list[float] = []
    for idx in range(k_smooth - 1, len(raw_k)):
        smoothed_k.append(sum(raw_k[idx - k_smooth + 1 : idx + 1]) / k_smooth)

    if len(smoothed_k) < d_smooth:
        return None

    d_val = sum(smoothed_k[-d_smooth:]) / d_smooth
    return StochasticValue(round(smoothed_k[-1], 2), round(d_val, 2))


def mfi(bars: Sequence[OHLCV], period: int = 14) -> float | None:
    """Return Money Flow Index (MFI) for the bar sequence."""
    _require_period(period)
    if len(bars) <= period:
        return None

    typical_prices = [(float(b.high) + float(b.low) + float(b.close)) / 3.0 for b in bars]
    volumes = [float(b.volume) for b in bars]

    pos_flow: list[float] = []
    neg_flow: list[float] = []

    for i in range(1, len(bars)):
        raw_money_flow = typical_prices[i] * volumes[i]
        if typical_prices[i] > typical_prices[i - 1]:
            pos_flow.append(raw_money_flow)
            neg_flow.append(0.0)
        elif typical_prices[i] < typical_prices[i - 1]:
            pos_flow.append(0.0)
            neg_flow.append(raw_money_flow)
        else:
            pos_flow.append(0.0)
            neg_flow.append(0.0)

    if len(pos_flow) < period:
        return None

    pos_sum = sum(pos_flow[-period:])
    neg_sum = sum(neg_flow[-period:])

    if neg_sum == 0.0:
        return 100.0 if pos_sum > 0 else 50.0

    money_ratio = pos_sum / neg_sum
    mfi_val = 100.0 - (100.0 / (1.0 + money_ratio))
    return round(mfi_val, 2)


def macd(
    values: Sequence[float],
    fast: int = 12,
    slow: int = 26,
    signal: int = 9,
) -> MACDValue | None:
    """Return MACD line, signal line and histogram for the sequence."""
    _require_period(fast)
    _require_period(slow)
    _require_period(signal)
    if fast >= slow:
        raise ValueError("fast period must be smaller than slow period")
    if len(values) < slow + signal:
        return None

    alpha_fast = 2.0 / (fast + 1.0)
    alpha_slow = 2.0 / (slow + 1.0)
    alpha_signal = 2.0 / (signal + 1.0)

    # Initial SMA for fast and slow
    fast_ema = sum(values[:fast]) / fast
    slow_ema = sum(values[:slow]) / slow

    # Advance fast_ema to match slow index
    for val in values[fast:slow]:
        fast_ema = alpha_fast * float(val) + (1.0 - alpha_fast) * fast_ema

    macd_line_series: list[float] = [fast_ema - slow_ema]

    for val in values[slow:]:
        fast_ema = alpha_fast * float(val) + (1.0 - alpha_fast) * fast_ema
        slow_ema = alpha_slow * float(val) + (1.0 - alpha_slow) * slow_ema
        macd_line_series.append(fast_ema - slow_ema)

    if len(macd_line_series) < signal:
        return None

    signal_ema = sum(macd_line_series[:signal]) / signal
    for m in macd_line_series[signal:]:
        signal_ema = alpha_signal * m + (1.0 - alpha_signal) * signal_ema

    latest_macd = macd_line_series[-1]
    latest_hist = latest_macd - signal_ema
    return MACDValue(round(latest_macd, 4), round(signal_ema, 4), round(latest_hist, 4))


def parabolic_sar(
    bars: Sequence[OHLCV],
    af_start: float = 0.02,
    af_step: float = 0.02,
    af_max: float = 0.20,
) -> ParabolicSARValue | None:
    """Return Parabolic SAR for the latest bar in the sequence."""
    if len(bars) < 3:
        return None

    # Initialize trend using first 2 bars
    is_bull = float(bars[1].close) >= float(bars[0].close)
    if is_bull:
        sar = min(float(bars[0].low), float(bars[1].low))
        ep = max(float(bars[0].high), float(bars[1].high))
    else:
        sar = max(float(bars[0].high), float(bars[1].high))
        ep = min(float(bars[0].low), float(bars[1].low))

    af = af_start
    prev_trend = "BULLISH" if is_bull else "BEARISH"
    flipped = False

    for i in range(2, len(bars)):
        cur = bars[i]
        prev1 = bars[i - 1]
        prev2 = bars[i - 2]
        cur_high = float(cur.high)
        cur_low = float(cur.low)
        prev1_high = float(prev1.high)
        prev1_low = float(prev1.low)
        prev2_high = float(prev2.high)
        prev2_low = float(prev2.low)

        # Update SAR
        sar = sar + af * (ep - sar)

        if is_bull:
            # Rule: In uptrend, SAR cannot be above prior two lows
            sar = min(sar, prev1_low, prev2_low)
            if cur_low < sar:
                # Flip to Bearish
                is_bull = False
                sar = ep
                ep = cur_low
                af = af_start
                flipped = True
            else:
                flipped = False
                if cur_high > ep:
                    ep = cur_high
                    af = min(af + af_step, af_max)
        else:
            # Rule: In downtrend, SAR cannot be below prior two highs
            sar = max(sar, prev1_high, prev2_high)
            if cur_high > sar:
                # Flip to Bullish
                is_bull = True
                sar = ep
                ep = cur_high
                af = af_start
                flipped = True
            else:
                flipped = False
                if cur_low < ep:
                    ep = cur_low
                    af = min(af + af_step, af_max)

    trend_str = "BULLISH" if is_bull else "BEARISH"
    return ParabolicSARValue(round(sar, 3), trend_str, flipped)


def linear_regression(values: Sequence[float], period: int = 20, *, atr_value: float | None = None) -> LinearRegressionResult | None:
    """Return Linear Regression slope, intercept, R-squared and angle for the sequence."""
    _require_period(period)
    if period <= 1 or len(values) < period:
        return None
    y = [float(v) for v in values[-period:]]
    n = float(period)
    x = [float(i) for i in range(period)]
    x_mean = (n - 1.0) / 2.0
    y_mean = mean(y)

    ss_xx = sum((xi - x_mean) ** 2 for xi in x)
    ss_yy = sum((yi - y_mean) ** 2 for yi in y)
    ss_xy = sum((xi - x_mean) * (yi - y_mean) for xi, yi in zip(x, y))

    if ss_xx == 0.0:
        return None
    slope = ss_xy / ss_xx
    intercept = y_mean - slope * x_mean
    r2 = (ss_xy ** 2) / (ss_xx * ss_yy) if (ss_xx * ss_yy) > 0.0 else 0.0
    angle = degrees(atan(slope))
    normalized = None
    if atr_value is not None:
        if not math_isfinite(atr_value) or atr_value <= 0:
            return None
        normalized = slope / atr_value
    return LinearRegressionResult(
        slope=round(slope, 6),
        intercept=round(intercept, 6),
        r_squared=round(r2, 4),
        angle_deg=round(angle, 2),
        slope_atr=round(normalized, 6) if normalized is not None else None,
        angle_atr_deg=round(degrees(atan(normalized)), 2) if normalized is not None else None,
    )


def kama(
    values: Sequence[float],
    period: int = 10,
    fast_ema: int = 2,
    slow_ema: int = 30,
) -> float | None:
    """Return Kaufman Adaptive Moving Average (KAMA) for the sequence."""
    _require_period(period)
    _require_period(fast_ema)
    _require_period(slow_ema)
    if len(values) < period + 1:
        return None
    fast_sc = 2.0 / (fast_ema + 1.0)
    slow_sc = 2.0 / (slow_ema + 1.0)
    kama_val = float(values[period])
    for i in range(period + 1, len(values)):
        change = abs(float(values[i]) - float(values[i - period]))
        vol = sum(abs(float(values[j]) - float(values[j - 1])) for j in range(i - period + 1, i + 1))
        er = change / vol if vol > 0 else 0.0
        sc = (er * (fast_sc - slow_sc) + slow_sc) ** 2
        kama_val = kama_val + sc * (float(values[i]) - kama_val)
    return round(kama_val, 5)


def choppiness_index(bars: Sequence[OHLCV], period: int = 14) -> float | None:
    """Return Choppiness Index (0-100) for the bar sequence.

    Values > 61.8 indicate consolidation / sideway; values < 38.2 indicate trending.
    """
    _require_period(period)
    if len(bars) < period + 1:
        return None
    window = bars[-(period + 1):]
    tr_sum = sum(
        max(float(cur.high) - float(cur.low), abs(float(cur.high) - float(prev.close)), abs(float(cur.low) - float(prev.close)))
        for prev, cur in zip(window[:-1], window[1:])
    )
    highs = [float(b.high) for b in window[1:]]
    lows = [float(b.low) for b in window[1:]]
    hl_diff = max(highs) - min(lows)
    if hl_diff <= 0.0 or tr_sum <= 0.0:
        return 50.0
    ratio = tr_sum / hl_diff
    chop = 100.0 * (log10(ratio) / log10(period))
    return max(0.0, min(100.0, round(chop, 2)))


_ASIA_TZ = ZoneInfo("Asia/Tokyo")
_LONDON_TZ = ZoneInfo("Europe/London")
_NEW_YORK_TZ = ZoneInfo("America/New_York")


def _session_anchor(moment: datetime) -> tuple[str, datetime] | None:
    """Use exact timezone-aware, DST-adjusted session boundaries.

    New York takes priority during the London/NY overlap. Bars outside all
    three windows are unavailable, rather than silently using stale VWAP.
    """
    if not isinstance(moment, datetime) or moment.tzinfo is None:
        return None
    utc = moment.astimezone(timezone.utc)
    ny = utc.astimezone(_NEW_YORK_TZ)
    if 8 <= ny.hour < 17:
        return "NEW_YORK", ny.replace(hour=8, minute=0, second=0, microsecond=0).astimezone(timezone.utc)
    london = utc.astimezone(_LONDON_TZ)
    if 7 <= london.hour < 17:
        return "LONDON", london.replace(hour=7, minute=0, second=0, microsecond=0).astimezone(timezone.utc)
    tokyo = utc.astimezone(_ASIA_TZ)
    if 9 <= tokyo.hour < 17:
        return "ASIA", tokyo.replace(hour=9, minute=0, second=0, microsecond=0).astimezone(timezone.utc)
    return None


def session_vwap(
    bars: Sequence[OHLCV],
    stddev_mult1: float = 1.0,
    stddev_mult2: float = 2.0,
) -> SessionVWAP | None:
    """Session-anchored VWAP using strictly positive *provided* candle volume.

    This is a broker tick-volume proxy when OHLCV.volume is MT5 tick volume,
    not institutional exchange volume. Never synthesize volume 1 from zero.
    A missing/invalid bar in the active session invalidates the entire VWAP.
    """
    if not bars or stddev_mult1 <= 0 or stddev_mult2 <= 0:
        return None
    last_time = getattr(bars[-1], "time_utc", None)
    anchor = _session_anchor(last_time)
    if anchor is None:
        return None
    name, start = anchor
    last_seen = None
    valid: list[tuple[float, float]] = []
    for b in bars:
        stamp = getattr(b, "time_utc", None)
        if not isinstance(stamp, datetime) or stamp.tzinfo is None:
            return None
        utc = stamp.astimezone(timezone.utc)
        if last_seen is not None and utc <= last_seen:
            return None
        last_seen = utc
        if not start <= utc <= last_time.astimezone(timezone.utc):
            continue
        # Session may have transitioned during an overlapping window.
        if _session_anchor(utc) != anchor:
            continue
        v = float(b.volume)
        high, low, close = float(b.high), float(b.low), float(b.close)
        if not all(math_isfinite(x) for x in (v, high, low, close)) or v <= 0 or low > high:
            return None
        valid.append(((high + low + close) / 3, v))
    if not valid:
        return None
    total = sum(v for _, v in valid)
    weighted = sum(p * v for p, v in valid) / total
    variance = sum(v * ((p - weighted) ** 2) for p, v in valid) / total
    deviation = sqrt(variance)
    return SessionVWAP(
        vwap=round(weighted, 5),
        upper_band_1=round(weighted + stddev_mult1 * deviation, 5),
        lower_band_1=round(weighted - stddev_mult1 * deviation, 5),
        upper_band_2=round(weighted + stddev_mult2 * deviation, 5),
        lower_band_2=round(weighted - stddev_mult2 * deviation, 5),
        total_volume=round(total, 2),
        session_name=name,
        anchor_utc=start.isoformat(),
    )
