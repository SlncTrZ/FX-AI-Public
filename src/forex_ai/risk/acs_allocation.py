"""Offline ACS allocation over caller-supplied remaining allowances.
Wing: risk | Topic: acs_allocation | Updated: 2026-12-17 14:56

Pure deterministic single-account proposal allocation. This is not a live
risk gate, ledger, or broker adapter; group_caps and available are already
remaining caller inputs. No AI-EXEC-02 account-wide hard gate is added.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from decimal import Decimal

ZERO = Decimal(0)

__all__ = ["Proposal", "allocate"]


@dataclass(frozen=True, slots=True)
class Proposal:
    candidate_id: str
    account: str
    group: str
    priority: Decimal
    budget: Decimal
    capacity: Decimal
    min_loss: Decimal


def _finite(value: object) -> bool:
    return isinstance(value, Decimal) and value.is_finite()


def allocate(
    proposals: Iterable[Proposal],
    *,
    account: str,
    available: Decimal,
    slots: int,
    group_caps: Mapping[str, Decimal],
) -> dict[str, Decimal]:
    """Allocate proposals in descending priority without exceeding caps.

    Duplicate, cross-account, unpriced, unknown-group, slot-blocked, and
    below-min-loss proposals are returned with zero. Only positive allocations
    consume a slot or caller-supplied remaining allowance. Equal priorities
    break ties by candidate_id; denied proposals return zero and never consume slots.
    """
    rows = list(proposals)
    result: dict[str, Decimal] = {}
    counts: dict[str, int] = {}
    for row in rows:
        if isinstance(row, Proposal) and isinstance(row.candidate_id, str):
            cid = row.candidate_id
            result[cid] = ZERO
            counts[cid] = counts.get(cid, 0) + 1
    if (
        not isinstance(account, str)
        or not account.strip()
        or not _finite(available)
        or available < ZERO
        or type(slots) is not int
        or slots < 0
        or not isinstance(group_caps, Mapping)
    ):
        return result
    caps: dict[str, Decimal] = {}
    for group, cap in group_caps.items():
        if isinstance(group, str) and _finite(cap) and cap >= ZERO:
            caps[group] = cap
    candidates: list[Proposal] = []
    for row in rows:
        if not isinstance(row, Proposal):
            continue
        cid = row.candidate_id
        if (
            not isinstance(cid, str)
            or not cid.strip()
            or counts.get(cid, 0) != 1
            or row.account != account
            or not isinstance(row.group, str)
            or row.group not in caps
            or not _finite(row.priority)
            or not all(
                _finite(value) and value > ZERO
                for value in (row.budget, row.capacity, row.min_loss)
            )
        ):
            continue
        candidates.append(row)
    candidates.sort(key=lambda row: (-row.priority, row.candidate_id))
    remaining = available
    remaining_caps = dict(caps)
    used = 0
    for row in candidates:
        if used >= slots:
            break
        amount = min(
            row.budget,
            row.capacity,
            remaining,
            remaining_caps[row.group],
        )
        if amount <= ZERO or amount < row.min_loss:
            continue
        result[row.candidate_id] = amount
        remaining -= amount
        remaining_caps[row.group] -= amount
        used += 1
    return result
