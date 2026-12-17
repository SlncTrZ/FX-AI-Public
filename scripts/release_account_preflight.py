#!/usr/bin/env python3
"""Verify MT5 connectivity and owner-bound account identity."""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
from contextlib import closing
from pathlib import Path

from forex_ai.config import load_runtime_config
from forex_ai.execution.account_mode import account_mode_label
from forex_ai.execution.manual_close_claim import owner_close_pending
from forex_ai.mt5.client import MT5Client
from forex_ai.release_preflight import assess_release_account
from forex_ai.risk.account_guard import account_matches


def _verify_drained_journal(db: Path) -> bool:
    """Ensure zero unresolved execution records and return True if currently armed."""
    try:
        with closing(sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True, timeout=3)) as con:
            con.execute("BEGIN")
            unresolved = con.execute("""
                SELECT EXISTS(SELECT 1 FROM order_intents_v1
                              WHERE state NOT IN ('PARTIALLY_FILLED','FILLED','PROTECTION_VERIFIED',
                                                  'RECONCILED','CLOSED','CANCELLED','REJECTED'))
                    OR EXISTS(SELECT 1 FROM execution_claims_v1
                              WHERE state NOT IN ('PARTIALLY_FILLED','FILLED','PROTECTION_VERIFIED',
                                                  'RECONCILED','CLOSED','CANCELLED','REJECTED','RELEASED'))
                    OR EXISTS(SELECT 1 FROM execution_mutations_v1
                              WHERE state NOT IN ('REJECTED','CANCELLED','RECONCILED','READBACK_VERIFIED'))
                    OR EXISTS(SELECT 1 FROM risk_reservations_v1 WHERE state IN ('PENDING','INFLIGHT'))
                    OR EXISTS(SELECT 1 FROM account_candidate_claims_v1
                              WHERE claim_state IN ('CLAIMED','SEND_STARTED','UNKNOWN'))
                    OR EXISTS(SELECT 1 FROM execution_risk_reservations_v1 WHERE status='RESERVED')
            """).fetchone()
            if unresolved != (0,):
                raise RuntimeError("SCHEDULED_UPDATE_UNRESOLVED_EXECUTION")
            if owner_close_pending(con):
                raise RuntimeError("SCHEDULED_UPDATE_UNRESOLVED_EXECUTION")
            if (con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='manual_attach_pending_v1'").fetchone()
                    and con.execute('SELECT 1 FROM manual_attach_pending_v1 LIMIT 1').fetchone()):
                raise RuntimeError("SCHEDULED_UPDATE_UNRESOLVED_EXECUTION")
            armed_row = con.execute(
                "SELECT armed FROM trading_control_state WHERE singleton=1"
            ).fetchone()
            return bool(armed_row and armed_row[0])
    except (OSError, sqlite3.Error):
        raise RuntimeError("SCHEDULED_UPDATE_JOURNAL_UNAVAILABLE") from None


def verify_scheduled_preflight(db: Path) -> dict[str, int]:
    """Require resolved execution and readable bound DEMO inventory, regardless of ARM."""
    _verify_drained_journal(db)

    try:
        cfg = load_runtime_config()
        if cfg.db_path.resolve() != db.resolve():
            raise ValueError("journal mismatch")
        client = MT5Client(cfg)
        try:
            if not client.connect():
                raise ValueError("broker unavailable")
            account = client.account_info()
            if not account or not account_matches(account):
                raise ValueError("binding unavailable")
            mode = account_mode_label(account)
            if mode == "DEMO":
                positions, pending = client.positions(), client.active_orders()
                # Do not accept an inventory spanning a broker account switch.
                after = client.account_info()
                if not after or any(account.get(key) != after.get(key) for key in ("login", "server", "currency", "trade_mode")):
                    raise ValueError("broker account changed")
                if not isinstance(positions, list) or not isinstance(pending, list):
                    raise TypeError("invalid broker inventory")
            else:
                positions, pending = None, None
        finally:
            client.close()
    except Exception:  # noqa: BLE001 - transport errors must fail closed without account details
        raise RuntimeError("SCHEDULED_UPDATE_BROKER_UNVERIFIED") from None
    if mode != "DEMO":
        raise RuntimeError("SCHEDULED_UPDATE_DEMO_REQUIRED")
    return {"observed_positions": len(positions), "observed_pending": len(pending)}


def verify_manual_update_preflight(db: Path) -> dict[str, int]:
    """UPDATE NOW permits managed positions and pending orders on a bound account.

    The manual lane must prove the same broker binding, readable inventory and
    drained journal as the scheduled lane. There is no implicit offline
    exception: a disconnected broker, missing account identity or absent owner
    binding fails closed. An offline update needs a separately documented Owner
    decision (the direct supervised coordinator), never a silent pass here.
    """
    _verify_drained_journal(db)
    try:
        cfg = load_runtime_config()
        if cfg.db_path.resolve() != db.resolve():
            raise ValueError("journal mismatch")
        client = MT5Client(cfg)
        try:
            if not client.connect():
                raise ValueError("broker unavailable")
            account = client.account_info()
            if not account or not account_matches(account):
                raise ValueError("binding unavailable")
            positions, pending = client.positions(), client.active_orders()
            # Do not accept an inventory spanning a broker account switch.
            after = client.account_info()
            if not after or any(account.get(key) != after.get(key) for key in ("login", "server", "currency", "trade_mode")):
                raise ValueError("broker account changed")
            if not isinstance(positions, list) or not isinstance(pending, list):
                raise TypeError("invalid broker inventory")
        finally:
            client.close()
    except Exception:  # noqa: BLE001 - transport errors must fail closed
        raise RuntimeError("SCHEDULED_UPDATE_BROKER_UNVERIFIED") from None
    if os.environ.get('FOREX_AI_REQUIRE_FLAT_UPDATE') == '1' and (positions or pending):
        raise RuntimeError('SCHEDULED_UPDATE_BROKER_EXPOSURE')
    return {"observed_positions": len(positions), "observed_pending": len(pending)}


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--approval", type=Path, help=argparse.SUPPRESS)
    parser.add_argument("--scheduled-db", type=Path)
    args = parser.parse_args()
    if args.scheduled_db is not None:
        try:
            verify_scheduled_preflight(args.scheduled_db)
        except RuntimeError as exc:
            print(str(exc))
            return 3
        return 0

    client = MT5Client(load_runtime_config())
    try:
        if not client.connect():
            raise RuntimeError("MT5_CONNECT_FAILED")
        raw = client.account_info()
        if not raw:
            raise RuntimeError("MT5_ACCOUNT_UNAVAILABLE")
        result = assess_release_account(mode=account_mode_label(raw), bound=account_matches(raw))
    except Exception:  # noqa: BLE001 - transport errors must fail closed without account details
        print(json.dumps({"permitted": False, "reason_code": "RELEASE_BROKER_UNAVAILABLE"}))
        return 3
    finally:
        client.close()

    print(json.dumps({"permitted": result.permitted,
                      "reason_code": result.reason_code, "mode": result.mode}))
    return 0 if result.permitted else 3


if __name__ == "__main__":
    raise SystemExit(main())
