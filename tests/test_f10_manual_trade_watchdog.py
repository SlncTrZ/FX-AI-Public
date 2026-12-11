"""F10 — Manual trade watchdog (Owner policy 2026-11-20).

Positions that no strategy owns are unprotected by the LAB/EA management
loop. The watchdog enforces:

  * No SL/TP present 0.5s after detection -> market close immediately
    (accept the spread/slippage cost; account protection wins).
  * SL and TP present:
      - profit >= +0.5R  -> move the stop to breakeven (entry),
      - profit >= +0.8R  -> trail: 1 USD of gold when the original stop was
        within 4 USD of entry, 2 USD otherwise.
  * Stops only ever move in the protective direction (monotonic).

These are RED gates for the watchdog module: they fail until
``forex_ai.execution.manual_trade_watchdog`` exists.
"""
from __future__ import annotations

from datetime import UTC, datetime, timedelta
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
        "stop_loss": 3695.0,      # 5 USD -> trailing distance 2 USD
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


def test_below_half_r_holds():
    action = _plan(_position(price=3702.0))  # +0.4R on a 5 USD stop
    assert action.action == "HOLD"
    assert action.reason == "MANUAL_BELOW_TRIGGERS"


def test_half_r_moves_stop_to_breakeven():
    action = _plan(_position(price=3702.5))  # exactly +0.5R
    assert action.action == "MOVE_STOP"
    assert action.reason == "MANUAL_BREAKEVEN"
    assert action.stop_loss == pytest.approx(3700.0)


def test_eight_r_trails_one_usd_when_stop_within_four():
    # stop 4 USD from entry -> trailing distance 1 USD
    action = _plan(_position(entry=3700.0, stop_loss=3696.0, price=3703.2))
    assert action.action == "MOVE_STOP"
    assert action.reason == "MANUAL_TRAIL_1USD"
    assert action.stop_loss == pytest.approx(3702.2)


def test_eight_r_trails_two_usd_when_stop_beyond_four():
    # default position: stop 5 USD from entry -> trailing distance 2 USD
    action = _plan(_position(price=3704.0))
    assert action.action == "MOVE_STOP"
    assert action.reason == "MANUAL_TRAIL_2USD"
    assert action.stop_loss == pytest.approx(3702.0)


def test_trailing_never_loosens_the_current_stop():
    # Already trailed to 3702.5; a pullback to 3702.6 must not move it lower.
    action = _plan(_position(stop_loss=3702.5, price=3702.6))
    assert action.action in {"HOLD", "MOVE_STOP"}
    if action.action == "MOVE_STOP":
        assert action.stop_loss is not None and action.stop_loss >= 3702.5


def test_sell_side_mirrors_breakeven_and_trailing():
    be = _plan(_position(side="SELL", entry=3700.0, stop_loss=3705.0,
                         take_profit=3685.0, price=3697.5))
    assert be.action == "MOVE_STOP" and be.reason == "MANUAL_BREAKEVEN"
    assert be.stop_loss == pytest.approx(3700.0)

    trail = _plan(_position(side="SELL", entry=3700.0, stop_loss=3705.0,
                            take_profit=3685.0, price=3691.0))
    assert trail.action == "MOVE_STOP" and trail.reason == "MANUAL_TRAIL_2USD"
    assert trail.stop_loss == pytest.approx(3693.0)


def test_zero_risk_distance_fails_closed():
    action = _plan(_position(entry=3700.0, stop_loss=3700.0, price=3710.0))
    assert action.action == "HOLD"
    assert action.reason == "MANUAL_RISK_INVALID"


def test_grace_and_owner_approved_dispatch_sla_are_independent():
    from forex_ai.execution.manual_trade_watchdog import (
        GRACE_SECONDS, CLOSE_DISPATCH_SLA_SECONDS, watchdog_policy,
    )
    assert GRACE_SECONDS == 0.1
    assert CLOSE_DISPATCH_SLA_SECONDS == 1.0
    contract = watchdog_policy()
    assert contract["grace_seconds"] == 0.1
    assert contract["close_dispatch_sla_seconds"] == 1.0
