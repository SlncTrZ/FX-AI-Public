"""ACS-05 offline defense state machine: deterministic, ordered, fail-closed.
Wing: risk | Topic: acs_defense | Updated: 2026-12-17 14:58
"""

from __future__ import annotations

import inspect
from dataclasses import FrozenInstanceError
from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal as D

import pytest

from forex_ai.risk.acs_defense import (
    HOLD,
    MIN_RECOVERY_CONFIRMATIONS,
    NORMAL,
    RECOVERY,
    RECOVERY_STEP,
    DefenseState,
)

BASE = datetime(2026, 12, 17, 7, 0, tzinfo=UTC)
DEFENSE_AT = D("0.20")
RECOVER_BELOW = D("0.08")


def _advance(state: DefenseState, **overrides) -> DefenseState:
    values = {
        "drawdown": D("0.05"),
        "defense_at": DEFENSE_AT,
        "recover_below": RECOVER_BELOW,
        "confirmations": MIN_RECOVERY_CONFIRMATIONS,
        "evidence_ok": True,
        "event_id": "evt-1",
        "at": BASE,
    }
    values.update(overrides)
    return state.advance(**values)


def _hold() -> DefenseState:
    return _advance(
        DefenseState(),
        drawdown=DEFENSE_AT,
        confirmations=0,
        event_id="breach",
        at=BASE,
    )


def test_advance_signature_is_keyword_only_without_defaults():
    sig = inspect.signature(DefenseState.advance)
    expected = [
        "self",
        "drawdown",
        "defense_at",
        "recover_below",
        "confirmations",
        "evidence_ok",
        "event_id",
        "at",
    ]
    assert list(sig.parameters) == expected
    for name in expected[1:]:
        param = sig.parameters[name]
        assert param.kind is inspect.Parameter.KEYWORD_ONLY
        assert param.default is inspect.Parameter.empty


def test_initial_state_is_normal_full_factor_and_immutable():
    state = DefenseState()
    assert state.state == NORMAL == "NORMAL"
    assert state.factor == D(1)
    assert isinstance(state.factor, D)
    assert not hasattr(state, "__dict__")
    with pytest.raises(FrozenInstanceError):
        state.state = HOLD  # type: ignore[misc]
    with pytest.raises(FrozenInstanceError):
        state.factor = D(0)  # type: ignore[misc]


def test_healthy_observation_stays_normal_with_full_factor():
    state = _advance(DefenseState(), drawdown=D(0), confirmations=0)
    assert state.state == NORMAL
    assert state.factor == D(1)


@pytest.mark.parametrize("drawdown", [DEFENSE_AT, D("0.5"), D(1)])
def test_breach_at_or_above_defense_threshold_is_immediate_hold(drawdown):
    state = _advance(
        DefenseState(), drawdown=drawdown, event_id="breach", at=BASE
    )
    assert state.state == HOLD
    assert state.factor == D(0)


def test_unknown_evidence_is_immediate_hold_even_with_low_drawdown():
    state = _advance(
        DefenseState(),
        drawdown=D(0),
        confirmations=10,
        evidence_ok=False,
        event_id="unknown",
    )
    assert state.state == HOLD
    assert state.factor == D(0)


def test_no_recovery_at_or_above_recover_threshold_or_without_confirmations():
    hold = _hold()
    at_threshold = _advance(
        hold,
        drawdown=RECOVER_BELOW,
        event_id="not-below",
        at=BASE + timedelta(minutes=1),
    )
    assert at_threshold.state == HOLD
    assert at_threshold.factor == D(0)

    for confirmations in (0, 1):
        waiting = _advance(
            hold,
            drawdown=D("0.02"),
            confirmations=confirmations,
            event_id=f"unconfirmed-{confirmations}",
            at=BASE + timedelta(minutes=confirmations + 2),
        )
        assert waiting.state == HOLD
        assert waiting.factor == D(0)


def test_recovery_is_gradual_and_eventually_normal_without_exceeding_one():
    state = _hold()
    factors = []
    for step in range(1, 5):
        state = _advance(
            state,
            drawdown=D("0.05"),
            confirmations=MIN_RECOVERY_CONFIRMATIONS,
            event_id=f"recover-{step}",
            at=BASE + timedelta(minutes=step),
        )
        factors.append(state.factor)
        assert D(0) <= state.factor <= D(1)
        if step < 4:
            assert state.state == RECOVERY
            assert D(0) < state.factor < D(1)
        else:
            assert state.state == NORMAL
            assert state.factor == D(1)
    assert factors == sorted(factors)
    assert factors[0] == RECOVERY_STEP
    assert factors[-1] == D(1)


def test_recovery_pause_does_not_increase_and_breach_or_unknown_resets():
    state = _advance(
        _hold(),
        drawdown=D("0.05"),
        event_id="recover-1",
        at=BASE + timedelta(minutes=1),
    )
    paused = _advance(
        state,
        drawdown=RECOVER_BELOW,
        confirmations=MIN_RECOVERY_CONFIRMATIONS,
        event_id="pause-threshold",
        at=BASE + timedelta(minutes=2),
    )
    assert paused.state == RECOVERY
    assert paused.factor == state.factor

    unconfirmed = _advance(
        paused,
        drawdown=D("0.01"),
        confirmations=MIN_RECOVERY_CONFIRMATIONS - 1,
        event_id="pause-confirm",
        at=BASE + timedelta(minutes=3),
    )
    assert unconfirmed.state == RECOVERY
    assert unconfirmed.factor == state.factor

    resumed = _advance(
        unconfirmed,
        drawdown=D("0.01"),
        confirmations=MIN_RECOVERY_CONFIRMATIONS,
        event_id="resume",
        at=BASE + timedelta(minutes=4),
    )
    assert resumed.state == RECOVERY
    assert resumed.factor == state.factor + RECOVERY_STEP

    breached = _advance(
        resumed,
        drawdown=DEFENSE_AT,
        event_id="new-breach",
        at=BASE + timedelta(minutes=5),
    )
    assert breached.state == HOLD
    assert breached.factor == D(0)

    unknown = _advance(
        resumed,
        drawdown=D("0.01"),
        evidence_ok=False,
        event_id="new-unknown",
        at=BASE + timedelta(minutes=6),
    )
    assert unknown.state == HOLD
    assert unknown.factor == D(0)


def test_after_recovery_reaches_normal_later_observations_never_exceed_one():
    state = _hold()
    for step in range(1, 5):
        state = _advance(
            state,
            event_id=f"up-{step}",
            at=BASE + timedelta(minutes=step),
        )
    assert state.state == NORMAL
    assert state.factor == D(1)
    later = _advance(
        state,
        drawdown=D(0),
        confirmations=100,
        event_id="later",
        at=BASE + timedelta(minutes=10),
    )
    assert later.state == NORMAL
    assert later.factor == D(1)


def test_exact_retry_returns_same_state_without_double_advancing():
    first = _advance(
        _hold(),
        drawdown=D("0.05"),
        event_id="recover-1",
        at=BASE + timedelta(minutes=1),
    )
    assert first.state == RECOVERY
    assert first.factor == RECOVERY_STEP

    retry = _advance(
        first,
        drawdown=D("0.05"),
        event_id="recover-1",
        at=BASE + timedelta(minutes=1),
    )
    assert retry == first
    assert retry.factor == RECOVERY_STEP

    same_instant_other_offset = (BASE + timedelta(minutes=1)).astimezone(
        timezone(timedelta(hours=7))
    )
    retry_offset = _advance(
        first,
        drawdown=D("0.05"),
        event_id="recover-1",
        at=same_instant_other_offset,
    )
    assert retry_offset == first
    assert retry_offset.factor == RECOVERY_STEP


def test_conflicting_or_reused_event_id_is_rejected():
    first = _advance(
        _hold(),
        drawdown=D("0.05"),
        event_id="recover-1",
        at=BASE + timedelta(minutes=1),
    )
    with pytest.raises(ValueError, match="DUPLICATE_EVENT"):
        _advance(
            first,
            drawdown=D("0.04"),
            event_id="recover-1",
            at=BASE + timedelta(minutes=1),
        )
    with pytest.raises(ValueError, match="DUPLICATE_EVENT"):
        _advance(
            first,
            drawdown=D("0.05"),
            confirmations=MIN_RECOVERY_CONFIRMATIONS + 1,
            event_id="recover-1",
            at=BASE + timedelta(minutes=1),
        )

    later = _advance(
        first,
        drawdown=D("0.05"),
        event_id="recover-2",
        at=BASE + timedelta(minutes=2),
    )
    with pytest.raises(ValueError, match="DUPLICATE_EVENT"):
        _advance(
            later,
            drawdown=D("0.05"),
            event_id="recover-1",
            at=BASE + timedelta(minutes=1),
        )


def test_new_event_must_be_strictly_ordered_by_time():
    first = _advance(
        _hold(),
        drawdown=D("0.05"),
        event_id="recover-1",
        at=BASE + timedelta(minutes=1),
    )
    with pytest.raises(ValueError, match="OUT_OF_ORDER"):
        _advance(
            first,
            event_id="recover-2",
            at=BASE + timedelta(minutes=1),
        )
    with pytest.raises(ValueError, match="OUT_OF_ORDER"):
        _advance(
            first,
            event_id="recover-3",
            at=BASE + timedelta(seconds=59),
        )


@pytest.mark.parametrize(
    "drawdown",
    [
        D("-0.01"),
        D("1.01"),
        D("NaN"),
        D("Infinity"),
        "0.10",
        0.1,
    ],
)
def test_invalid_drawdown_is_rejected(drawdown):
    with pytest.raises(ValueError):
        _advance(DefenseState(), drawdown=drawdown)


@pytest.mark.parametrize(
    "overrides",
    [
        {"defense_at": D(0)},
        {"defense_at": D("-0.1")},
        {"defense_at": D("1.01")},
        {"defense_at": D("NaN")},
        {"recover_below": D(0)},
        {"recover_below": D("-0.01")},
        {"recover_below": DEFENSE_AT},
        {"recover_below": D("0.21")},
        {"recover_below": D("NaN")},
    ],
)
def test_invalid_thresholds_are_rejected(overrides):
    with pytest.raises(ValueError):
        _advance(DefenseState(), **overrides)


@pytest.mark.parametrize(
    "overrides",
    [
        {"confirmations": -1},
        {"confirmations": True},
        {"confirmations": 2.0},
        {"confirmations": "2"},
        {"evidence_ok": 1},
        {"evidence_ok": "true"},
        {"evidence_ok": None},
        {"event_id": ""},
        {"event_id": "   "},
        {"event_id": None},
        {"event_id": 7},
        {"at": datetime(2026, 12, 17, 7, 0)},
        {"at": "2026-12-17T07:00:00+00:00"},
    ],
)
def test_invalid_types_and_values_are_rejected(overrides):
    with pytest.raises(ValueError):
        _advance(DefenseState(), **overrides)


def test_replay_is_deterministic_and_never_grants_execution_authority():
    def run() -> DefenseState:
        state = _advance(
            DefenseState(),
            drawdown=DEFENSE_AT,
            event_id="breach",
            at=BASE,
        )
        for step in range(1, 5):
            state = _advance(
                state,
                drawdown=D("0.05"),
                confirmations=MIN_RECOVERY_CONFIRMATIONS,
                event_id=f"shadow-verified-{step}",
                at=BASE + timedelta(minutes=step),
            )
            assert state.state in {NORMAL, HOLD, RECOVERY}
            assert state.state not in {"ARM", "ARMED", "TRADE"}
            assert state.factor <= D(1)
        return state

    first, second = run(), run()
    assert first == second
    assert first.state == NORMAL
    assert first.factor == D(1)
    assert not hasattr(first, "armed")
    assert not hasattr(first, "execution_allowed")
