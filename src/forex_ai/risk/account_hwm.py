"""Persistent Lifetime/Program HWM (WP3.2) and Strategy Virtual Capital / Attributable PnL (WP3.5).

Uses SQLite BEGIN IMMEDIATE with explicit connection closure for Windows safety.
Config changes, restarts, or rollbacks never reset persistent HWM downward.
Deposits/withdrawals adjust HWM by exact cashflow delta without creating fake DD.
"""
from __future__ import annotations

from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
import math
import sqlite3
from typing import Iterable, Mapping

D = Decimal
UTC = timezone.utc


def _utc_iso(dt: datetime) -> str:
    if dt.tzinfo is None:
        raise ValueError("timestamp must be timezone-aware")
    return dt.astimezone(UTC).isoformat()


def _ensure_hwm_schema(con: sqlite3.Connection) -> None:
    con.execute(
        """CREATE TABLE IF NOT EXISTS account_hwm_state_v1 (
            account_fingerprint TEXT NOT NULL,
            program_id TEXT NOT NULL,
            currency TEXT NOT NULL,
            hwm_equity TEXT NOT NULL,
            reference_floor TEXT NOT NULL,
            total_net_cashflow TEXT NOT NULL,
            updated_at_utc TEXT NOT NULL,
            source_revision TEXT NOT NULL,
            checkpoint_balance TEXT,
            checkpoint_equity TEXT,
            checkpoint_started_at_utc TEXT,
            PRIMARY KEY (account_fingerprint, program_id)
        )"""
    )
    # Additive migration for the earlier standalone helper's table.
    columns = {row[1] for row in con.execute("PRAGMA table_info(account_hwm_state_v1)")}
    for name in ("checkpoint_balance", "checkpoint_equity", "checkpoint_started_at_utc"):
        if name not in columns:
            con.execute(f"ALTER TABLE account_hwm_state_v1 ADD COLUMN {name} TEXT")
    con.execute(
        """CREATE TABLE IF NOT EXISTS strategy_hwm_state_v1 (
            account_fingerprint TEXT NOT NULL,
            instance_id TEXT NOT NULL,
            currency TEXT NOT NULL,
            allocated_capital TEXT NOT NULL,
            hwm_virtual_equity TEXT NOT NULL,
            updated_at_utc TEXT NOT NULL,
            PRIMARY KEY (account_fingerprint, instance_id)
        )"""
    )


@dataclass(frozen=True)
class PersistentHWMRecord:
    account_fingerprint: str
    program_id: str
    currency: str
    hwm_equity: Decimal
    current_equity: Decimal
    reference_floor: Decimal
    lifetime_drawdown: Decimal
    total_net_cashflow: Decimal
    updated_at_utc: str
    source_revision: str


@dataclass(frozen=True)
class VirtualCapitalSnapshot:
    account_fingerprint: str
    instance_id: str
    currency: str
    allocated_capital: Decimal
    attributable_realized_pnl: Decimal
    unrealized_pnl: Decimal
    manual_or_unknown_pnl: Decimal
    virtual_equity: Decimal
    strategy_hwm: Decimal
    strategy_drawdown: Decimal
    deal_count: int


def record_and_get_persistent_hwm(
    db_path: Path,
    *,
    account_fingerprint: str,
    currency: str,
    equity: Decimal,
    net_cashflow_delta: Decimal = D("0"),
    reference_floor: Decimal | None = None,
    program_id: str = "lifetime",
    source_revision: str = "runtime",
    now_utc: datetime | None = None,
) -> PersistentHWMRecord:
    """Persist and return monotonic cashflow-adjusted HWM for an account/program."""
    eq = D(str(equity))
    cf_delta = D(str(net_cashflow_delta))
    if not eq.is_finite() or eq < 0:
        raise ValueError("INVALID_EQUITY")
    if not cf_delta.is_finite():
        raise ValueError("INVALID_CASHFLOW_DELTA")
    clean_cur = str(currency or "").strip().upper()
    if not clean_cur or not account_fingerprint or not program_id:
        raise ValueError("INVALID_HWM_IDENTITY")
    ts = _utc_iso(now_utc or datetime.now(UTC))
    floor_val = D(str(reference_floor)) if reference_floor is not None else D("0")
    if not floor_val.is_finite() or floor_val < 0:
        raise ValueError("INVALID_REFERENCE_FLOOR")

    with closing(sqlite3.connect(db_path, timeout=8, isolation_level=None)) as con:
        con.execute("BEGIN IMMEDIATE")
        try:
            _ensure_hwm_schema(con)
            row = con.execute(
                """SELECT currency, hwm_equity, reference_floor, total_net_cashflow, checkpoint_balance
                   FROM account_hwm_state_v1
                   WHERE account_fingerprint=? AND program_id=?""",
                (account_fingerprint, program_id),
            ).fetchone()
            if row is None:
                new_hwm = eq
                total_cf = cf_delta
                eff_floor = floor_val
                con.execute(
                    """INSERT INTO account_hwm_state_v1(
                        account_fingerprint, program_id, currency, hwm_equity,
                        reference_floor, total_net_cashflow, updated_at_utc, source_revision
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        account_fingerprint,
                        program_id,
                        clean_cur,
                        str(new_hwm),
                        str(eff_floor),
                        str(total_cf),
                        ts,
                        source_revision,
                    ),
                )
            else:
                prev_cur, prev_hwm_s, prev_floor_s, prev_cf_s, checkpoint_balance = row
                if checkpoint_balance is not None:
                    raise ValueError("HWM_VERIFIED_CHECKPOINT_REQUIRES_LEDGER")
                if prev_cur != clean_cur:
                    raise ValueError(f"HWM_CURRENCY_MISMATCH:{prev_cur}!={clean_cur}")
                adjusted_hwm = max(D("0"), D(prev_hwm_s) + cf_delta)
                new_hwm = max(adjusted_hwm, eq)
                total_cf = D(prev_cf_s) + cf_delta
                eff_floor = max(D(prev_floor_s), floor_val)
                con.execute(
                    """UPDATE account_hwm_state_v1
                       SET hwm_equity=?, reference_floor=?, total_net_cashflow=?,
                           updated_at_utc=?, source_revision=?
                       WHERE account_fingerprint=? AND program_id=?""",
                    (
                        str(new_hwm),
                        str(eff_floor),
                        str(total_cf),
                        ts,
                        source_revision,
                        account_fingerprint,
                        program_id,
                    ),
                )
            con.commit()
        except BaseException:
            con.rollback()
            raise

    return PersistentHWMRecord(
        account_fingerprint=account_fingerprint,
        program_id=program_id,
        currency=clean_cur,
        hwm_equity=new_hwm,
        current_equity=eq,
        reference_floor=eff_floor,
        lifetime_drawdown=max(D("0"), new_hwm - eq),
        total_net_cashflow=total_cf,
        updated_at_utc=ts,
        source_revision=source_revision,
    )


def compute_virtual_capital_state(
    db_path: Path,
    *,
    account_fingerprint: str,
    instance_id: str,
    currency: str,
    allocated_capital: Decimal,
    attributable_deals: Iterable[Mapping[str, object]],
    unrealized_pnl: Decimal = D("0"),
    manual_or_unknown_pnl: Decimal = D("0"),
    now_utc: datetime | None = None,
) -> VirtualCapitalSnapshot:
    """Compute strategy virtual equity and persist monotonic strategy-level HWM.

    Only deals positively attributed to ``instance_id`` are included in
    ``attributable_realized_pnl`` (profit + commission + swap + fee across partial/multi-fill).
    Manual or unattributed PnL is tracked separately and never mixed into strategy DD.
    """
    alloc = D(str(allocated_capital))
    unreal = D(str(unrealized_pnl))
    manual = D(str(manual_or_unknown_pnl))
    if not alloc.is_finite() or alloc <= 0:
        raise ValueError("INVALID_ALLOCATED_CAPITAL")
    if not unreal.is_finite() or not manual.is_finite():
        raise ValueError("INVALID_PNL_VALUE")
    clean_cur = str(currency or "").strip().upper()
    if not clean_cur or not account_fingerprint or not instance_id:
        raise ValueError("INVALID_VIRTUAL_CAPITAL_IDENTITY")

    realized = D("0")
    deal_count = 0
    for deal in attributable_deals:
        if deal.get("instance_id") not in (None, instance_id):
            continue
        net = (
            D(str(deal.get("profit", 0)))
            + D(str(deal.get("commission", 0)))
            + D(str(deal.get("swap", 0)))
            + D(str(deal.get("fee", 0)))
        )
        if not net.is_finite():
            raise ValueError("INVALID_DEAL_PNL")
        realized += net
        deal_count += 1

    virtual_equity = alloc + realized + unreal
    ts = _utc_iso(now_utc or datetime.now(UTC))

    with closing(sqlite3.connect(db_path, timeout=8, isolation_level=None)) as con:
        con.execute("BEGIN IMMEDIATE")
        try:
            _ensure_hwm_schema(con)
            row = con.execute(
                """SELECT currency, hwm_virtual_equity
                   FROM strategy_hwm_state_v1
                   WHERE account_fingerprint=? AND instance_id=?""",
                (account_fingerprint, instance_id),
            ).fetchone()
            if row is None:
                strategy_hwm = max(alloc, virtual_equity)
                con.execute(
                    """INSERT INTO strategy_hwm_state_v1(
                        account_fingerprint, instance_id, currency,
                        allocated_capital, hwm_virtual_equity, updated_at_utc
                    ) VALUES (?, ?, ?, ?, ?, ?)""",
                    (account_fingerprint, instance_id, clean_cur, str(alloc), str(strategy_hwm), ts),
                )
            else:
                prev_cur, prev_hwm_s = row
                if prev_cur != clean_cur:
                    raise ValueError(f"STRATEGY_HWM_CURRENCY_MISMATCH:{prev_cur}!={clean_cur}")
                strategy_hwm = max(D(prev_hwm_s), virtual_equity)
                con.execute(
                    """UPDATE strategy_hwm_state_v1
                       SET allocated_capital=?, hwm_virtual_equity=?, updated_at_utc=?
                       WHERE account_fingerprint=? AND instance_id=?""",
                    (str(alloc), str(strategy_hwm), ts, account_fingerprint, instance_id),
                )
            con.commit()
        except BaseException:
            con.rollback()
            raise

    return VirtualCapitalSnapshot(
        account_fingerprint=account_fingerprint,
        instance_id=instance_id,
        currency=clean_cur,
        allocated_capital=alloc,
        attributable_realized_pnl=realized,
        unrealized_pnl=unreal,
        manual_or_unknown_pnl=manual,
        virtual_equity=virtual_equity,
        strategy_hwm=strategy_hwm,
        strategy_drawdown=max(D("0"), strategy_hwm - virtual_equity),
        deal_count=deal_count,
    )


def _interval_covers(con: sqlite3.Connection, identity: tuple[int, str, str],
                     start: int, end: int) -> bool:
    """Check contiguous fetched intervals, never the legacy coverage hull."""
    if end <= start:
        return True
    cursor = start
    for lo, hi in con.execute(
        """SELECT start_epoch,end_epoch FROM mt5_account_deal_intervals_v1
           WHERE login=? AND server=? AND currency=? AND end_epoch>=?
           ORDER BY start_epoch,end_epoch""", (*identity, start),
    ):
        if lo > cursor:
            break
        cursor = max(cursor, hi)
        if cursor >= end:
            return True
    return False


def reconcile_account_hwm_in_transaction(
    con: sqlite3.Connection, *, account, scope: tuple[int, str, str] | None,
    week_start: datetime, reconciled_peak: Decimal,
) -> tuple[Decimal | None, str]:
    """Project persistent account HWM from reconciled account-native evidence.

    The caller holds BEGIN IMMEDIATE while validating cashflow and invoking
    this function. Only exact completed history coverage may advance the
    persistent watermark. A short lag may project from the previous verified
    checkpoint after balance reconciliation, but cannot consume cashflow twice.
    The first anchor is observed evidence, not claimed historical lifetime data.
    """
    from forex_ai.runtime.cashflow_drawdown import (
        ACCOUNTING_TOLERANCE, MAX_RECONCILED_SNAPSHOT_AGE_SECONDS,
        CashflowReconciliationPending,
    )
    if not con.in_transaction:
        raise RuntimeError("HWM_TRANSACTION_REQUIRED")
    identity = (account.login, account.server, account.currency)
    acct = account.identity_fingerprint
    captured = account.captured_at_utc.astimezone(UTC)
    now_ms = int(captured.timestamp()*1000)
    now_sec = math.ceil(captured.timestamp())
    stamp = _utc_iso(captured)
    eq = D(str(account.equity))
    balance = D(str(account.balance))
    peak = D(str(reconciled_peak))
    if any(not v.is_finite() or v <= 0 for v in (eq,balance,peak)):
        raise CashflowReconciliationPending("HWM_INVALID_ACCOUNT_MONEY")
    exists = con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='account_hwm_state_v1'").fetchone()
    if not exists and scope is None:
        return None, "UNAVAILABLE"
    _ensure_hwm_schema(con)
    row = con.execute(
        """SELECT currency,hwm_equity,reference_floor,total_net_cashflow,
                  updated_at_utc,checkpoint_balance,checkpoint_equity,checkpoint_started_at_utc
           FROM account_hwm_state_v1 WHERE account_fingerprint=? AND program_id='lifetime'""",
        (acct,),
    ).fetchone()
    if scope != identity:
        if row is not None:
            raise CashflowReconciliationPending("HWM_ACCOUNT_HISTORY_UNAVAILABLE")
        return None, "UNAVAILABLE"
    if row is None:
        if not _interval_covers(con, identity, int(week_start.timestamp()), now_sec):
            return None, "UNAVAILABLE"
        hwm = max(eq,peak)
        con.execute(
            """INSERT INTO account_hwm_state_v1(
                account_fingerprint,program_id,currency,hwm_equity,reference_floor,
                total_net_cashflow,updated_at_utc,source_revision,checkpoint_balance,
                checkpoint_equity,checkpoint_started_at_utc)
               VALUES(?, 'lifetime', ?, ?, '0', '0', ?, 'broker-ledger-v1', ?, ?, ?)""",
            (acct,identity[2],str(hwm),stamp,str(balance),str(eq),stamp),
        )
        return hwm,"VERIFIED_SINCE_CHECKPOINT"
    currency, old_peak, floor, total_cf, old_stamp, old_balance, old_eq, anchor = row
    if currency != identity[2] or old_balance is None or old_eq is None or anchor is None:
        # Never replace a previous standalone or unscoped watermark with a
        # guessed new baseline. A reviewed migration is needed.
        raise CashflowReconciliationPending("HWM_CHECKPOINT_MIGRATION_REQUIRED")
    old_at = datetime.fromisoformat(old_stamp).astimezone(UTC)
    if captured < old_at:
        raise CashflowReconciliationPending("HWM_SNAPSHOT_OUT_OF_ORDER")
    if captured == old_at:
        if balance != D(old_balance) or eq != D(old_eq):
            raise CashflowReconciliationPending("HWM_SNAPSHOT_CONFLICT")
        return D(old_peak),"VERIFIED_SINCE_CHECKPOINT"

    old_sec = int(old_at.timestamp())
    complete = _interval_covers(con,identity,old_sec,now_sec)
    if not complete and not _interval_covers(
            con,identity,old_sec,max(old_sec,now_sec-MAX_RECONCILED_SNAPSHOT_AGE_SECONDS)):
        raise CashflowReconciliationPending("HWM_ACCOUNT_HISTORY_INCOMPLETE")
    old_ms = int(old_at.timestamp()*1000)
    rows = con.execute(
        """SELECT type,profit,commission,swap,fee FROM mt5_account_deals
           WHERE login=? AND server=? AND currency=? AND time>=? AND time<=?
             AND COALESCE(NULLIF(time_msc,0),time*1000)>?
             AND COALESCE(NULLIF(time_msc,0),time*1000)<=?""",
        (*identity,old_sec,now_sec,old_ms,now_ms),
    ).fetchall()
    net = cash = D("0")
    for typ,profit,commission,swap,fee in rows:
        values = tuple(D(str(v or 0)) for v in (profit,commission,swap,fee))
        if any(not v.is_finite() for v in values):
            raise CashflowReconciliationPending("HWM_LEDGER_INVALID")
        net += sum(values,D("0"))
        if typ == 2:
            cash += values[0]
    tolerance = max(ACCOUNTING_TOLERANCE,abs(balance)*D("0.00000001"))
    if abs(balance - D(old_balance) - net) > tolerance:
        raise CashflowReconciliationPending("HWM_BALANCE_RECONCILIATION_PENDING")
    hwm = max(D("0"),D(old_peak)+cash,eq,peak)
    if not complete:
        return hwm,"RECONCILED_NOT_CHECKPOINTED"
    con.execute(
        """UPDATE account_hwm_state_v1
           SET hwm_equity=?,total_net_cashflow=?,updated_at_utc=?,
               source_revision='broker-ledger-v1',checkpoint_balance=?,checkpoint_equity=?
           WHERE account_fingerprint=? AND program_id='lifetime'""",
        (str(hwm),str(D(total_cf)+cash),stamp,str(balance),str(eq),acct),
    )
    return hwm,"VERIFIED_SINCE_CHECKPOINT"
