"""ACS-03 maturity classification from scoped immutable evidence (offline only).
Wing: risk | Topic: acs_maturity | Updated: 2026-12-17 14:08
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

RESOLVED_OUTCOMES = frozenset({"win", "loss", "breakeven"})


@dataclass(frozen=True, slots=True)
class MaturityObservation:
    scope: str
    observed_at: datetime
    cycle_id: str
    cluster_id: str
    outcome: str


@dataclass(frozen=True, slots=True)
class MaturityAssessment:
    early: bool
    verified: bool
    inception_known: bool
    retained_count: int
    eligible_count: int
    retained_cycles: int
    retained_clusters: int
    eligible_cycles: int
    eligible_clusters: int
    stale_count: int
    wrong_scope_count: int
    future_count: int
    ambiguous_count: int
    invalid_count: int
    reason_codes: tuple[str, ...]

    @property
    def mature(self) -> bool:
        return self.verified and not self.early


def _aware(value: object) -> datetime | None:
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value)
        except ValueError:
            return None
    if (
        not isinstance(value, datetime)
        or value.tzinfo is None
        or value.utcoffset() is None
    ):
        return None
    return value.astimezone(UTC)


def _text(value: object) -> str | None:
    return value.strip() if isinstance(value, str) and value.strip() else None


def _coerce(item: object) -> MaturityObservation | None:
    if isinstance(item, MaturityObservation):
        return item
    if not isinstance(item, Mapping):
        return None
    at = item.get("observed_at", item.get("timestamp", item.get("at")))
    return MaturityObservation(
        item.get("scope"),
        at,
        item.get("cycle_id"),
        item.get("cluster_id"),
        item.get("outcome"),
    )


def _positive_int(name: str, value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError(f"{name} must be a positive integer")
    return value


def assess_maturity(
    observations: Iterable[MaturityObservation | Mapping[str, object]],
    *,
    scope: str,
    as_of: datetime,
    min_distinct_cycles: int,
    min_independent_clusters: int,
    expiry: timedelta,
    inception_at: datetime | None = None,
) -> MaturityAssessment:
    """Classify early/mature from complete scoped history as of ``as_of``.

    ``expiry`` limits eligibility only; stale history stays retained and cannot
    re-qualify a scope as early. ``inception_at=None`` means inception is unknown.
    This offline classifier grants no trading authority.
    """
    clean_scope, as_of_utc = _text(scope), _aware(as_of)
    if clean_scope is None or as_of_utc is None:
        raise ValueError("scope and timezone-aware as_of are required")
    min_cycles = _positive_int("min_distinct_cycles", min_distinct_cycles)
    min_clusters = _positive_int("min_independent_clusters", min_independent_clusters)
    if not isinstance(expiry, timedelta) or expiry <= timedelta(0):
        raise ValueError("expiry must be a positive timedelta")
    inception = None if inception_at is None else _aware(inception_at)
    if inception_at is not None and (inception is None or inception > as_of_utc):
        raise ValueError("inception_at must be timezone-aware and not after as_of")

    wrong_scope = future = ambiguous = invalid = before_inception = 0
    candidates: list[tuple[datetime, str, str, str]] = []
    for item in observations:
        row = _coerce(item)
        if row is None:
            invalid += 1
            continue
        if row.scope != clean_scope:
            wrong_scope += 1
            continue
        timestamp, cycle, cluster = (
            _aware(row.observed_at),
            _text(row.cycle_id),
            _text(row.cluster_id),
        )
        if timestamp is None or cycle is None or cluster is None:
            invalid += 1
        elif timestamp > as_of_utc:
            future += 1
        elif inception is not None and timestamp < inception:
            before_inception += 1
        elif (
            outcome := _text(row.outcome)
        ) is not None and outcome.lower() in RESOLVED_OUTCOMES:
            candidates.append((timestamp, cycle, cluster, outcome.lower()))
        else:
            ambiguous += 1

    candidates.sort(key=lambda r: (r[0], r[1], r[2], r[3]))
    grouped: dict[tuple[str, str], list[tuple[datetime, str, str, str]]] = {}
    for row in candidates:
        grouped.setdefault((row[1], row[2]), []).append(row)
    retained: list[tuple[datetime, str, str, str]] = []
    for rows in grouped.values():
        if len({r[3] for r in rows}) > 1:
            ambiguous += len(rows)
        else:
            retained.append(rows[0])

    cutoff = as_of_utc - expiry
    eligible = [row for row in retained if row[0] >= cutoff]
    retained_cycles, retained_clusters = (
        len({r[1] for r in retained}),
        len({r[2] for r in retained}),
    )
    eligible_cycles, eligible_clusters = (
        len({r[1] for r in eligible}),
        len({r[2] for r in eligible}),
    )
    stale_count = len(retained) - len(eligible)
    mature = eligible_cycles >= min_cycles and eligible_clusters >= min_clusters
    ever_mature = retained_cycles >= min_cycles and retained_clusters >= min_clusters
    contaminated = bool(
        stale_count or future or ambiguous or invalid or before_inception
    )
    early = verified = False
    if mature:
        verified = True
    elif inception is not None and not contaminated and not ever_mature:
        early = verified = True

    reasons = [
        code
        for count, code in (
            (wrong_scope, "SCOPE_MISMATCH"),
            (future, "LOOK_AHEAD_REJECTED"),
            (ambiguous, "AMBIGUOUS_OUTCOME"),
            (before_inception, "BEFORE_INCEPTION"),
            (invalid, "INVALID_EVIDENCE"),
            (stale_count, "STALE_EVIDENCE"),
        )
        if count
    ]
    if inception is None:
        reasons.append("INCEPTION_UNKNOWN")
        if not retained:
            reasons.append("INSUFFICIENT_HISTORY")
    if mature:
        reasons.append("EARLY_TRANSITION_THRESHOLDS_MET")
    elif early:
        reasons.append("BELOW_EARLY_TRANSITION_THRESHOLDS")
    if ever_mature and not mature:
        reasons.append("HISTORY_RETAINED_NO_REJUVENATION")
    if not early and not verified and "INSUFFICIENT_HISTORY" not in reasons:
        reasons.append("EARLY_NOT_ESTABLISHED")
    return MaturityAssessment(
        early,
        verified,
        inception is not None,
        len(retained),
        len(eligible),
        retained_cycles,
        retained_clusters,
        eligible_cycles,
        eligible_clusters,
        stale_count,
        wrong_scope,
        future,
        ambiguous,
        invalid,
        tuple(reasons),
    )
