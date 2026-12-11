"""Fund Rules schema, Static/Trailing DD evaluation, DST-aware daily reset,
and deduplicated breach/warning alert payloads (WP6.1-WP6.5).
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from enum import StrEnum
import json
import math
import os
import sqlite3
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from forex_ai.strategy.contracts import fingerprint

D = Decimal
UTC = timezone.utc


class DrawdownType(StrEnum):
    STATIC = "static"
    TRAILING = "trailing"


class ComplianceStatus(StrEnum):
    COMPLIANT = "COMPLIANT"
    WARNING = "WARNING"
    BREACHED = "BREACHED"
    UNAVAILABLE = "UNAVAILABLE"


@dataclass(frozen=True)
class FundRuleSpec:
    """Versioned program-specific fund rulebook with explicit provenance."""

    rule_id: str
    program_name: str
    version: str
    currency: str
    initial_balance: Decimal
    max_total_dd_pct: Decimal
    max_daily_dd_pct: Decimal
    dd_type: DrawdownType
    reset_timezone: str = "UTC"
    reset_hour: int = 0
    reset_minute: int = 0
    source_reference: str = ""
    source_date: str = ""
    warning_threshold_ratio: Decimal = D("0.8")

    def __post_init__(self) -> None:
        if not self.rule_id or not self.program_name or not self.version:
            raise ValueError("FUND_RULE_IDENTITY_REQUIRED")
        if not str(self.currency or "").strip():
            raise ValueError("FUND_RULE_CURRENCY_REQUIRED")
        for label, val in (
            ("initial_balance", self.initial_balance),
            ("max_total_dd_pct", self.max_total_dd_pct),
            ("max_daily_dd_pct", self.max_daily_dd_pct),
            ("warning_threshold_ratio", self.warning_threshold_ratio),
        ):
            d = D(str(val))
            if not d.is_finite() or d <= 0:
                raise ValueError(f"INVALID_FUND_RULE_{label.upper()}")
        if D(str(self.max_total_dd_pct)) > D("100") or D(str(self.max_daily_dd_pct)) > D("100"):
            raise ValueError("FUND_RULE_PCT_EXCEEDS_100")
        if not (0 <= self.reset_hour <= 23 and 0 <= self.reset_minute <= 59):
            raise ValueError("FUND_RULE_RESET_TIME_INVALID")
        try:
            ZoneInfo(self.reset_timezone)
        except (ZoneInfoNotFoundError, KeyError, ValueError) as exc:
            raise ValueError(f"FUND_RULE_TIMEZONE_INVALID:{self.reset_timezone}") from exc

    @property
    def rule_fingerprint(self) -> str:
        return fingerprint({
            "rule_id": self.rule_id,
            "program_name": self.program_name,
            "version": self.version,
            "currency": self.currency.upper(),
            "initial_balance": str(self.initial_balance),
            "max_total_dd_pct": str(self.max_total_dd_pct),
            "max_daily_dd_pct": str(self.max_daily_dd_pct),
            "dd_type": self.dd_type.value,
            "reset_timezone": self.reset_timezone,
            "reset_hour": self.reset_hour,
            "reset_minute": self.reset_minute,
        })


def current_daily_reset_window(
    now_utc: datetime,
    *,
    tz_name: str,
    reset_hour: int = 0,
    reset_minute: int = 0,
) -> tuple[datetime, datetime]:
    """Compute exact (window_start_utc, next_reset_utc) honoring local DST transitions."""
    if now_utc.tzinfo is None:
        raise ValueError("now_utc must be timezone-aware")
    tz = ZoneInfo(tz_name)
    local_now = now_utc.astimezone(tz)
    candidate_today = local_now.replace(hour=reset_hour, minute=reset_minute, second=0, microsecond=0)
    if local_now >= candidate_today:
        start_local = candidate_today
        next_local = (local_now.date() + timedelta(days=1))
        next_dt_local = datetime(next_local.year, next_local.month, next_local.day, reset_hour, reset_minute, tzinfo=tz)
    else:
        prev_date = local_now.date() - timedelta(days=1)
        start_local = datetime(prev_date.year, prev_date.month, prev_date.day, reset_hour, reset_minute, tzinfo=tz)
        next_dt_local = candidate_today
    return start_local.astimezone(UTC), next_dt_local.astimezone(UTC)


@dataclass(frozen=True)
class FundComplianceSnapshot:
    rule_id: str
    program_name: str
    version: str
    rule_fingerprint: str
    currency: str
    dd_type: str
    status: ComplianceStatus
    current_equity: Decimal
    hwm_equity: Decimal
    daily_reference_equity: Decimal
    total_floor: Decimal
    daily_floor: Decimal
    effective_floor: Decimal
    total_dd_headroom: Decimal
    daily_dd_headroom: Decimal
    effective_headroom: Decimal
    binding_rule: str | None
    reset_window_start_utc: datetime
    next_reset_utc: datetime

    def as_dict(self) -> dict[str, Any]:
        return {
            "rule_id": self.rule_id,
            "program_name": self.program_name,
            "version": self.version,
            "rule_fingerprint": self.rule_fingerprint,
            "currency": self.currency,
            "dd_type": self.dd_type,
            "status": self.status.value,
            "current_equity": float(self.current_equity),
            "hwm_equity": float(self.hwm_equity),
            "daily_reference_equity": float(self.daily_reference_equity),
            "total_floor": float(self.total_floor),
            "daily_floor": float(self.daily_floor),
            "effective_floor": float(self.effective_floor),
            "total_dd_headroom": float(self.total_dd_headroom),
            "daily_dd_headroom": float(self.daily_dd_headroom),
            "effective_headroom": float(self.effective_headroom),
            "binding_rule": self.binding_rule,
            "reset_window_start_utc": self.reset_window_start_utc.isoformat(),
            "next_reset_utc": self.next_reset_utc.isoformat(),
        }


def evaluate_fund_compliance(
    rule: FundRuleSpec,
    *,
    current_equity: Decimal,
    daily_start_equity: Decimal,
    hwm_equity: Decimal | None = None,
    current_balance: Decimal | None = None,
    now_utc: datetime,
) -> FundComplianceSnapshot:
    """Evaluate static/trailing total DD and daily DD floor intersection."""
    eq = D(str(current_equity))
    day_eq = D(str(daily_start_equity))
    bal = D(str(current_balance)) if current_balance is not None else day_eq
    hwm = max(D(str(rule.initial_balance)), D(str(hwm_equity)) if hwm_equity is not None else eq, eq)
    if not (eq.is_finite() and day_eq.is_finite() and bal.is_finite() and hwm.is_finite()):
        raise ValueError("INVALID_FUND_EQUITY_VALUE")

    win_start, next_reset = current_daily_reset_window(
        now_utc,
        tz_name=rule.reset_timezone,
        reset_hour=rule.reset_hour,
        reset_minute=rule.reset_minute,
    )

    if rule.dd_type is DrawdownType.STATIC:
        total_ref = D(str(rule.initial_balance))
    else:
        total_ref = hwm

    total_limit_amount = total_ref * D(str(rule.max_total_dd_pct)) / D("100")
    total_floor = total_ref - total_limit_amount

    daily_ref = max(day_eq, bal)
    daily_limit_amount = daily_ref * D(str(rule.max_daily_dd_pct)) / D("100")
    daily_floor = daily_ref - daily_limit_amount

    effective_floor = max(total_floor, daily_floor)
    total_headroom = eq - total_floor
    daily_headroom = eq - daily_floor
    effective_headroom = eq - effective_floor

    binding_rule = "DAILY_DD_FLOOR" if daily_floor >= total_floor else "TOTAL_DD_FLOOR"
    if eq <= effective_floor:
        status = ComplianceStatus.BREACHED
    else:
        total_used_ratio = (total_ref - eq) / total_limit_amount if total_limit_amount > 0 else D("1")
        daily_used_ratio = (daily_ref - eq) / daily_limit_amount if daily_limit_amount > 0 else D("1")
        if max(total_used_ratio, daily_used_ratio) >= rule.warning_threshold_ratio:
            status = ComplianceStatus.WARNING
        else:
            status = ComplianceStatus.COMPLIANT

    return FundComplianceSnapshot(
        rule_id=rule.rule_id,
        program_name=rule.program_name,
        version=rule.version,
        rule_fingerprint=rule.rule_fingerprint,
        currency=rule.currency.upper(),
        dd_type=rule.dd_type.value,
        status=status,
        current_equity=eq,
        hwm_equity=hwm,
        daily_reference_equity=daily_ref,
        total_floor=total_floor,
        daily_floor=daily_floor,
        effective_floor=effective_floor,
        total_dd_headroom=total_headroom,
        daily_dd_headroom=daily_headroom,
        effective_headroom=effective_headroom,
        binding_rule=binding_rule if status is not ComplianceStatus.COMPLIANT else None,
        reset_window_start_utc=win_start,
        next_reset_utc=next_reset,
    )


def build_fund_alert_event(snapshot: FundComplianceSnapshot) -> dict[str, Any] | None:
    """Create a deduplicated breach/warning notification payload (never mutates state)."""
    if snapshot.status not in (ComplianceStatus.WARNING, ComplianceStatus.BREACHED):
        return None
    dedupe_key = fingerprint({
        "rule_id": snapshot.rule_id,
        "rule_fingerprint": snapshot.rule_fingerprint,
        "status": snapshot.status.value,
        "reset_window_start_utc": snapshot.reset_window_start_utc.isoformat(),
    })
    return {
        "dedupe_key": dedupe_key,
        "event_type": f"FUND_COMPLIANCE_{snapshot.status.value}",
        "rule_id": snapshot.rule_id,
        "program_name": snapshot.program_name,
        "status": snapshot.status.value,
        "effective_headroom": float(snapshot.effective_headroom),
        "effective_floor": float(snapshot.effective_floor),
        "binding_rule": snapshot.binding_rule,
        "state_change_implied": False,
    }


class FundEvidenceUnavailable(ValueError):
    """A configured fund policy cannot safely be evaluated."""


def load_active_fund_rulebook(path: Path | str | None = None) -> FundRuleSpec | None:
    """None means not configured, never a lost or unreadable configured file."""
    raw_path = path if path is not None else os.getenv("FOREX_AI_FUND_RULEBOOK", "").strip()
    if not raw_path:
        return None
    try:
        data = json.loads(Path(raw_path).expanduser().read_text(encoding="utf-8"))
        return _parse_rulebook(data)
    except OSError as exc:
        raise FundEvidenceUnavailable("FUND_RULEBOOK_UNAVAILABLE") from exc
    except (ArithmeticError, KeyError, ValueError, TypeError, RuntimeError) as exc:
        raise FundEvidenceUnavailable("FUND_RULEBOOK_INVALID") from exc


def _parse_rulebook(data: Any) -> FundRuleSpec:
    if not isinstance(data, dict):
        raise ValueError("INVALID_FUND_RULEBOOK_FORMAT")
    return FundRuleSpec(
        rule_id=str(data["rule_id"]),
        program_name=str(data["program_name"]),
        version=str(data["version"]),
        currency=str(data["currency"]),
        initial_balance=D(str(data["initial_balance"])),
        max_total_dd_pct=D(str(data["max_total_dd_pct"])),
        max_daily_dd_pct=D(str(data["max_daily_dd_pct"])),
        dd_type=DrawdownType(str(data["dd_type"])),
        reset_timezone=str(data.get("reset_timezone", "UTC")),
        reset_hour=int(data.get("reset_hour", 0)),
        reset_minute=int(data.get("reset_minute", 0)),
        source_reference=str(data.get("source_reference", "")),
        source_date=str(data.get("source_date", "")),
        warning_threshold_ratio=D(str(data.get("warning_threshold_ratio", "0.8"))),
    )


def evaluate_account_fund_compliance(con, rule: FundRuleSpec, *, account) -> FundComplianceSnapshot:
    """One read-only valuation for admission and dashboard, at the broker capture."""
    from forex_ai.risk.account_hwm import _interval_covers
    from forex_ai.runtime.cashflow_drawdown import (
        MAX_RECONCILED_SNAPSHOT_AGE_SECONDS,
        CashflowReconciliationPending,
        reconciled_equity_drawdown,
    )

    if rule.currency.upper() != account.currency.upper():
        raise FundEvidenceUnavailable("FUND_RULE_CURRENCY_MISMATCH")
    captured = account.captured_at_utc
    start, _ = current_daily_reset_window(captured, tz_name=rule.reset_timezone,
                                         reset_hour=rule.reset_hour, reset_minute=rule.reset_minute)
    identity = (account.login, account.server, account.currency)
    try:
        if not _interval_covers(con, identity, int(start.timestamp()), math.ceil(captured.timestamp())):
            raise FundEvidenceUnavailable("FUND_RESET_HISTORY_UNAVAILABLE")
        reconciled = reconciled_equity_drawdown(
            con, login=account.login, server=account.server, currency=account.currency,
            week_start=start, day_start=start, captured_at_utc=captured,
            balance=D(str(account.balance)), equity=D(str(account.equity)), deal_scope=identity,
        )
        if (reconciled.daily_reference_at_utc - start).total_seconds() > MAX_RECONCILED_SNAPSHOT_AGE_SECONDS:
            raise FundEvidenceUnavailable("FUND_RESET_REFERENCE_UNAVAILABLE")
        # A late anchor cannot erase realized activity between reset and first observation.
        if con.execute(
            "SELECT 1 FROM mt5_account_deals WHERE login=? AND server=? AND currency=? AND time BETWEEN ? AND ? "
            "AND COALESCE(NULLIF(time_msc,0),time*1000) <= ? LIMIT 1",
            (*identity, int(start.timestamp()), int(reconciled.daily_reference_at_utc.timestamp()),
             int(reconciled.daily_reference_at_utc.timestamp() * 1000)),
        ).fetchone():
            raise FundEvidenceUnavailable("FUND_RESET_REFERENCE_UNAVAILABLE")
        hwm = None
        if rule.dd_type is DrawdownType.TRAILING:
            from forex_ai.runtime.cashflow_drawdown import ACCOUNTING_TOLERANCE

            latest = con.execute(
                "SELECT hwm_equity,updated_at_utc,checkpoint_balance,checkpoint_equity,currency "
                "FROM account_hwm_state_v1 "
                "WHERE account_fingerprint=? AND program_id='lifetime' AND checkpoint_balance IS NOT NULL "
                "AND checkpoint_started_at_utc IS NOT NULL",
                (account.identity_fingerprint,),
            ).fetchone()
            if latest is None or latest[4] != account.currency:
                raise FundEvidenceUnavailable("FUND_HWM_UNAVAILABLE")
            hwm_at = datetime.fromisoformat(latest[1]).astimezone(UTC)
            if hwm_at == captured:
                hwm = D(latest[0])
            elif hwm_at < captured and (captured - hwm_at).total_seconds() <= MAX_RECONCILED_SNAPSHOT_AGE_SECONDS:
                old_sec = int(hwm_at.timestamp())
                now_sec = math.ceil(captured.timestamp())
                if not _interval_covers(
                    con, identity, old_sec, max(old_sec, now_sec - MAX_RECONCILED_SNAPSHOT_AGE_SECONDS)
                ):
                    raise FundEvidenceUnavailable("FUND_HWM_UNAVAILABLE")
                old_ms = int(hwm_at.timestamp() * 1000)
                now_ms = int(captured.timestamp() * 1000)
                deal_rows = con.execute(
                    """SELECT type,profit,commission,swap,fee FROM mt5_account_deals
                       WHERE login=? AND server=? AND currency=? AND time>=? AND time<=?
                         AND COALESCE(NULLIF(time_msc,0),time*1000)>?
                         AND COALESCE(NULLIF(time_msc,0),time*1000)<=?""",
                    (*identity, old_sec, now_sec, old_ms, now_ms),
                ).fetchall()
                net = cash = D("0")
                for typ, profit, commission, swap, fee in deal_rows:
                    values = tuple(D(str(v or 0)) for v in (profit, commission, swap, fee))
                    if any(not v.is_finite() for v in values):
                        raise FundEvidenceUnavailable("FUND_HWM_UNAVAILABLE")
                    net += sum(values, D("0"))
                    if typ == 2:
                        cash += values[0]
                balance = D(str(account.balance))
                tolerance = max(ACCOUNTING_TOLERANCE, abs(balance) * D("0.00000001"))
                if abs(balance - D(latest[2]) - net) > tolerance:
                    raise FundEvidenceUnavailable("FUND_HWM_UNAVAILABLE")
                hwm = max(D("0"), D(latest[0]) + cash, D(str(account.equity)), reconciled.peak_equity_adjusted)
            else:
                raise FundEvidenceUnavailable("FUND_HWM_UNAVAILABLE")
        return evaluate_fund_compliance(
            rule, current_equity=D(str(account.equity)),
            daily_start_equity=reconciled.daily_reference_equity + reconciled.daily_cash_after_reference,
            hwm_equity=hwm, current_balance=D(str(account.balance)), now_utc=captured,
        )
    except FundEvidenceUnavailable:
        raise
    except (sqlite3.Error, ArithmeticError, ValueError, TypeError, CashflowReconciliationPending) as exc:
        raise FundEvidenceUnavailable("FUND_ACCOUNT_EVIDENCE_UNAVAILABLE") from exc
