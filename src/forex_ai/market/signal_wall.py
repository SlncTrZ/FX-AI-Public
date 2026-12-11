"""Versioned, read-only 8x14 Signal Wall evidence from *closed* candles.

Independent from the legacy strategy matrix, risk, scanner and execution policy.
All candlestick recognition uses existing ATR-aware market.candles primitives.
"""
from __future__ import annotations

import hashlib
import json
import math
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Mapping

from forex_ai.integration.adapters import timeframe_snapshot
from forex_ai.journal.db import log_audit_event, session
from forex_ai.market.candles import (
    candle_shape, is_bearish_engulfing, is_bullish_engulfing,
    is_bearish_pinbar, is_bullish_pinbar,
    is_morning_star, is_evening_star, is_inside_bar, is_inside_bar_fakeout,
)
from forex_ai.market.indicators import atr, bollinger_squeeze, dmi_adx, ema, rsi, supertrend
from forex_ai.strategy.contracts import fingerprint

POLICY = "signal-wall-v1"
EVENT = "SIGNAL_WALL_OBSERVATION"
DURATIONS = {"M1": timedelta(minutes=1), "M5": timedelta(minutes=5),
             "M15": timedelta(minutes=15), "M30": timedelta(minutes=30),
             "H1": timedelta(hours=1)}
FRESHNESS = {"M1": timedelta(minutes=7), "M5": timedelta(minutes=12),
             "M15": timedelta(minutes=30), "M30": timedelta(minutes=55),
             "H1": timedelta(minutes=90)}
TIMEFRAMES = ("M1","M5","M15","H1")
COLUMNS = (
    ("RSI", "RSI14 > 50 / < 50"), ("EMA", "EMA20 > EMA50"),
    ("ADX", "ADX14 >= 20, +DI vs -DI"), ("VOL", "Volume >=1.15x SMA20 + candle"),
    ("ST", "Supertrend10/3"), ("SQZ", "Squeeze release + momentum"),
    ("ENG", "Bull/Bear engulfing ATR filtered"), ("PIN", "Bull/Bear pinbar ATR filtered"),
    ("DOJ", "Doji <= 10% body / candle range"),
    ("STAR", "Morning/Evening Star ATR filtered"),
    ("INS", "Inside bar / 3-bar fakeout"),
    ("BOS", "Close breaks prior 20-bar high/low"),
    ("SWP", "Liquidity sweep/reclaim prior 20-bar level"),
    ("FVG", "Three-candle unfilled FVG >= 0.15 ATR"),
)
_STATES = {"BULL", "BEAR", "NEUTRAL", "UNKNOWN", "STALE"}
UTC = timezone.utc


def cell(state: str = "UNKNOWN", *, value: float | None = None,
         rule: str = "", closed_utc: str | None = None) -> dict:
    assert state in _STATES
    return {"state": state, "value": round(value, 5) if value is not None and math.isfinite(value) else None,
            "rule": rule, "closed_utc": closed_utc}


def state_for(bull: bool, bear: bool) -> str:
    return "BULL" if bull and not bear else "BEAR" if bear and not bull else "NEUTRAL"


def closed_bars(raw: list[dict], tf: str, now: datetime):
    ordered = sorted(raw, key=lambda r: int(r["time"]))
    snapshot = timeframe_snapshot(tf, ordered)
    bars = snapshot.closed_bars
    if snapshot.current_bar is not None and snapshot.current_bar.time_utc + DURATIONS[tf] <= now:
        bars = (*bars, snapshot.current_bar)
    return bars


def metrics(bars, tf: str, now: datetime) -> list[dict]:
    missing = [cell(rule=rule) for _, rule in COLUMNS]
    if len(bars) < 60:
        return missing
    last = bars[-1]
    close = last.time_utc + DURATIONS[tf]
    closed_iso = close.isoformat()
    if close > now or now - close > FRESHNESS[tf]:
        return [cell("STALE", rule=rule, closed_utc=closed_iso) for _, rule in COLUMNS]
    prev = bars[-2]
    a = atr(bars, 14)
    closes = [b.close for b in bars]
    r = rsi(closes, 14)
    fast, slow = ema(closes, 20), ema(closes, 50)
    adx = dmi_adx(bars, 14)
    st = supertrend(bars, 10, 3.0)
    base = sum(b.volume for b in bars[-21:-1]) / 20
    ratio = last.volume / base if base > 0 else None
    sq = bollinger_squeeze(bars, 20, 2.0, 1.5)
    before_sq = bollinger_squeeze(bars[:-1], 20, 2.0, 1.5)
    released = bool(sq and before_sq and before_sq.squeeze_on and not sq.squeeze_on)
    engulf_up = is_bullish_engulfing(prev, last, a) if a > 0 else False
    engulf_down = is_bearish_engulfing(prev, last, a) if a > 0 else False
    pin_up = is_bullish_pinbar(last, a) if a > 0 else False
    pin_down = is_bearish_pinbar(last, a) if a > 0 else False
    shape = candle_shape(last, a if a > 0 else None)
    doji = shape.range > 0 and shape.body_ratio <= .10
    morning = is_morning_star(bars[-3], prev, last, a) if a > 0 else False
    evening = is_evening_star(bars[-3], prev, last, a) if a > 0 else False
    inside = is_inside_bar(prev, last)
    fakeout, side = is_inside_bar_fakeout(bars[-3], prev, last)
    ceiling = max(b.high for b in bars[-21:-1])
    floor = min(b.low for b in bars[-21:-1])
    bos_up, bos_down = last.close > ceiling, last.close < floor
    sweep_up = last.low < floor and last.close > floor and last.close > last.open
    sweep_down = last.high > ceiling and last.close < ceiling and last.close < last.open
    # FVG is a three-candle non-overlap. Require an ATR-scaled unfilled gap;
    # otherwise leave neutral instead of claiming persistence or a retracement.
    first = bars[-3]
    gap_up = last.low - first.high
    gap_down = first.low - last.high
    fvg_up = a > 0 and gap_up >= .15 * a
    fvg_down = a > 0 and gap_down >= .15 * a
    states = [
        state_for(r is not None and r > 50, r is not None and r < 50),
        state_for(fast > slow, fast < slow),
        state_for(bool(adx and adx.adx >= 20 and adx.plus_di > adx.minus_di),
                  bool(adx and adx.adx >= 20 and adx.minus_di > adx.plus_di)),
        state_for(ratio is not None and ratio >= 1.15 and last.close > last.open,
                  ratio is not None and ratio >= 1.15 and last.close < last.open),
        state_for(bool(st and st.trend == "UP"), bool(st and st.trend == "DOWN")),
        state_for(bool(released and sq.momentum_direction == "UP"),
                  bool(released and sq.momentum_direction == "DOWN")),
        state_for(engulf_up, engulf_down), state_for(pin_up, pin_down),
        "NEUTRAL", state_for(morning, evening),
        state_for(fakeout and side == "BULLISH_SWEEP", fakeout and side == "BEARISH_SWEEP"),
        state_for(bos_up, bos_down), state_for(sweep_up, sweep_down),
        state_for(fvg_up, fvg_down),
    ]
    values = [
        r, fast - slow, adx.adx if adx else None, ratio, st.value if st else None,
        sq.bandwidth if sq else None, float(engulf_up or engulf_down), float(pin_up or pin_down),
        shape.body_ratio if doji else None, float(morning or evening),
        float(fakeout or inside), last.close, last.close, max(gap_up, gap_down, 0),
    ]
    # An ordinary inside bar and Doji are neutral events, never directional entry.
    if inside and not fakeout:
        values[10] = 1.0
    return [
        {**cell(state, value=value, rule=description, closed_utc=closed_iso),
         "pattern_present": bool(doji) if key == "DOJ" else
         bool(inside or fakeout) if key == "INS" else state in ("BULL", "BEAR")}
        for (key, description), state, value in zip(COLUMNS, states, values, strict=True)
    ]


def build_wall(symbol: str, *, bars_by_tf: Mapping[str, list[dict]],
               market_state: str, now_utc: datetime) -> dict:
    now = now_utc.astimezone(UTC)
    out = []
    for tf in TIMEFRAMES:
        if market_state != "ACTIVE":
            cells = [cell("STALE", rule=description) for _, description in COLUMNS]
        else:
            try:
                cells = metrics(closed_bars(bars_by_tf.get(tf, []), tf, now), tf, now)
            except (KeyError, TypeError, ValueError, OverflowError):
                cells = [cell(rule=description) for _, description in COLUMNS]
        out.append({"timeframe": tf, "cells": [
            {"indicator": key, **c} for (key, _), c in zip(COLUMNS, cells, strict=True)
        ]})
    result = {"policy_version": POLICY, "symbol": symbol,
              "market_state": market_state, "observed_at": now.isoformat(),
              "columns": [{"id": key, "description": label} for key, label in COLUMNS],
              "timeframes": out, "diagnostic_only": True}
    # Evidence ID is independent of observer heartbeat, to dedupe D3 requests.
    result["evidence_fingerprint"] = fingerprint({
        "policy": POLICY, "symbol": symbol, "timeframes": [
            {"timeframe": row["timeframe"], "cells": [
                (c["indicator"], c["state"], c.get("closed_utc"), c.get("pattern_present"))
                for c in row["cells"]]} for row in out]})
    return result


def observe_wall(db_path: Path, result: dict) -> dict:
    # Heartbeat per one-minute market-observation cycle. Identical evidence on a
    # subsequent cycle remains fresh without flooding the journal.
    bucket = int(datetime.fromisoformat(result["observed_at"]).timestamp()) // 60
    identity = hashlib.sha256(f"{EVENT}:{result['symbol']}:{result['evidence_fingerprint']}:{bucket}".encode()).hexdigest()
    with session(db_path) as con:
        exists = con.execute("SELECT 1 FROM audit_events WHERE event_type=? AND entity_id=? LIMIT 1",
                             (EVENT, identity)).fetchone()
    if not exists:
        log_audit_event(db_path, event_type=EVENT, source="signal_wall_observer",
                        symbol=result["symbol"], entity_id=identity, payload=result)
    return result
