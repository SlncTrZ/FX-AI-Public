"""Owner-authorized, account-bound close of a confirmed broker position snapshot.

Wing: execution | Topic: owner-close-all | Updated: 2026-12-12 18:08
"""
from __future__ import annotations

import hashlib
import hmac
import json
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation
from pathlib import Path
from time import monotonic
from typing import Any

from forex_ai.config import load_execution_enabled, load_reduce_only_enabled, load_runtime_config
from forex_ai.dashboard.setup_v2 import HEX, SetupDenied
from forex_ai.execution.claims import MutationOperation, list_unresolved_mutations
from forex_ai.execution.locking import LockAcquisitionError, dispatch_lock_path, file_lock
from forex_ai.execution.manual_close_claim import claim_close, reconcile_close, record_close_ack, record_definitely_unsent_close
from forex_ai.execution.manual_mt5_adapter import ManualMT5Adapter
from forex_ai.execution.manual_watchdog_sweep import WATCHDOG_CLOSE_POLICY
from forex_ai.execution.mt5 import MT5MarketRequestPolicy, order_check_passed
from forex_ai.execution.readiness import detailed_broker_trade_permissions
from forex_ai.journal.db import log_audit_event
from forex_ai.mt5.client import MT5Client
from forex_ai.release_identity import cutover_marker
from forex_ai.risk.account_guard import (
    DEFAULT_FINGERPRINT_PATH, AccountBindingError, assert_account_matches,
    canonical_account_fingerprint,
)

_POLICY = MT5MarketRequestPolicy(WATCHDOG_CLOSE_POLICY.deviation_points, 0, "OWNER")
_HEDGING_MARGIN_MODE = 2  # MT5 ACCOUNT_MARGIN_MODE_RETAIL_HEDGING
_DISPATCH_SECONDS = 75


@dataclass(frozen=True)
class _Snapshot:
    account: dict[str, Any]
    fingerprint: str
    positions: dict[int, dict[str, Any]]

    @property
    def digest(self) -> str:
        rows = sorted(_position_key(row) for row in self.positions.values())
        return hashlib.sha256(json.dumps((self.fingerprint, rows)).encode()).hexdigest()


def _position_key(row: Mapping[str, Any]) -> tuple[int, str, int, float, int]:
    ticket, identifier = int(row["ticket"]), int(row["identifier"])
    symbol, side, volume = row["symbol"], row["type"], Decimal(str(row["volume"]))
    if (ticket <= 0 or identifier <= 0 or not isinstance(symbol, str) or not symbol
            or type(side) is not int or side not in (0, 1) or not volume.is_finite() or volume <= 0):
        raise ValueError("CLOSE_ALL_POSITION_INVALID")
    return ticket, symbol, side, float(volume), identifier


def _bound_account(client: MT5Client, binding_path: Path) -> tuple[dict[str, Any], str]:
    account = client.account_info()
    if not isinstance(account, dict):
        raise SetupDenied("MT5_ACCOUNT_UNAVAILABLE", 503)
    try:
        fingerprint = assert_account_matches(account, path=binding_path, require_binding=True)
    except AccountBindingError as exc:
        raise SetupDenied(exc.reason, 409) from exc
    if not fingerprint:
        raise SetupDenied("ACCOUNT_BINDING_MISSING", 409)
    return account, fingerprint


def _snapshot(client: MT5Client, binding_path: Path) -> _Snapshot:
    account, fingerprint = _bound_account(client, binding_path)
    rows = client.positions()
    if not isinstance(rows, list):
        raise SetupDenied("CLOSE_ALL_POSITIONS_UNAVAILABLE", 503)
    keys = [_position_key(row) for row in rows]
    if len({key[0] for key in keys}) != len(keys) or len({key[4] for key in keys}) != len(keys):
        raise SetupDenied("CLOSE_ALL_POSITIONS_UNAVAILABLE", 503)
    if _bound_account(client, binding_path)[1] != fingerprint:
        raise SetupDenied("CLOSE_ALL_SNAPSHOT_CHANGED", 409)
    return _Snapshot(account, fingerprint, {key[0]: row for key, row in zip(keys, rows, strict=True)})


@contextmanager
def _connected(client: MT5Client | None) -> Iterator[MT5Client]:
    if client is not None:
        yield client
        return
    conn = MT5Client(load_runtime_config())
    try:
        if not conn.connect():
            raise SetupDenied("MT5_NOT_CONNECTED", 503)
        yield conn
    finally:
        conn.close()


def _preflight(client: MT5Client, account: dict[str, Any]) -> None:
    if cutover_marker().exists():
        raise SetupDenied("RELEASE_CUTOVER_IN_PROGRESS", 503)
    if not (load_execution_enabled() or load_reduce_only_enabled()):
        raise SetupDenied("CLOSE_ALL_EXECUTION_DISABLED", 409)
    if account.get("margin_mode") != _HEDGING_MARGIN_MODE:
        raise SetupDenied("CLOSE_ALL_HEDGING_REQUIRED", 409)
    blockers = detailed_broker_trade_permissions(account, client.terminal_info())
    if blockers:
        raise SetupDenied(blockers[0], 409)


def preview_close_all(*, client: MT5Client | None = None, binding_path: Path = DEFAULT_FINGERPRINT_PATH) -> dict:
    try:
        with _connected(client) as conn:
            snapshot = _snapshot(conn, binding_path)
            if snapshot.positions:
                _preflight(conn, snapshot.account)
    except SetupDenied:
        raise
    except Exception as exc:
        raise SetupDenied("CLOSE_ALL_POSITIONS_UNAVAILABLE", 503) from exc
    return {
        "account": {key: str(snapshot.account[key]) for key in ("login", "server", "currency")},
        "count": len(snapshot.positions), "snapshot": snapshot.digest,
    }


def _submit_position(conn: MT5Client, adapter: ManualMT5Adapter, db_path: Path, binding_path: Path,
                     snapshot: _Snapshot, ticket: int, row: dict[str, Any]) -> str:
    if cutover_marker().exists() or not (load_execution_enabled() or load_reduce_only_enabled()):
        return "DISPATCH_BLOCKED"
    if _bound_account(conn, binding_path)[1] != snapshot.fingerprint:
        raise SetupDenied("CLOSE_ALL_SNAPSHOT_CHANGED", 409)
    try:
        request, price_band = adapter.close_request(row, policy=_POLICY, max_volume=True)
        if not order_check_passed(conn.order_check(request)):
            return "PREFLIGHT_REJECTED"
    except (KeyError, TypeError, ValueError, RuntimeError, InvalidOperation):
        return "PREFLIGHT_REJECTED"

    key = _position_key(row)
    account = snapshot.account
    account_identity = int(account["login"]), str(account["server"]), str(account["currency"])
    if cutover_marker().exists() or not (load_execution_enabled() or load_reduce_only_enabled()):
        return "DISPATCH_BLOCKED"
    claimed = claim_close(db_path, snapshot.fingerprint, ticket, key[1], str(row["volume"]),
                          datetime.now(UTC), position_identifier=key[4])
    if claimed != "CLAIMED":
        return claimed
    try:
        if cutover_marker().exists() or not (load_execution_enabled() or load_reduce_only_enabled()):
            record_definitely_unsent_close(db_path, snapshot.fingerprint, ticket, "PREFLIGHT_REJECTED")
            return "DISPATCH_BLOCKED"
        if _bound_account(conn, binding_path)[1] != snapshot.fingerprint:
            record_definitely_unsent_close(db_path, snapshot.fingerprint, ticket, "POSITION_CHANGED")
            return "DISPATCH_BLOCKED"
        report = conn.close_position_if_unchanged(request, account=account_identity,
                                                  position=key, max_price_change=price_band)
        if report.get("sent") is False:
            proof = record_definitely_unsent_close(db_path, snapshot.fingerprint, ticket, "POSITION_CHANGED")
            return "NOT_SENT_VERIFIED" if proof == "UNSENT_RECORDED" else "UNVERIFIED"
        if report.get("sent") is True and record_close_ack(
            db_path, snapshot.fingerprint, ticket, report.get("response"),
        ) == "ACK_RECORDED":
            return "ACK"
    except Exception:  # The send may have reached MT5; keep the durable claim.
        pass
    return "UNVERIFIED"


def _dispatch_confirmed(conn: MT5Client, db_path: Path, binding_path: Path, before: _Snapshot,
                        expected: str, deadline: float) -> dict[int, str]:
    outcomes: dict[int, str] = {}
    adapter = ManualMT5Adapter(conn, binding_path=binding_path)
    for ticket, row in before.positions.items():
        if monotonic() >= deadline:
            outcomes[ticket] = "DISPATCH_TIMEOUT"
            continue
        try:
            # Yield the controller between tickets so emergency DISARM/KILL and
            # protection can run while the batch is in progress.
            with file_lock(dispatch_lock_path(db_path, "controller"), blocking=False):
                if not outcomes and _snapshot(conn, binding_path).digest != expected:
                    raise SetupDenied("CLOSE_ALL_SNAPSHOT_CHANGED", 409)
                unresolved = list_unresolved_mutations(db_path,
                    account_fingerprint=canonical_account_fingerprint(before.account), include_acknowledged_close=True)
                if any(mutation.operation_type is MutationOperation.CLOSE and mutation.broker_position_ticket in (ticket, None)
                       for mutation in unresolved):
                    outcomes[ticket] = "RECONCILE_REQUIRED"
                else:
                    outcomes[ticket] = _submit_position(conn, adapter, db_path, binding_path, before, ticket, row)
        except SetupDenied:
            if not outcomes:
                raise
            outcomes[ticket] = "DISPATCH_BLOCKED"
        except LockAcquisitionError:
            outcomes[ticket] = "CONTROLLER_BUSY"
        except Exception:
            outcomes[ticket] = "DISPATCH_BLOCKED"
    return outcomes


def _result(conn: MT5Client, db_path: Path, binding_path: Path, before: _Snapshot,
            outcomes: dict[int, str], started: datetime) -> dict:
    after = None
    try:
        observed = _snapshot(conn, binding_path)
        if observed.fingerprint == before.fingerprint:
            after = observed
    except Exception:
        pass

    remaining = None if after is None else [str(ticket) for ticket in sorted(after.positions)]
    deals = None
    now = datetime.now(UTC)
    if after is not None and "ACK" in outcomes.values():
        try:
            deals = conn.history_deals((started - timedelta(seconds=2)).timestamp(),
                                       (now + timedelta(seconds=2)).timestamp())
        except Exception:
            deals = None
        try:
            if _bound_account(conn, binding_path)[1] != before.fingerprint:
                deals, remaining = None, None
        except Exception:
            deals, remaining = None, None

    verified = []
    for ticket, state in outcomes.items():
        if state != "ACK":
            continue
        outcomes[ticket] = "UNVERIFIED"
        if isinstance(deals, list) and after is not None:
            try:
                verdict = reconcile_close(db_path, before.fingerprint, ticket, list(after.positions.values()), deals, True, now)
            except Exception:
                continue
            if verdict == "CLOSED_VERIFIED":
                outcomes[ticket] = verdict
                verified.append(ticket)
    return {
        "status": "CLOSED_ALL_VERIFIED" if len(verified) == len(before.positions) and remaining == [] else "INCOMPLETE",
        "requested_count": len(before.positions), "closed_count": len(verified), "remaining": remaining,
        "positions": [{"ticket": str(ticket), "symbol": row["symbol"], "status": outcomes[ticket]}
                      for ticket, row in before.positions.items()],
    }


def close_all(request: Mapping[str, Any], *, db_path: Path, client: MT5Client | None = None,
              binding_path: Path = DEFAULT_FINGERPRINT_PATH) -> dict:
    expected = request.get("snapshot")
    if request.get("confirmation") != "CLOSE ALL" or not isinstance(expected, str) or not HEX.fullmatch(expected):
        raise SetupDenied("CLOSE_ALL_CONFIRMATION_REQUIRED")
    if not db_path.is_file():
        raise SetupDenied("CLOSE_ALL_JOURNAL_UNAVAILABLE", 503)
    binding_lock = binding_path.with_name(binding_path.name + ".setup.lock")
    try:
        with file_lock(binding_lock, blocking=False), _connected(client) as conn:
            before = _snapshot(conn, binding_path)
            if not before.positions or not hmac.compare_digest(expected, before.digest):
                raise SetupDenied("CLOSE_ALL_SNAPSHOT_CHANGED", 409)
            _preflight(conn, before.account)
            started = datetime.now(UTC)
            deadline = monotonic() + _DISPATCH_SECONDS
            log_audit_event(db_path, event_type="OWNER_CLOSE_ALL_CONFIRMED", source="dashboard",
                            payload={"account_fingerprint": before.fingerprint, "snapshot": expected,
                                     "tickets": sorted(before.positions)})
            outcomes = _dispatch_confirmed(conn, db_path, binding_path, before, expected, deadline)
            return _result(conn, db_path, binding_path, before, outcomes, started)
    except LockAcquisitionError as exc:
        raise SetupDenied("CLOSE_ALL_BUSY", 409) from exc
