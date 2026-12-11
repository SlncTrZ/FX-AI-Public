"""Dedicated F10 watchdog polling loop for the next source version.
Wing: code | Topic: manual-watchdog | Updated: 2026-11-21 16:05
"""
from __future__ import annotations

import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path

from forex_ai.execution.manual_coordinator import (
    ManualCloseBroker,
    process_manual_close,
)
from forex_ai.execution.manual_bulk_close import process_manual_close_batch
from forex_ai.execution.manual_close_claim import (
    pending_close_claims,
    reconcile_close,
    reconcile_unknown_close,
)
from forex_ai.execution.manual_trade_watchdog import GRACE_SECONDS
from forex_ai.journal.db import session

POLL_INTERVAL_SECONDS = 0.05  # 50-ms discovery; 100-ms grace deadline
IDLE_POLL_INTERVAL_SECONDS = 0.5  # 0-position idle cadence (PERF-03)
BROKER_BACKOFF_MAX_SECONDS = 2.0
_BROKER_FAILURE_PREFIXES = (
    "BROKER_READBACK_ERROR", "POSITIONS_UNAVAILABLE",
    "RECONCILE_READBACK_ERROR", "RECONCILE_HISTORY_UNAVAILABLE",
    "RECONCILE_ORDER_HISTORY_UNAVAILABLE",
    "ACCOUNT_UNBOUND", "ACCOUNT_DRIFT", "OWNERSHIP_OR_ACCOUNT_UNAVAILABLE",
    "BULK:ACCOUNT_DRIFT", "BULK:POSITIONS_UNAVAILABLE",
    "BULK:WINDOW_UNAVAILABLE", "BULK:CLOCK_UNVERIFIED",
)
RECONCILE_INTERVAL_SECONDS = 1.0
PROTECT_INTERVAL_SECONDS = 1.0



def reconcile_pending_claims(
    *, db_path: Path, broker: ManualCloseBroker,
    account_fingerprint: str, clock: Callable[[], datetime],
) -> tuple[str, ...]:
    """Read-only broker discovery, durable close verification; NEVER send.

    A successful MT5 history query for the complete requested interval is
    positive readback. An empty or ambiguous result cannot certify CLOSED and
    cannot release a claim for a retry.
    """
    history_deals = getattr(broker, "history_deals", None)
    if not callable(history_deals):
        return ()  # Isolated fake brokers without history are not reconciled.
    try:
        pending = pending_close_claims(db_path, account_fingerprint)
        if not pending:
            return ()
        fresh = broker.positions()
        if not isinstance(fresh, list):
            return ("RECONCILE_POSITIONS_UNAVAILABLE",)
        first = min(datetime.fromisoformat(row["claimed_at_utc"]) for row in pending)
        now = clock()
        if first.tzinfo is None or now.tzinfo is None or now < first:
            return ("RECONCILE_CLOCK_UNVERIFIED",)
        # Include a small margin for the MT5 API's seconds-granularity query.
        # Opening ENTRY_IN deals in the margin do not prove an EXIT_OUT.
        start = (first - timedelta(seconds=2)).timestamp()
        end = (now + timedelta(seconds=2)).timestamp()
        deals = history_deals(start, end)
        if not isinstance(deals, list):
            return ("RECONCILE_HISTORY_UNAVAILABLE",)
        need_orders = any(row["state"] == "SEND_STARTED" for row in pending)
        orders: list[dict] = []
        if need_orders:
            history_orders = getattr(broker, "history_orders", None)
            if not callable(history_orders):
                return ("RECONCILE_ORDER_HISTORY_UNAVAILABLE",)
            orders = history_orders(start, end)
            if not isinstance(orders, list):
                return ("RECONCILE_ORDER_HISTORY_UNAVAILABLE",)
        if broker.fingerprint() != account_fingerprint:
            return ("RECONCILE_ACCOUNT_DRIFT",)
    except Exception:  # noqa: BLE001 - no broker effect, retain claims
        return ("RECONCILE_READBACK_ERROR",)

    outcomes: list[str] = []
    for claim in pending:
        try:
            if claim["state"] == "ACK":
                verdict = reconcile_close(
                    db_path, account_fingerprint, int(claim["ticket"]),
                    fresh, deals, True, now,
                )
            elif claim["state"] == "SEND_STARTED":
                verdict = reconcile_unknown_close(
                    db_path, account_fingerprint, int(claim["ticket"]),
                    fresh, deals, orders, True, now,
                )
            else:
                continue
            outcomes.append(f"RECONCILE:{claim['ticket']}:{verdict}")
        except Exception:  # noqa: BLE001 - quarantine this claim, continue next
            outcomes.append(f"RECONCILE:{claim['ticket']}:ERROR")
    return tuple(outcomes)


def poll_watchdog(
    *, db_path: Path, broker: ManualCloseBroker, now_utc: datetime,
    owned: Callable[[], tuple[set[int], set[str]]],
    clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    reconcile_due: bool = True,
    protected: Callable[[list[dict], str], tuple[str, ...]] | None = None,
    protect_due: bool = False,
    bulk: bool = False,
) -> tuple[str, ...]:
    """One nonblocking sweep; broker client lifecycle belongs to the caller."""
    try:
        rows = broker.positions()
        if not isinstance(rows, list):
            return ("POSITIONS_UNAVAILABLE",)
        # One bound account identity per snapshot; identity failure must not
        # terminate this managed loop or permit a send.
        fingerprint = broker.fingerprint()
    except Exception:  # noqa: BLE001 - temporary broker outage, no send
        return ("BROKER_READBACK_ERROR",)
    results: list[str] = []
    if bulk:
        try:
            results.extend(process_manual_close_batch(
                db_path=db_path, broker=broker, detected_rows=rows,
                account_fingerprint=fingerprint, owned=owned, clock=clock,
            ))
        except Exception as exc:  # noqa: BLE001 - keep UNKNOWN claims
            results.append(f"MANUAL_BULK_WATCHDOG_ERROR:{type(exc).__name__}")
    else:
        for row in rows:
            try:
                results.append(process_manual_close(
                    db_path=db_path, broker=broker, detected=row,
                    account_fingerprint=fingerprint, now_utc=now_utc,
                    owned=owned, clock=clock,
                ))
            except Exception as exc:  # noqa: BLE001 - isolate ticket, retain any UNKNOWN claim
                results.append(f"MANUAL_WATCHDOG_ERROR:{type(exc).__name__}")
    if reconcile_due:
        results.extend(reconcile_pending_claims(
            db_path=db_path, broker=broker,
            account_fingerprint=fingerprint, clock=clock,
        ))
    if protect_due and protected is not None:
        try:
            results.extend(protected(rows, fingerprint))
        except Exception as exc:  # noqa: BLE001 - isolated SL manager cannot kill F10
            results.append(f"MANUAL_PROTECTION_ERROR:{type(exc).__name__}")
    return tuple(results)



def next_grace_sleep(db_path: Path, *, now_utc: datetime, bulk: bool = False) -> float:
    """Deadline-aware poll interval after an observed missing-protection GRACE.

    Normal discovery stays at 50 ms. Only a position already in grace gets a
    shorter final sleep so an arbitrary 50-ms polling phase does not push the
    last readback far past first_seen+0.1 s.
    """
    if now_utc.tzinfo is None:
        return POLL_INTERVAL_SECONDS
    if bulk:
        # The only meaningful deadline is the FIRST group detection T0,
        # including when that initiating ticket has since disappeared.
        with session(db_path) as con:
            exists = con.execute(
                "SELECT 1 FROM sqlite_master "
                "WHERE type='table' AND name='manual_bulk_window_v1'"
            ).fetchone()
            if exists is None:
                return POLL_INTERVAL_SECONDS
            row = con.execute(
                "SELECT first_seen_utc FROM manual_bulk_window_v1 "
                "ORDER BY first_seen_utc LIMIT 1"
            ).fetchone()
        if row is None:
            return POLL_INTERVAL_SECONDS
        try:
            first = datetime.fromisoformat(row[0])
            if first.tzinfo is None:
                return POLL_INTERVAL_SECONDS
            delay = (
                first + timedelta(seconds=GRACE_SECONDS) - now_utc
            ).total_seconds()
        except (TypeError, ValueError):
            return POLL_INTERVAL_SECONDS
        if delay > 0:
            return min(POLL_INTERVAL_SECONDS, max(0.0, delay - 0.001))
        return 0.0 if delay >= -0.1 else POLL_INTERVAL_SECONDS
    since = (now_utc.astimezone(UTC) - timedelta(seconds=GRACE_SECONDS + 0.1)).isoformat()
    with session(db_path) as con:
        table = con.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='manual_detection_v1'"
        ).fetchone()
        if table is None:
            return POLL_INTERVAL_SECONDS
        rows = con.execute(
            """SELECT first_seen_utc FROM manual_detection_v1
               WHERE first_seen_utc>? ORDER BY first_seen_utc LIMIT 100""",
            (since,),
        ).fetchall()
    remaining: list[float] = []
    just_due = False
    for row in rows:
        try:
            first = datetime.fromisoformat(row[0])
            if first.tzinfo is None:
                continue
            delay = (first + timedelta(seconds=GRACE_SECONDS) - now_utc).total_seconds()
            if delay > 0:
                remaining.append(delay)
            elif delay >= -0.1:
                just_due = True
        except (TypeError, ValueError):
            continue
    if not remaining:
        # The last GRACE poll may itself have crossed the deadline;
        # do not add another 50 ms idle sleep to a due position.
        return 0.0 if just_due else POLL_INTERVAL_SECONDS
    return min(POLL_INTERVAL_SECONDS, max(0.0, min(remaining) - 0.001))


def run_watchdog(
    *, db_path: Path, broker: ManualCloseBroker,
    owned: Callable[[], tuple[set[int], set[str]]], stop: Callable[[], bool],
    clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    sleep: Callable[[float], None] = time.sleep,
    protected: Callable[[list[dict], str], tuple[str, ...]] | None = None,
    bulk: bool = False,
) -> None:
    """Use only in a separately approved, managed broker session/process."""
    if bulk and not callable(getattr(broker, "bulk_client_factory", None)):
        raise RuntimeError("BULK_CLIENT_FACTORY_REQUIRED")
    next_reconcile_at: datetime | None = None
    next_protect_at: datetime | None = None
    consecutive_failures = 0
    while not stop():
        cycle_start = time.monotonic()
        now = clock()
        reconcile_due = next_reconcile_at is None or now >= next_reconcile_at
        protect_due = protected is not None and (next_protect_at is None or now >= next_protect_at)
        outcomes = poll_watchdog(
            db_path=db_path, broker=broker, now_utc=now,
            owned=owned, clock=clock, reconcile_due=reconcile_due,
            protected=protected, protect_due=protect_due, bulk=bulk,
        ) or ()
        if reconcile_due:
            next_reconcile_at = now + timedelta(seconds=RECONCILE_INTERVAL_SECONDS)
        if protect_due:
            next_protect_at = clock() + timedelta(seconds=PROTECT_INTERVAL_SECONDS)
        grace_delay: float | None = None
        if outcomes and "GRACE" in outcomes:
            try:
                grace_delay = next_grace_sleep(db_path, now_utc=clock(), bulk=bulk)
            except Exception:  # noqa: BLE001 - scheduling failover never sends
                pass
        # The 50-ms target is START-to-START, not 50 ms after an already
        # expensive broker/SQLite sweep. Give 100-ms GRACE the
        # shorter remaining sleep without accumulating RPC jitter.
        # With no position and no pending claim, poll at the slower idle
        # cadence instead of 20 Hz (PERF-03). Broker readback failures must
        # also back off instead of polling fastest while the bridge is down.
        if any(str(outcome).startswith(_BROKER_FAILURE_PREFIXES) for outcome in outcomes):
            consecutive_failures = min(consecutive_failures + 1, 6)
            if consecutive_failures >= 3 and callable(getattr(broker, "reconnect", None)):
                try:
                    broker.reconnect()
                except Exception:  # noqa: BLE001 - recovery retry continues under backoff
                    pass
            target = min(BROKER_BACKOFF_MAX_SECONDS,
                         IDLE_POLL_INTERVAL_SECONDS * (2 ** consecutive_failures))
        else:
            consecutive_failures = 0
            target = POLL_INTERVAL_SECONDS if outcomes else IDLE_POLL_INTERVAL_SECONDS
        interval = max(0.0, target - (time.monotonic() - cycle_start))
        if grace_delay is not None:
            interval = min(interval, grace_delay)
        sleep(interval)
