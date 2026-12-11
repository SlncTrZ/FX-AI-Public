"""Fresh minimum-lot approval cannot consume unreserved exposure."""
from dataclasses import replace
from decimal import Decimal as D

import pytest

from forex_ai.execution.mt5 import MT5RetcodeClassifier, order_check_passed
from forex_ai.execution.state import ExecutionState
from tests.test_guarded_entry_durable_receipts import prepared
from tests.test_gate3_execution import NOW, constants


def test_minimum_exception_does_not_bypass_reserved_loss(tmp_path):
    service, db, item, risk, request = prepared(tmp_path)
    fresh = replace(risk, risk_budget=D('1'),
                    projected_loss_account_currency=D('1000'), minimum_lot_applied=True)
    calls = []
    result = service.send_once(item.intent_id, now_utc=NOW, request=request,
        send=lambda payload: calls.append(payload),
        classify=MT5RetcodeClassifier(constants()).classify,
        fresh_revalidate=lambda _: fresh, final_check=lambda _: {'retcode': 0},
        is_final_check_passed=order_check_passed)
    assert result.state is ExecutionState.REJECTED
    assert result.last_reason == 'FRESH_RESERVATION_RISK_EXCEEDED'
    assert calls == []
