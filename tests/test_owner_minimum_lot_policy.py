"""Owner minimum-lot execution policy regressions."""
from decimal import Decimal as D

from test_p6_portfolio_and_reservations import (
    NOW, _make_account, _make_candidate, _make_contract, _make_profile,
    _make_safety, _make_tick, _calc_profit, _calc_margin,
)
from forex_ai.risk.broker_engine import BrokerAwareRiskEngine, RiskContext
from forex_ai.risk.missed_sizing import MissedSizingInput, calculate_missed_sizing


def test_strategy_risk_budget_rejects_when_minimum_lot_loss_exceeds_budget():
    """Capped min-lot (2026-11-19): min-lot loss $20 > $10 budget MUST reject.

    The old uncapped design approved this (loss 20 vs budget 10); the cap
    requires MIN_VOLUME_EXCEEDS_RISK + PER_TRADE_RISK_LIMIT and zero volume.
    """
    result = BrokerAwareRiskEngine(_make_profile()).evaluate(
        _make_candidate(stop_loss=D('1.0800'), take_profit=D('1.1400'),
                        sizing_mode='risk_budget', proposed_risk_pct=D('1')),
        account=_make_account(), contract=_make_contract(), tick=_make_tick(),
        safety=_make_safety(), context=RiskContext(), calc_profit=_calc_profit,
        calc_margin=_calc_margin, now_utc=NOW,
    )
    assert not result.approved, result.reason_codes
    assert result.normalized_volume == D('0')
    assert result.risk_budget == D('10')
    assert result.projected_loss_account_currency == D('0')
    assert result.minimum_lot_applied is False
    assert "MIN_VOLUME_EXCEEDS_RISK" in result.reason_codes
    assert "PER_TRADE_RISK_LIMIT" in result.reason_codes
    assert result.stop_loss == D('1.0800')


def test_strategy_risk_budget_min_lot_approved_when_loss_within_budget():
    """Capped min-lot (2026-11-19): min-lot loss $20 <= $20 budget approves at 0.01."""
    result = BrokerAwareRiskEngine(_make_profile(max_risk_per_trade_pct=D('2'))).evaluate(
        _make_candidate(stop_loss=D('1.0800'), take_profit=D('1.1400'),
                        sizing_mode='risk_budget', proposed_risk_pct=D('2')),
        account=_make_account(), contract=_make_contract(), tick=_make_tick(),
        safety=_make_safety(), context=RiskContext(), calc_profit=_calc_profit,
        calc_margin=_calc_margin, now_utc=NOW,
    )
    assert result.approved, result.reason_codes
    assert result.normalized_volume == D('0.01')
    assert result.risk_budget == D('20')
    assert result.projected_loss_account_currency == D('20')
    assert result.stop_loss == D('1.0800')


def test_shadow_minimum_lot_keeps_actual_loss_not_nominal_budget():
    result = calculate_missed_sizing(MissedSizingInput(
        symbol='EURUSD', side='BUY', entry_price=D('1.10'), stop_loss=D('1.08'),
        equity=D('1000'), initial_deposit=D('1000'), contract_size=D('100000'),
        sizing_mode='risk_budget', proposed_risk_pct=D('1'),
        max_risk_per_trade_pct=D('3'), allow_forced_min_lot=True,
    ))
    assert result.feasible, result.reason
    assert result.final_volume == D('0.01')
    assert result.risk_budget == D('10')
    assert result.initial_risk == D('20')
    assert result.effective_risk_pct == D('2')


def test_shadow_minimum_lot_does_not_override_hard_cap():
    result = calculate_missed_sizing(MissedSizingInput(
        symbol='EURUSD', side='BUY', entry_price=D('1.10'), stop_loss=D('1.08'),
        equity=D('1000'), initial_deposit=D('1000'), contract_size=D('100000'),
        sizing_mode='risk_budget', proposed_risk_pct=D('2'),
        max_risk_per_trade_pct=D('1'), allow_forced_min_lot=True,
    ))
    assert not result.feasible
    assert result.reason == 'MIN_LOT_EXCEEDS_RISK_CAP'
    assert result.final_volume == 0
    assert result.risk_budget == D('10')


def test_shadow_explicit_strategy_percentage_obeys_cap():
    result = calculate_missed_sizing(MissedSizingInput(
        symbol='EURUSD', side='BUY', entry_price=D('1.10'), stop_loss=D('1.09'),
        equity=D('10000'), initial_deposit=D('10000'), contract_size=D('100000'),
        sizing_mode='risk_budget', proposed_risk_pct=D('2'),
        max_risk_per_trade_pct=D('0.3'), allow_forced_min_lot=True,
    ))
    assert result.feasible
    assert result.effective_risk_pct == D('0.3')
    assert result.risk_budget == D('30')
    assert result.final_volume == D('0.03')
    assert result.initial_risk == D('30')


def test_minimum_lot_dispatch_receipt_freezes_actual_loss(tmp_path):
    from dataclasses import replace
    import json
    from forex_ai.execution.mt5 import MT5RetcodeClassifier, order_check_passed
    from forex_ai.journal.db import session
    try:
        from tests.test_guarded_entry_durable_receipts import prepared
        from tests.test_gate3_execution import NOW as DISPATCH_NOW, constants
    except ImportError:
        from test_guarded_entry_durable_receipts import prepared
        from test_gate3_execution import NOW as DISPATCH_NOW, constants

    service, db, item, risk, request = prepared(tmp_path)
    risk = replace(risk, risk_budget=D('1'), projected_loss_account_currency=D('10'),
                   minimum_lot_applied=True)
    calls = []
    result = service.send_once(
        item.intent_id, now_utc=DISPATCH_NOW, request=request,
        send=lambda payload: (calls.append(payload) or {'retcode': 10009, 'order': 701}),
        classify=MT5RetcodeClassifier(constants()).classify,
        fresh_revalidate=lambda _: risk, final_check=lambda _: {'retcode': 0},
        is_final_check_passed=order_check_passed,
    )
    assert len(calls) == 1, result  # In-memory fake sender; no broker connection.
    with session(db) as con:
        row = con.execute('SELECT approved_loss,risk_result_json FROM execution_fill_risk_dispatch_v1').fetchone()
        assert D(row['approved_loss']) == D('10')
        evidence = json.loads(row['risk_result_json'])
        assert evidence['minimum_lot_applied'] is True
        assert D(evidence['risk_budget']) == D('1')
    from forex_ai.journal.integration_repository import persist_fill_risk_reconciliation
    from datetime import timedelta
    assert persist_fill_risk_reconciliation(
        db, account_fingerprint='fixture-account', intent_id=item.intent_id,
        approved_loss=D('10'), actual_loss=D('10'),
        timestamp_utc=DISPATCH_NOW+timedelta(seconds=1), evidence={'fixture': True},
    ) is None


def test_dispatch_without_explicit_minimum_exception_remains_overbudget_blocked(tmp_path):
    from dataclasses import replace
    from forex_ai.integration.execution import GuardedExecutionService
    try:
        from tests.test_guarded_entry_durable_receipts import prepared
        from tests.test_gate3_execution import NOW as DISPATCH_NOW
    except ImportError:
        from test_guarded_entry_durable_receipts import prepared
        from test_gate3_execution import NOW as DISPATCH_NOW
    _, _, item, risk, _ = prepared(tmp_path)
    risk = replace(risk, risk_budget=D('1'), projected_loss_account_currency=D('10'))
    assert GuardedExecutionService._fresh_risk_mismatch(item, risk, now_utc=DISPATCH_NOW) == 'FRESH_RISK_REJECTED'
