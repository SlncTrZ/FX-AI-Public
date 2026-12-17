"""Offline ACS capital memory: immutability, flow neutrality, idempotency, replay."""

from __future__ import annotations

import copy
from dataclasses import FrozenInstanceError
from datetime import datetime, timedelta, timezone
from decimal import Decimal as D
import json
import pytest

from forex_ai.risk.acs_memory import CapitalMemory

UTC = timezone.utc
BASE = datetime(2026, 12, 17, 7, 0, tzinfo=UTC)
SCOPE = {"account": "acc-1", "currency": "USD"}


def base() -> CapitalMemory:
    return CapitalMemory.start(**SCOPE, equity=D("100"), at=BASE)


def obs(
    m: CapitalMemory, n: int, equity: str, flow: str, event_id: str
) -> CapitalMemory:
    return m.observe(
        **SCOPE,
        equity=D(equity),
        flow=D(flow),
        at=BASE + timedelta(hours=n),
        event_id=event_id,
    )


def test_start_properties_and_immutability():
    m = base()
    assert m.account == "acc-1"
    assert m.currency == "USD"
    assert m.at == BASE
    assert m.equity == D("100")
    assert m.peak_equity == D("100")
    assert m.drawdown == D("0")
    with pytest.raises(FrozenInstanceError):
        m.equity = D("101")  # type: ignore[misc]


def test_profit_and_loss_drawdown_is_flow_adjusted_index_fraction():
    m = obs(base(), 1, "120", "0", "e1")
    assert m.equity == D("120")
    assert m.peak_equity == D("120")
    assert m.drawdown == D("0")
    m = obs(m, 2, "90", "0", "e2")
    assert m.peak_equity == D("120")
    assert m.drawdown == D("0.25")  # (1.2 - 0.9) / 1.2


def test_deposit_and_withdrawal_are_flow_neutral_and_peak_equity_never_lowers():
    m = obs(base(), 1, "150", "50", "deposit")
    assert m.equity == D("150")
    assert m.peak_equity == D("150")
    assert m.drawdown == D("0")
    m = obs(m, 2, "100", "-50", "withdraw")
    assert m.equity == D("100")
    assert m.peak_equity == D("150")
    assert m.drawdown == D("0")
    m = obs(m, 3, "90", "0", "loss")
    assert m.peak_equity == D("150")
    assert m.drawdown == D("0.1")  # (1 - 0.9) / 1


def test_profit_before_withdrawal_still_counts_towards_native_peak():
    memory = obs(base(), 1, "100", "-100", "withdraw-profit")
    assert memory.peak_equity == D("200")
    assert memory.drawdown == 0


def test_withdraw_all_does_not_create_fake_drawdown():
    m = obs(base(), 1, "0", "-100", "full-withdraw")
    assert m.equity == D("0")
    assert m.peak_equity == D("100")
    assert m.drawdown == D("0")


def test_partial_withdrawal_and_profit_mix_uses_end_of_period_flow():
    # Start 100; earn 10 and deposit 50 at period end -> 160; pre-flow 110.
    m = obs(base(), 1, "160", "50", "mixed-deposit")
    assert m.drawdown == D("0")
    assert m.peak_equity == D("160")
    # Then lose 16 from 160 -> index 1.1 * 144/160 = 0.99; DD 0.11/1.1 = 0.1.
    m = obs(m, 2, "144", "0", "loss")
    assert m.drawdown == D("0.1")
    assert m.peak_equity == D("160")


def test_total_loss_reaches_drawdown_one_and_no_further_observation():
    m = obs(base(), 1, "0", "0", "wiped")
    assert m.drawdown == D("1")
    assert m.peak_equity == D("100")
    with pytest.raises(ValueError, match="ZERO_EQUITY_BASE"):
        obs(m, 2, "100", "100", "after-zero")


def test_exact_last_retry_is_idempotent_and_original_unchanged():
    m = base()
    first = obs(m, 1, "110", "0", "e1")
    assert m.equity == D("100") and m.peak_equity == D("100") and m.at == BASE
    retry = obs(first, 1, "110", "0", "e1")
    assert retry is first
    with pytest.raises(ValueError, match="DUPLICATE_EVENT"):
        obs(first, 1, "111", "0", "e1")


def test_duplicate_non_last_id_and_out_of_order_rejected():
    m = obs(base(), 1, "110", "0", "e1")
    m = obs(m, 2, "120", "0", "e2")
    with pytest.raises(ValueError, match="DUPLICATE_EVENT"):
        obs(m, 1, "110", "0", "e1")
    with pytest.raises(ValueError, match="OUT_OF_ORDER"):
        obs(m, 2, "120", "0", "e3")
    with pytest.raises(ValueError, match="OUT_OF_ORDER"):
        obs(m, 1, "115", "0", "e3")


def test_scope_mismatch_and_invalid_inputs_rejected():
    m = base()
    with pytest.raises(ValueError, match="SCOPE_MISMATCH"):
        m.observe(
            account="acc-2",
            currency="USD",
            equity=D("110"),
            at=BASE + timedelta(hours=1),
            flow=D("0"),
            event_id="e1",
        )
    with pytest.raises(ValueError, match="SCOPE_MISMATCH"):
        m.observe(
            account="acc-1",
            currency="EUR",
            equity=D("110"),
            at=BASE + timedelta(hours=1),
            flow=D("0"),
            event_id="e1",
        )
    for value in (D("NaN"), D("Infinity"), D("-Infinity")):
        with pytest.raises(ValueError, match="NONFINITE"):
            CapitalMemory.start(**SCOPE, equity=value, at=BASE)
        with pytest.raises(ValueError, match="NONFINITE"):
            obs(m, 1, str(value), "0", "bad-eq")
        with pytest.raises(ValueError, match="NONFINITE"):
            obs(m, 1, "110", str(value), "bad-flow")
    with pytest.raises(ValueError):
        CapitalMemory.start(**SCOPE, equity=D("0"), at=BASE)
    with pytest.raises(ValueError):
        obs(m, 1, "-1", "0", "negative")
    with pytest.raises(ValueError, match="INVALID_TIMESTAMP"):
        CapitalMemory.start(**SCOPE, equity=D("100"), at=datetime(2026, 12, 17, 7, 0))


def test_serialize_restore_replays_and_continues_identically():
    m = obs(base(), 1, "160", "50", "e1")
    m = obs(m, 2, "144", "0", "e2")
    payload = m.serialize()
    assert payload["version"] == 1
    assert payload["schema_version"] == 1
    restored = CapitalMemory.restore(payload)
    assert restored == m
    assert CapitalMemory.restore(json.dumps(payload)) == m
    assert obs(restored, 3, "150", "0", "e3") == obs(m, 3, "150", "0", "e3")
    retry = obs(restored, 2, "144", "0", "e2")
    assert retry is restored


def test_restore_rejects_unsupported_version_and_replay_tampering():
    m = obs(base(), 1, "110", "0", "e1")
    payload = m.serialize()
    for key in ("version", "schema_version"):
        bad = copy.deepcopy(payload)
        bad[key] = 2
        with pytest.raises(ValueError, match="UNSUPPORTED_VERSION"):
            CapitalMemory.restore(bad)
    bad = copy.deepcopy(payload)
    del bad["version"]
    del bad["schema_version"]
    with pytest.raises(ValueError, match="UNSUPPORTED_VERSION"):
        CapitalMemory.restore(bad)
    for field, value in (
        ("equity", "999"),
        ("peak_equity", "999"),
        ("drawdown", "0.5"),
        ("at", (BASE + timedelta(hours=2)).isoformat()),
    ):
        tampered = copy.deepcopy(payload)
        tampered[field] = value
        with pytest.raises(ValueError, match="REPLAY_MISMATCH"):
            CapitalMemory.restore(tampered)
    tampered = copy.deepcopy(payload)
    tampered["events"][0]["equity"] = "120"
    with pytest.raises(ValueError, match="REPLAY_MISMATCH"):
        CapitalMemory.restore(tampered)
    tampered = copy.deepcopy(payload)
    tampered["events"].append(copy.deepcopy(tampered["events"][0]))
    with pytest.raises(ValueError):
        CapitalMemory.restore(tampered)
    for bad_payload in ([], {}, "not-json", {"version": 1}):
        with pytest.raises(ValueError):
            CapitalMemory.restore(bad_payload)
