"""Publish a bounded, read-only MT5 candle snapshot for local consumers."""
from __future__ import annotations

import json
import os
from datetime import UTC, datetime, timedelta
from itertools import pairwise
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any

TIMEFRAME_MINUTES = {"M1": 1, "M5": 5, "M15": 15, "M30": 30, "H1": 60, "H4": 240}
BAR_COUNT = 50


def candle_export_path(data_dir: Path) -> Path:
    return data_dir / "runtime" / "candles_latest.json"


def unavailable_snapshot(reason: str, now: datetime | None = None) -> dict[str, Any]:
    return {"schema_version": 1, "status": "UNAVAILABLE", "reason": reason,
            "attempted_at_utc": now.isoformat() if now else None, "captured_at_utc": None, "symbols": {}}


def publish_candles(path: Path, snapshot: dict[str, Any], *, seed: bool = False) -> bool:
    """Replace a complete JSON file, or publish a seed without replacing a reader's data."""
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if path.parent.is_symlink():
        raise ValueError("CANDLE_EXPORT_SYMLINK_DIRECTORY")
    data = json.dumps(snapshot, allow_nan=False, separators=(",", ":")) + "\n"
    temp: Path | None = None
    try:
        with NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
                                prefix=".candles-", delete=False) as handle:
            temp = Path(handle.name)
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        if seed:
            try:
                os.link(temp, path)
            except FileExistsError:
                return False
        else:
            os.replace(temp, path)
        return True
    finally:
        if temp is not None:
            temp.unlink(missing_ok=True)


def seed_candle_export(data_dir: Path) -> bool:
    return publish_candles(candle_export_path(data_dir), unavailable_snapshot("AWAITING_CAPTURE"), seed=True)


def _has_unexpected_bar_gap(bars: tuple[Any, ...], interval: timedelta, *, is_crypto: bool) -> bool:
    from forex_ai.runtime.resilience import (
        _expected_crypto_sunday_maintenance_gap,
        _expected_daily_rollover_gap,
        _expected_weekend_gap,
    )

    for left, right in pairwise(bars):
        # MT5 timestamps mark opens: only the time after the prior bar is missing.
        gap_start = left.time_utc + interval
        reopen = right.time_utc
        if reopen == gap_start:
            continue
        if reopen < gap_start:
            return True
        if _expected_daily_rollover_gap(gap_start, reopen, allow_weekend=is_crypto):
            continue
        if is_crypto and _expected_crypto_sunday_maintenance_gap(gap_start, reopen):
            continue
        if not is_crypto and _expected_weekend_gap(left.time_utc, reopen):
            friday = left.time_utc.replace(hour=0, minute=0, second=0, microsecond=0)
            if (friday.weekday() == 4 and left.time_utc <= friday + timedelta(hours=22)
                    and gap_start >= friday + timedelta(hours=20)
                    and friday + timedelta(days=2, hours=20) <= reopen <= friday + timedelta(days=3)):
                continue
        return True
    return False


def _series(symbol: str, timeframe: str, rows: list[dict], now: datetime) -> dict[str, Any]:
    from forex_ai.integration.adapters import timeframe_snapshot
    from forex_ai.runtime.market_schedule import new_entries_allowed

    interval = timedelta(minutes=TIMEFRAME_MINUTES[timeframe])
    is_crypto = symbol.upper().startswith(("BTC", "ETH", "LTC", "XRP"))
    try:
        tf = timeframe_snapshot(timeframe, sorted(rows, key=lambda row: int(row["time"])))
        observed = tf.closed_bars + ((tf.current_bar,) if tf.current_bar is not None else ())
        bars = tuple(bar for bar in observed if bar.time_utc + interval <= now)[-BAR_COUNT:]
        last_closed = bars[-1].time_utc + interval if bars else None
    except (KeyError, ValueError, TypeError, OverflowError, OSError):
        bars, last_closed = (), None
    age = (now - last_closed).total_seconds() if last_closed is not None else None
    if age is None:
        status = "UNAVAILABLE"
    elif age >= 2 * interval.total_seconds():
        status = "OFF_SESSION" if not new_entries_allowed(now, symbol) else "STALE"
    elif _has_unexpected_bar_gap(bars, interval, is_crypto=is_crypto):
        status = "GAPPED_BARS"
    else:
        status = "OK" if len(bars) == BAR_COUNT else "INSUFFICIENT_BARS"
    return {
        "status": status,
        "last_closed_at_utc": last_closed.isoformat() if last_closed else None,
        "age_seconds": age,
        "bars": [{"open_time_utc": bar.time_utc.isoformat(), "open": bar.open,
                  "high": bar.high, "low": bar.low, "close": bar.close} for bar in bars],
    }


def capture_candles(client: Any, symbols: tuple[str, ...], *, now: datetime) -> dict[str, Any]:
    """Fetch only identity for symbol mapping and OHLC; never expose that identity."""
    from forex_ai.mt5.account_symbols import resolve_account_symbol

    if now.tzinfo is None:
        raise ValueError("CANDLE_EXPORT_UTC_REQUIRED")
    now = now.astimezone(UTC)
    def identity(row: dict) -> tuple:
        return tuple(row.get(key) for key in ("login", "server", "currency"))

    account = client.account_info()
    if not isinstance(account, dict) or not all(identity(account)):
        return unavailable_snapshot("MT5_ACCOUNT_UNAVAILABLE", now)
    available = client.symbol_candidates(symbols)
    mapping = {symbol: resolve_account_symbol(symbol, available, account) for symbol in symbols}
    constants = client.constants()
    frames = {tf: constants[tf] for tf in TIMEFRAME_MINUTES if tf in constants}
    actuals = tuple(dict.fromkeys(actual for actual in mapping.values() if actual is not None))
    raw = client.bars_universe_bundle(actuals, frames, BAR_COUNT + 1) if actuals and frames else {}
    confirmed = client.account_info()
    if not isinstance(confirmed, dict) or identity(confirmed) != identity(account):
        return unavailable_snapshot("MT5_ACCOUNT_CHANGED", now)
    result = {
        symbol: {"broker_symbol": actual, "timeframes": {
            tf: _series(symbol, tf, (raw.get(actual) or {}).get(tf) or [], now)
            for tf in TIMEFRAME_MINUTES
        }} for symbol, actual in mapping.items()
    }
    statuses = [series["status"] for row in result.values() for series in row["timeframes"].values()]
    status = "OK" if statuses and all(state == "OK" for state in statuses) else "DEGRADED"
    return {"schema_version": 1, "status": status, "attempted_at_utc": now.isoformat(),
            "captured_at_utc": now.isoformat() if actuals and frames else None, "symbols": result}
