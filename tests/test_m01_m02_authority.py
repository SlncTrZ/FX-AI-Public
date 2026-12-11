"""M-01 & M-02 Contract Regressions: Base risk guards vs LAB financial authority."""
from decimal import Decimal as D
from datetime import datetime, timezone

from test_p6_portfolio_and_reservations import (
    NOW, _make_account, _make_candidate, _make_contract, _make_profile,
    _make_safety, _make_tick, _calc_profit, _calc_margin,
)
from forex_ai.risk.broker_engine import BrokerAwareRiskEngine, RiskContext


def test_m01_base_strategy_cannot_bypass_cooldown_and_loss_limits():
    """Base strategies (lab_financial_authority=False) MUST be rejected by base guards.

    The candidate MUST be non-strategy-owned: strategy-owned sizing is exempt
    from generic financial limits (see
    test_strategy_policy_is_not_vetoed_by_generic_financial_limits), so the
    base-guard veto is proven here on a non-owned candidate.
    """
    engine = BrokerAwareRiskEngine(_make_profile(daily_loss_limit_pct=D("3"), max_drawdown_pct=D("5")))
    cand = _make_candidate(
        stop_loss=D("1.0800"), take_profit=D("1.1400"),
    )
    # Context with cooldown active and daily loss exceeded
    ctx = RiskContext(
        cooldown_active=True,
        daily_realized_loss_amount=D("999999"),
        drawdown_amount=D("999999"),
        daily_reference_equity=D("1000"),
        weekly_reference_equity=D("1000"),
    )
    result = engine.evaluate(
        cand,
        account=_make_account(), contract=_make_contract(), tick=_make_tick(),
        safety=_make_safety(), context=ctx, calc_profit=_calc_profit,
        calc_margin=_calc_margin, now_utc=NOW,
    )
    assert not result.approved
    assert "COOLDOWN_ACTIVE" in result.reason_codes
    assert "DAILY_LOSS_LIMIT" in result.reason_codes
    assert "DRAWDOWN_LIMIT" in result.reason_codes
