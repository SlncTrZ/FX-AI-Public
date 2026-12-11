"""Fresh quotes do not confer authority to change strategy SL/TP."""
from dataclasses import replace

import pytest

from forex_ai.integration.execution import GuardedExecutionService
from tests.test_guarded_entry_durable_receipts import prepared
from tests.test_gate3_execution import NOW


@pytest.mark.parametrize('field,reason', [('stop_loss', 'FRESH_STOP_CHANGED'),
                                         ('take_profit', 'FRESH_TARGET_CHANGED')])
def test_fresh_risk_preserves_strategy_protection(tmp_path, field, reason):
    _, _, item, risk, _ = prepared(tmp_path)
    fresh = replace(risk, **{field: getattr(risk, field) + risk.executable_entry / 1000})
    assert GuardedExecutionService._fresh_risk_mismatch(item, fresh, now_utc=NOW) == reason
