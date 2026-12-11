"""Monetary deviations are ledger facts, not global entry vetoes."""
from decimal import Decimal as D
import pytest

from forex_ai.integration.execution import ExecutionDisarmed
from forex_ai.journal.integration_repository import persist_fill_risk_reconciliation
from tests.test_gate3_execution import NOW
from tests.test_actual_fill_broker_proof import dispatched


@pytest.mark.parametrize("actual, blocks", [(D("12"), False), (None, True)])
def test_entry_gate_distinguishes_measured_loss_from_unknown_execution(tmp_path, actual, blocks):
    service, db, item, _, _, _ = dispatched(tmp_path)
    persist_fill_risk_reconciliation(
        db, account_fingerprint="fixture-account", intent_id=item.intent_id,
        approved_loss=D("10"), actual_loss=actual, timestamp_utc=NOW,
        evidence={"source": "offline broker monetary observation"},
    )
    if blocks:
        with pytest.raises(ExecutionDisarmed, match="ACTUAL_FILL_RISK_RECONCILIATION_REQUIRED"):
            service._assert_entry_allowed(now_utc=NOW)
    else:
        service._assert_entry_allowed(now_utc=NOW)
