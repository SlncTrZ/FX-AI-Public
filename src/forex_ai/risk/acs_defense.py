"""ACS-05 offline defense state machine — fail-closed hold, gradual verified recovery.
Wing: risk | Topic: acs_defense | Updated: 2026-12-17 14:58

Pure immutable observer. It never grants ARM/TRADE or execution authority.
Breach or unverified evidence enters HOLD with factor 0 immediately; recovery
requires strictly lower drawdown, verified independent observations, and
increases factor only one bounded step per new ordered event. Exact retries
are idempotent and never count twice.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from decimal import Decimal

NORMAL = "NORMAL"
RECOVERY = "RECOVERY"
HOLD = "HOLD"
STATES = (NORMAL, RECOVERY, HOLD)

ZERO = Decimal(0)
ONE = Decimal(1)
RECOVERY_STEP = Decimal("0.25")
MIN_RECOVERY_CONFIRMATIONS = 2

__all__ = [
    "HOLD",
    "MIN_RECOVERY_CONFIRMATIONS",
    "NORMAL",
    "RECOVERY",
    "RECOVERY_STEP",
    "STATES",
    "DefenseState",
]


def _decimal(value: object, name: str) -> Decimal:
    if not isinstance(value, Decimal) or not value.is_finite():
        raise ValueError(f"INVALID_{name}")
    return value


def _timestamp(value: object) -> datetime:
    if (
        not isinstance(value, datetime)
        or value.tzinfo is None
        or value.utcoffset() is None
    ):
        raise ValueError("INVALID_TIMESTAMP")
    return value.astimezone(UTC)


def _event_id(value: object) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError("INVALID_EVENT_ID")
    return value


@dataclass(frozen=True, slots=True)
class DefenseState:
    """Immutable risk-defense state; ``factor`` is a bounded Decimal risk multiplier."""

    state: str = NORMAL
    factor: Decimal = ONE
    _last_event_id: str | None = field(default=None, repr=False)
    _last_at: datetime | None = field(default=None, repr=False)
    _last_signature: tuple[Decimal, Decimal, Decimal, int, bool] | None = field(
        default=None, repr=False
    )
    _seen_event_ids: tuple[str, ...] = field(default=(), repr=False)

    def __post_init__(self) -> None:
        if self.state not in STATES:
            raise ValueError("INVALID_STATE")
        if (
            not isinstance(self.factor, Decimal)
            or not self.factor.is_finite()
            or not (ZERO <= self.factor <= ONE)
        ):
            raise ValueError("INVALID_FACTOR")

    def advance(
        self,
        *,
        drawdown: Decimal,
        defense_at: Decimal,
        recover_below: Decimal,
        confirmations: int,
        evidence_ok: bool,
        event_id: str,
        at: datetime,
    ) -> DefenseState:
        """Apply one verified observation and return the next immutable state."""
        dd = _decimal(drawdown, "DRAWDOWN")
        defense = _decimal(defense_at, "DEFENSE_AT")
        recover = _decimal(recover_below, "RECOVER_BELOW")
        if not (ZERO <= dd <= ONE):
            raise ValueError("INVALID_DRAWDOWN")
        if not (ZERO < defense <= ONE):
            raise ValueError("INVALID_DEFENSE_AT")
        if not (ZERO < recover < defense):
            raise ValueError("INVALID_RECOVER_BELOW")
        if type(confirmations) is not int or confirmations < 0:
            raise ValueError("INVALID_CONFIRMATIONS")
        if type(evidence_ok) is not bool:
            raise ValueError("INVALID_EVIDENCE")
        eid, ts = _event_id(event_id), _timestamp(at)

        signature = (dd, defense, recover, confirmations, evidence_ok)
        if event_id == self._last_event_id and self._last_signature is not None:
            if signature == self._last_signature and ts == self._last_at:
                return self
            raise ValueError("DUPLICATE_EVENT")
        if eid in self._seen_event_ids:
            raise ValueError("DUPLICATE_EVENT")
        if self._last_at is not None and ts <= self._last_at:
            raise ValueError("OUT_OF_ORDER")

        if not evidence_ok or dd >= defense:
            next_state, next_factor = HOLD, ZERO
        elif self.state == NORMAL:
            next_state, next_factor = NORMAL, ONE
        elif dd < recover and confirmations >= MIN_RECOVERY_CONFIRMATIONS:
            base = ZERO if self.state == HOLD else self.factor
            stepped = min(ONE, base + RECOVERY_STEP)
            if stepped == ONE:
                next_state, next_factor = NORMAL, ONE
            else:
                next_state, next_factor = RECOVERY, stepped
        elif self.state == RECOVERY:
            next_state, next_factor = RECOVERY, self.factor
        else:
            next_state, next_factor = HOLD, ZERO

        return replace(
            self,
            state=next_state,
            factor=next_factor,
            _last_event_id=event_id,
            _last_at=ts,
            _last_signature=signature,
            _seen_event_ids=self._seen_event_ids + (event_id,),
        )
