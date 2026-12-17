"""ACS offline competence tests: net edge, decay, fail-closed."""
from __future__ import annotations

import inspect
from dataclasses import FrozenInstanceError, fields, is_dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal as D

import pytest

from forex_ai.risk.acs_competence import (
    COMPETENT,
    DECAYING,
    NO_EDGE,
    UNKNOWN,
    CompetenceAssessment,
    NetObservation,
    assess_competence,
)

AS_OF = datetime(2026, 12, 17, 12, 0, tzinfo=UTC)
WINDOW = timedelta(days=10)
SCOPE = "acct-1:broker-a:USD"


def obs(at, cluster="k0", net_r=D("1"), scope=SCOPE):
    return NetObservation(scope, cluster, at, net_r)


def assess(evidence, **overrides):
    params = dict(scope=SCOPE, as_of=AS_OF, min_clusters=4, window=WINDOW)
    params.update(overrides)
    return assess_competence(evidence, **params)


def series(values, end=None, gap=timedelta(hours=1), scope=SCOPE):
    end = AS_OF if end is None else end
    start = end - gap * (len(values) - 1)
    return [
        obs(start + gap * idx, f"k{idx:02d}", D(value), scope)
        for idx, value in enumerate(values)
    ]


def test_api_is_typed_frozen_and_keyword_only():
    assert is_dataclass(NetObservation) and is_dataclass(CompetenceAssessment)
    assert tuple(f.name for f in fields(NetObservation)) == (
        "scope",
        "cluster_id",
        "observed_at",
        "net_r",
    )
    assert tuple(f.name for f in fields(CompetenceAssessment)) == ("state", "factor")
    sig = inspect.signature(assess_competence)
    assert list(sig.parameters) == ["evidence", "scope", "as_of", "min_clusters", "window"]
    for name in ("scope", "as_of", "min_clusters", "window"):
        assert sig.parameters[name].kind is inspect.Parameter.KEYWORD_ONLY
        assert sig.parameters[name].default is inspect.Parameter.empty
    item = obs(AS_OF, "k1", D("1"))
    with pytest.raises(FrozenInstanceError):
        item.net_r = D("2")  # type: ignore[misc]
    result = assess(series(["1", "1", "1", "1"]))
    assert isinstance(result.state, str) and isinstance(result.factor, D)
    assert D("0") <= result.factor <= D("1")
    assert not hasattr(result, "activation_allowed")
    with pytest.raises(FrozenInstanceError):
        result.factor = D("0")  # type: ignore[misc]


def test_unknown_and_invalid_inputs_fail_closed_to_zero():
    cases = [
        assess([]),
        assess(series(["1", "1", "1"]), min_clusters=4),
        assess(series(["1", "1", "1", "1"]), scope="other"),
        assess([obs(AS_OF, "k1", D("1"))], min_clusters=1),
        assess(series(["1", "1", "1", "1"]), min_clusters=0),
        assess(series(["1", "1", "1", "1"]), min_clusters=True),
        assess(series(["1", "1", "1", "1"]), window=timedelta(0)),
        assess(series(["1", "1", "1", "1"]), as_of=datetime(2026, 12, 17, 12, 0)),
        assess([obs(AS_OF, "k1", 1), obs(AS_OF, "k2", D("1")), obs(AS_OF, "k3", D("1")), obs(AS_OF, "k4", D("1"))]),
        assess([obs(AS_OF, "k1", D("NaN")), obs(AS_OF, "k2", D("1")), obs(AS_OF, "k3", D("1")), obs(AS_OF, "k4", D("1"))]),
        assess([obs(datetime(2026, 12, 17, 12, 0), "k1", D("1")), obs(AS_OF, "k2", D("1")), obs(AS_OF, "k3", D("1")), obs(AS_OF, "k4", D("1"))]),
    ]
    for result in cases:
        assert result == CompetenceAssessment(UNKNOWN, D("0"))


def test_scope_stale_future_and_duplicate_clusters_fail_closed():
    good = series(["1", "1", "1", "1"])
    stale = [obs(AS_OF - WINDOW - timedelta(seconds=1), "old", D("1"))] + good[:3]
    future = good[:3] + [obs(AS_OF + timedelta(seconds=1), "future", D("1"))]
    wrong = good[:3] + [obs(AS_OF, "k4", D("1"), scope="acct-2")]
    duplicate = good[:3] + [obs(AS_OF, "k00", D("-1"))]
    duplicate_same = good[:3] + [obs(AS_OF, "k00", D("1"))]
    for result in (assess(stale), assess(future), assess(wrong), assess(duplicate), assess(duplicate_same)):
        assert result == CompetenceAssessment(UNKNOWN, D("0"))


def test_window_and_as_of_boundaries_are_inclusive_and_never_mutate_input():
    rows = [
        obs(AS_OF - WINDOW, "k1", D("0.5")),
        obs(AS_OF - timedelta(hours=1), "k2", D("1")),
        obs(AS_OF, "k3", D("1")),
        obs(AS_OF - timedelta(hours=2), "k4", D("0.5")),
    ]
    before = list(rows)
    result = assess(rows)
    assert rows == before
    assert result.state == COMPETENT and result.factor > 0
    assert assess(reversed(rows)) == result
    assert assess(tuple(rows)) == result
    assert assess(iter(rows)) == result


def test_equal_losses_and_wins_have_no_edge_and_never_promote_authority():
    result = assess(series(["1", "1", "1", "1", "-1", "-1", "-1", "-1"]))
    assert result == CompetenceAssessment(NO_EDGE, D("0"))
    losses = assess(series(["-1", "-1", "-1", "-1"]))
    assert losses == CompetenceAssessment(NO_EDGE, D("0"))
    assert result.state != "ACTIVE" and result.factor <= 0


def test_losing_cluster_or_recent_decay_cannot_increase_factor():
    stable = assess(series(["1", "1", "1", "1"]))
    assert stable.state == COMPETENT
    assert D("0") < stable.factor < D("1")
    with_loss = assess(series(["1", "1", "1", "1", "-1"]))
    assert D("0") <= with_loss.factor <= stable.factor
    worsening = assess(
        [obs(AS_OF - timedelta(days=3), f"p{i}", D("2")) for i in range(2)]
        + [obs(AS_OF - timedelta(hours=2 - i), f"r{i}", D("0.25")) for i in range(2)]
    )
    assert worsening.state == DECAYING
    assert D("0") < worsening.factor < stable.factor
    fading = assess(series(["2", "2", "2", "-0.1", "-0.1", "-0.1"]))
    assert fading.state == DECAYING and fading.factor == D("0")
    improved = assess(
        [obs(AS_OF - timedelta(days=2), f"p{i}", D("1")) for i in range(2)]
        + [obs(AS_OF - timedelta(hours=2 - i), f"r{i}", D("3")) for i in range(2)]
    )
    assert improved == assess(series(["2", "2", "2", "2"]))
    assert improved.factor <= D("1")


def test_prior_history_ordering_uses_chronology_not_cluster_labels():
    early_good = [obs(AS_OF - timedelta(hours=4 - i), f"z{i}", D("1")) for i in range(2)]
    late_bad = [obs(AS_OF - timedelta(hours=1 - i), f"a{i}", D("0.1")) for i in range(2)]
    rows = list(reversed(early_good + late_bad))
    result = assess(rows)
    assert result.state == DECAYING
    assert assess(rows) == result
