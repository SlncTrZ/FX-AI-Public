"""SL distance and broker stop floor normalization helpers across assets."""
from __future__ import annotations

from typing import Any


def resolve_broker_stop_floor(snapshot: Any, configured_val: float = 0.0) -> float:
    """Compute broker minimum stop distance from contract metadata when available."""
    contract = None
    ctx = getattr(snapshot, "context", None)
    if isinstance(ctx, dict):
        contract = ctx.get("contract")
    if contract is None:
        return max(0.0, float(configured_val or 0.0))
    if isinstance(contract, dict):
        stops_level = float(contract.get("trade_stops_level", 0) or 0)
        freeze_level = float(contract.get("trade_freeze_level", 0) or 0)
        point = float(contract.get("point", 0.0) or 0.0)
    else:
        stops_level = float(getattr(contract, "trade_stops_level", 0) or 0)
        freeze_level = float(getattr(contract, "trade_freeze_level", 0) or 0)
        point = float(getattr(contract, "point", 0.0) or 0.0)
    spread = max(0.0, float(getattr(snapshot, "ask", 0.0) or 0.0) - float(getattr(snapshot, "bid", 0.0) or 0.0))
    broker_floor = max(stops_level, freeze_level, 0.0) * point
    if broker_floor > 0:
        broker_floor += spread
    return max(float(configured_val or 0.0), broker_floor)


def _is_xau_symbol(symbol: str) -> bool:
    sym = symbol.upper()
    return "XAU" in sym or "GOLD" in sym


def _is_btc_symbol(symbol: str) -> bool:
    return "BTC" in symbol.upper()


def _is_jpy_symbol(symbol: str) -> bool:
    return "JPY" in symbol.upper()


def _plausible_override_for_symbol(symbol: str, value: float) -> bool:
    if value <= 0:
        return False
    if _is_xau_symbol(symbol):
        return True
    if _is_btc_symbol(symbol):
        return value >= 25.0
    if _is_jpy_symbol(symbol):
        return 0.01 <= value <= 5.0
    return 0.0001 <= value <= 0.05


def resolve_symbol_min_stop(
    symbol: str,
    configured_val: float = 0.0,
    *,
    snapshot: Any = None,
) -> float:
    """Xác định khoảng cách Stop Loss tối thiểu an toàn thích ứng theo lớp tài sản & broker spec."""
    broker_floor = resolve_broker_stop_floor(snapshot, 0.0) if snapshot is not None else 0.0
    sym = symbol.upper()
    if "XAU" in sym or "GOLD" in sym:
        base = max(configured_val, 5.0) if configured_val >= 1.0 else 6.0
    elif "BTC" in sym:
        base = max(configured_val, 150.0) if configured_val >= 10.0 else 300.0
    elif "JPY" in sym:
        base = configured_val if (0.05 <= configured_val <= 2.0) else 0.15
    else:
        # Standard FX (EURUSD, GBPUSD, AUDUSD, etc.)
        base = configured_val if (0.0005 <= configured_val <= 0.01) else 0.0015
    return max(base, broker_floor)


def resolve_symbol_sl_bounds(
    snapshot: Any,
    params: dict[str, Any] | Any,
    *,
    atr_val: float,
    default_min_sl_atr: float = 0.25,
    default_max_sl_atr: float = 8.0,
    legacy_xau_min_sl: float = 0.8,
    legacy_xau_max_sl: float = 5.5,
) -> tuple[float, float]:
    """Normalize SL min/max risk distance bounds across XAU, BTC, and FX symbols."""
    symbol = str(getattr(snapshot, "symbol", "XAUUSD"))
    broker_floor = resolve_broker_stop_floor(snapshot, 0.0)
    raw_min = params.get("min_sl_distance", legacy_xau_min_sl)
    raw_max = params.get("max_sl_distance", legacy_xau_max_sl)
    min_param = float(raw_min) if raw_min is not None else legacy_xau_min_sl
    max_param = float(raw_max) if raw_max is not None else legacy_xau_max_sl

    if "min_risk_atr" in params or "max_risk_atr" in params:
        min_atr = float(params.get("min_risk_atr", default_min_sl_atr))
        max_atr = float(params.get("max_risk_atr", default_max_sl_atr))
        lo = max(broker_floor, min_atr * atr_val)
        hi = max(lo * 1.25, max_atr * atr_val)
        return lo, hi

    if _is_xau_symbol(symbol):
        lo = max(min_param, broker_floor)
        hi = max(lo, max_param)
        return lo, hi

    spread = max(0.0, float(getattr(snapshot, "ask", 0.0) or 0.0) - float(getattr(snapshot, "bid", 0.0) or 0.0))
    atr_min = max(broker_floor, spread * 1.2, default_min_sl_atr * atr_val)
    atr_max = max(atr_min * 2.0, default_max_sl_atr * atr_val)

    min_is_legacy = abs(min_param - legacy_xau_min_sl) < 1e-9
    max_is_legacy = abs(max_param - legacy_xau_max_sl) < 1e-9

    lo = atr_min if (min_is_legacy or not _plausible_override_for_symbol(symbol, min_param)) else max(broker_floor, min_param)
    hi = atr_max if (max_is_legacy or not _plausible_override_for_symbol(symbol, max_param)) else max(lo, max_param)
    return lo, hi


def resolve_symbol_sl_buffer(
    snapshot: Any,
    params: dict[str, Any] | Any,
    *,
    atr_val: float,
    legacy_xau_buffer: float = 3.0,
    atr_mult: float = 0.5,
) -> float:
    """Normalize fixed-price Supertrend SL buffer for XAU vs BTC/FX symbols."""
    symbol = str(getattr(snapshot, "symbol", "XAUUSD"))
    raw_buf = float(params.get("sl_buffer", legacy_xau_buffer))
    if _is_xau_symbol(symbol):
        return raw_buf
    if abs(raw_buf - legacy_xau_buffer) < 1e-9 or not _plausible_override_for_symbol(symbol, raw_buf):
        return max(resolve_broker_stop_floor(snapshot, 0.0), atr_mult * atr_val)
    return raw_buf
