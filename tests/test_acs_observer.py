from datetime import UTC, datetime, timedelta
from decimal import Decimal as D
from types import SimpleNamespace

import pytest

from forex_ai.risk.acs_capacity import FillSample
from forex_ai.risk.acs_memory import CapitalMemory
from forex_ai.risk.acs_observer import observe_decision


def test_real_decision_adapter_preserves_owner_caps_and_unverified_capacity():
    now = datetime(2026, 12, 17, tzinfo=UTC)
    memory = CapitalMemory.start(
        account="account", currency="USD", equity=D(1000), at=now
    )
    scope = "account:USD:pin:XAUUSD:ASIA"
    fills = [FillSample(scope, str(i), now, D("0.02"), D(2)) for i in range(3)]
    risk = SimpleNamespace(
        candidate_id="id",
        risk_budget=D(10),
        normalized_symbol="XAUUSD",
        projected_loss_account_currency=D(30),
        normalized_volume=D("0.10"),
        equity_before_entry=D(1000),
        expires_at_utc=now + timedelta(seconds=5),
    )
    decision = SimpleNamespace(
        executable=True, config_fingerprint="pin", risk_result=risk
    )

    def observe(samples):
        return observe_decision(
            decision,
            account="account",
            currency="USD",
            memory=memory,
            session="ASIA",
            group="metal",
            priority=D(1),
            min_lot=D("0.01"),
            samples=samples,
            max_shortfall_bps=D(3),
            min_fills=2,
            window=timedelta(days=1),
            evidence=(),
        )

    item = observe(fills)
    assert item.scope == scope and item.owner_budget == 10
    assert item.capacity == 6 and item.min_loss == 3
    assert observe([]).capacity == 0
    assert risk.normalized_volume == D("0.10") and risk.risk_budget == 10
    decision.executable = False
    with pytest.raises(ValueError, match="INELIGIBLE"):
        observe(fills)
    decision.executable = True
    risk.expires_at_utc = now
    with pytest.raises(ValueError, match="INELIGIBLE"):
        observe(fills)
