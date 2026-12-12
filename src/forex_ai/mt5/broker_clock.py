"""Account-scoped broker server-time offset verification and shared persistence.

Updated: 2026-12-05 00:10
All broker timestamp consumers read through ``broker_utc_offset_seconds()``.
This module verifies the broker server-to-UTC offset from multiple live,
advancing tick samples and persists the verified result atomically per account
so running workers, restarted workers, new workers, and timer jobs stay
synchronized without manual per-unit systemd overrides.
"""
from __future__ import annotations

import json
import os
import statistics
import tempfile
import threading
import time
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping, Sequence

_MAX_ABS_OFFSET_SECONDS = 14 * 3600
_SNAP_GRID_SECONDS = 900  # 15-minute grid covers all global timezone offsets.
_CLOCK_PATH_ENV = "FOREX_AI_BROKER_CLOCK_PATH"

_cache_lock = threading.Lock()
_cached_key: tuple[str, int, int] | None = None
_cached_doc: dict[str, Any] | None = None


@dataclass(frozen=True)
class TickClockSample:
    symbol: str
    broker_time_ms: int
    observed_utc_ms: int


@dataclass(frozen=True)
class BrokerClockState:
    account_fingerprint: str
    server: str
    status: str  # "VERIFIED" | "UNVERIFIED"
    offset_seconds: int | None
    sample_count: int
    distinct_tick_times: int
    verified_at_utc: str
    reason: str


def broker_clock_state_path(path: Path | None = None) -> Path:
    if path is not None:
        return Path(path).expanduser()
    explicit = (os.getenv(_CLOCK_PATH_ENV) or "").strip()
    if explicit:
        return Path(explicit).expanduser()
    cfg_dir = (os.getenv("FOREX_AI_CONFIG_DIR") or "").strip()
    if cfg_dir:
        return Path(cfg_dir).expanduser() / "broker-clock.json"
    return Path.home() / ".config" / "forex-ai" / "broker-clock.json"


def _read_active_account_fingerprint() -> str | None:
    cfg_dir = (os.getenv("FOREX_AI_CONFIG_DIR") or "").strip()
    fp_path = (
        Path(cfg_dir).expanduser() / "account_fingerprint"
        if cfg_dir
        else Path.home() / ".config" / "forex-ai" / "account_fingerprint"
    )
    try:
        if fp_path.is_file():
            val = fp_path.read_text(encoding="utf-8").strip()
            return val or None
    except OSError:
        return None
    return None


def verify_broker_clock_samples(
    samples: Sequence[TickClockSample],
    *,
    account_fingerprint: str,
    server: str,
    now_utc: datetime | None = None,
    min_samples: int = 3,
    min_distinct_times: int = 2,
    max_spread_seconds: float = 30.0,
    max_residual_seconds: float = 60.0,
) -> BrokerClockState:
    """Verify broker server UTC offset from multiple advancing live ticks.

    Never guesses an offset when samples are missing, static (closed market),
    inconsistent, or outside valid timezone bounds.
    """
    ts = (now_utc or datetime.now(timezone.utc)).astimezone(timezone.utc).isoformat()
    fp = str(account_fingerprint or "").strip()
    srv = str(server or "").strip()
    valid = [s for s in samples if int(s.broker_time_ms) > 0 and int(s.observed_utc_ms) > 0]
    distinct_times = len({int(s.broker_time_ms) for s in valid})

    if len(valid) < min_samples:
        return BrokerClockState(
            account_fingerprint=fp,
            server=srv,
            status="UNVERIFIED",
            offset_seconds=None,
            sample_count=len(valid),
            distinct_tick_times=distinct_times,
            verified_at_utc=ts,
            reason="INSUFFICIENT_UPDATING_TICKS",
        )

    # Require real forward movement in broker timestamps so closed-market static ticks cannot verify.
    if distinct_times < min_distinct_times:
        return BrokerClockState(
            account_fingerprint=fp,
            server=srv,
            status="UNVERIFIED",
            offset_seconds=None,
            sample_count=len(valid),
            distinct_tick_times=distinct_times,
            verified_at_utc=ts,
            reason="MARKET_CLOSED_OR_STATIC_TICKS",
        )

    deltas = [(int(s.broker_time_ms) - int(s.observed_utc_ms)) / 1000.0 for s in valid]
    if max(deltas) - min(deltas) > max_spread_seconds:
        return BrokerClockState(
            account_fingerprint=fp,
            server=srv,
            status="UNVERIFIED",
            offset_seconds=None,
            sample_count=len(valid),
            distinct_tick_times=distinct_times,
            verified_at_utc=ts,
            reason="INCONSISTENT_OFFSET_SAMPLES",
        )

    med = statistics.median(deltas)
    snapped = int(round(med / _SNAP_GRID_SECONDS) * _SNAP_GRID_SECONDS)
    if abs(snapped) > _MAX_ABS_OFFSET_SECONDS:
        return BrokerClockState(
            account_fingerprint=fp,
            server=srv,
            status="UNVERIFIED",
            offset_seconds=None,
            sample_count=len(valid),
            distinct_tick_times=distinct_times,
            verified_at_utc=ts,
            reason="OFFSET_OUT_OF_RANGE",
        )

    if abs(med - snapped) > max_residual_seconds:
        return BrokerClockState(
            account_fingerprint=fp,
            server=srv,
            status="UNVERIFIED",
            offset_seconds=None,
            sample_count=len(valid),
            distinct_tick_times=distinct_times,
            verified_at_utc=ts,
            reason="TICKS_STALE_OR_CLOCK_RESIDUAL_EXCEEDED",
        )

    return BrokerClockState(
        account_fingerprint=fp,
        server=srv,
        status="VERIFIED",
        offset_seconds=snapped,
        sample_count=len(valid),
        distinct_tick_times=distinct_times,
        verified_at_utc=ts,
        reason="VERIFIED_LIVE_TICKS",
    )


def _load_document(path: Path) -> dict[str, Any] | None:
    global _cached_key, _cached_doc
    try:
        st = path.stat()
    except OSError:
        return None
    key = (str(path), st.st_mtime_ns, st.st_size)
    with _cache_lock:
        if _cached_key == key and _cached_doc is not None:
            return _cached_doc
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, ValueError):
        return None
    if not isinstance(raw, dict) or raw.get("schema_version") != 1:
        return None
    with _cache_lock:
        _cached_key = key
        _cached_doc = raw
    return raw


def save_broker_clock_state(state: BrokerClockState, *, path: Path | None = None) -> Path:
    """Persist account-scoped broker clock state atomically."""
    global _cached_key, _cached_doc
    target = broker_clock_state_path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    doc = _load_document(target)
    accounts: dict[str, Any] = dict(doc.get("accounts", {})) if isinstance(doc, dict) and isinstance(doc.get("accounts"), dict) else {}
    accounts[state.account_fingerprint] = asdict(state)
    payload = {
        "schema_version": 1,
        "active_account_fingerprint": state.account_fingerprint,
        "accounts": accounts,
    }
    encoded = json.dumps(payload, indent=2, sort_keys=True) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=".broker-clock.", suffix=".tmp", dir=str(target.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(encoded)
        os.replace(tmp_name, target)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    with _cache_lock:
        _cached_key = None
        _cached_doc = None
    return target


def load_broker_clock_state(
    *,
    account_fingerprint: str | None = None,
    path: Path | None = None,
) -> BrokerClockState | None:
    """Load the persisted clock state for the specified or active account."""
    target = broker_clock_state_path(path)
    doc = _load_document(target)
    if not doc:
        return None
    accounts = doc.get("accounts")
    if not isinstance(accounts, dict):
        return None
    fp = account_fingerprint or _read_active_account_fingerprint() or doc.get("active_account_fingerprint")
    if not fp or fp not in accounts:
        return None
    entry = accounts[fp]
    if not isinstance(entry, dict):
        return None
    try:
        offset = entry.get("offset_seconds")
        offset_int = int(offset) if offset is not None else None
        return BrokerClockState(
            account_fingerprint=str(entry["account_fingerprint"]),
            server=str(entry.get("server") or ""),
            status=str(entry["status"]),
            offset_seconds=offset_int,
            sample_count=int(entry.get("sample_count") or 0),
            distinct_tick_times=int(entry.get("distinct_tick_times") or 0),
            verified_at_utc=str(entry.get("verified_at_utc") or ""),
            reason=str(entry.get("reason") or ""),
        )
    except (KeyError, TypeError, ValueError):
        return None


def resolve_verified_broker_offset_seconds(
    *,
    account_fingerprint: str | None = None,
    path: Path | None = None,
) -> int | None:
    """Return verified offset seconds for the active account, or None if unverified."""
    state = load_broker_clock_state(account_fingerprint=account_fingerprint, path=path)
    if state is None or state.status != "VERIFIED" or state.offset_seconds is None:
        return None
    if abs(state.offset_seconds) > _MAX_ABS_OFFSET_SECONDS:
        return None
    return state.offset_seconds


def probe_and_sync_broker_clock(
    read_raw_tick,
    *,
    symbols: Sequence[str],
    account_fingerprint: str,
    server: str,
    rounds: int = 3,
    interval_seconds: float = 0.4,
    sleep_fn=time.sleep,
    now_ms_fn=None,
    path: Path | None = None,
) -> BrokerClockState:
    """Sample live raw MT5 ticks over multiple rounds, verify offset, and persist."""
    clock_ms = now_ms_fn or (lambda: int(time.time() * 1000))
    samples_by_symbol: dict[str, list[TickClockSample]] = {}
    for r in range(max(1, rounds)):
        if r > 0 and interval_seconds > 0:
            sleep_fn(interval_seconds)
        for sym in symbols:
            raw = read_raw_tick(sym)
            if not isinstance(raw, Mapping):
                continue
            observed = int(clock_ms())
            t_msc = raw.get("time_msc")
            if t_msc is None and raw.get("time") is not None:
                t_msc = int(raw["time"]) * 1000
            if t_msc is not None and int(t_msc) > 0:
                samples_by_symbol.setdefault(sym, []).append(
                    TickClockSample(symbol=str(sym), broker_time_ms=int(t_msc), observed_utc_ms=observed)
                )
    # A closed symbol can return Friday's quote alongside an active weekend feed.
    # Use only streams that advance during this probe; conflicting active streams
    # still go through the same spread check and cannot verify an offset.
    advancing = [stream for stream in samples_by_symbol.values()
                 if len({sample.broker_time_ms for sample in stream}) > 1]
    samples = [sample for stream in advancing for sample in stream]
    if not samples:
        # Keep the existing static/insufficient distinction without letting
        # different stale timestamps across symbols appear to be movement.
        samples = max(samples_by_symbol.values(), key=len, default=[])
    if any(a.broker_time_ms > b.broker_time_ms for stream in advancing for a, b in zip(stream, stream[1:])):
        state = BrokerClockState(
            account_fingerprint=account_fingerprint,
            server=server,
            status="UNVERIFIED",
            offset_seconds=None,
            sample_count=len(samples),
            distinct_tick_times=len({sample.broker_time_ms for sample in samples}),
            verified_at_utc=datetime.fromtimestamp(clock_ms() / 1000.0, timezone.utc).isoformat(),
            reason="INCONSISTENT_OFFSET_SAMPLES",
        )
        save_broker_clock_state(state, path=path)
        return state
    state = verify_broker_clock_samples(
        samples,
        account_fingerprint=account_fingerprint,
        server=server,
        now_utc=datetime.fromtimestamp(clock_ms() / 1000.0, timezone.utc),
    )
    save_broker_clock_state(state, path=path)
    return state
