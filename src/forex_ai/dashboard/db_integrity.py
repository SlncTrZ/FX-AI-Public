"""Nonblocking, dashboard-only SQLite integrity sampling.

Wing: code | Topic: dashboard health | Updated: 2026-12-17 21:28
"""
from __future__ import annotations

import os
import sqlite3
import threading
import time
from collections.abc import Callable
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path

DB_INTEGRITY_UNKNOWN = "DB_INTEGRITY_UNKNOWN"
DB_INTEGRITY_STALE = "DB_INTEGRITY_STALE"
DB_INTEGRITY_FAILED = "DB_INTEGRITY_FAILED"

_UNKNOWN = "unknown"
_OK = "ok"
_STALE = "stale"
_FAILED = "failed"
_REASONS = {
    _UNKNOWN: DB_INTEGRITY_UNKNOWN,
    _STALE: DB_INTEGRITY_STALE,
    _FAILED: DB_INTEGRITY_FAILED,
}


@dataclass(frozen=True)
class IntegritySnapshot:
    state: str
    healthy: bool
    reason: str | None
    db_integrity: str
    age_seconds: float | None
    consecutive_failures: int


def _quick_check(path: Path) -> str:
    uri = f"{path.resolve().as_uri()}?mode=ro"
    with closing(sqlite3.connect(uri, uri=True, timeout=5)) as con:
        con.execute("PRAGMA busy_timeout=5000")
        row = con.execute("PRAGMA quick_check(1)").fetchone()
    if row is None:
        raise sqlite3.DatabaseError("QUICK_CHECK_EMPTY_RESULT")
    return str(row[0])


def _db_key(path: Path) -> str:
    return os.path.normcase(os.path.abspath(os.fspath(path)))


def _db_identity(path: Path) -> tuple[int, int] | None:
    """Stable identity for replacement detection; mtime is deliberately excluded."""
    try:
        stat = os.stat(path)
    except OSError:
        return None
    return (int(stat.st_dev), int(stat.st_ino))


class _DbState:
    __slots__ = (
        "checked_at",
        "consecutive_failures",
        "epoch",
        "identity",
        "next_retry_at",
        "path",
        "state",
        "worker_active",
    )

    def __init__(self, path: Path) -> None:
        self.path = path
        self.identity: tuple[int, int] | None = None
        self.epoch = 0
        self.state = _UNKNOWN
        self.checked_at: float | None = None
        self.consecutive_failures = 0
        self.next_retry_at = 0.0
        self.worker_active = False

    def invalidate(self, identity: tuple[int, int] | None) -> None:
        self.identity = identity
        self.epoch += 1
        self.state = _UNKNOWN
        self.checked_at = None
        self.consecutive_failures = 0
        self.next_retry_at = 0.0


def _backoff_delay(consecutive_failures: int, base: float, ceiling: float) -> float:
    exponent = max(0, consecutive_failures - 1)
    # Bound the exponent so a long failure streak cannot overflow float arithmetic.
    if exponent > 60:
        return ceiling
    return min(base * (2 ** exponent), ceiling)


class IntegritySampler:
    """One daemon integrity scan at a time per database, never on the caller thread."""

    def __init__(
        self,
        *,
        ttl_seconds: float = 300.0,
        backoff_seconds: float = 30.0,
        max_backoff_seconds: float = 600.0,
        clock: Callable[[], float] = time.monotonic,
        scanner: Callable[[Path], str] | None = None,
    ) -> None:
        self.ttl_seconds = float(ttl_seconds)
        self.backoff_seconds = float(backoff_seconds)
        self.max_backoff_seconds = float(max_backoff_seconds)
        self._clock = clock
        self._scanner = scanner
        self._lock = threading.Lock()
        self._states: dict[str, _DbState] = {}

    def _snapshot(self, entry: _DbState, now: float) -> IntegritySnapshot:
        state = entry.state
        if (
            state == _OK
            and entry.checked_at is not None
            and now - entry.checked_at >= self.ttl_seconds
        ):
            state = _STALE
        age = None if entry.checked_at is None else max(0.0, now - entry.checked_at)
        reason = _REASONS.get(state)
        return IntegritySnapshot(
            state=state,
            healthy=state == _OK,
            reason=reason,
            db_integrity=state,
            age_seconds=age,
            consecutive_failures=entry.consecutive_failures,
        )

    def observe(self, db_path: Path) -> IntegritySnapshot:
        """Return the cached integrity immediately and schedule a daemon scan if due."""
        path = Path(db_path)
        key = _db_key(path)
        identity = _db_identity(path)
        start_worker = False
        with self._lock:
            entry = self._states.get(key)
            now = self._clock()
            if entry is None:
                entry = _DbState(path)
                self._states[key] = entry
                entry.invalidate(identity)
                start_worker = identity is not None
            elif entry.identity != identity:
                # Replacement (different inode/device) invalidates all old results,
                # including an old failure or a result for a still-running old scan.
                entry.invalidate(identity)
                start_worker = identity is not None and not entry.worker_active
            else:
                if entry.state == _UNKNOWN:
                    start_worker = identity is not None
                elif entry.state == _OK:
                    start_worker = now - (entry.checked_at or 0.0) >= self.ttl_seconds
                elif entry.state == _FAILED:
                    start_worker = now >= entry.next_retry_at
                elif entry.state == _STALE:
                    start_worker = True
                if entry.worker_active:
                    start_worker = False
            snapshot = self._snapshot(entry, now)
            if start_worker and not entry.worker_active:
                entry.worker_active = True
                thread = threading.Thread(
                    target=self._scan_loop,
                    args=(key,),
                    name="forex-ai-db-integrity",
                    daemon=True,
                )
                try:
                    thread.start()
                except RuntimeError:
                    entry.worker_active = False
                    entry.state = _FAILED
                    entry.consecutive_failures += 1
                    entry.checked_at = None
                    entry.next_retry_at = now + _backoff_delay(
                        entry.consecutive_failures,
                        self.backoff_seconds,
                        self.max_backoff_seconds,
                    )
                    snapshot = self._snapshot(entry, now)
        return snapshot

    def _scan_loop(self, key: str) -> None:
        # Single worker per key while worker_active is true. A replacement
        # observed during a scan invalidates the epoch; that old result is
        # discarded and this same worker rescans the new inode (never two scans
        # at once).
        while True:
            with self._lock:
                entry = self._states.get(key)
                if entry is None or entry.identity is None:
                    if entry is not None:
                        entry.worker_active = False
                    return
                path = entry.path
                scan_epoch = entry.epoch
            try:
                result = str((self._scanner or _quick_check)(path))
            except Exception:  # noqa: BLE001 - daemon must fail closed, never hang unknown state
                result = _FAILED
            with self._lock:
                entry = self._states.get(key)
                if entry is None:
                    return
                if entry.epoch != scan_epoch:
                    # observe() saw a replacement while this scan was running.
                    # Discard the stale result and rescan the current identity.
                    continue
                actual_identity = _db_identity(path)
                if actual_identity != entry.identity:
                    # Unobserved replacement: discard the old result and rescan
                    # the current inode in this same worker.
                    entry.invalidate(actual_identity)
                    continue
                now = self._clock()
                if result == _OK:
                    entry.state = _OK
                    entry.checked_at = now
                    entry.consecutive_failures = 0
                    entry.next_retry_at = 0.0
                else:
                    entry.state = _FAILED
                    entry.checked_at = None
                    entry.consecutive_failures += 1
                    entry.next_retry_at = now + _backoff_delay(
                        entry.consecutive_failures,
                        self.backoff_seconds,
                        self.max_backoff_seconds,
                    )
                entry.worker_active = False
                return


INTEGRITY_SAMPLER = IntegritySampler()
