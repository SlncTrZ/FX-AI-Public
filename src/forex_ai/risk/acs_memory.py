"""Offline ACS capital memory: flow-neutral index, native peak, replayable state.
Wing: risk | Topic: acs-memory | Updated: 2026-12-17 14:07
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from typing import Any


def _decimal(value: object, name: str) -> Decimal:
    try:
        out = value if isinstance(value, Decimal) else Decimal(str(value))
    except (InvalidOperation, ValueError):
        raise ValueError(f"INVALID_{name}") from None
    if not out.is_finite():
        raise ValueError(f"NONFINITE_{name}")
    return out


def _text(value: object, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"INVALID_{name}")
    return value


def _at(value: object) -> datetime:
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value)
        except ValueError:
            raise ValueError("INVALID_TIMESTAMP") from None
    if not isinstance(value, datetime) or value.tzinfo is None:
        raise ValueError("INVALID_TIMESTAMP")
    return value.astimezone(UTC)


@dataclass(frozen=True)
class CapitalMemory:
    SCHEMA_VERSION = VERSION = 1
    account: str
    currency: str
    at: datetime
    equity: Decimal
    peak_equity: Decimal
    _index: Decimal = field(repr=False)
    _peak_index: Decimal = field(repr=False)
    _start: tuple[datetime, Decimal] = field(repr=False)
    _events: tuple[tuple[str, datetime, Decimal, Decimal], ...] = field(
        default=(), repr=False
    )

    @classmethod
    def start(
        cls, *, account: str, currency: str, equity: Decimal, at: datetime
    ) -> CapitalMemory:
        acct = _text(account, "ACCOUNT")
        cur = _text(currency, "CURRENCY").strip().upper()
        ts, eq = _at(at), _decimal(equity, "EQUITY")
        if eq <= 0:
            raise ValueError("INVALID_EQUITY")
        one = Decimal(1)
        return cls(acct, cur, ts, eq, eq, one, one, (ts, eq))

    @property
    def drawdown(self) -> Decimal:
        return (self._peak_index - self._index) / self._peak_index

    def observe(
        self,
        *,
        account: str,
        currency: str,
        equity: Decimal,
        at: datetime,
        flow: Decimal,
        event_id: str,
    ) -> CapitalMemory:
        acct = _text(account, "ACCOUNT")
        cur = _text(currency, "CURRENCY").strip().upper()
        ts, eid = _at(at), _text(event_id, "EVENT_ID")
        eq, fl = _decimal(equity, "EQUITY"), _decimal(flow, "FLOW")
        if acct != self.account or cur != self.currency:
            raise ValueError("SCOPE_MISMATCH")
        if eq < 0:
            raise ValueError("INVALID_EQUITY")
        if self._events and eid == self._events[-1][0]:
            last = self._events[-1]
            if (ts, eq, fl) == (last[1], last[2], last[3]):
                return self
            raise ValueError("DUPLICATE_EVENT")
        if any(eid == event[0] for event in self._events):
            raise ValueError("DUPLICATE_EVENT")
        if ts <= self.at:
            raise ValueError("OUT_OF_ORDER")
        if self.equity <= 0:
            raise ValueError("ZERO_EQUITY_BASE")
        adjusted = eq - fl
        if adjusted < 0:
            raise ValueError("INVALID_ADJUSTED_EQUITY")
        index = self._index * adjusted / self.equity
        return replace(
            self,
            at=ts,
            equity=eq,
            peak_equity=max(self.peak_equity, adjusted, eq),
            _index=index,
            _peak_index=max(self._peak_index, index),
            _events=self._events + ((eid, ts, eq, fl),),
        )

    def extends(self, previous: CapitalMemory) -> bool:
        return (self.account == previous.account and self.currency == previous.currency
                and self._start == previous._start and self.at >= previous.at
                and self._events[:len(previous._events)] == previous._events)

    def serialize(self) -> dict[str, Any]:
        return {
            "version": self.SCHEMA_VERSION,
            "schema_version": self.SCHEMA_VERSION,
            "account": self.account,
            "currency": self.currency,
            "at": self.at.isoformat(),
            "equity": str(self.equity),
            "peak_equity": str(self.peak_equity),
            "drawdown": str(self.drawdown),
            "start": {"at": self._start[0].isoformat(), "equity": str(self._start[1])},
            "events": [
                {
                    "event_id": e[0],
                    "at": e[1].isoformat(),
                    "equity": str(e[2]),
                    "flow": str(e[3]),
                }
                for e in self._events
            ],
        }

    @classmethod
    def restore(cls, payload: Mapping[str, Any] | str) -> CapitalMemory:
        if isinstance(payload, str):
            try:
                data = json.loads(payload)
            except ValueError:
                raise ValueError("INVALID_SERIALIZED_STATE") from None
        else:
            data = payload
        if not isinstance(data, Mapping) or not data:
            raise ValueError("INVALID_SERIALIZED_STATE")
        versions = [data[k] for k in ("version", "schema_version") if k in data]
        if not versions or any(
            type(v) is not int or v != cls.SCHEMA_VERSION for v in versions
        ):
            raise ValueError("UNSUPPORTED_VERSION")
        try:
            start, events = data["start"], data["events"]
            if not isinstance(start, Mapping) or not start or not isinstance(events, (list, tuple)):
                raise ValueError("INVALID_SERIALIZED_STATE")
            snap_at = _at(data["at"])
            snap_eq = _decimal(data["equity"], "EQUITY")
            snap_peak = _decimal(data["peak_equity"], "EQUITY")
            snap_dd = _decimal(data["drawdown"], "DRAWDOWN")
            memory = cls.start(
                account=data["account"],
                currency=data["currency"],
                equity=_decimal(start["equity"], "EQUITY"),
                at=_at(start["at"]),
            )
            seen: set[str] = set()
            for event in events:
                if not isinstance(event, Mapping) or not event:
                    raise ValueError("INVALID_SERIALIZED_STATE")
                eid = event["event_id"]
                if not isinstance(eid, str) or eid in seen:
                    raise ValueError("INVALID_SERIALIZED_STATE")
                seen.add(eid)
                memory = memory.observe(
                    account=memory.account,
                    currency=memory.currency,
                    equity=_decimal(event["equity"], "EQUITY"),
                    at=_at(event["at"]),
                    flow=_decimal(event["flow"], "FLOW"),
                    event_id=eid,
                )
        except (KeyError, TypeError):
            raise ValueError("INVALID_SERIALIZED_STATE") from None
        if (
            memory.at != snap_at
            or memory.equity != snap_eq
            or memory.peak_equity != snap_peak
            or memory.drawdown != snap_dd
        ):
            raise ValueError("REPLAY_MISMATCH")
        return memory
