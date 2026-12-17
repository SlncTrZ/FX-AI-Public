"""ACS-05 offline defense state machine — fail-closed hold, gradual verified recovery.
Wing: risk | Topic: acs_defense | Updated: 2026-12-17 21:23

Pure immutable observer. It never grants ARM/TRADE or execution authority.
Breach or unverified evidence enters HOLD with factor 0 immediately; recovery
requires strictly lower drawdown, verified independent observations, and
increases factor only one bounded step per new ordered event. Exact retries
are idempotent and never count twice.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from typing import Any, ClassVar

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


def _scope_text(value: object, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"INVALID_{name}")
    return value


def _scope(
    *, account: object, currency: object, revision: object, policy: object, at: object
) -> tuple[str, str, int, str, datetime]:
    acct = _scope_text(account, "ACCOUNT")
    cur = _scope_text(currency, "CURRENCY").strip().upper()
    if type(revision) is not int or revision < 1:
        raise ValueError("INVALID_REVISION")
    pol = _scope_text(policy, "POLICY")
    ts = _timestamp(at)
    return acct, cur, revision, pol, ts


def _parse_decimal(value: object) -> Decimal:
    if not isinstance(value, str) or not value.strip():
        raise ValueError("INVALID_DECIMAL")
    try:
        out = Decimal(value)
    except InvalidOperation:
        raise ValueError("INVALID_DECIMAL") from None
    if not out.is_finite():
        raise ValueError("INVALID_DECIMAL")
    return out


def _from_iso(value: object) -> datetime:
    if not isinstance(value, str) or not value.strip():
        raise ValueError("INVALID_TIMESTAMP")
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        raise ValueError("INVALID_TIMESTAMP") from None
    return _timestamp(parsed)


def _signature_valid(
    signature: object, state: str, factor: Decimal
) -> tuple[Decimal, Decimal, Decimal, int, bool] | None:
    if not isinstance(signature, list) or len(signature) != 5:
        return None
    dd, defense, recover, confirmations, evidence_ok = signature
    try:
        dd_d, def_d, rec_d = (
            _parse_decimal(dd),
            _parse_decimal(defense),
            _parse_decimal(recover),
        )
    except ValueError:
        return None
    if not (
        ZERO <= dd_d <= ONE
        and ZERO < def_d <= ONE
        and ZERO < rec_d < def_d
        and type(confirmations) is int
        and confirmations >= 0
        and type(evidence_ok) is bool
    ):
        return None
    if (not evidence_ok or dd_d >= def_d) and (state != HOLD or factor != ZERO):
        return None
    if state == RECOVERY and not (
        evidence_ok
        and dd_d < rec_d
        and confirmations >= MIN_RECOVERY_CONFIRMATIONS
    ):
        return None
    if (
        state == HOLD
        and evidence_ok
        and dd_d < rec_d
        and confirmations >= MIN_RECOVERY_CONFIRMATIONS
    ):
        return None
    return (dd_d, def_d, rec_d, confirmations, evidence_ok)


def _validate_runtime(state: DefenseState) -> None:
    if state.state not in STATES or not isinstance(state.factor, Decimal):
        raise ValueError("ACS_DEFENSE_INCONSISTENT")
    if not state.factor.is_finite():
        raise ValueError("ACS_DEFENSE_INCONSISTENT")
    if state.state == NORMAL and state.factor != ONE:
        raise ValueError("ACS_DEFENSE_INCONSISTENT")
    if state.state == HOLD and state.factor != ZERO:
        raise ValueError("ACS_DEFENSE_INCONSISTENT")
    if state.state == RECOVERY and not (
        ZERO < state.factor < ONE
        and state.factor % RECOVERY_STEP == ZERO
    ):
        raise ValueError("ACS_DEFENSE_INCONSISTENT")
    if not isinstance(state._seen_event_ids, tuple) or bool(state._seen_event_ids) != (state._last_event_id is not None):
        raise ValueError("ACS_DEFENSE_INCONSISTENT")
    seen = state._seen_event_ids
    if any(not isinstance(eid, str) or not eid.strip() for eid in seen):
        raise ValueError("ACS_DEFENSE_INCONSISTENT")
    if len(set(seen)) != len(seen):
        raise ValueError("ACS_DEFENSE_INCONSISTENT")
    if state._last_event_id is None:
        if (
            state.state != NORMAL
            or state._last_at is not None
            or state._last_signature is not None
            or seen
        ):
            raise ValueError("ACS_DEFENSE_INCONSISTENT")
        return
    if (
        not isinstance(state._last_event_id, str)
        or not state._last_event_id.strip()
        or not seen
        or seen[-1] != state._last_event_id
        or state._last_at is None
        or state._last_at.tzinfo is None
        or state._last_at.utcoffset() is None
        or state._last_signature is None
        or not isinstance(state._last_signature, tuple)
        or len(state._last_signature) != 5
    ):
        raise ValueError("ACS_DEFENSE_INCONSISTENT")
    dd, defense, recover, confirmations, evidence_ok = state._last_signature
    if not (
        isinstance(dd, Decimal)
        and isinstance(defense, Decimal)
        and isinstance(recover, Decimal)
        and dd.is_finite()
        and defense.is_finite()
        and recover.is_finite()
        and type(confirmations) is int
        and confirmations >= 0
        and type(evidence_ok) is bool
    ):
        raise ValueError("ACS_DEFENSE_INCONSISTENT")
    parsed = _signature_valid(
        [str(dd), str(defense), str(recover), confirmations, evidence_ok],
        state.state,
        state.factor,
    )
    if parsed != state._last_signature:
        raise ValueError("ACS_DEFENSE_INCONSISTENT")


@dataclass(frozen=True, slots=True)
class DefenseState:
    """Immutable risk-defense state; ``factor`` is a bounded Decimal risk multiplier."""

    SCHEMA_VERSION: ClassVar[int] = 1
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

    def serialize(
        self,
        *,
        account: str,
        currency: str,
        revision: int,
        policy: str,
        at: datetime,
    ) -> dict[str, Any]:
        """Serialize with an explicit scope binding; reject inconsistent state."""
        _validate_runtime(self)
        acct, cur, rev, pol, ts = _scope(
            account=account, currency=currency, revision=revision,
            policy=policy, at=at,
        )
        if self._last_at is not None and self._last_at != ts:
            raise ValueError("ACS_DEFENSE_SCOPE")
        signature = None
        if self._last_signature is not None:
            dd, defense, recover, confirmations, evidence_ok = self._last_signature
            signature = [
                str(dd), str(defense), str(recover), confirmations, evidence_ok,
            ]
        return {
            "version": self.SCHEMA_VERSION,
            "schema_version": self.SCHEMA_VERSION,
            "account": acct,
            "currency": cur,
            "revision": rev,
            "policy": pol,
            "at": ts.isoformat(),
            "state": self.state,
            "factor": str(self.factor),
            "last_event_id": self._last_event_id,
            "last_at": None if self._last_at is None else self._last_at.isoformat(),
            "last_signature": signature,
            "seen_event_ids": list(self._seen_event_ids),
        }

    @classmethod
    def restore(
        cls,
        payload: Mapping[str, Any] | str,
        *,
        account: str,
        currency: str,
        revision: int,
        policy: str,
        at: datetime,
    ) -> DefenseState:
        """Restore only when scope, revision, policy and timestamp all match."""
        bound = _scope(
            account=account, currency=currency, revision=revision,
            policy=policy, at=at,
        )
        if isinstance(payload, str):
            try:
                data: object = json.loads(payload)
            except ValueError:
                raise ValueError("ACS_DEFENSE_INCONSISTENT") from None
        else:
            data = payload
        if not isinstance(data, Mapping) or not data:
            raise ValueError("ACS_DEFENSE_INCONSISTENT")
        versions = [
            data.get(key) for key in ("version", "schema_version") if key in data
        ]
        if not versions or any(
            type(value) is not int or value != cls.SCHEMA_VERSION
            for value in versions
        ):
            raise ValueError("ACS_DEFENSE_INCONSISTENT")
        if (
            data.get("account") != bound[0]
            or data.get("currency") != bound[1]
            or type(data.get("revision")) is not int
            or data.get("revision") != bound[2]
            or data.get("policy") != bound[3]
        ):
            raise ValueError("ACS_DEFENSE_SCOPE")
        try:
            snap_at = _from_iso(data.get("at"))
        except ValueError:
            raise ValueError("ACS_DEFENSE_INCONSISTENT") from None
        if snap_at != bound[4]:
            raise ValueError("ACS_DEFENSE_SCOPE")

        state = data.get("state")
        factor_raw = data.get("factor")
        try:
            factor = _parse_decimal(factor_raw)
        except ValueError:
            raise ValueError("ACS_DEFENSE_INCONSISTENT") from None
        if state not in STATES:
            raise ValueError("ACS_DEFENSE_INCONSISTENT")

        last_event_id = data.get("last_event_id")
        if last_event_id is not None and (
            not isinstance(last_event_id, str) or not last_event_id.strip()
        ):
            raise ValueError("ACS_DEFENSE_INCONSISTENT")
        last_at_raw = data.get("last_at")
        try:
            last_at = None if last_at_raw is None else _from_iso(last_at_raw)
        except ValueError:
            raise ValueError("ACS_DEFENSE_INCONSISTENT") from None
        signature_raw = data.get("last_signature")
        signature = None
        if signature_raw is not None:
            parsed = _signature_valid(signature_raw, state, factor)
            if parsed is None:
                raise ValueError("ACS_DEFENSE_INCONSISTENT")
            signature = parsed
        seen_raw = data.get("seen_event_ids")
        if not isinstance(seen_raw, list) or any(
            not isinstance(eid, str) or not eid.strip() for eid in seen_raw
        ):
            raise ValueError("ACS_DEFENSE_INCONSISTENT")
        seen = tuple(seen_raw)
        if last_event_id is None:
            if last_at is not None or signature is not None or seen:
                raise ValueError("ACS_DEFENSE_INCONSISTENT")
        elif (
            not seen
            or seen[-1] != last_event_id
            or last_at is None
            or signature is None
            or last_at != bound[4]
        ):
            raise ValueError("ACS_DEFENSE_INCONSISTENT")

        restored = cls(
            state=state,
            factor=factor,
            _last_event_id=last_event_id,
            _last_at=last_at,
            _last_signature=signature,
            _seen_event_ids=seen,
        )
        # Re-run full invariants (recovery factor lattice, duplicates, rules).
        _validate_runtime(restored)
        return restored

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
