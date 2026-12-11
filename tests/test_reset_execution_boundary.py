"""Reset invalidates old sizing; the fresh evaluation re-derives it (no MT5 sends)."""
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal

from execution_fixture import seed_execution_candidates
from test_session_reset import reset_env, reset
from test_tiered_risk_integration import (
    make_profile, make_account, make_contract, make_tick, make_safety,
    make_candidate, calc_profit, calc_margin,
)
from forex_ai.dashboard import live_account
from forex_ai.execution.mt5 import order_check_passed
from forex_ai.integration.execution import GuardedExecutionService
from forex_ai.journal.integration_repository import TradingControlState, save_trading_control
from forex_ai.risk.broker_engine import BrokerAwareRiskEngine, RiskContext

D = Decimal
UTC = timezone.utc


def test_reset_old_approval_revalidated_by_fresh_risk_before_send(reset_env, monkeypatch):
    db, state = reset_env
    state.account.update(server='Broker-Demo', balance=18000, equity=18000)
    profile = make_profile(enable_tiered_compound=True, initial_deposit_v0=D('1000'),
                           max_risk_per_trade_pct=D('3'))
    monkeypatch.setattr(live_account, 'load_risk_profile', lambda: profile)
    from forex_ai.journal.repository import insert_account
    insert_account(db, dict(state.account, equity='1000', balance='1000'))
    now = datetime.now(UTC) + timedelta(seconds=1)
    candidate = make_candidate(candidate_id='pre-reset-approval', expires_at_utc=now + timedelta(minutes=5))
    account = make_account(D('18000'), D('18000')).model_copy(update={'captured_at_utc': now})
    context = RiskContext(daily_reference_equity=D('18000'), weekly_reference_equity=D('18000'))

    def evaluate(at):
        # Use the same audited baseline resolver as live telemetry, then the real
        # broker-aware sizing engine; never synthesize a drifted risk result.
        baseline, source = live_account.resolve_initial_deposit_v0(
            account.login, now=at, server=account.server, currency=account.currency)
        effective_context = replace(context, level_reference_equity=D(str(baseline)) if baseline else None)
        return BrokerAwareRiskEngine(profile).evaluate(
            candidate, account=account, contract=make_contract(),
            tick=make_tick().model_copy(update={'captured_at_utc': at}),
            safety=make_safety().model_copy(update={'captured_at_utc': at}), context=effective_context,
            calc_profit=calc_profit, calc_margin=calc_margin, now_utc=at)

    old = evaluate(now)
    assert old.approved, old.reason_codes
    assert old.level_baseline == D('1000')
    result = reset(expected_account={k: state.account[k] for k in ('login', 'server', 'currency')})
    after = datetime.fromisoformat(result['reset_at']) + timedelta(milliseconds=1)
    fresh = evaluate(after)
    assert fresh.approved, fresh.reason_codes
    assert fresh.level_baseline == D('18000')
    assert fresh.normalized_volume != old.normalized_volume

    # Approval existed before reset, but no in-flight intent: reset must succeed.
    # The stale approval becomes an intent only after reset and cannot be sent.
    snapshot = seed_execution_candidates(db, now, [candidate.candidate_id])
    save_trading_control(db, TradingControlState(
        armed=True, arm_expires_at_utc=None, kill_switch=False,
        maintenance_mode=False, reason='TEST_OWNER_ARM'))
    service = GuardedExecutionService(db_path=db, execution_enabled=True,
                                      identity_guard=lambda: None, strategy_snapshot=snapshot)
    intent = service.create_intent(old, now_utc=after)
    service.preflight(intent.intent_id, now_utc=after, request={},
                      check=lambda _: {'retcode': 0}, is_passed=order_check_passed)
    # Under current Runtime Policy, approved lot is immutable at fresh
    # dispatch: a changed volume after reset is rejected as FRESH_VOLUME_CHANGED.
    assert service._fresh_risk_mismatch(intent, fresh, now_utc=after) == 'FRESH_VOLUME_CHANGED'
