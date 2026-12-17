"""ACS-03 maturity assessment tests — scoped, causal, anti-rejuvenation."""

from dataclasses import FrozenInstanceError
from datetime import datetime, timedelta, timezone

import pytest

from forex_ai.risk.acs_maturity import MaturityObservation, assess_maturity

UTC = timezone.utc
AS_OF = datetime(2026, 12, 17, 12, 0, tzinfo=UTC)
INCEPTION = datetime(2026, 12, 1, tzinfo=UTC)
SCOPE = "acct-1:broker-a:USD"


def obs(at, cycle, cluster, outcome="win", scope=SCOPE):
    return MaturityObservation(
        scope=scope, observed_at=at, cycle_id=cycle, cluster_id=cluster, outcome=outcome
    )


def assess(observations, **overrides):
    params = dict(
        scope=SCOPE,
        as_of=AS_OF,
        min_distinct_cycles=2,
        min_independent_clusters=2,
        expiry=timedelta(days=2),
        inception_at=INCEPTION,
    )
    params.update(overrides)
    return assess_maturity(observations, **params)


def test_thresholds_are_explicit_and_validated():
    with pytest.raises(TypeError):
        assess_maturity([], scope=SCOPE, as_of=AS_OF, expiry=timedelta(days=2))
    for field in ("min_distinct_cycles", "min_independent_clusters"):
        with pytest.raises(ValueError):
            assess([], **{field: 0})
        with pytest.raises(ValueError):
            assess([], **{field: True})
    with pytest.raises(ValueError):
        assess([], expiry=timedelta(0))
    with pytest.raises(ValueError):
        assess_maturity(
            [],
            scope="",
            as_of=AS_OF,
            min_distinct_cycles=1,
            min_independent_clusters=1,
            expiry=timedelta(days=1),
        )
    with pytest.raises(ValueError):
        assess([], as_of=datetime(2026, 12, 17, 12, 0))
    with pytest.raises(ValueError):
        assess([], inception_at=AS_OF + timedelta(seconds=1))


def test_unknown_inception_cannot_establish_early_even_with_few_cycles():
    result = assess([obs(AS_OF - timedelta(hours=1), "c1", "k1")], inception_at=None)
    assert result.early is False
    assert result.verified is False
    assert result.inception_known is False
    assert result.eligible_cycles == 1
    assert "INCEPTION_UNKNOWN" in result.reason_codes


def test_known_inception_below_thresholds_is_verified_early():
    rows = [
        obs(AS_OF - timedelta(hours=2), "c1", "k1"),
        obs(AS_OF - timedelta(hours=1), "c2", "k1"),
    ]
    result = assess(rows)
    assert result.early is True
    assert result.verified is True
    assert result.mature is False
    assert result.inception_known is True
    assert result.eligible_cycles == 2
    assert result.eligible_clusters == 1
    assert "BELOW_EARLY_TRANSITION_THRESHOLDS" in result.reason_codes


def test_duplicate_opportunity_cluster_counts_once_across_cycles():
    rows = [
        obs(AS_OF - timedelta(hours=4), "c1", "cluster-x"),
        obs(AS_OF - timedelta(hours=3), "c2", "cluster-x"),
        obs(AS_OF - timedelta(hours=2), "c3", "cluster-x"),
        obs(AS_OF - timedelta(hours=1), "c4", "cluster-x"),
    ]
    result = assess(rows, min_distinct_cycles=3, min_independent_clusters=2)
    assert result.early is True
    assert result.verified is True
    assert result.eligible_cycles == 4
    assert result.eligible_clusters == 1
    assert result.mature is False

    duplicate = assess(
        rows + [obs(AS_OF - timedelta(hours=1), "c4", "cluster-x")],
        min_distinct_cycles=3,
        min_independent_clusters=1,
    )
    assert duplicate.mature is True
    assert duplicate.eligible_count == 4


def test_distinct_cycles_and_clusters_meet_early_transition_thresholds():
    rows = [
        obs(AS_OF - timedelta(hours=3), "c1", "k1"),
        obs(AS_OF - timedelta(hours=2), "c2", "k2", outcome="loss"),
    ]
    result = assess(rows)
    assert result.early is False
    assert result.verified is True
    assert result.mature is True
    assert result.eligible_cycles == 2
    assert result.eligible_clusters == 2
    assert "EARLY_TRANSITION_THRESHOLDS_MET" in result.reason_codes


def test_stale_evidence_is_retained_but_not_eligible_and_never_rejuvenates():
    old = [
        obs(AS_OF - timedelta(days=5), "c1", "k1"),
        obs(AS_OF - timedelta(days=4, hours=23), "c2", "k2"),
    ]
    stale = assess(old)
    assert stale.early is False
    assert stale.verified is False
    assert stale.retained_count == 2
    assert stale.retained_cycles == 2
    assert stale.retained_clusters == 2
    assert stale.eligible_count == 0
    assert stale.eligible_cycles == 0
    assert stale.stale_count == 2
    assert "STALE_EVIDENCE" in stale.reason_codes
    assert "HISTORY_RETAINED_NO_REJUVENATION" in stale.reason_codes

    # Fresh evidence below thresholds does not turn formerly mature history early.
    mixed = assess(old + [obs(AS_OF - timedelta(hours=1), "c3", "k3")])
    assert mixed.early is False
    assert mixed.verified is False
    assert mixed.retained_cycles == 3
    assert mixed.eligible_cycles == 1
    assert mixed.stale_count == 2

    # Fresh evidence meeting thresholds re-verifies maturity, with retained history.
    reverified = assess(
        old
        + [
            obs(AS_OF - timedelta(hours=2), "c3", "k3"),
            obs(AS_OF - timedelta(hours=1), "c4", "k4"),
        ]
    )
    assert reverified.early is False
    assert reverified.verified is True
    assert reverified.retained_cycles == 4
    assert reverified.eligible_cycles == 2
    assert reverified.stale_count == 2


def test_expiry_boundary_is_inclusive_and_as_of_is_not_future():
    rows = [
        obs(AS_OF - timedelta(days=2), "c1", "k1"),
        obs(AS_OF, "c2", "k2"),
    ]
    result = assess(rows)
    assert result.stale_count == 0
    assert result.future_count == 0
    assert result.mature is True


def test_future_look_ahead_is_rejected_and_blocks_unverified_early():
    rows = [
        obs(AS_OF + timedelta(seconds=1), "c1", "k1"),
        obs(AS_OF + timedelta(hours=1), "c2", "k2"),
    ]
    result = assess(rows)
    assert result.early is False
    assert result.verified is False
    assert result.future_count == 2
    assert result.retained_count == 0
    assert result.eligible_count == 0
    assert "LOOK_AHEAD_REJECTED" in result.reason_codes


def test_wrong_scope_is_rejected_without_counting_or_poisoning_valid_scope():
    rows = [
        obs(AS_OF - timedelta(hours=3), "c1", "k1", scope="acct-2:broker-a:USD"),
        obs(AS_OF - timedelta(hours=2), "c1", "k1"),
        obs(AS_OF - timedelta(hours=1), "c2", "k2"),
    ]
    result = assess(rows)
    assert result.wrong_scope_count == 1
    assert "SCOPE_MISMATCH" in result.reason_codes
    assert result.retained_count == 2
    assert result.mature is True


def test_ambiguous_and_conflicting_outcomes_are_rejected():
    rows = [
        obs(AS_OF - timedelta(hours=3), "c1", "k1", outcome="open"),
        obs(AS_OF - timedelta(hours=2), "c2", "k2", outcome=None),
        obs(AS_OF - timedelta(hours=1), "c3", "k3", outcome="win"),
        obs(AS_OF - timedelta(minutes=30), "c3", "k3", outcome="loss"),
    ]
    result = assess(rows, inception_at=None)
    assert result.ambiguous_count == 4
    assert "AMBIGUOUS_OUTCOME" in result.reason_codes
    assert result.retained_count == 0
    assert result.eligible_cycles == 0
    assert result.early is False
    assert result.verified is False

    # Rejected ambiguity cannot establish early even with known inception.
    known = assess(rows)
    assert known.early is False
    assert known.verified is False


def test_out_of_order_observations_are_assessed_chronologically():
    rows = [
        obs(AS_OF - timedelta(hours=1), "c2", "k2", outcome="loss"),
        obs(AS_OF - timedelta(hours=2), "c1", "k1", outcome="win"),
    ]
    result = assess(rows)
    assert result.mature is True
    assert result.eligible_cycles == 2
    assert result.eligible_clusters == 2


def test_observations_are_immutable_and_mapping_inputs_are_not_mutated():
    item = obs(AS_OF - timedelta(hours=1), "c1", "k1")
    with pytest.raises(FrozenInstanceError):
        item.outcome = "loss"  # type: ignore[misc]

    payload = {
        "scope": SCOPE,
        "observed_at": AS_OF - timedelta(hours=1),
        "cycle_id": "c1",
        "cluster_id": "k1",
        "outcome": "breakeven",
    }
    before = dict(payload)
    result = assess([payload], inception_at=None)
    assert payload == before
    assert result.eligible_cycles == 1


def test_without_evidence_known_inception_is_verified_early_but_unknown_is_not():
    known = assess([])
    assert known.early is True
    assert known.verified is True
    assert known.eligible_count == 0
    unknown = assess([], inception_at=None)
    assert unknown.early is False
    assert unknown.verified is False
    assert "INCEPTION_UNKNOWN" in unknown.reason_codes
    assert "INSUFFICIENT_HISTORY" in unknown.reason_codes
