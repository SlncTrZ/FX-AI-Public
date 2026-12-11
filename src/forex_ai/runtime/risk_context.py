from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json
from pathlib import Path
import os
from typing import Iterable, Mapping

from forex_ai.journal.db import log_audit_event, session
from forex_ai.mt5.contracts import BrokerState
from forex_ai.risk.broker_engine import ExistingPosition, PendingExposure, RiskContext
from forex_ai.runtime.level_reset import active_baseline
from forex_ai.runtime.cashflow_drawdown import (
    CashflowReconciliationPending, covered_deal_scope, deal_source, reconciled_equity_drawdown,
)
from forex_ai.risk.account_hwm import compute_virtual_capital_state, reconcile_account_hwm_in_transaction
from forex_ai.risk.closed_position_pnl import prove_instance_closed_history
from forex_ai.risk.fund_rules import (
    ComplianceStatus,
    FundEvidenceUnavailable,
    build_fund_alert_event,
    evaluate_account_fund_compliance,
    load_active_fund_rulebook,
)

D = Decimal
UTC = timezone.utc


def _period_start(now_utc: datetime) -> tuple[datetime, datetime]:
    now = now_utc.astimezone(UTC)
    day = now.replace(hour=0, minute=0, second=0, microsecond=0)
    week = day - timedelta(days=day.weekday())
    return day, week


def _realized_loss(con, start_utc: datetime, as_of_utc: datetime, *, scope=None) -> Decimal:
    """Realized trading loss after offsetting wins and fees, as-of broker capture.

    Reuse the already audited weekly net ledger calculation. In particular, a
    future or foreign-account deal must not change an earlier risk decision.
    """
    return _weekly_net_realized_loss(con, start_utc, as_of_utc, scope=scope)


def _weekly_net_realized_loss(con, start_utc: datetime, as_of_utc: datetime, *, scope=None) -> Decimal:
    source, params = deal_source(scope)
    rows = con.execute(
        f"""SELECT profit, commission, swap, fee FROM {source}
           WHERE time BETWEEN ? AND ? AND type IN (0, 1)
             AND COALESCE(NULLIF(time_msc, 0), time * 1000) <= ?""",
        (*params, int(start_utc.timestamp()), int(as_of_utc.timestamp()), int(as_of_utc.timestamp() * 1000)),
    )
    net = sum((D(str(value or 0)) for row in rows for value in row), D(0))
    return max(D(0), -net)


def build_risk_context(
    db_path: Path,
    broker: BrokerState,
    *,
    now_utc: datetime,
    instance_allocations: Mapping[str, Decimal] | None = None,
    instance_ids: Iterable[str] | None = None,
) -> RiskContext:
    """Build conservative broker+journal risk state for production V1 decisions.

    Pending broker orders are deliberately treated as unquantified active exposure
    until their full direction/protection semantics can be reconstructed safely.
    That makes the deterministic engine fail closed instead of undercounting risk.

    ``instance_ids`` seeds closed-history/streak evidence for instances that need
    it (for example an ALLOW_DERISK policy on an equity basis) but have no
    reservation or allocation entry yet; without it their first ENTRY can never
    prove a zero-loss streak.
    """
    # Match execute_pending._policy's request allowance, not an observed fill
    # estimate. Deviation is a reservation scenario, never a broker fill guarantee.
    slippage_points = D(int(os.getenv("FOREX_AI_DEVIATION_POINTS", "20")))
    if slippage_points < 0:
        raise ValueError("deviation_points must be >= 0")
    captured = broker.account.captured_at_utc.astimezone(UTC)
    observed = now_utc.astimezone(UTC)
    if observed < captured:
        raise CashflowReconciliationPending("ACCOUNT_SNAPSHOT_TIME_INVALID")
    equity_age = D(str((observed-captured).total_seconds()))
    # Risk references are as-of the account snapshot, not a future wall-clock
    # period that the broker has not yet observed.
    day_start, week_start = _period_start(captured)
    login = broker.account.login
    if not login:
        raise CashflowReconciliationPending("CASHFLOW_ACCOUNT_IDENTITY_UNAVAILABLE")
    current_equity = D(str(broker.account.equity))
    with session(db_path) as con:
        con.execute("BEGIN IMMEDIATE")
        scope = covered_deal_scope(
            con, (login, broker.account.server, broker.account.currency), week_start=week_start,
            captured_at_utc=broker.account.captured_at_utc,
        )
        reconciled = reconciled_equity_drawdown(
            con, login=login, week_start=week_start, day_start=day_start,
            captured_at_utc=broker.account.captured_at_utc,
            balance=D(str(broker.account.balance)), equity=current_equity,
            server=broker.account.server, currency=broker.account.currency, deal_scope=scope,
        )
        level_baseline = active_baseline(
            con, login=login, now=broker.account.captured_at_utc, current_equity=current_equity,
            server=broker.account.server, currency=broker.account.currency, deal_scope=scope,
        )
        daily_reference = reconciled.daily_reference_equity
        weekly_reference = reconciled.weekly_reference_equity
        daily_cash = reconciled.daily_cash_after_reference
        weekly_cash = reconciled.weekly_cash_after_reference
        daily_loss = _realized_loss(con, day_start, broker.account.captured_at_utc, scope=scope)
        weekly_loss = _weekly_net_realized_loss(con, week_start, broker.account.captured_at_utc, scope=scope)
        persistent, hwm_status = reconcile_account_hwm_in_transaction(con,
            account=broker.account, scope=scope, week_start=week_start,
            reconciled_peak=reconciled.peak_equity_adjusted)
        hwm = max(reconciled.peak_equity_adjusted, persistent) if persistent is not None else reconciled.peak_equity_adjusted
        drawdown = max(D("0"), hwm-current_equity)
        fund_snap = None
        fund_breach_reason: str | None = None
        try:
            fund_rule = load_active_fund_rulebook()
            if fund_rule is not None:
                fund_snap = evaluate_account_fund_compliance(con, fund_rule, account=broker.account)
                if fund_snap.status is ComplianceStatus.BREACHED:
                    fund_breach_reason = "FUND_RULE_BREACHED"
        except FundEvidenceUnavailable as exc:
            fund_breach_reason = str(exc)

        instance_loss_streaks: dict[str, int | None] = {}
        instance_histories = {}
        candidate_instances: set[str] = set(instance_allocations or {})
        for raw_instance in instance_ids or ():
            clean_instance = str(raw_instance or "").strip()
            if clean_instance:
                candidate_instances.add(clean_instance)
        has_res_tbl = con.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='risk_reservations_v1'"
        ).fetchone()
        if has_res_tbl and broker.account is not None:
            for r_row in con.execute(
                "SELECT payload_json FROM risk_reservations_v1 WHERE account_fingerprint=?",
                (broker.account.identity_fingerprint,),
            ).fetchall():
                try:
                    p_json = json.loads(r_row["payload_json"] or "{}")
                except (TypeError, ValueError):
                    continue
                inst = p_json.get("resolved_instance_id") or (p_json.get("metadata") or {}).get("instance_id")
                if isinstance(inst, str) and inst.strip():
                    candidate_instances.add(inst.strip())
        for inst_id in sorted(candidate_instances):
            hist = prove_instance_closed_history(con, broker, instance_id=inst_id)
            instance_histories[inst_id] = hist
            instance_loss_streaks[inst_id] = hist.consecutive_losses if hist.status == "AVAILABLE" else None

    if daily_reference <= 0 and current_equity > 0:
        daily_reference = current_equity
    if weekly_reference <= 0 and current_equity > 0:
        weekly_reference = current_equity

    instance_virtual_equities: dict[str, Decimal | None] = {}
    if instance_allocations and broker.account is not None:
        pos_by_ticket = {int(p.ticket): p for p in broker.positions}
        linked_unrealized: dict[str, Decimal] = {}
        with session(db_path) as con:
            if con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='risk_reservations_v1'").fetchone():
                open_res = con.execute(
                    "SELECT broker_position_ticket, payload_json FROM risk_reservations_v1 "
                    "WHERE account_fingerprint=? AND state IN ('OPEN', 'INFLIGHT')",
                    (broker.account.identity_fingerprint,),
                ).fetchall()
                for row in open_res:
                    tk = row["broker_position_ticket"]
                    if tk is not None and int(tk) in pos_by_ticket:
                        try:
                            p_json = json.loads(row["payload_json"] or "{}")
                        except (TypeError, ValueError):
                            continue
                        inst = p_json.get("resolved_instance_id") or (p_json.get("metadata") or {}).get("instance_id")
                        if isinstance(inst, str) and inst.strip():
                            pos_obj = pos_by_ticket[int(tk)]
                            linked_unrealized[inst.strip()] = linked_unrealized.get(inst.strip(), D("0")) + D(str(getattr(pos_obj, "profit", 0) or 0))
        for inst_id, alloc_amt in instance_allocations.items():
            hist = instance_histories.get(inst_id)
            if hist is None or hist.status != "AVAILABLE" or hist.realized_net_pnl is None:
                instance_virtual_equities[inst_id] = None
            else:
                snap = compute_virtual_capital_state(
                    db_path,
                    account_fingerprint=broker.account.identity_fingerprint,
                    instance_id=inst_id,
                    currency=broker.account.currency,
                    allocated_capital=D(str(alloc_amt)),
                    attributable_deals=(
                        {"instance_id": inst_id, "profit": hist.realized_net_pnl, "commission": 0, "swap": 0, "fee": 0},
                    ),
                    unrealized_pnl=linked_unrealized.get(inst_id, D("0")),
                    now_utc=captured,
                )
                instance_virtual_equities[inst_id] = snap.virtual_equity

    alert_payload = build_fund_alert_event(fund_snap) if fund_snap is not None else None
    if alert_payload is not None:
        with session(db_path) as con:
            already = con.execute(
                "SELECT 1 FROM audit_events WHERE event_type=? AND entity_id=? LIMIT 1",
                (alert_payload["event_type"], alert_payload["dedupe_key"]),
            ).fetchone()
        if already is None:
            log_audit_event(
                db_path, event_type=alert_payload["event_type"], source="fund_compliance",
                entity_id=alert_payload["dedupe_key"], payload=alert_payload,
            )

    existing, pending, active_ids = broker_exposure_inputs(broker)
    net_floating = sum((D(str(getattr(pos, "profit", 0) or 0)) + D(str(getattr(pos, "swap", 0) or 0)) for pos in broker.positions), D("0"))
    floating_loss = max(D("0"), -net_floating)
    tick_age = D("0")
    if broker.ticks:
        newest_capture = max(tick.captured_at_utc for tick in broker.ticks)
        tick_age = max(D("0"), D(str((now_utc.astimezone(UTC) - newest_capture).total_seconds())))

    return RiskContext(
        active_intent_ids=active_ids,
        existing_positions=existing,
        pending_exposures=pending,
        tick_age_seconds=tick_age,
        expected_slippage_points=slippage_points,
        daily_realized_loss_amount=daily_loss,
        weekly_realized_loss_amount=weekly_loss,
        floating_loss_amount=floating_loss,
        drawdown_amount=drawdown,
        daily_reference_equity=daily_reference,
        weekly_reference_equity=weekly_reference,
        daily_net_cash_flow=daily_cash,
        weekly_net_cash_flow=weekly_cash,
        high_water_mark=hwm,
        level_reference_equity=level_baseline,
        equity_age_seconds=equity_age,
        consecutive_losses=None,
        lifetime_hwm_status=hwm_status,
        instance_loss_streaks=instance_loss_streaks,
        instance_virtual_equities=instance_virtual_equities,
        fund_breached=fund_breach_reason is not None,
        fund_breach_reason=fund_breach_reason,
    )


def broker_exposure_inputs(broker: BrokerState):
    """Use identical position/order inputs for admission and portfolio pricing."""
    existing = tuple(
        ExistingPosition(intent_id=f"broker-position:{position.ticket}", position=position)
        for position in broker.positions
    )
    pending_exposures_list: list[PendingExposure] = []
    for order in broker.pending_orders:
        if (
            order.side in {"BUY", "SELL"}
            and order.sl > 0
            and order.tp > 0
            and order.volume_current > 0
            and order.price_open > 0
            and (
                (order.side == "BUY" and order.sl < order.price_open < order.tp)
                or (order.side == "SELL" and order.tp < order.price_open < order.sl)
            )
        ):
            pending_exposures_list.append(
                PendingExposure(
                    intent_id=f"broker-order:{order.ticket}",
                    symbol=order.symbol,
                    side=order.side,
                    volume=D(str(order.volume_current)),
                    entry=D(str(order.price_open)),
                    stop_loss=D(str(order.sl)),
                    take_profit=D(str(order.tp)),
                )
            )
    active_ids = [item.intent_id for item in existing]
    active_ids.extend(f"broker-order:{order.ticket}" for order in broker.pending_orders)

    return existing, tuple(pending_exposures_list), tuple(active_ids)
