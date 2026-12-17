"""ACS offline competence from scoped mature net observations.
Wing: risk | Topic: acs_competence | Updated: 2026-12-17 15:02

Pure deterministic evaluator. It splits immutable history chronologically,
penalizes recent decay, and returns a multiplier in [0, 1]. No activation.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal, localcontext

ZERO, ONE = Decimal(0), Decimal(1)
UNKNOWN, NO_EDGE = "UNKNOWN", "NO_EDGE"
DECAYING, COMPETENT = "DECAYING", "COMPETENT"
STATES = (UNKNOWN, NO_EDGE, DECAYING, COMPETENT)
__all__ = ["COMPETENT", "DECAYING", "NO_EDGE", "STATES", "UNKNOWN",
           "CompetenceAssessment", "NetObservation", "assess_competence"]


@dataclass(frozen=True, slots=True)
class NetObservation:
    scope: str
    cluster_id: str
    observed_at: datetime
    net_r: Decimal


@dataclass(frozen=True, slots=True)
class CompetenceAssessment:
    state: str
    factor: Decimal

    def __post_init__(self) -> None:
        if self.state not in STATES or not isinstance(self.factor, Decimal):
            raise ValueError("INVALID_ASSESSMENT")
        if not self.factor.is_finite() or not (ZERO <= self.factor <= ONE):
            raise ValueError("INVALID_FACTOR")


def _unknown() -> CompetenceAssessment:
    return CompetenceAssessment(UNKNOWN, ZERO)


def _aware(value: object) -> datetime | None:
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value)
        except ValueError:
            return None
    if not isinstance(value, datetime) or value.tzinfo is None:
        return None
    if value.utcoffset() is None:
        return None
    return value.astimezone(UTC)


def _text(value: object) -> str | None:
    return value.strip() if isinstance(value, str) and value.strip() else None


def assess_competence(
    evidence: Iterable[NetObservation], *, scope: str, as_of: datetime,
    min_clusters: int, window: timedelta,
) -> CompetenceAssessment:
    """Return deterministic state and factor; contaminated evidence fails closed."""
    clean_scope, at = _text(scope), _aware(as_of)
    if (clean_scope is None or at is None or type(min_clusters) is not int
            or min_clusters <= 0 or not isinstance(window, timedelta)
            or window <= timedelta(0)):
        return _unknown()
    cutoff = at - window
    rows: list[tuple[datetime, str, Decimal]] = []
    seen: set[str] = set()
    try:
        iterator = iter(evidence)
    except TypeError:
        return _unknown()
    for item in iterator:
        if not isinstance(item, NetObservation):
            return _unknown()
        item_scope, cluster = _text(item.scope), _text(item.cluster_id)
        observed, amount = _aware(item.observed_at), item.net_r
        if (item_scope != clean_scope or cluster is None or observed is None
                or not isinstance(amount, Decimal) or not amount.is_finite()
                or observed < cutoff or observed > at or cluster in seen):
            return _unknown()
        seen.add(cluster)
        rows.append((observed, cluster, amount))
    if len(rows) < max(min_clusters, 2):
        return _unknown()
    ordered = tuple(sorted(rows, key=lambda row: (row[0], row[1])))
    mid = len(ordered) // 2
    prior, recent = ordered[:mid], ordered[mid:]
    with localcontext() as ctx:
        ctx.prec = 28
        total = sum((row[2] for row in ordered), ZERO)
        if total <= ZERO:
            return CompetenceAssessment(NO_EDGE, ZERO)
        prior_avg = sum((row[2] for row in prior), ZERO) / len(prior)
        recent_avg = sum((row[2] for row in recent), ZERO) / len(recent)
        if prior_avg <= ZERO:
            return CompetenceAssessment(NO_EDGE, ZERO)
        if recent_avg <= ZERO:
            return CompetenceAssessment(DECAYING, ZERO)
        avg = total / Decimal(len(ordered))
        base = avg / (ONE + avg)
        if recent_avg < prior_avg:
            factor = base * recent_avg / prior_avg
            return CompetenceAssessment(DECAYING, min(ONE, max(ZERO, factor)))
        return CompetenceAssessment(COMPETENT, min(ONE, max(ZERO, base)))
