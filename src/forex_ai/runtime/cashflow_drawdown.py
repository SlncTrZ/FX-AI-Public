"""Cashflow-neutral equity drawdown, reconciled against MT5 balance/deal ledger.

Broker balance/equity snapshots can arrive between MT5 cashflow deals. Never
treat such a partial balance as performance, and never silently forgive trading
losses by resetting the evaluation window on a deposit/withdrawal.
"""
from __future__ import annotations

from bisect import bisect_right
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
import math
import sqlite3

D = Decimal
UTC = timezone.utc
# Polls normally finish within seconds; allow slow journal snapshots without
# accepting an old reference during broker reconciliation failures.
MAX_RECONCILED_SNAPSHOT_AGE_SECONDS = 180
ACCOUNTING_TOLERANCE = D("0.05")


class CashflowReconciliationPending(RuntimeError):
    """Fail closed until broker balance and cashflow journal agree."""

    def __init__(self, reason: str = "CASHFLOW_RECONCILIATION_PENDING") -> None:
        super().__init__(reason)


@dataclass(frozen=True)
class EquityReconciliation:
    peak_equity_adjusted: Decimal
    drawdown_amount: Decimal
    daily_reference_equity: Decimal
    weekly_reference_equity: Decimal
    daily_cash_after_reference: Decimal
    weekly_cash_after_reference: Decimal
    valid_snapshots: int
    skipped_inconsistent_snapshots: int
    daily_reference_at_utc: datetime


def covered_deal_scope(
    con: sqlite3.Connection, identity: tuple[int, str, str], *,
    week_start: datetime, captured_at_utc: datetime,
) -> tuple[int, str, str] | None:
    capture = int(captured_at_utc.timestamp())
    coverage = con.execute(
        "SELECT start_epoch,end_epoch FROM mt5_account_deal_coverage WHERE login=? AND server=? AND currency=?",
        identity,
    ).fetchone()
    if coverage is None:
        return None
    has_intervals = con.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='mt5_account_deal_intervals_v1'"
    ).fetchone()
    # Legacy min/max rows cannot prove that intermediate history was fetched.
    if not has_intervals:
        raise CashflowReconciliationPending("CASHFLOW_ACCOUNT_HISTORY_INCOMPLETE")
    cursor = int(week_start.timestamp())
    target = capture - MAX_RECONCILED_SNAPSHOT_AGE_SECONDS
    intervals = con.execute(
        "SELECT start_epoch,end_epoch FROM mt5_account_deal_intervals_v1 "
        "WHERE login=? AND server=? AND currency=? ORDER BY start_epoch,end_epoch",
        identity,
    ).fetchall()
    for start, end in intervals:
        if end < cursor:
            continue
        if start > cursor:
            break
        cursor = max(cursor, end)
        if cursor >= target:
            return identity
    raise CashflowReconciliationPending("CASHFLOW_ACCOUNT_HISTORY_INCOMPLETE")


def deal_source(scope: tuple[int, str, str] | None) -> tuple[str, tuple]:
    if scope is None:
        return "mt5_deals", ()
    return "(SELECT * FROM mt5_account_deals WHERE login=? AND server=? AND currency=?)", scope


def reconciled_equity_drawdown(
    con: sqlite3.Connection, *, login: int, week_start: datetime,
    day_start: datetime, captured_at_utc: datetime,
    balance: Decimal, equity: Decimal,
    server: str | None = None, currency: str | None = None,
    deal_scope: tuple[int, str, str] | None = None,
) -> EquityReconciliation:
    """Roll older account equity into *current* deposit/withdrawal units.

    Rebuild each historical broker balance from the current account balance and
    the intervening MT5 deals. Snapshot values that do not reconcile are
    excluded from the peak (e.g. a transient +91m broker balance); there must
    still be a fresh verified snapshot and consistent history across funding
    events. Missing or inconsistent ledger means no risk approval.
    """
    captured_at_utc = captured_at_utc.astimezone(UTC)
    week_start = week_start.astimezone(UTC)
    day_start = day_start.astimezone(UTC)
    if (not login or not balance.is_finite() or not equity.is_finite()
            or balance <= 0 or equity <= 0 or captured_at_utc < week_start):
        raise CashflowReconciliationPending()
    if deal_scope is None:
        # mt5_deals is not keyed by login: sharing this week's journal between
        # accounts makes the cash ledger un-attributable.
        identity_columns = "login, server, currency" if server is not None and currency is not None else "login"
        expected_identity = (login, server, currency) if identity_columns != "login" else (login,)
        accounts = con.execute(
            f"SELECT DISTINCT {identity_columns} FROM accounts WHERE timestamp>=? AND timestamp<=? LIMIT 2",
            (week_start.isoformat(), captured_at_utc.isoformat()),
        ).fetchall()
        if len(accounts) != 1 or tuple(accounts[0]) != expected_identity:
            raise CashflowReconciliationPending("CASHFLOW_ACCOUNT_COHORT_AMBIGUOUS")
    elif deal_scope != (login, server, currency):
        raise CashflowReconciliationPending("CASHFLOW_ACCOUNT_SCOPE_MISMATCH")
    source, scope_params = deal_source(deal_scope)
    raw_deals = con.execute(
        f"SELECT time, time_msc, type, profit, commission, swap, fee FROM {source} "
        "WHERE time>=? AND time<=? ORDER BY time_msc, ticket",
        (*scope_params, int(week_start.timestamp()), int(captured_at_utc.timestamp())),
    ).fetchall()
    deals: list[tuple[int, Decimal, Decimal]] = []
    for sec, ms, typ, profit, commission, swap, fee in raw_deals:
        at = int(ms or sec * 1000)
        if at > int(captured_at_utc.timestamp() * 1000):
            continue
        values = tuple(D(str(v or 0)) for v in (profit, commission, swap, fee))
        if not all(v.is_finite() for v in values):
            raise CashflowReconciliationPending("CASHFLOW_LEDGER_INVALID")
        net = sum(values, D(0))
        deals.append((at, net, D(str(profit or 0)) if typ == 2 else D(0)))
    deals.sort(key=lambda x: x[0])
    times = [d[0] for d in deals]
    balance_prefix = [D(0)]
    cash_prefix = [D(0)]
    for _, delta, cash in deals:
        balance_prefix.append(balance_prefix[-1] + delta)
        cash_prefix.append(cash_prefix[-1] + cash)
    full_balance = balance_prefix[-1]
    full_cash = cash_prefix[-1]
    filters = "login=? AND server=? AND currency=?" if deal_scope is not None else "login=?"
    account_params = deal_scope if deal_scope is not None else (login,)
    sample_rows = con.execute(
        f"SELECT timestamp,balance,equity FROM accounts WHERE {filters} "
        "AND timestamp>=? AND timestamp<=? ORDER BY timestamp ASC",
        (*account_params, week_start.isoformat(), captured_at_utc.isoformat()),
    )
    first_positive = None
    weekly = daily = None
    last = None
    valid = 0
    peak = equity
    excluded = 0
    tolerance = max(ACCOUNTING_TOLERANCE, abs(balance) * D("0.00000001"))
    for stamp, recorded_balance, recorded_equity in sample_rows:
        try:
            at = datetime.fromisoformat(stamp).astimezone(UTC)
            original_balance = D(str(recorded_balance))
            original_equity = D(str(recorded_equity))
            if not all(v.is_finite() and v > 0 for v in (original_balance, original_equity)):
                excluded += 1
                continue
        except (ValueError, TypeError):
            excluded += 1
            continue
        if first_positive is None:
            first_positive = at
        # MT5 deals can be recorded before their account_info snapshots settle.
        # Confirm the snapshot's balance against *all* intervening trade and
        # funding deals, rather than trusting a MAX(balance) from that interval.
        n = bisect_right(times, int(at.timestamp() * 1000))
        expected_balance = balance - (full_balance - balance_prefix[n])
        if abs(original_balance - expected_balance) > tolerance:
            excluded += 1
            continue
        future_cash = full_cash - cash_prefix[n]
        reference = (at, original_equity, future_cash)
        if weekly is None:
            weekly = reference
        if daily is None and at >= day_start:
            daily = reference
        last = at
        valid += 1
        peak = max(peak, original_equity + future_cash)

    if weekly is None or last is None:
        raise CashflowReconciliationPending()
    # The first positive snapshot must reconcile before it can anchor the week.
    if weekly[0] != first_positive:
        raise CashflowReconciliationPending("CASHFLOW_LEDGER_INCOMPLETE")
    fresh_age = (captured_at_utc - last).total_seconds()
    if not 0 <= fresh_age <= MAX_RECONCILED_SNAPSHOT_AGE_SECONDS:
        raise CashflowReconciliationPending()
    # Funding within the journal window requires a reconciled snapshot on each side.
    last_funding = next((
        datetime.fromtimestamp(t / 1000, UTC) for t, _, cash in reversed(deals) if cash
    ), None)
    if last_funding is not None and last_funding >= weekly[0] and not weekly[0] < last_funding < last:
        raise CashflowReconciliationPending()
    if daily is None:
        raise CashflowReconciliationPending()
    # The existing broker engine adds cashflow AFTER the reference equity.
    # Return each original reference together with only its future cashflows,
    # so deposits are neither double-counted nor treated as trading profits.
    return EquityReconciliation(
        peak_equity_adjusted=peak,
        drawdown_amount=max(D(0), peak - equity),
        daily_reference_equity=daily[1],
        weekly_reference_equity=weekly[1],
        daily_cash_after_reference=daily[2],
        weekly_cash_after_reference=weekly[2],
        valid_snapshots=valid,
        skipped_inconsistent_snapshots=excluded,
        daily_reference_at_utc=daily[0],
    )
