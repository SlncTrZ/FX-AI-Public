"""Batch 5 tests: Fund Rules schema, static/trailing DD, DST-aware reset (WP6.1-6.5),
and Portfolio Dashboard / external position accounting (WP4.1-4.9).
"""
from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal as D

import pytest

from forex_ai.risk.fund_rules import (
    ComplianceStatus,
    DrawdownType,
    FundRuleSpec,
    build_fund_alert_event,
    current_daily_reset_window,
    evaluate_fund_compliance,
)
from forex_ai.risk.portfolio_projection import build_portfolio_projection

UTC = timezone.utc


def test_fund_rule_dst_daily_reset_america_new_york():
    # Before US spring-forward (2026-03-08): EST is UTC-5 -> 17:00 NY = 22:00 UTC
    winter_utc = datetime(2026, 3, 6, 22, 30, tzinfo=UTC)
    w_start, w_next = current_daily_reset_window(winter_utc, tz_name="America/New_York", reset_hour=17, reset_minute=0)
    assert w_start == datetime(2026, 3, 6, 22, 0, tzinfo=UTC)
    assert w_next == datetime(2026, 3, 7, 22, 0, tzinfo=UTC)

    # After US spring-forward (2026-03-09): EDT is UTC-4 -> 17:00 NY = 21:00 UTC
    summer_utc = datetime(2026, 3, 9, 21, 30, tzinfo=UTC)
    s_start, s_next = current_daily_reset_window(summer_utc, tz_name="America/New_York", reset_hour=17, reset_minute=0)
    assert s_start == datetime(2026, 3, 9, 21, 0, tzinfo=UTC)
    assert s_next == datetime(2026, 3, 10, 21, 0, tzinfo=UTC)


def test_static_and_trailing_dd_with_daily_floor_intersection_and_alerts():
    now = datetime(2026, 11, 25, 14, 0, tzinfo=UTC)
    static_rule = FundRuleSpec(
        rule_id="ftmo-100k",
        program_name="FTMO 100K",
        version="2026.1",
        currency="USD",
        initial_balance=D("100000"),
        max_total_dd_pct=D("10"),
        max_daily_dd_pct=D("5"),
        dd_type=DrawdownType.STATIC,
        reset_timezone="UTC",
    )
    # Static total_floor = 90000; daily_start = 102000 -> daily_floor = 102000 * 0.95 = 96900
    snap_warn = evaluate_fund_compliance(
        static_rule,
        current_equity=D("97500"),
        daily_start_equity=D("102000"),
        hwm_equity=D("104000"),
        now_utc=now,
    )
    assert snap_warn.total_floor == D("90000")
    assert snap_warn.daily_floor == D("96900")
    assert snap_warn.effective_floor == D("96900")
    assert snap_warn.status is ComplianceStatus.WARNING
    alert = build_fund_alert_event(snap_warn)
    assert alert is not None
    assert alert["event_type"] == "FUND_COMPLIANCE_WARNING"
    assert alert["state_change_implied"] is False

    # Trailing DD rule: HWM = 105000, max_total_dd = 6% -> total_floor = 105000 * 0.94 = 98700
    trailing_rule = FundRuleSpec(
        rule_id="apex-trailing",
        program_name="Apex 100K",
        version="2026.1",
        currency="USD",
        initial_balance=D("100000"),
        max_total_dd_pct=D("6"),
        max_daily_dd_pct=D("5"),
        dd_type=DrawdownType.TRAILING,
    )
    snap_breach = evaluate_fund_compliance(
        trailing_rule,
        current_equity=D("98600"),
        daily_start_equity=D("101000"),
        hwm_equity=D("105000"),
        now_utc=now,
    )
    assert snap_breach.total_floor == D("98700")
    assert snap_breach.effective_floor == D("98700")
    assert snap_breach.status is ComplianceStatus.BREACHED
    assert snap_breach.binding_rule == "TOTAL_DD_FLOOR"
    breach_alert = build_fund_alert_event(snap_breach)
    assert breach_alert is not None
    assert breach_alert["event_type"] == "FUND_COMPLIANCE_BREACHED"
    assert breach_alert["state_change_implied"] is False


def test_portfolio_projection_counts_external_positions_without_seizing_ownership():
    proj = build_portfolio_projection(
        account_budget_total=D("500"),
        strategy_exposures=[
            {"instance_id": "gold_1", "symbol": "XAUUSDm", "side": "BUY", "risk_amount": D("150")},
        ],
        external_exposures=[
            {"symbol": "GOLD", "side": "SELL", "risk_amount": D("100")},
        ],
        label="LIVE",
    )
    assert proj["label"] == "LIVE"
    assert proj["account_budget_used"] == 250.0
    assert proj["account_budget_remaining"] == 250.0
    assert proj["strategy_exposure_risk"] == 150.0
    assert proj["external_exposure_risk"] == 100.0
    assert proj["external_position_count"] == 1
    assert proj["external_ownership"] == "EXTERNAL_UNMANAGED"
    # External GOLD mapped canonically into XAUUSD alongside XAUUSDm without adding to by_strategy
    assert list(proj["by_strategy"].keys()) == ["gold_1"]
    assert proj["by_symbol"]["XAUUSD"]["buy_risk"] == 150.0
    assert proj["by_symbol"]["XAUUSD"]["sell_risk"] == 100.0
    assert proj["by_symbol"]["XAUUSD"]["total_risk"] == 250.0
    assert proj["by_correlation_group"]["METALS_USD"] == 250.0
