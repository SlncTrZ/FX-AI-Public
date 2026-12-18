"""Atomic Account-Wide SQLite Risk Reservations & Causal Cooldowns (P6b).
Wing: risk | Topic: reservations | Updated: 2026-11-10 12:02

Implements durable SQLite BEGIN IMMEDIATE reservations over:
- risk_reservations_v1 (OPEN / PENDING / INFLIGHT + terminal RELEASED / EXPIRED / REJECTED)
- risk_baskets_v1 (OPEN / CLOSING / CLOSED basket identity and risk/order fences)
- account_cooldown_events_v1 (account-scoped causal cooldowns)

Enforces:
- Durable-only capacity calculations directly from SQLite state.
- PENDING lease expiration vs INFLIGHT and OPEN fencing (never expire on timeout).
- Account/basket identity, strategy/basket policies, and margin-reserve checks.
- Hard broker volume, per-trade, order, margin and instance limits apply to all entries.
- Explicit USD/USC conversion metadata validation (never silently dividing USC equity by 100).
- Explicit sqlite3 connection closure on every call for Windows concurrency safety.
"""
from __future__ import annotations

import json
import random
import sqlite3
import time
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from enum import StrEnum
from pathlib import Path
from types import MappingProxyType
from typing import Any

from forex_ai.mt5.contracts import canonical_fingerprint
from forex_ai.risk.exposure_capacity import (
    CapacityEvidence,
    shared_capacity_reasons,
    union_capacity_rows,
)
from forex_ai.risk.portfolio_arbiter import normalize_strategy_id, normalize_symbol

D = Decimal
EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


class ReservationState(StrEnum):
    """Lifecycle states for durable risk reservations."""

    PENDING = "PENDING"
    INFLIGHT = "INFLIGHT"
    OPEN = "OPEN"
    RELEASED = "RELEASED"
    EXPIRED = "EXPIRED"
    REJECTED = "REJECTED"


ACTIVE_STATES: frozenset[str] = frozenset({
    ReservationState.PENDING.value,
    ReservationState.INFLIGHT.value,
    ReservationState.OPEN.value,
})
TERMINAL_STATES: frozenset[str] = frozenset({
    ReservationState.RELEASED.value,
    ReservationState.EXPIRED.value,
    ReservationState.REJECTED.value,
})


class BasketState(StrEnum):
    """Lifecycle states for risk_baskets_v1."""

    OPEN = "OPEN"
    CLOSING = "CLOSING"
    CLOSED = "CLOSED"


class CooldownScope(StrEnum):
    """Causal cooldown matching scope within a single account."""

    ACCOUNT = "ACCOUNT"
    SYMBOL = "SYMBOL"
    STRATEGY = "STRATEGY"


def derive_account_fingerprint(login: int, server: str, currency: str) -> str:
    """Derive canonical SHA-256 account identity matching AccountSnapshot.identity_fingerprint.

    Updated: 2026-11-10 12:02
    """
    clean_server = str(server or "").strip()
    clean_currency = str(currency or "").strip().upper()
    if int(login) <= 0 or not clean_server or not clean_currency:
        raise ValueError("INVALID_ACCOUNT_IDENTITY")
    return canonical_fingerprint({
        "login": int(login),
        "server": clean_server,
        "currency": clean_currency,
    })


def _utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        raise ValueError("timestamp must be timezone-aware")
    return dt.astimezone(UTC)


def _epoch_ms(dt: datetime) -> int:
    return int((_utc(dt) - EPOCH) // timedelta(milliseconds=1))


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)


@dataclass(frozen=True)
class CurrencyConversionSpec:
    """Explicit USD/USC and account-native currency metadata for fail-closed validation.

    Updated: 2026-11-10 12:02
    """

    account_currency: str
    equity: Decimal
    equity_currency: str
    risk_amount_currency: str
    budget_currency: str
    account_units_per_usd: Decimal | None = None
    profit_currency: str | None = None
    profit_to_account_rate: Decimal | None = None


def validate_currency_conversion(spec: CurrencyConversionSpec) -> tuple[bool, tuple[str, ...]]:
    """Validate explicit account currency and USD/USC conversion metadata without silent scaling.

    Updated: 2026-11-10 12:02
    """
    reasons: list[str] = []
    acc_cur = str(spec.account_currency or "").strip().upper()
    eq_cur = str(spec.equity_currency or "").strip().upper()
    risk_cur = str(spec.risk_amount_currency or "").strip().upper()
    bud_cur = str(spec.budget_currency or "").strip().upper()

    if not acc_cur or not eq_cur or not risk_cur or not bud_cur:
        reasons.append("MISSING_CURRENCY_METADATA")
        return False, tuple(reasons)

    eq = D(str(spec.equity))
    if not eq.is_finite() or eq <= 0:
        reasons.append("INVALID_ACCOUNT_EQUITY")

    if eq_cur != acc_cur or risk_cur != acc_cur or bud_cur != acc_cur:
        reasons.append("CURRENCY_MISMATCH")

    units = D(str(spec.account_units_per_usd)) if spec.account_units_per_usd is not None else None
    if acc_cur == "USC":
        if units is None or not units.is_finite() or units != D("100"):
            reasons.append("INVALID_USC_CONVERSION_METADATA")
    elif acc_cur == "USD":
        if units is None or not units.is_finite() or units != D("1"):
            reasons.append("INVALID_USD_CONVERSION_METADATA")
    else:
        if units is None or not units.is_finite() or units <= 0:
            reasons.append("INVALID_CURRENCY_CONVERSION_METADATA")

    if spec.profit_currency is not None:
        prof_cur = str(spec.profit_currency or "").strip().upper()
        if not prof_cur:
            reasons.append("INVALID_PROFIT_CURRENCY_CONVERSION")
        else:
            rate = D(str(spec.profit_to_account_rate)) if spec.profit_to_account_rate is not None else None
            if prof_cur == acc_cur:
                if rate is not None and (not rate.is_finite() or rate != D("1")):
                    reasons.append("INVALID_PROFIT_CURRENCY_CONVERSION")
            elif acc_cur == "USC" and prof_cur == "USD":
                if rate is None or not rate.is_finite() or rate != D("100"):
                    reasons.append("INVALID_PROFIT_CURRENCY_CONVERSION")
            elif acc_cur == "USD" and prof_cur == "USC":
                if rate is None or not rate.is_finite() or rate != D("0.01"):
                    reasons.append("INVALID_PROFIT_CURRENCY_CONVERSION")
            else:
                if rate is None or not rate.is_finite() or rate <= 0:
                    reasons.append("INVALID_PROFIT_CURRENCY_CONVERSION")

    unique = tuple(dict.fromkeys(reasons))
    return not unique, unique


def convert_amount_explicit(
    amount: Decimal,
    *,
    from_currency: str,
    to_currency: str,
    account_units_per_usd: Decimal,
) -> Decimal:
    """Explicitly convert monetary amounts between USD and USC using validated metadata.

    Updated: 2026-11-10 12:02
    """
    val = D(str(amount))
    units = D(str(account_units_per_usd))
    if not val.is_finite() or not units.is_finite() or units <= 0:
        raise ValueError("INVALID_CONVERSION_NUMERIC")
    src = str(from_currency or "").strip().upper()
    dst = str(to_currency or "").strip().upper()
    if not src or not dst:
        raise ValueError("INVALID_CURRENCY")
    if src == dst:
        return val
    if {src, dst} != {"USD", "USC"}:
        raise ValueError(f"UNSUPPORTED_EXPLICIT_CONVERSION:{src}->{dst}")
    if units != D("100"):
        raise ValueError("USC_CONVERSION_REQUIRES_UNITS_100")
    if src == "USD" and dst == "USC":
        return val * units
    return val / units


@dataclass(frozen=True)
class RiskBasket:
    """Durable basket record from risk_baskets_v1.

    Updated: 2026-11-10 12:02
    """

    basket_id: str
    account_fingerprint: str
    canonical_symbol: str
    strategy_id: str
    side: str
    state: BasketState
    max_orders: int
    max_risk_amount: Decimal
    opening_equity: Decimal
    account_currency: str
    created_at_utc: datetime
    updated_at_utc: datetime
    closed_at_utc: datetime | None = None


@dataclass(frozen=True)
class ReservationRequest:
    """Atomic reservation request covering lot rules, budgets, quotas, and currency metadata.

    Updated: 2026-11-10 12:02
    """

    account_fingerprint: str
    opportunity_id: str
    candidate_id: str
    idempotency_key: str
    strategy_id: str
    symbol: str
    side: str
    correlation_group: str | None
    volume: Decimal
    volume_min: Decimal
    volume_max: Decimal
    volume_step: Decimal
    risk_amount: Decimal
    margin_required: Decimal
    per_trade_budget: Decimal
    total_risk_budget: Decimal
    correlated_risk_budget: Decimal
    max_active_orders: int
    lease_seconds: int
    conversion: CurrencyConversionSpec
    basket_id: str | None = None
    instance_id: str | None = None
    strategy_max_orders: int | None = None
    strategy_max_risk_amount: Decimal | None = None
    max_correlated_orders: int | None = None
    available_margin_free: Decimal | None = None
    min_margin_reserve: Decimal = field(default_factory=lambda: D("0"))
    allow_forced_min_lot: bool = False
    symbol_aliases: Mapping[str, str] = field(default_factory=dict)
    strategy_aliases: Mapping[str, str] = field(default_factory=dict)
    metadata: Mapping[str, Any] = field(default_factory=dict)
    strategy_owned_finance: bool = False  # Legacy input; never exempts hard limits.
    capacity_evidence: CapacityEvidence | None = None
    # Compatibility inputs only; account aggregates do not gate reservations.
    enforce_total_budget: bool = False
    enforce_correlated_budget: bool = False
    # Block a second active reservation for the same strategy/symbol on one
    # account; same non-empty basket_id remains exempt for grid/DCA adds.
    block_duplicate_strategy_symbol: bool = False


@dataclass(frozen=True)
class RiskReservation:
    """Durable reservation record from risk_reservations_v1.

    Updated: 2026-11-10 12:02
    """

    reservation_id: str
    account_fingerprint: str
    account_currency: str
    opportunity_id: str
    candidate_id: str
    idempotency_key: str
    strategy_id: str
    canonical_symbol: str
    broker_symbol: str
    side: str
    correlation_group: str
    basket_id: str | None
    volume: Decimal
    risk_amount: Decimal
    margin_required: Decimal
    state: ReservationState
    created_at_utc: datetime
    updated_at_utc: datetime
    lease_expires_at_utc: datetime | None
    inflight_at_utc: datetime | None = None
    opened_at_utc: datetime | None = None
    released_at_utc: datetime | None = None
    release_reason: str | None = None
    broker_order_ticket: int | None = None
    broker_position_ticket: int | None = None


def dispatch_envelope_reason(
    *, reserved_volume: Decimal, reserved_risk: Decimal, reserved_margin: Decimal,
    volume: Decimal, risk: Decimal, margin: Decimal,
) -> str | None:
    """Known-unsent validation against the immutable allocated envelope.

    Repricing is allowed without resizing the approved lot or consuming more
    shared capacity than reserved. Retain the original reservation amounts
    until positive reconciliation, even when the latest quote is favorable.
    """
    values = tuple(D(str(v)) for v in (reserved_volume, reserved_risk, reserved_margin,
                                     volume, risk, margin))
    if any(not v.is_finite() for v in values):
        return "FRESH_RESERVATION_NUMERIC_INVALID"
    rv, rr, rm, v, loss, m = values
    if min(rv, rr, v, loss) <= 0 or min(rm, m) < 0:
        return "FRESH_RESERVATION_NUMERIC_INVALID"
    if v != rv:
        return "FRESH_VOLUME_CHANGED"
    if loss > rr:
        return "FRESH_RESERVATION_RISK_EXCEEDED"
    if m > rm:
        return "FRESH_RESERVATION_MARGIN_EXCEEDED"
    return None


@dataclass(frozen=True)
class ReservationResult:
    """Outcome of an atomic RiskReservationStore.reserve() call.

    Updated: 2026-11-10 12:02
    """

    approved: bool
    reason_codes: tuple[str, ...]
    reservation: RiskReservation | None = None
    idempotent_replay: bool = False


@dataclass(frozen=True)
class ReleaseResult:
    """Outcome of an atomic RiskReservationStore.release() call.

    Updated: 2026-11-10 12:02
    """

    released: bool
    already_terminal: bool
    state: str
    reservation: RiskReservation | None = None


@dataclass(frozen=True)
class AccountCapacitySnapshot:
    """Durable account-wide capacity summary derived directly from SQLite rows.

    Updated: 2026-11-10 12:02
    """

    account_fingerprint: str
    as_of_utc: datetime
    pending_count: int
    inflight_count: int
    open_count: int
    active_orders: int
    reserved_risk_total: Decimal
    pending_inflight_margin: Decimal
    risk_by_correlation_group: Mapping[str, Decimal]
    risk_by_strategy: Mapping[str, Decimal]
    orders_by_basket: Mapping[str, int]
    risk_by_basket: Mapping[str, Decimal]


from forex_ai.journal.execution_schema import _DDL


class RiskReservationStore:
    """Atomic SQLite store for P6b risk reservations, baskets, and account-scoped causal cooldowns.

    Updated: 2026-11-10 12:02
    """

    def __init__(self, db_path: Path, *, timeout_seconds: float = 30.0) -> None:
        self.db_path = Path(db_path)
        self.timeout_seconds = float(timeout_seconds)
        self._ensure_schema()

    @contextmanager
    def _open_connection(self) -> Iterator[sqlite3.Connection]:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        con = sqlite3.connect(
            str(self.db_path),
            timeout=self.timeout_seconds,
            isolation_level=None,
        )
        con.row_factory = sqlite3.Row
        try:
            con.execute(f"PRAGMA busy_timeout={int(self.timeout_seconds * 1000)}")
            con.execute("PRAGMA foreign_keys=ON")
            yield con
        finally:
            con.close()

    def _run_immediate(self, fn):
        deadline = time.monotonic() + self.timeout_seconds
        while True:
            try:
                with self._open_connection() as con:
                    con.execute("BEGIN IMMEDIATE")
                    try:
                        result = fn(con)
                        con.execute("COMMIT")
                        return result
                    except BaseException:
                        try:
                            if con.in_transaction:
                                con.execute("ROLLBACK")
                        except sqlite3.Error:
                            pass
                        raise
            except sqlite3.OperationalError as exc:
                msg = str(exc).lower()
                if ("locked" in msg or "busy" in msg) and time.monotonic() < deadline:
                    time.sleep(0.005 + random.uniform(0.0, 0.015))
                    continue
                raise

    def _ensure_schema(self) -> None:
        deadline = time.monotonic() + self.timeout_seconds
        while True:
            try:
                with self._open_connection() as con:
                    mode_row = con.execute("PRAGMA journal_mode").fetchone()
                    if not mode_row or str(mode_row[0]).lower() != "wal":
                        con.execute("PRAGMA journal_mode=WAL")
                    con.execute("PRAGMA synchronous=NORMAL")
                    con.execute("BEGIN IMMEDIATE")
                    try:
                        con.executescript(_DDL)
                        if con.in_transaction:
                            con.execute("COMMIT")
                        return
                    except BaseException:
                        try:
                            if con.in_transaction:
                                con.execute("ROLLBACK")
                        except sqlite3.Error:
                            pass
                        raise
            except sqlite3.OperationalError as exc:
                msg = str(exc).lower()
                if ("locked" in msg or "busy" in msg) and time.monotonic() < deadline:
                    time.sleep(0.005 + random.uniform(0.0, 0.015))
                    continue
                raise

    @staticmethod
    def _row_to_basket(row: sqlite3.Row) -> RiskBasket:
        return RiskBasket(
            basket_id=str(row["basket_id"]),
            account_fingerprint=str(row["account_fingerprint"]),
            canonical_symbol=str(row["canonical_symbol"]),
            strategy_id=str(row["strategy_id"]),
            side=str(row["side"]),
            state=BasketState(str(row["state"])),
            max_orders=int(row["max_orders"]),
            max_risk_amount=D(str(row["max_risk_amount"])),
            opening_equity=D(str(row["opening_equity"])),
            account_currency=str(row["account_currency"]),
            created_at_utc=datetime.fromisoformat(str(row["created_at_utc"])).astimezone(UTC),
            updated_at_utc=datetime.fromisoformat(str(row["updated_at_utc"])).astimezone(UTC),
            closed_at_utc=(
                datetime.fromisoformat(str(row["closed_at_utc"])).astimezone(UTC)
                if row["closed_at_utc"] is not None
                else None
            ),
        )

    @staticmethod
    def _row_to_reservation(row: sqlite3.Row) -> RiskReservation:
        return RiskReservation(
            reservation_id=str(row["reservation_id"]),
            account_fingerprint=str(row["account_fingerprint"]),
            account_currency=str(row["account_currency"]),
            opportunity_id=str(row["opportunity_id"]),
            candidate_id=str(row["candidate_id"]),
            idempotency_key=str(row["idempotency_key"]),
            strategy_id=str(row["strategy_id"]),
            canonical_symbol=str(row["canonical_symbol"]),
            broker_symbol=str(row["broker_symbol"]),
            side=str(row["side"]),
            correlation_group=str(row["correlation_group"]),
            basket_id=str(row["basket_id"]) if row["basket_id"] is not None else None,
            volume=D(str(row["volume"])),
            risk_amount=D(str(row["risk_amount"])),
            margin_required=D(str(row["margin_required"])),
            state=ReservationState(str(row["state"])),
            created_at_utc=datetime.fromisoformat(str(row["created_at_utc"])).astimezone(UTC),
            updated_at_utc=datetime.fromisoformat(str(row["updated_at_utc"])).astimezone(UTC),
            lease_expires_at_utc=(
                datetime.fromisoformat(str(row["lease_expires_at_utc"])).astimezone(UTC)
                if row["lease_expires_at_utc"] is not None
                else None
            ),
            inflight_at_utc=(
                datetime.fromisoformat(str(row["inflight_at_utc"])).astimezone(UTC)
                if row["inflight_at_utc"] is not None
                else None
            ),
            opened_at_utc=(
                datetime.fromisoformat(str(row["opened_at_utc"])).astimezone(UTC)
                if row["opened_at_utc"] is not None
                else None
            ),
            released_at_utc=(
                datetime.fromisoformat(str(row["released_at_utc"])).astimezone(UTC)
                if row["released_at_utc"] is not None
                else None
            ),
            release_reason=str(row["release_reason"]) if row["release_reason"] is not None else None,
            broker_order_ticket=int(row["broker_order_ticket"]) if row["broker_order_ticket"] is not None else None,
            broker_position_ticket=int(row["broker_position_ticket"]) if row["broker_position_ticket"] is not None else None,
        )

    @staticmethod
    def _expire_pending_in_txn(con: sqlite3.Connection, *, now: datetime, account_fingerprint: str | None = None) -> int:
        now_ms = _epoch_ms(now)
        now_iso = now.isoformat(timespec="microseconds")
        if account_fingerprint is not None:
            cur = con.execute(
                """UPDATE risk_reservations_v1
                   SET state='EXPIRED', updated_at_utc=?, released_at_utc=?, release_reason='LEASE_EXPIRED'
                   WHERE account_fingerprint=? AND state='PENDING'
                     AND lease_expires_epoch_ms IS NOT NULL AND lease_expires_epoch_ms <= ?""",
                (now_iso, now_iso, account_fingerprint, now_ms),
            )
        else:
            cur = con.execute(
                """UPDATE risk_reservations_v1
                   SET state='EXPIRED', updated_at_utc=?, released_at_utc=?, release_reason='LEASE_EXPIRED'
                   WHERE state='PENDING'
                     AND lease_expires_epoch_ms IS NOT NULL AND lease_expires_epoch_ms <= ?""",
                (now_iso, now_iso, now_ms),
            )
        return int(cur.rowcount)

    @staticmethod
    def _cooldown_active_in_txn(
        con: sqlite3.Connection,
        *,
        account_fingerprint: str,
        now_ms: int,
        canonical_symbol: str | None = None,
        strategy_id: str | None = None,
    ) -> bool:
        sym = canonical_symbol or ""
        sid = strategy_id or ""
        row = con.execute(
            """SELECT 1 FROM account_cooldown_events_v1
               WHERE account_fingerprint=?
                 AND event_epoch_ms <= ?
                 AND cooldown_until_epoch_ms > ?
                 AND (
                     scope = 'ACCOUNT'
                     OR (scope = 'SYMBOL' AND canonical_symbol = ?)
                     OR (scope = 'STRATEGY' AND strategy_id = ?)
                 )
               LIMIT 1""",
            (account_fingerprint, now_ms, now_ms, sym, sid),
        ).fetchone()
        return row is not None

    def open_basket(
        self,
        *,
        basket_id: str,
        account_fingerprint: str,
        symbol: str,
        strategy_id: str,
        side: str,
        account_currency: str,
        opening_equity: Decimal,
        max_orders: int,
        max_risk_amount: Decimal,
        now_utc: datetime,
        symbol_aliases: Mapping[str, str] | None = None,
        strategy_aliases: Mapping[str, str] | None = None,
    ) -> RiskBasket:
        """Atomically create or return a durable risk basket scoped to one account.

        Updated: 2026-11-10 12:02
        """
        if not basket_id or not account_fingerprint:
            raise ValueError("BASKET_IDENTITY_REQUIRED")
        canon_sym = normalize_symbol(symbol, symbol_aliases=symbol_aliases)
        canon_strat = normalize_strategy_id(strategy_id, strategy_aliases=strategy_aliases)
        clean_side = str(side or "").strip().upper()
        if clean_side not in {"BUY", "SELL"}:
            raise ValueError("INVALID_BASKET_SIDE")
        clean_currency = str(account_currency or "").strip().upper()
        if not clean_currency:
            raise ValueError("INVALID_ACCOUNT_CURRENCY")
        eq = D(str(opening_equity))
        max_risk = D(str(max_risk_amount))
        if not eq.is_finite() or eq <= 0 or not max_risk.is_finite() or max_risk <= 0 or max_orders <= 0:
            raise ValueError("INVALID_BASKET_BUDGET")
        now = _utc(now_utc)
        now_iso = now.isoformat(timespec="microseconds")

        def _op(con: sqlite3.Connection) -> RiskBasket:
            con.execute(
                """INSERT OR IGNORE INTO risk_baskets_v1(
                    basket_id, account_fingerprint, canonical_symbol, strategy_id, side,
                    state, max_orders, max_risk_amount, opening_equity, account_currency,
                    created_at_utc, updated_at_utc, closed_at_utc
                ) VALUES(?,?,?,?,?,'OPEN',?,?,?,?,?,?,NULL)""",
                (
                    basket_id, account_fingerprint, canon_sym, canon_strat, clean_side,
                    int(max_orders), str(max_risk), str(eq), clean_currency, now_iso, now_iso,
                ),
            )
            row = con.execute("SELECT * FROM risk_baskets_v1 WHERE basket_id=?", (basket_id,)).fetchone()
            assert row is not None
            basket = self._row_to_basket(row)
            if (
                basket.account_fingerprint != account_fingerprint
                or basket.canonical_symbol != canon_sym
                or basket.strategy_id != canon_strat
                or basket.side != clean_side
                or basket.account_currency != clean_currency
            ):
                raise ValueError("BASKET_IDENTITY_MISMATCH")
            return basket

        return self._run_immediate(_op)

    def get_basket(self, basket_id: str) -> RiskBasket | None:
        """Read one basket by ID.

        Updated: 2026-11-10 12:02
        """
        with self._open_connection() as con:
            row = con.execute("SELECT * FROM risk_baskets_v1 WHERE basket_id=?", (basket_id,)).fetchone()
            return self._row_to_basket(row) if row is not None else None

    def request_basket_close(self, basket_id: str, *, account_fingerprint: str, now_utc: datetime) -> RiskBasket:
        """Persist CLOSING fence on a basket so no new reservations may enter it.

        Updated: 2026-11-10 12:02
        """
        now_iso = _utc(now_utc).isoformat(timespec="microseconds")

        def _op(con: sqlite3.Connection) -> RiskBasket:
            row = con.execute("SELECT * FROM risk_baskets_v1 WHERE basket_id=?", (basket_id,)).fetchone()
            if row is None:
                raise ValueError("BASKET_NOT_FOUND")
            if str(row["account_fingerprint"]) != account_fingerprint:
                raise ValueError("BASKET_ACCOUNT_MISMATCH")
            if str(row["state"]) == BasketState.OPEN.value:
                con.execute(
                    "UPDATE risk_baskets_v1 SET state='CLOSING', updated_at_utc=? WHERE basket_id=?",
                    (now_iso, basket_id),
                )
            updated = con.execute("SELECT * FROM risk_baskets_v1 WHERE basket_id=?", (basket_id,)).fetchone()
            assert updated is not None
            return self._row_to_basket(updated)

        return self._run_immediate(_op)

    def close_basket(self, basket_id: str, *, account_fingerprint: str, now_utc: datetime) -> RiskBasket:
        """Mark a CLOSING basket CLOSED only when zero active reservations remain.

        Updated: 2026-11-10 12:02
        """
        now = _utc(now_utc)
        now_iso = now.isoformat(timespec="microseconds")

        def _op(con: sqlite3.Connection) -> RiskBasket:
            self._expire_pending_in_txn(con, now=now, account_fingerprint=account_fingerprint)
            row = con.execute("SELECT * FROM risk_baskets_v1 WHERE basket_id=?", (basket_id,)).fetchone()
            if row is None:
                raise ValueError("BASKET_NOT_FOUND")
            if str(row["account_fingerprint"]) != account_fingerprint:
                raise ValueError("BASKET_ACCOUNT_MISMATCH")
            unresolved = con.execute(
                "SELECT 1 FROM risk_reservations_v1 WHERE basket_id=? AND state IN ('PENDING', 'INFLIGHT', 'OPEN') LIMIT 1",
                (basket_id,),
            ).fetchone()
            if unresolved is not None:
                raise ValueError("BASKET_EXPOSURE_UNRESOLVED")
            if str(row["state"]) == BasketState.OPEN.value:
                raise ValueError("BASKET_CLOSE_NOT_REQUESTED")
            con.execute(
                "UPDATE risk_baskets_v1 SET state='CLOSED', updated_at_utc=?, closed_at_utc=COALESCE(closed_at_utc, ?) WHERE basket_id=?",
                (now_iso, now_iso, basket_id),
            )
            updated = con.execute("SELECT * FROM risk_baskets_v1 WHERE basket_id=?", (basket_id,)).fetchone()
            assert updated is not None
            return self._row_to_basket(updated)

        return self._run_immediate(_op)

    def expire_stale_pending(self, *, now_utc: datetime, account_fingerprint: str | None = None) -> int:
        """Expire PENDING reservations whose lease elapsed; INFLIGHT and OPEN remain fenced.

        Updated: 2026-11-10 12:02
        """
        now = _utc(now_utc)
        return self._run_immediate(
            lambda con: self._expire_pending_in_txn(con, now=now, account_fingerprint=account_fingerprint)
        )

    def record_cooldown(
        self,
        *,
        event_id: str,
        account_fingerprint: str,
        event_time_utc: datetime,
        cooldown_seconds: int,
        scope: CooldownScope = CooldownScope.ACCOUNT,
        symbol: str | None = None,
        strategy_id: str | None = None,
        reason: str = "LOSS_EXIT_COOLDOWN",
        source_reservation_id: str | None = None,
        symbol_aliases: Mapping[str, str] | None = None,
        strategy_aliases: Mapping[str, str] | None = None,
    ) -> None:
        """Persist an account-scoped causal cooldown window starting at event_time_utc.

        Updated: 2026-11-10 12:02
        """
        if not event_id or not account_fingerprint:
            raise ValueError("COOLDOWN_IDENTITY_REQUIRED")
        if cooldown_seconds <= 0:
            raise ValueError("cooldown_seconds must be > 0")
        ev_time = _utc(event_time_utc)
        until_time = ev_time + timedelta(seconds=int(cooldown_seconds))
        canon_sym = normalize_symbol(symbol, symbol_aliases=symbol_aliases) if symbol else ""
        canon_strat = normalize_strategy_id(strategy_id, strategy_aliases=strategy_aliases) if strategy_id else ""
        if scope is CooldownScope.SYMBOL and not canon_sym:
            raise ValueError("SYMBOL_COOLDOWN_REQUIRES_SYMBOL")
        if scope is CooldownScope.STRATEGY and not canon_strat:
            raise ValueError("STRATEGY_COOLDOWN_REQUIRES_STRATEGY")
        now_iso = datetime.now(UTC).isoformat(timespec="microseconds")

        def _op(con: sqlite3.Connection) -> None:
            con.execute(
                """INSERT OR IGNORE INTO account_cooldown_events_v1(
                    event_id, account_fingerprint, scope, canonical_symbol, strategy_id,
                    reason, event_time_utc, event_epoch_ms, cooldown_until_utc,
                    cooldown_until_epoch_ms, source_reservation_id, created_at_utc
                ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    event_id, account_fingerprint, scope.value, canon_sym, canon_strat,
                    str(reason or "COOLDOWN"), ev_time.isoformat(timespec="microseconds"), _epoch_ms(ev_time),
                    until_time.isoformat(timespec="microseconds"), _epoch_ms(until_time),
                    source_reservation_id, now_iso,
                ),
            )

        self._run_immediate(_op)

    def is_cooldown_active(
        self,
        account_fingerprint: str,
        *,
        now_utc: datetime,
        symbol: str | None = None,
        strategy_id: str | None = None,
        symbol_aliases: Mapping[str, str] | None = None,
        strategy_aliases: Mapping[str, str] | None = None,
    ) -> bool:
        """Check whether an account-scoped causal cooldown is active at now_utc.

        Updated: 2026-11-10 12:02
        """
        now_ms = _epoch_ms(_utc(now_utc))
        canon_sym = normalize_symbol(symbol, symbol_aliases=symbol_aliases) if symbol else None
        canon_strat = normalize_strategy_id(strategy_id, strategy_aliases=strategy_aliases) if strategy_id else None
        with self._open_connection() as con:
            return self._cooldown_active_in_txn(
                con,
                account_fingerprint=account_fingerprint,
                now_ms=now_ms,
                canonical_symbol=canon_sym,
                strategy_id=canon_strat,
            )

    def reserve(self, req: ReservationRequest, *, now_utc: datetime) -> ReservationResult:
        """Atomically validate lot/conversion/budgets/quotas and reserve durable capacity.

        Updated: 2026-11-10 12:02
        """
        now = _utc(now_utc)
        now_ms = _epoch_ms(now)
        now_iso = now.isoformat(timespec="microseconds")

        if not req.account_fingerprint or not req.opportunity_id or not req.candidate_id or not req.idempotency_key:
            return ReservationResult(False, ("INVALID_RESERVATION_IDENTITY",))

        side = str(req.side or "").strip().upper()
        if side not in {"BUY", "SELL"}:
            return ReservationResult(False, ("INVALID_SIDE",))

        try:
            canon_sym = normalize_symbol(req.symbol, symbol_aliases=req.symbol_aliases)
            canon_strat = normalize_strategy_id(req.strategy_id, strategy_aliases=req.strategy_aliases)
        except ValueError:
            return ReservationResult(False, ("INVALID_SYMBOL_OR_STRATEGY",))

        inst_id = canon_strat
        if req.instance_id and str(req.instance_id).strip():
            raw_inst = str(req.instance_id).strip()
            if raw_inst != req.strategy_id.strip():
                norm_inst = normalize_strategy_id(raw_inst, strategy_aliases=req.strategy_aliases)
                inst_id = norm_inst if norm_inst == canon_strat else raw_inst

        conv_ok, conv_reasons = validate_currency_conversion(req.conversion)
        if not conv_ok:
            return ReservationResult(False, conv_reasons)

        acc_currency = req.conversion.account_currency.strip().upper()
        corr_grp = str(req.correlation_group or "").strip().upper()
        if not corr_grp or corr_grp == "UNKNOWN":
            return ReservationResult(False, ("UNKNOWN_CORRELATION_GROUP",))

        vol = D(str(req.volume))
        vmin = D(str(req.volume_min))
        vmax = D(str(req.volume_max))
        vstep = D(str(req.volume_step))
        risk = D(str(req.risk_amount))
        margin = D(str(req.margin_required))
        per_trade = D(str(req.per_trade_budget))
        total_budget = D(str(req.total_risk_budget))
        corr_budget = D(str(req.correlated_risk_budget))
        min_reserve = D(str(req.min_margin_reserve))

        nums = (vol, vmin, vmax, vstep, risk, margin, per_trade, total_budget, corr_budget, min_reserve)
        if any(not x.is_finite() for x in nums) or vmin <= 0 or vstep <= 0 or vmax < vmin or margin < 0 or req.max_active_orders <= 0 or req.lease_seconds <= 0:
            return ReservationResult(False, ("INVALID_NUMERIC_PARAMETER",))

        pre_reasons: list[str] = []
        if vol <= 0 or vol < vmin:
            pre_reasons.append("VOLUME_BELOW_MIN")
        if vol > vmax:
            pre_reasons.append("VOLUME_ABOVE_MAX")
        if vol >= vmin and (vol - vmin) % vstep != 0:
            pre_reasons.append("VOLUME_INVALID_STEP")
        if risk <= 0:
            pre_reasons.append("INVALID_RISK_AMOUNT")
        # Hard budget enforcement regardless of allow_forced_min_lot!
        if risk > per_trade:
            if vol == vmin:
                pre_reasons.append("MIN_VOLUME_EXCEEDS_RISK")
            pre_reasons.append("PER_TRADE_RISK_LIMIT")
        if pre_reasons:
            return ReservationResult(False, tuple(dict.fromkeys(pre_reasons)))

        lease_expires = now + timedelta(seconds=int(req.lease_seconds))
        lease_ms = _epoch_ms(lease_expires)
        lease_iso = lease_expires.isoformat(timespec="microseconds")
        reservation_id = canonical_fingerprint({
            "account_fingerprint": req.account_fingerprint,
            "idempotency_key": req.idempotency_key,
        })[:32]
        conv_json = _json({
            "account_currency": acc_currency,
            "equity": str(req.conversion.equity),
            "equity_currency": req.conversion.equity_currency.upper(),
            "risk_amount_currency": req.conversion.risk_amount_currency.upper(),
            "budget_currency": req.conversion.budget_currency.upper(),
            "account_units_per_usd": str(req.conversion.account_units_per_usd),
            "profit_currency": req.conversion.profit_currency,
            "profit_to_account_rate": (
                str(req.conversion.profit_to_account_rate)
                if req.conversion.profit_to_account_rate is not None
                else None
            ),
        })

        def _op(con: sqlite3.Connection) -> ReservationResult:
            self._expire_pending_in_txn(con, now=now, account_fingerprint=req.account_fingerprint)

            # Check idempotency key first
            existing_by_key = con.execute(
                "SELECT * FROM risk_reservations_v1 WHERE account_fingerprint=? AND idempotency_key=?",
                (req.account_fingerprint, req.idempotency_key),
            ).fetchone()
            if existing_by_key is not None:
                existing = self._row_to_reservation(existing_by_key)
                if existing.state.value in ACTIVE_STATES:
                    if (
                        existing.opportunity_id != req.opportunity_id
                        or existing.candidate_id != req.candidate_id
                        or existing.strategy_id != inst_id
                        or existing.account_currency != acc_currency
                        or existing.canonical_symbol != canon_sym
                        or existing.broker_symbol != req.symbol
                        or existing.side != side
                        or existing.volume != vol
                        or existing.risk_amount != risk
                        or existing.margin_required != margin
                        or existing.basket_id != req.basket_id
                        or existing.correlation_group != corr_grp
                    ):
                        return ReservationResult(False, ("RESERVATION_IDENTITY_MISMATCH",))
                    return ReservationResult(True, (), existing, idempotent_replay=True)
                return ReservationResult(False, ("RESERVATION_ALREADY_TERMINAL",))

            # A policy/config/opportunity fingerprint may change while the
            # original candidate still owns an active reservation. Never
            # allocate a second account slot for that same candidate under a
            # new idempotency key. _run_immediate serializes this check with
            # INSERT under BEGIN IMMEDIATE (no cross-account blocking).
            existing_candidate = con.execute(
                """SELECT reservation_id FROM risk_reservations_v1
                   WHERE account_fingerprint=? AND candidate_id=?
                     AND state IN ('PENDING','INFLIGHT','OPEN') LIMIT 1""",
                (req.account_fingerprint, req.candidate_id),
            ).fetchone()
            if existing_candidate is not None:
                return ReservationResult(False, ("DUPLICATE_ACTIVE_CANDIDATE",))

            # Check duplicate active opportunity
            existing_opp = con.execute(
                """SELECT * FROM risk_reservations_v1
                   WHERE account_fingerprint=? AND opportunity_id=? AND state IN ('PENDING', 'INFLIGHT', 'OPEN')""",
                (req.account_fingerprint, req.opportunity_id),
            ).fetchone()
            if existing_opp is not None:
                return ReservationResult(False, ("DUPLICATE_ACTIVE_OPPORTUNITY",))

            if req.block_duplicate_strategy_symbol and inst_id:
                req_basket = req.basket_id if req.basket_id is not None else None
                existing_strategy_symbol = con.execute(
                    """SELECT 1 FROM risk_reservations_v1
                       WHERE account_fingerprint=? AND strategy_id=? AND canonical_symbol=?
                         AND state IN ('PENDING','INFLIGHT','OPEN')
                         AND NOT (
                             basket_id IS NOT NULL AND basket_id <> ''
                             AND ? IS NOT NULL AND ? <> ''
                             AND basket_id = ?
                         )
                       LIMIT 1""",
                    (req.account_fingerprint, inst_id, canon_sym, req_basket, req_basket, req_basket),
                ).fetchone()
                if existing_strategy_symbol is not None:
                    return ReservationResult(False, ("DUPLICATE_STRATEGY_SYMBOL_ACTIVE",))

            reasons: list[str] = []

            # Account-scoped causal cooldown check. Binds EVERY candidate,
            # including strategy-owned ones: a loss-exit pause is account
            # coherence, not sizing. (2026-11-16, fix-all-2.)
            if self._cooldown_active_in_txn(
                con,
                account_fingerprint=req.account_fingerprint,
                now_ms=now_ms,
                canonical_symbol=canon_sym,
                strategy_id=inst_id,
            ):
                reasons.append("COOLDOWN_ACTIVE")

            # Durable capacity rows for this account (OPEN + PENDING + INFLIGHT)
            active_rows = con.execute(
                """SELECT * FROM risk_reservations_v1
                   WHERE account_fingerprint=? AND state IN ('PENDING', 'INFLIGHT', 'OPEN')""",
                (req.account_fingerprint,),
            ).fetchall()
            if req.capacity_evidence is not None:
                evidence = req.capacity_evidence
                evidence.assert_current(account_fingerprint=req.account_fingerprint,currency=acc_currency,now=now)
                active_rows = union_capacity_rows(active_rows,evidence)
                prospective = {"strategy_id":inst_id,"correlation_group":corr_grp,
                    "basket_id":req.basket_id,"risk_amount":risk,"margin_required":margin,"state":"PENDING"}
                reasons.extend(shared_capacity_reasons([*active_rows,prospective],group=corr_grp,evidence=evidence))
                if evidence.hard_trade_budget is not None and risk>evidence.hard_trade_budget:
                    reasons.append("PER_TRADE_RISK_LIMIT")

            active_orders = len(active_rows)
            corr_active_orders = 0
            strat_active_orders = 0
            strat_active_risk = D("0")
            basket_active_orders = 0
            basket_active_risk = D("0")
            pending_inflight_margin = D("0")

            for row in active_rows:
                r_risk = D(str(row["risk_amount"]))
                if str(row["correlation_group"]) == corr_grp:
                    corr_active_orders += 1
                if str(row["strategy_id"]) == inst_id:
                    strat_active_orders += 1
                    strat_active_risk += r_risk
                if req.basket_id is not None and row["basket_id"] == req.basket_id:
                    basket_active_orders += 1
                    basket_active_risk += r_risk
                if str(row["state"]) in {ReservationState.PENDING.value, ReservationState.INFLIGHT.value}:
                    pending_inflight_margin += D(str(row["margin_required"]))

            # Financial ownership never bypasses account-wide order capacity.
            # Count PENDING and INFLIGHT reservations in the same transaction
            # so concurrent LAB admissions cannot consume the same last slot.
            if active_orders + 1 > int(req.max_active_orders):
                reasons.append("MAX_ACTIVE_ORDERS")
            if req.max_correlated_orders is not None and corr_active_orders + 1 > int(req.max_correlated_orders):
                reasons.append("CORRELATED_ORDER_LIMIT")
            if req.strategy_max_orders is not None and strat_active_orders + 1 > int(req.strategy_max_orders):
                reasons.append("STRATEGY_ORDER_QUOTA_EXCEEDED")
            if req.strategy_max_risk_amount is not None and strat_active_risk + risk > D(str(req.strategy_max_risk_amount)):
                reasons.append("STRATEGY_RISK_QUOTA_EXCEEDED")

            # Basket constraints
            if req.basket_id is not None:
                b_row = con.execute("SELECT * FROM risk_baskets_v1 WHERE basket_id=?", (req.basket_id,)).fetchone()
                if b_row is None:
                    reasons.append("BASKET_NOT_FOUND")
                else:
                    basket = self._row_to_basket(b_row)
                    if basket.account_fingerprint != req.account_fingerprint:
                        reasons.append("BASKET_ACCOUNT_MISMATCH")
                    elif basket.canonical_symbol != canon_sym or basket.side != side or basket.account_currency != acc_currency:
                        reasons.append("BASKET_IDENTITY_MISMATCH")
                    if basket.state is not BasketState.OPEN:
                        reasons.append("BASKET_FENCED")
                    if basket_active_orders + 1 > basket.max_orders:
                        reasons.append("BASKET_ORDER_LIMIT")
                    if basket_active_risk + risk > basket.max_risk_amount:
                        reasons.append("BASKET_RISK_LIMIT")

            # Margin reserve check
            if req.available_margin_free is not None:
                avail = D(str(req.available_margin_free))
                # Account policy for every strategy; broker acceptance is a
                # separate boundary.
                if not avail.is_finite() or avail - pending_inflight_margin - margin < min_reserve:
                    reasons.append("MARGIN_RESERVE_LIMIT")

            if reasons:
                return ReservationResult(False, tuple(dict.fromkeys(reasons)))

            payload_json = _json({
                "strategy_id": req.strategy_id,
                "canonical_strategy_id": canon_strat,
                "resolved_instance_id": inst_id,
                "metadata": dict(req.metadata),
                "instance_limits": {
                    "max_orders":req.strategy_max_orders,
                    "max_risk_amount":str(req.strategy_max_risk_amount) if req.strategy_max_risk_amount is not None else None,
                    "max_correlated_orders":req.max_correlated_orders,
                },
            })
            con.execute(
                """INSERT INTO risk_reservations_v1(
                    reservation_id, account_fingerprint, account_currency, opportunity_id,
                    candidate_id, idempotency_key, strategy_id, canonical_symbol, broker_symbol,
                    side, correlation_group, basket_id, volume, risk_amount, margin_required,
                    state, created_at_utc, updated_at_utc, lease_expires_at_utc,
                    lease_expires_epoch_ms, inflight_at_utc, opened_at_utc, released_at_utc,
                    release_reason, broker_order_ticket, broker_position_ticket,
                    conversion_metadata_json, payload_json
                ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,'PENDING',?,?,?,?,NULL,NULL,NULL,NULL,NULL,NULL,?,?)""",
                (
                    reservation_id, req.account_fingerprint, acc_currency, req.opportunity_id,
                    req.candidate_id, req.idempotency_key, inst_id, canon_sym, req.symbol,
                    side, corr_grp, req.basket_id, str(vol), str(risk), str(margin),
                    now_iso, now_iso, lease_iso, lease_ms, conv_json, payload_json,
                ),
            )
            created_row = con.execute(
                "SELECT * FROM risk_reservations_v1 WHERE reservation_id=?",
                (reservation_id,),
            ).fetchone()
            assert created_row is not None
            return ReservationResult(True, (), self._row_to_reservation(created_row))

        return self._run_immediate(_op)

    def mark_inflight(
        self,
        reservation_id: str,
        *,
        account_fingerprint: str,
        now_utc: datetime,
        dispatch_volume: Decimal | None = None,
        dispatch_risk: Decimal | None = None,
        dispatch_margin: Decimal | None = None,
        capacity_evidence: CapacityEvidence | None = None,
        instance_order_limit: int | None = None,
        instance_open_risk_budget: Decimal | None = None,
    ) -> RiskReservation:
        """Promote PENDING to INFLIGHT under the same transaction as the envelope check.

        Legacy reconciliation callers omit dispatch amounts; a guarded ENTRY
        supplies all three, and the receipt boundary independently checks them.
        """
        amounts = (dispatch_volume, dispatch_risk, dispatch_margin)
        if ((any(v is not None for v in amounts) or capacity_evidence is not None)
                and any(v is None for v in amounts)):
            raise ValueError("FRESH_RESERVATION_ENVELOPE_INCOMPLETE")
        now = _utc(now_utc)
        now_iso = now.isoformat(timespec="microseconds")

        def _op(con: sqlite3.Connection) -> RiskReservation:
            self._expire_pending_in_txn(con, now=now, account_fingerprint=account_fingerprint)
            row = con.execute("SELECT * FROM risk_reservations_v1 WHERE reservation_id=?", (reservation_id,)).fetchone()
            if row is None:
                raise KeyError(reservation_id)
            if str(row["account_fingerprint"]) != account_fingerprint:
                raise ValueError("RESERVATION_ACCOUNT_MISMATCH")
            state = ReservationState(str(row["state"]))
            if dispatch_volume is not None:
                reason = dispatch_envelope_reason(
                    reserved_volume=D(str(row["volume"])), reserved_risk=D(str(row["risk_amount"])),
                    reserved_margin=D(str(row["margin_required"])), volume=dispatch_volume,
                    risk=dispatch_risk, margin=dispatch_margin,
                )
                if reason is not None and (reason not in {
                        "FRESH_RESERVATION_RISK_EXCEEDED","FRESH_RESERVATION_MARGIN_EXCEEDED"}
                        or capacity_evidence is None or state is not ReservationState.PENDING):
                    raise ValueError(reason)
            if state is ReservationState.INFLIGHT and capacity_evidence is None:
                return self._row_to_reservation(row)
            if state is ReservationState.EXPIRED:
                raise ValueError("RESERVATION_LEASE_EXPIRED")
            if state not in {ReservationState.PENDING,ReservationState.INFLIGHT}:
                raise ValueError(f"INVALID_RESERVATION_TRANSITION:{state.value}->INFLIGHT")
            allocated_risk=D(str(row["risk_amount"]))
            allocated_margin=D(str(row["margin_required"]))
            payload_json=row["payload_json"]
            if capacity_evidence is not None:
                evidence=capacity_evidence
                evidence.assert_current(account_fingerprint=account_fingerprint,
                    currency=str(row["account_currency"]),now=now)
                if evidence.hard_trade_budget is not None and dispatch_risk>evidence.hard_trade_budget:
                    raise ValueError("PER_TRADE_RISK_LIMIT")
                # Never release original capacity on a more favorable quote.
                # Increase only the known-unsent row after checking the
                # complete snapshot + current durable ledger in this txn.
                new_risk=max(allocated_risk,dispatch_risk)
                new_margin=max(allocated_margin,dispatch_margin)
                active=con.execute("""SELECT * FROM risk_reservations_v1
                    WHERE account_fingerprint=? AND state IN ('PENDING','INFLIGHT','OPEN')""",
                    (account_fingerprint,)).fetchall()
                prospective=[]
                for active_row in active:
                    item=dict(active_row)
                    if item["reservation_id"]==reservation_id:
                        item.update(risk_amount=new_risk,margin_required=new_margin)
                    prospective.append(item)
                merged=union_capacity_rows(prospective,evidence)
                reasons=list(shared_capacity_reasons(merged,group=str(row["correlation_group"]),evidence=evidence))
                payload=json.loads(payload_json or "{}")
                caps=payload.get("instance_limits") or {}
                instance_rows=[item for item in merged if item["strategy_id"]==row["strategy_id"]]
                order_limits = [int(limit) for limit in (caps.get("max_orders"), instance_order_limit)
                                if limit is not None]
                risk_limits = [D(limit) for limit in (caps.get("max_risk_amount"), instance_open_risk_budget)
                               if limit is not None]
                if order_limits and len(instance_rows) > min(order_limits):
                    reasons.append("STRATEGY_ORDER_QUOTA_EXCEEDED")
                if risk_limits and sum((D(str(item["risk_amount"])) for item in instance_rows), D(0)) > min(risk_limits):
                    reasons.append("STRATEGY_RISK_QUOTA_EXCEEDED")
                if caps.get("max_correlated_orders") is not None:
                    # Unknown correlations are counted conservatively.
                    from forex_ai.risk.exposure_capacity import UNKNOWN
                    grp=str(row["correlation_group"]).upper()
                    if grp in {UNKNOWN,"UNKNOWN","UNGROUPED"}:
                        count=len(merged)
                    else:
                        count=sum(str(item["correlation_group"]).upper() in {
                            grp,UNKNOWN,"UNKNOWN","UNGROUPED"} for item in merged)
                    if count>int(caps["max_correlated_orders"]):
                        reasons.append("CORRELATED_ORDER_LIMIT")
                if row["basket_id"] is not None:
                    b_row=con.execute("SELECT * FROM risk_baskets_v1 WHERE basket_id=?",(row["basket_id"],)).fetchone()
                    if b_row is None:
                        reasons.append("BASKET_NOT_FOUND")
                    else:
                        basket=self._row_to_basket(b_row)
                        members=[item for item in merged if item["basket_id"]==row["basket_id"]]
                        if basket.state is not BasketState.OPEN or basket.account_fingerprint!=account_fingerprint:
                            reasons.append("BASKET_FENCED")
                        if len(members)>basket.max_orders:
                            reasons.append("BASKET_ORDER_LIMIT")
                        if sum((D(str(item["risk_amount"])) for item in members),D(0))>basket.max_risk_amount:
                            reasons.append("BASKET_RISK_LIMIT")
                if reasons:
                    raise ValueError(reasons[0])
                # Idempotent INFLIGHT replay revalidates the current union,
                # but never expands or rewrites its allocation/receipt.
                if state is ReservationState.INFLIGHT:
                    return self._row_to_reservation(row)
                payload["dispatch_allocation"]={
                    "previous_risk":str(allocated_risk),"previous_margin":str(allocated_margin),
                    "fresh_risk":str(dispatch_risk),"fresh_margin":str(dispatch_margin),
                    "allocated_risk":str(new_risk),"allocated_margin":str(new_margin),
                    "captured_at":evidence.captured_at.isoformat(),
                    "profile_fingerprint":evidence.profile_fingerprint,
                }
                allocated_risk,allocated_margin=new_risk,new_margin
                payload_json=_json(payload)
            con.execute(
                """UPDATE risk_reservations_v1
                   SET state='INFLIGHT', updated_at_utc=?, inflight_at_utc=?,
                       risk_amount=?,margin_required=?,payload_json=?
                   WHERE reservation_id=?""",
                (now_iso, now_iso, str(allocated_risk),str(allocated_margin),payload_json,reservation_id),
            )
            updated = con.execute("SELECT * FROM risk_reservations_v1 WHERE reservation_id=?", (reservation_id,)).fetchone()
            assert updated is not None
            return self._row_to_reservation(updated)

        return self._run_immediate(_op)

    def mark_open(
        self,
        reservation_id: str,
        *,
        account_fingerprint: str,
        now_utc: datetime,
        broker_order_ticket: int | None = None,
        broker_position_ticket: int | None = None,
    ) -> RiskReservation:
        """Promote a non-expired PENDING or INFLIGHT reservation to FENCED OPEN state.

        Updated: 2026-11-10 12:02
        """
        now = _utc(now_utc)
        now_iso = now.isoformat(timespec="microseconds")

        def _op(con: sqlite3.Connection) -> RiskReservation:
            self._expire_pending_in_txn(con, now=now, account_fingerprint=account_fingerprint)
            row = con.execute("SELECT * FROM risk_reservations_v1 WHERE reservation_id=?", (reservation_id,)).fetchone()
            if row is None:
                raise KeyError(reservation_id)
            if str(row["account_fingerprint"]) != account_fingerprint:
                raise ValueError("RESERVATION_ACCOUNT_MISMATCH")
            state = ReservationState(str(row["state"]))
            if state is ReservationState.OPEN:
                existing_order = row["broker_order_ticket"]
                existing_pos = row["broker_position_ticket"]
                if broker_order_ticket is not None and existing_order is not None and int(existing_order) != int(broker_order_ticket):
                    raise ValueError("RESERVATION_ORDER_TICKET_CONFLICT")
                if broker_position_ticket is not None and existing_pos is not None and int(existing_pos) != int(broker_position_ticket):
                    raise ValueError("RESERVATION_POSITION_TICKET_CONFLICT")
                if (broker_order_ticket is not None and existing_order is None) or (broker_position_ticket is not None and existing_pos is None):
                    con.execute(
                        """UPDATE risk_reservations_v1
                           SET updated_at_utc=?,
                               broker_order_ticket=COALESCE(broker_order_ticket, ?),
                               broker_position_ticket=COALESCE(broker_position_ticket, ?)
                           WHERE reservation_id=?""",
                        (now_iso, broker_order_ticket, broker_position_ticket, reservation_id),
                    )
                    updated = con.execute("SELECT * FROM risk_reservations_v1 WHERE reservation_id=?", (reservation_id,)).fetchone()
                    assert updated is not None
                    return self._row_to_reservation(updated)
                return self._row_to_reservation(row)
            if state is ReservationState.EXPIRED:
                raise ValueError("RESERVATION_LEASE_EXPIRED")
            if state not in {ReservationState.PENDING, ReservationState.INFLIGHT}:
                raise ValueError(f"INVALID_RESERVATION_TRANSITION:{state.value}->OPEN")
            con.execute(
                """UPDATE risk_reservations_v1
                   SET state='OPEN', updated_at_utc=?, opened_at_utc=?,
                       broker_order_ticket=COALESCE(?, broker_order_ticket),
                       broker_position_ticket=COALESCE(?, broker_position_ticket)
                   WHERE reservation_id=?""",
                (now_iso, now_iso, broker_order_ticket, broker_position_ticket, reservation_id),
            )
            updated = con.execute("SELECT * FROM risk_reservations_v1 WHERE reservation_id=?", (reservation_id,)).fetchone()
            assert updated is not None
            return self._row_to_reservation(updated)

        return self._run_immediate(_op)

    def release(
        self,
        reservation_id: str,
        *,
        account_fingerprint: str,
        now_utc: datetime,
        reason: str = "RELEASED",
    ) -> ReleaseResult:
        """Atomically and idempotently release an active reservation (zero double-release).

        Updated: 2026-11-10 12:02
        """
        now = _utc(now_utc)
        now_iso = now.isoformat(timespec="microseconds")

        def _op(con: sqlite3.Connection) -> ReleaseResult:
            row = con.execute("SELECT * FROM risk_reservations_v1 WHERE reservation_id=?", (reservation_id,)).fetchone()
            if row is None:
                raise KeyError(reservation_id)
            if str(row["account_fingerprint"]) != account_fingerprint:
                raise ValueError("RESERVATION_ACCOUNT_MISMATCH")
            cur_state = str(row["state"])
            if cur_state in TERMINAL_STATES:
                return ReleaseResult(
                    released=False,
                    already_terminal=True,
                    state=cur_state,
                    reservation=self._row_to_reservation(row),
                )
            cur = con.execute(
                """UPDATE risk_reservations_v1
                   SET state='RELEASED', updated_at_utc=?, released_at_utc=?, release_reason=?
                   WHERE reservation_id=? AND state IN ('PENDING', 'INFLIGHT', 'OPEN')""",
                (now_iso, now_iso, str(reason or "RELEASED"), reservation_id),
            )
            updated = con.execute("SELECT * FROM risk_reservations_v1 WHERE reservation_id=?", (reservation_id,)).fetchone()
            assert updated is not None
            if cur.rowcount == 1:
                return ReleaseResult(
                    released=True,
                    already_terminal=False,
                    state=ReservationState.RELEASED.value,
                    reservation=self._row_to_reservation(updated),
                )
            return ReleaseResult(
                released=False,
                already_terminal=True,
                state=str(updated["state"]),
                reservation=self._row_to_reservation(updated),
            )

        return self._run_immediate(_op)

    def get_reservation(self, reservation_id: str) -> RiskReservation | None:
        """Read one reservation record by reservation_id.

        Updated: 2026-11-10 12:02
        """
        with self._open_connection() as con:
            row = con.execute("SELECT * FROM risk_reservations_v1 WHERE reservation_id=?", (reservation_id,)).fetchone()
            return self._row_to_reservation(row) if row is not None else None

    def list_active_reservations(
        self,
        account_fingerprint: str,
        *,
        states: tuple[str, ...] = ("PENDING", "INFLIGHT", "OPEN"),
    ) -> tuple[RiskReservation, ...]:
        """List reservations for a single account filtered strictly by account_fingerprint and states.

        Updated: 2026-11-11 12:30
        """
        if not account_fingerprint:
            raise ValueError("ACCOUNT_FINGERPRINT_REQUIRED")
        clean_states = tuple(ReservationState(s).value for s in states)
        if not clean_states:
            return ()
        placeholders = ",".join("?" for _ in clean_states)
        with self._open_connection() as con:
            rows = con.execute(
                f"SELECT * FROM risk_reservations_v1 "
                f"WHERE account_fingerprint=? AND state IN ({placeholders}) "
                f"ORDER BY created_at_utc, reservation_id",
                (account_fingerprint, *clean_states),
            ).fetchall()
        return tuple(self._row_to_reservation(row) for row in rows)

    def account_capacity(self, account_fingerprint: str, *, now_utc: datetime) -> AccountCapacitySnapshot:
        """Compute account-wide capacity strictly from durable DB rows at now_utc.

        Updated: 2026-11-10 12:02
        """
        now = _utc(now_utc)
        now_ms = _epoch_ms(now)
        with self._open_connection() as con:
            rows = con.execute(
                """SELECT state, strategy_id, correlation_group, basket_id, risk_amount, margin_required
                   FROM risk_reservations_v1
                   WHERE account_fingerprint=?
                     AND (
                         state IN ('INFLIGHT', 'OPEN')
                         OR (state = 'PENDING' AND (lease_expires_epoch_ms IS NULL OR lease_expires_epoch_ms > ?))
                     )""",
                (account_fingerprint, now_ms),
            ).fetchall()

        pending_count = 0
        inflight_count = 0
        open_count = 0
        total_risk = D("0")
        pi_margin = D("0")
        by_corr: dict[str, Decimal] = {}
        by_strat: dict[str, Decimal] = {}
        orders_by_basket: dict[str, int] = {}
        risk_by_basket: dict[str, Decimal] = {}

        for row in rows:
            st = str(row["state"])
            if st == ReservationState.PENDING.value:
                pending_count += 1
            elif st == ReservationState.INFLIGHT.value:
                inflight_count += 1
            elif st == ReservationState.OPEN.value:
                open_count += 1
            r = D(str(row["risk_amount"]))
            total_risk += r
            if st in {ReservationState.PENDING.value, ReservationState.INFLIGHT.value}:
                pi_margin += D(str(row["margin_required"]))
            grp = str(row["correlation_group"])
            by_corr[grp] = by_corr.get(grp, D("0")) + r
            sid = str(row["strategy_id"])
            by_strat[sid] = by_strat.get(sid, D("0")) + r
            bid = row["basket_id"]
            if bid is not None:
                b_key = str(bid)
                orders_by_basket[b_key] = orders_by_basket.get(b_key, 0) + 1
                risk_by_basket[b_key] = risk_by_basket.get(b_key, D("0")) + r

        return AccountCapacitySnapshot(
            account_fingerprint=account_fingerprint,
            as_of_utc=now,
            pending_count=pending_count,
            inflight_count=inflight_count,
            open_count=open_count,
            active_orders=pending_count + inflight_count + open_count,
            reserved_risk_total=total_risk,
            pending_inflight_margin=pi_margin,
            risk_by_correlation_group=MappingProxyType(dict(sorted(by_corr.items()))),
            risk_by_strategy=MappingProxyType(dict(sorted(by_strat.items()))),
            orders_by_basket=MappingProxyType(dict(sorted(orders_by_basket.items()))),
            risk_by_basket=MappingProxyType(dict(sorted(risk_by_basket.items()))),
        )
