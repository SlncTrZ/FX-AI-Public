"""Offline pure allocation tests for ACS proposals.
Wing: risk | Topic: acs_allocation | Updated: 2026-12-17 14:54
"""

from __future__ import annotations

import inspect
from dataclasses import fields, is_dataclass
from decimal import Decimal as D

import pytest

from forex_ai.risk.acs_allocation import Proposal, allocate

ZERO = D("0")
ACCOUNT = "acct-1"


def prop(
    candidate_id: str,
    *,
    account: str = ACCOUNT,
    group: str = "g1",
    priority: Decimal = D("10"),
    budget: Decimal = D("100"),
    capacity: Decimal = D("100"),
    min_loss: Decimal = D("1"),
) -> Proposal:
    return Proposal(
        candidate_id, account, group, priority, budget, capacity, min_loss
    )


def test_public_api_signature_and_proposal_fields() -> None:
    assert is_dataclass(Proposal)
    assert tuple(field.name for field in fields(Proposal)) == (
        "candidate_id",
        "account",
        "group",
        "priority",
        "budget",
        "capacity",
        "min_loss",
    )
    sig = inspect.signature(allocate)
    assert list(sig.parameters) == [
        "proposals",
        "account",
        "available",
        "slots",
        "group_caps",
    ]
    for name in ("account", "available", "slots", "group_caps"):
        param = sig.parameters[name]
        assert param.kind is inspect.Parameter.KEYWORD_ONLY
        assert param.default is inspect.Parameter.empty


def test_priority_capacity_and_denied_zero_keys() -> None:
    result = allocate(
        [
            prop("low", priority=D("1"), budget=D("40")),
            prop("high", priority=D("2"), budget=D("50"), capacity=D("30")),
            prop("other-account", account="acct-2", priority=D("9")),
        ],
        account=ACCOUNT,
        available=D("100"),
        slots=2,
        group_caps={"g1": D("100")},
    )
    assert result == {
        "low": D("40"),
        "high": D("30"),
        "other-account": ZERO,
    }
    assert all(isinstance(value, D) for value in result.values())
    assert sum(result.values()) <= D("100")


def test_slots_limit_and_stable_candidate_id_tiebreak() -> None:
    proposals = [
        prop("b", priority=D("5"), budget=D("10")),
        prop("a", priority=D("5"), budget=D("10")),
        prop("c", priority=D("4"), budget=D("10")),
    ]
    result = allocate(
        proposals,
        account=ACCOUNT,
        available=D("100"),
        slots=1,
        group_caps={"g1": D("100")},
    )
    assert result == {"b": ZERO, "a": D("10"), "c": ZERO}

    reversed_result = allocate(
        list(reversed(proposals)),
        account=ACCOUNT,
        available=D("100"),
        slots=1,
        group_caps={"g1": D("100")},
    )
    assert reversed_result == result


def test_shared_available_partially_allocates_then_exhausts() -> None:
    result = allocate(
        [
            prop("first", priority=D("3"), budget=D("80"), min_loss=D("10")),
            prop("second", priority=D("2"), budget=D("80"), min_loss=D("10")),
            prop("third", priority=D("1"), budget=D("80"), min_loss=D("10")),
        ],
        account=ACCOUNT,
        available=D("100"),
        slots=5,
        group_caps={"g1": D("1000")},
    )
    assert result == {"first": D("80"), "second": D("20"), "third": ZERO}
    assert sum(result.values()) == D("100")


def test_remaining_group_allowance_is_shared_and_partial() -> None:
    result = allocate(
        [
            prop("a1", group="A", priority=D("2"), budget=D("40"), min_loss=D("5")),
            prop("a2", group="A", priority=D("1"), budget=D("50"), min_loss=D("5")),
            prop("b1", group="B", priority=D("0"), budget=D("30"), min_loss=D("5")),
        ],
        account=ACCOUNT,
        available=D("1000"),
        slots=3,
        group_caps={"A": D("60"), "B": D("100")},
    )
    assert result == {"a1": D("40"), "a2": D("20"), "b1": D("30")}
    assert result["a1"] + result["a2"] <= D("60")


def test_below_min_loss_is_denied_without_consuming_slot_or_allowance() -> None:
    result = allocate(
        [
            prop("too-big", priority=D("9"), budget=D("100"), min_loss=D("30")),
            prop("fits", priority=D("1"), budget=D("20"), min_loss=D("10")),
        ],
        account=ACCOUNT,
        available=D("25"),
        slots=1,
        group_caps={"g1": D("100")},
    )
    assert result == {"too-big": ZERO, "fits": D("20")}


def test_min_loss_equal_to_allocation_is_allowed() -> None:
    result = allocate(
        [prop("exact", budget=D("100"), capacity=D("100"), min_loss=D("5"))],
        account=ACCOUNT,
        available=D("5"),
        slots=1,
        group_caps={"g1": D("100")},
    )
    assert result == {"exact": D("5")}


def test_duplicate_candidate_ids_are_all_denied_and_do_not_consume_capacity() -> None:
    result = allocate(
        [
            prop("dup", priority=D("9"), budget=D("60")),
            prop("dup", priority=D("1"), budget=D("10")),
            prop("ok", priority=D("0"), budget=D("20")),
        ],
        account=ACCOUNT,
        available=D("60"),
        slots=2,
        group_caps={"g1": D("60")},
    )
    assert result == {"dup": ZERO, "ok": D("20")}


def test_cross_account_and_unknown_group_denied_without_consuming_slots() -> None:
    result = allocate(
        [
            prop("other", account="acct-2", priority=D("9"), budget=D("80")),
            prop("unknown", group="missing", priority=D("8"), budget=D("80")),
            prop("valid", priority=D("1"), budget=D("30")),
        ],
        account=ACCOUNT,
        available=D("80"),
        slots=1,
        group_caps={"g1": D("80")},
    )
    assert result == {"other": ZERO, "unknown": ZERO, "valid": D("30")}


@pytest.mark.parametrize("bad_value", [D("NaN"), D("Infinity"), "100", None, D("0"), D("-1")])
@pytest.mark.parametrize("field", ["budget", "capacity", "min_loss"])
def test_unpriced_or_nonpositive_decimal_fields_denied(field: str, bad_value: object) -> None:
    bad = prop("bad", priority=D("9"), **{field: bad_value})
    result = allocate(
        [bad, prop("good", priority=D("1"), budget=D("10"), capacity=D("10"))],
        account=ACCOUNT,
        available=D("100"),
        slots=1,
        group_caps={"g1": D("100")},
    )
    assert result == {"bad": ZERO, "good": D("10")}


def test_invalid_priority_and_empty_candidate_id_denied() -> None:
    bad_priority = Proposal("bad", ACCOUNT, "g1", "10", D("10"), D("10"), D("1"))
    result = allocate(
        [bad_priority, prop("", priority=D("9")), prop("good")],
        account=ACCOUNT,
        available=D("100"),
        slots=1,
        group_caps={"g1": D("100")},
    )
    assert result == {"bad": ZERO, "": ZERO, "good": D("100")}


@pytest.mark.parametrize(
    "kwargs",
    [
        {"available": D("-1")},
        {"available": D("NaN")},
        {"available": "100"},
        {"slots": -1},
        {"slots": True},
        {"slots": 1.0},
        {"group_caps": None},
    ],
)
def test_invalid_global_inputs_fail_closed(kwargs: dict[str, object]) -> None:
    params: dict[str, object] = {
        "account": ACCOUNT,
        "available": D("100"),
        "slots": 2,
        "group_caps": {"g1": D("100")},
    }
    params.update(kwargs)
    result = allocate(
        [prop("a"), prop("b", priority=D("9"))],
        **params,
    )
    assert result == {"a": ZERO, "b": ZERO}


def test_zero_slots_or_zero_available_yields_all_zero_keys() -> None:
    proposals = [prop("a"), prop("b", priority=D("9"))]
    assert allocate(
        proposals,
        account=ACCOUNT,
        available=D("100"),
        slots=0,
        group_caps={"g1": D("100")},
    ) == {"a": ZERO, "b": ZERO}
    assert allocate(
        proposals,
        account=ACCOUNT,
        available=ZERO,
        slots=2,
        group_caps={"g1": D("100")},
    ) == {"a": ZERO, "b": ZERO}


@pytest.mark.parametrize("bad_cap", [D("NaN"), D("-1"), "100", None])
def test_invalid_or_zero_group_cap_denies_that_group_only(bad_cap: object) -> None:
    caps = {"bad": bad_cap, "g1": D("20")}
    result = allocate(
        [
            prop("bad-group", group="bad", priority=D("9"), budget=D("10")),
            prop("ok", group="g1", priority=D("1"), budget=D("10")),
        ],
        account=ACCOUNT,
        available=D("100"),
        slots=2,
        group_caps=caps,
    )
    assert result == {"bad-group": ZERO, "ok": D("10")}
    assert caps == {"bad": bad_cap, "g1": D("20")}


def test_pure_deterministic_and_does_not_mutate_inputs() -> None:
    proposals = (
        prop("b", priority=D("2"), budget=D("30")),
        prop("a", priority=D("2"), budget=D("30")),
        prop("c", priority=D("1"), budget=D("30")),
    )
    caps = {"g1": D("40")}
    snapshot = tuple(proposals), dict(caps)
    first = allocate(
        proposals,
        account=ACCOUNT,
        available=D("100"),
        slots=2,
        group_caps=caps,
    )
    second = allocate(
        proposals,
        account=ACCOUNT,
        available=D("100"),
        slots=2,
        group_caps=caps,
    )
    assert first == second == {"b": D("10"), "a": D("30"), "c": ZERO}
    assert (tuple(proposals), caps) == snapshot
    assert first is not second
