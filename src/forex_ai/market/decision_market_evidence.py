"""Bounded point-in-time OHLC/EMA evidence for protocol-neutral decision research.

Built from the observer's existing MT5 bar bundle; never from forming bars,
future timestamps, account metadata, or an order path. No trade permissions.
"""
from __future__ import annotations

import hashlib
import json
import math
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Mapping

from forex_ai.journal.db import log_audit_event, session
from forex_ai.market.indicators import (
    atr,
    choppiness_index,
    dmi_adx,
    kama,
    linear_regression,
)
from forex_ai.market.signal_wall import closed_bars
from forex_ai.market.regime_classifier import classify_detailed_regime

UTC = timezone.utc
SCHEMA_VERSION = "decision-market-evidence-v1"
EVENT = "DECISION_CLOSED_MARKET_EVIDENCE"

D3_SCHEMA_VERSION = "d3-market-evidence-v1"
D3_EVENT = "D3_CLOSED_MARKET_EVIDENCE"
SUPPORTED_SCHEMA_VERSIONS = {SCHEMA_VERSION, D3_SCHEMA_VERSION}
SUPPORTED_EVENTS = {EVENT, D3_EVENT}

DURATIONS = {
    "M5": timedelta(minutes=5),
    "M15": timedelta(minutes=15),
    "H1": timedelta(hours=1),
}
MAX_AGE = {
    "M5": timedelta(minutes=12),
    "M15": timedelta(minutes=30),
    "H1": timedelta(hours=3),
}
WARMUP = 220
ROWS_OUT = {"M5": 20, "M15": 20, "H1": 20}


def _emas(closes: list[float], period: int) -> list[float]:
    """One causal pass; the EMA for each bar sees no subsequent close."""
    alpha = 2 / (period + 1)
    current = float(closes[0])
    values = []
    for close in closes:
        current += alpha * (float(close) - current)
        values.append(current)
    return values


def _timeframe(raw: list[dict], tf: str, as_of_utc: datetime) -> dict:
    duration = DURATIONS[tf]
    ordered = sorted(raw, key=lambda row: int(row["time"]))
    bars = [bar for bar in closed_bars(ordered, tf, as_of_utc)
            if bar.time_utc + duration <= as_of_utc]
    if len(bars) < WARMUP:
        return {"status": "INSUFFICIENT_HISTORY", "bars": []}
    closed_at = bars[-1].time_utc + duration
    if not timedelta(0) <= as_of_utc - closed_at <= MAX_AGE[tf]:
        return {"status": "STALE", "closed_utc": closed_at.isoformat(), "bars": []}

    closes = [float(b.close) for b in bars]
    if not all(math.isfinite(v) and v > 0 for b in bars
               for v in (b.open, b.high, b.low, b.close)):
        return {"status": "INVALID_BAR", "bars": []}
    tracks = {p: _emas(closes, p) for p in (20, 50, 200)}
    volatility = atr(bars, 14)
    dmi = dmi_adx(bars, 14)
    if not math.isfinite(volatility) or volatility <= 0 or dmi is None:
        return {"status": "INVALID_INDICATORS", "bars": []}

    recent = bars[-20:]
    width = max(b.high for b in recent) - min(b.low for b in recent)
    width_atr = width / volatility
    slope = (tracks[50][-1] - tracks[50][-5]) / volatility
    # Experimental labels only: not calibrated and never used for admission.
    chop_val = choppiness_index(bars, 14)
    lr_val = linear_regression(closes, 20, atr_value=volatility)
    kama_val = kama(closes, 10)
    detail = classify_detailed_regime(bars, period=30)

    if dmi.adx < 20 and abs(slope) <= 0.22:
        range_class = ("SIDEWAY_NARROW" if width_atr <= 3 else
                       "SIDEWAY_WIDE" if width_atr >= 6 else "SIDEWAY_MEDIUM")
    else:
        range_class = "DIRECTIONAL_OR_TRANSITION"
    count = ROWS_OUT[tf]
    offset = len(bars) - count
    samples = []
    for i, bar in enumerate(bars[-count:], start=offset):
        samples.append({
            "closed_utc": (bar.time_utc + duration).isoformat(),
            "open": round(bar.open, 7), "high": round(bar.high, 7),
            "low": round(bar.low, 7), "close": round(bar.close, 7),
            "ema20": round(tracks[20][i], 7),
            "ema50": round(tracks[50][i], 7),
            "ema200": round(tracks[200][i], 7),
        })
    return {"status": "FRESH", "closed_utc": closed_at.isoformat(),
            "bars": samples,
            "atr14": round(volatility, 7),
            "adx14": round(dmi.adx, 5),
            "range_width_price": round(width, 7),
            "range_width_atr": round(width_atr, 5),
            "ema50_slope_atr": round(slope, 5),
            "chop_index": round(chop_val, 2) if chop_val is not None else None,
            "linreg_r2": round(lr_val.r_squared, 4) if lr_val is not None else None,
            "linreg_slope": round(lr_val.slope, 6) if lr_val is not None else None,
            "linreg_slope_atr": lr_val.slope_atr if lr_val is not None else None,
            "linreg_angle_atr_deg": lr_val.angle_atr_deg if lr_val is not None else None,
            "kama": round(kama_val, 5) if kama_val is not None else None,
            "kama_direction": detail.kama_direction if detail else None,
            "micro_regime": detail.to_evidence_dict() if detail else None,
            "volume_source": "broker_ohlcv_tick_volume_proxy",
            "macro_event_status": "UNVERIFIED_IN_BAR_BUNDLE",
            "range_class": range_class, "range_policy": "research-provisional-v2"}


def build_market_evidence(symbol: str, bars_by_tf: Mapping[str, list[dict]], *,
                          as_of_utc: datetime, schema_version: str = SCHEMA_VERSION) -> dict:
    """Build immutable evidence keyed by the actual closed-bar values."""
    if as_of_utc.tzinfo is None:
        raise ValueError("MARKET_EVIDENCE_NAIVE_ASOF")
    as_of = as_of_utc.astimezone(UTC)
    frames = {}
    for tf in DURATIONS:
        rows = bars_by_tf.get(tf)
        try:
            frames[tf] = (_timeframe(rows, tf, as_of) if rows
                          else {"status": "MISSING_BARS", "bars": []})
        except (TypeError, ValueError, KeyError, OverflowError):
            frames[tf] = {"status": "INVALID_BARS", "bars": []}
    packet = {"schema_version": schema_version, "symbol": symbol,
              "timeframes": frames, "diagnostic_only": True}
    body = json.dumps(packet, sort_keys=True, separators=(",", ":"), allow_nan=False)
    packet["fingerprint"] = hashlib.sha256(body.encode()).hexdigest()
    return packet


def observe_market_evidence(db_path: Path, packet: dict, *, event_type: str | None = None) -> str:
    """Idempotent audit: a heartbeat must not duplicate the same OHLC packet."""
    schema = packet.get("schema_version")
    if schema not in SUPPORTED_SCHEMA_VERSIONS or packet.get("diagnostic_only") is not True:
        raise ValueError("MARKET_EVIDENCE_INVALID_POLICY")
    identity = packet["fingerprint"]
    evt = event_type or (D3_EVENT if schema == D3_SCHEMA_VERSION else EVENT)
    with session(db_path) as con:
        exists = con.execute(
            "SELECT 1 FROM audit_events WHERE event_type IN (?, ?) AND entity_id=? LIMIT 1",
            (EVENT, D3_EVENT, identity),
        ).fetchone()
    if not exists:
        log_audit_event(db_path, event_type=evt, source="closed_bar_evidence",
                        symbol=packet["symbol"], entity_id=identity, payload=packet)
    return identity


def load_market_evidence(db_path: Path, fingerprint: str) -> dict | None:
    """Read one exact fingerprint; supports both DECISION_CLOSED_MARKET_EVIDENCE and D3_CLOSED_MARKET_EVIDENCE."""
    if not isinstance(fingerprint, str) or len(fingerprint) != 64:
        return None
    with session(db_path) as con:
        row = con.execute(
            "SELECT payload_json FROM audit_events WHERE event_type IN (?, ?) AND entity_id=? "
            "ORDER BY id DESC LIMIT 1", (EVENT, D3_EVENT, fingerprint),
        ).fetchone()
    if row is None:
        return None
    try:
        packet = json.loads(row["payload_json"])
        if (packet.get("fingerprint") != fingerprint
                or packet.get("schema_version") not in SUPPORTED_SCHEMA_VERSIONS
                or packet.get("diagnostic_only") is not True):
            return None
        body = {k: v for k, v in packet.items() if k != "fingerprint"}
        digest = hashlib.sha256(json.dumps(
            body, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()).hexdigest()
        return packet if digest == fingerprint else None
    except (TypeError, KeyError, ValueError, OverflowError):
        return None


__all__ = [
    "D3_EVENT",
    "D3_SCHEMA_VERSION",
    "DURATIONS",
    "EVENT",
    "MAX_AGE",
    "ROWS_OUT",
    "SCHEMA_VERSION",
    "SUPPORTED_EVENTS",
    "SUPPORTED_SCHEMA_VERSIONS",
    "WARMUP",
    "_emas",
    "_timeframe",
    "build_market_evidence",
    "load_market_evidence",
    "observe_market_evidence",
]
