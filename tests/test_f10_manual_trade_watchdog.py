"""F10 — Manual trade watchdog V2 (Owner policy 2026-12-17).

Positions that no strategy owns are unprotected by the LAB/EA management
loop. The watchdog enforces:

  * No SL/TP present 0.1s after detection -> market close immediately
    (accept the spread/slippage cost; account protection wins).
  * SL and TP present:
      - no breakeven move at +0.5R,
      - profit >= +0.8R of the immutable original R -> trail to 0.15R
        behind the current side price for supported XAU/BTC symbols,
        BUY and SELL,
      - original R is never re-derived from an already-trailed stop.
  * Stops only ever move in the protective direction (monotonic).

These are RED gates for the watchdog module: they fail until
``forex_ai.execution.manual_trade_watchdog`` exists.
"""
from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest

NOW = datetime(2026, 11, 20, 10, 0, tzinfo=UTC)


def _position(**kwargs):
    from forex_ai.execution.manual_trade_watchdog import WatchdogPosition

    base: dict[str, Any] = {
        "ticket": "9001",
        "symbol": "XAUUSDc",
        "side": "BUY",
        "entry": 3700.0,
        "stop_loss": 3695.0,      # 5 USD original risk R
        "take_profit": 3715.0,
        "opened_at_utc": NOW - timedelta(seconds=10),
        "price": 3700.0,
        "strategy_owned": False,
    }
    base.update(kwargs)
    return WatchdogPosition(**base)


def _plan(position, now=NOW):
    from forex_ai.execution.manual_trade_watchdog import plan_manual_trade_action

    return plan_manual_trade_action(position, now_utc=now)


def test_missing_protection_within_grace_waits():
    action = _plan(_position(stop_loss=None, take_profit=None,
                             opened_at_utc=NOW - timedelta(seconds=0.05)))
    assert action.action == "HOLD"
    assert action.reason == "MANUAL_GRACE_PERIOD"


def test_missing_protection_after_100ms_closes_at_market():
    action = _plan(_position(stop_loss=None, take_profit=None))
    assert action.action == "CLOSE_MARKET"
    assert action.reason == "MANUAL_NO_PROTECTION"


def test_missing_take_profit_only_still_closes():
    action = _plan(_position(take_profit=None))
    assert action.action == "CLOSE_MARKET"


def test_strategy_owned_position_is_never_touched():
    action = _plan(_position(strategy_owned=True))
    assert action.action == "NOT_APPLICABLE"


def test_below_trigger_holds():
    action = _plan(_position(price=3703.0))  # +0.6R on a 5 USD stop
    assert action.action == "HOLD"
    assert action.reason == "MANUAL_BELOW_TRIGGERS"


def test_half_r_no_longer_moves_stop_to_breakeven():
    action = _plan(_position(price=3702.5))  # exactly +0.5R
    assert action.action == "HOLD"
    assert action.reason == "MANUAL_BELOW_TRIGGERS"


def test_eight_r_trails_fifteen_percent_of_original_r_buy():
    action = _plan(_position(entry=3700.0, stop_loss=3695.0, price=3704.0))
    assert action.action == "MOVE_STOP"
    assert action.reason == "MANUAL_TRAIL_0_15R"
    assert action.stop_loss == pytest.approx(3703.25)  # 3704 - 0.15*5


def test_eight_r_near_risk_also_uses_fraction_not_fixed_usd():
    action = _plan(_position(entry=3700.0, stop_loss=3696.0, price=3703.2))
    assert action.action == "MOVE_STOP"
    assert action.reason == "MANUAL_TRAIL_0_15R"
    assert action.stop_loss == pytest.approx(3702.6)  # 3703.2 - 0.15*4


def test_eight_r_btc_buy_trails_fifteen_percent_of_original_r():
    action = _plan(_position(
        symbol="BTCUSDm", entry=58000.0, stop_loss=57900.0,
        take_profit=58300.0, price=58080.0,
    ))
    assert action.action == "MOVE_STOP"
    assert action.reason == "MANUAL_TRAIL_0_15R"
    assert action.stop_loss == pytest.approx(58065.0)  # 58080 - 15


def test_sell_side_mirrors_trailing_and_has_no_half_r_breakeven():
    half = _plan(_position(side="SELL", entry=3700.0, stop_loss=3705.0,
                           take_profit=3685.0, price=3697.5))
    assert half.action == "HOLD"
    assert half.reason == "MANUAL_BELOW_TRIGGERS"

    trail = _plan(_position(side="SELL", entry=3700.0, stop_loss=3705.0,
                            take_profit=3685.0, price=3696.0))
    assert trail.action == "MOVE_STOP" and trail.reason == "MANUAL_TRAIL_0_15R"
    assert trail.stop_loss == pytest.approx(3696.75)  # 3696 + 0.75


def test_sell_side_btc_trails_fifteen_percent_of_original_r():
    action = _plan(_position(
        side="SELL", symbol="BTCUSDm", entry=58000.0, stop_loss=58100.0,
        take_profit=57700.0, price=57920.0,
    ))
    assert action.action == "MOVE_STOP"
    assert action.reason == "MANUAL_TRAIL_0_15R"
    assert action.stop_loss == pytest.approx(57935.0)  # 57920 + 15


def test_trailing_never_loosens_the_current_stop_with_persisted_r():
    tight = _plan(_position(stop_loss=3703.9, price=3704.0, original_r=5.0))
    assert tight.action == "HOLD"
    assert tight.reason == "MANUAL_TRAIL_ALREADY_TIGHT"

    pullback = _plan(_position(stop_loss=3703.25, price=3703.0, original_r=5.0))
    assert pullback.action == "HOLD"
    assert pullback.reason == "MANUAL_BELOW_TRIGGERS"


def test_persisted_original_r_is_used_after_stop_has_moved():
    action = _plan(_position(stop_loss=3703.25, price=3705.0, original_r=5.0))
    assert action.action == "MOVE_STOP"
    assert action.reason == "MANUAL_TRAIL_0_15R"
    assert action.stop_loss == pytest.approx(3704.25)


def test_already_trailed_stop_without_persisted_r_fails_closed():
    buy = _plan(_position(stop_loss=3701.0, price=3720.0))
    assert buy.action == "HOLD"
    assert buy.reason == "MANUAL_ORIGINAL_R_UNVERIFIED"
    sell = _plan(_position(side="SELL", stop_loss=3699.0, price=3680.0))
    assert sell.action == "HOLD"
    assert sell.reason == "MANUAL_ORIGINAL_R_UNVERIFIED"


def test_unsupported_symbol_never_trails():
    action = _plan(_position(symbol="BTCUSDT", entry=58000.0, stop_loss=57900.0,
                             take_profit=58300.0, price=58150.0))
    assert action.action == "HOLD"
    assert action.reason == "MANUAL_UNSUPPORTED_SYMBOL"


def test_zero_risk_distance_fails_closed():
    action = _plan(_position(entry=3700.0, stop_loss=3700.0, price=3710.0))
    assert action.action == "HOLD"
    assert action.reason == "MANUAL_RISK_INVALID"


def test_shared_pure_helper_enforces_v2_policy_and_no_loosen():
    from forex_ai.execution.manual_trade_watchdog import trailing_stop_target

    target = trailing_stop_target(
        symbol="XAUUSDc", side=0,
        entry=Decimal("3700"), original_r=Decimal("5"),
        executable_price=Decimal("3704"), current_sl=Decimal("3695"),
        price_step=Decimal("0.01"),
    )
    assert target == Decimal("3703.25")
    assert trailing_stop_target(
        symbol="XAUUSDc", side=0,
        entry=Decimal("3700"), original_r=Decimal("5"),
        executable_price=Decimal("3703.9"), current_sl=Decimal("3695"),
        price_step=Decimal("0.01"),
    ) is None
    assert trailing_stop_target(
        symbol="XAUUSDc", side=0,
        entry=Decimal("3700"), original_r=Decimal("5"),
        executable_price=Decimal("3704"), current_sl=Decimal("3703.5"),
        price_step=Decimal("0.01"),
    ) is None


def test_grace_and_owner_approved_dispatch_sla_are_independent():
    from forex_ai.execution.manual_trade_watchdog import (
        CLOSE_DISPATCH_SLA_SECONDS, GRACE_SECONDS, TRAIL_OFFSET_R,
        TRAIL_TRIGGER_R, watchdog_policy,
    )
    assert GRACE_SECONDS == 0.1
    assert CLOSE_DISPATCH_SLA_SECONDS == 1.0
    assert TRAIL_TRIGGER_R == 0.8
    assert TRAIL_OFFSET_R == 0.15
    contract = watchdog_policy()
    assert contract["grace_seconds"] == 0.1
    assert contract["close_dispatch_sla_seconds"] == 1.0
    assert contract["trail_trigger_r"] == 0.8
    assert contract["trail_offset_r"] == 0.15
    assert "breakeven_trigger_r" not in contract
