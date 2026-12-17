from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal as D

import pytest

from forex_ai.learning.steward_replay import (
    MaturedOutcome,
    PinnedExposure,
    PinnedSnapshot,
    compare_steward_chronology,
    compare_steward_selection,
)
from forex_ai.risk.portfolio_arbiter import (
    ActivePortfolioExposure,
    PortfolioArbiterPolicy,
    PortfolioCandidate,
)
from forex_ai.strategy.contracts import fingerprint

NOW = datetime(2026, 1, 1, tzinfo=UTC)
POOL = tuple(PortfolioCandidate(k, "XAUUSD", "BUY", k, D(10), NOW, score=D(score))
             for k, score in (("alpha", 51), ("beta", 49)))
POLICY = PortfolioArbiterPolicy(1, D(100), D(100), symbol_correlation_groups={"XAUUSD": "METALS"})
BASE = MaturedOutcome("SHADOW", "BOT_ONLY", NOW + timedelta(minutes=1), D(-3), "USD", True)


def replay(**kwargs):
    params = {"candidates": POOL, "exposures": (), "policy": POLICY, "decision_at": NOW,
                  "as_of": NOW + timedelta(hours=1), "deltas": {"beta": D(5)}, "demoted": frozenset(),
                  "outcomes": {"alpha": BASE, "beta": replace(BASE, net_after_costs=D(2))}}
    return compare_steward_selection(**{**params, **kwargs})


def test_changed_vs_noop_and_full_slot():
    changed = replay()
    assert changed["baseline"] == ["alpha"] and changed["steward"] == ["beta"]
    assert changed["net_delta"] == "5" and changed["evidence"] == "SHADOW"
    assert changed["activation_allowed"] is False
    assert replay(candidates=tuple(reversed(POOL))) == changed
    assert replay(deltas={}, demoted=frozenset({"alpha"}))["added"] == ["beta"]
    assert replay(deltas={})["reason"] == "SAME_SELECTION"
    full = replay(exposures=(ActivePortfolioExposure("held", "XAUUSD", "BUY", D(10)),))
    assert full["reason"] == "FULL_SLOT" and full["net_delta"] is None


@pytest.mark.parametrize("change", [
    {"actor": "MANUAL_PARTIAL"}, {"actor": "UNKNOWN"}, {"actor": "MIXED"},
    {"source": "REAL"}, {"currency": "EUR"}, {"net_after_costs": D("NaN")},
    {"known_at": NOW}, {"known_at": NOW + timedelta(days=1)}, {"executable": False},
])
def test_incomparable_outcomes_do_not_create_profit(change):
    result = replay(outcomes={"alpha": BASE, "beta": replace(BASE, **change)})
    assert result["net_delta"] is None and result["evidence"] == "INSUFFICIENT"


def test_missing_and_loss_and_flat():
    assert replay(outcomes={})["net_delta"] is None
    assert replay(outcomes={"alpha": BASE, "beta": BASE})["effect"] == "FLAT"
    assert replay(outcomes={"alpha": BASE, "beta": replace(BASE, net_after_costs=D(-4))})["effect"] == "LOSS"


@pytest.mark.parametrize("change", [
    {"deltas": {"beta": D(16)}}, {"deltas": {"beta": D("NaN")}},
    {"candidates": POOL + POOL}, {"demoted": frozenset({"bogus"})},
    {"decision_at": NOW - timedelta(seconds=1)},
])
def test_invalid_pair_fails_closed(change):
    with pytest.raises(ValueError):
        replay(**change)


def test_opposing_near_tie_retains_conflict_stand_aside():
    report = replay(candidates=(POOL[0], replace(POOL[1], side="SELL")), deltas={})
    assert report["baseline"] == report["steward"] == []
    assert report["baseline_rejections"]["alpha"][0] == "CONFLICT_STAND_ASIDE"


AS_OF = NOW + timedelta(hours=1)


def cand(cid, *, score=50, expires=None):
    return PortfolioCandidate(cid, "XAUUSD", "BUY", cid, D(10), NOW,
                              expires_at_utc=expires, score=D(score))


def snap(decision_id, at, candidates=(), *, policy=POLICY, **kw):
    params = {"exposures": (), "deltas": {}, "demoted": frozenset(), "outcomes": {}}
    params.update(kw)
    return PinnedSnapshot(decision_id, "rev-1", "acct-1", policy, at,
                          tuple(candidates), **params)


def test_chronology_reports_changed_missed_noop_denial_and_matured_net():
    s1 = snap("d1", NOW, POOL, deltas={"beta": D(5)},
              outcomes={"alpha": BASE, "beta": replace(BASE, net_after_costs=D(2))})
    s2 = snap("d2", NOW + timedelta(minutes=1), (cand("gamma"),),
              demoted=frozenset({"gamma"}))
    held = PinnedExposure(ActivePortfolioExposure("held", "XAUUSD", "BUY", D(10)), "OPEN")
    s3 = snap("d3", NOW + timedelta(minutes=2), (cand("delta"),), exposures=(held,))
    s4 = snap("d4", NOW + timedelta(minutes=3), (cand("epsilon"),),
              outcomes={"epsilon": replace(BASE, known_at=NOW + timedelta(minutes=4),
                                           net_after_costs=D(999))})
    report = compare_steward_chronology((s1, s2, s3, s4), as_of=AS_OF)
    assert report["scope"] == "PAIRED_CHRONOLOGICAL_SAME_STATE"
    assert report["same_state_not_path_pnl"] is True
    assert report["path_pnl"] is None
    assert report["simulated_fills"] is False
    assert report["activation_allowed"] is False
    assert [s["decision_id"] for s in report["steps"]] == ["d1", "d2", "d3", "d4"]
    assert report["changed_winners"] == [
        {"decision_id": "d1", "baseline": ["alpha"], "steward": ["beta"],
         "removed": ["alpha"], "added": ["beta"],
         "lost": 0, "gained": 0, "replacements": 1}
    ]
    assert report["missed_slots"] == [{"decision_id": "d2", "baseline": ["gamma"]}]
    assert [(row["decision_id"], row["lost"]) for row in report["lost_slots"]] == [("d2", 1)]
    assert report["no_ops"] == [
        {"decision_id": "d3", "reason": "FULL_SLOT"},
        {"decision_id": "d4", "reason": "SAME_SELECTION"},
    ]
    assert report["denials"]["baseline"]["MAX_ACTIVE_ORDERS"] == 2
    assert report["denials"]["steward"]["MAX_ACTIVE_ORDERS"] == 2
    assert report["matured_net"] == {"SHADOW": {"USD": "5"}}
    assert report["matured_complete"] is False
    assert (report["net_delta"], report["evidence"], report["currency"], report["effect"]) == (
        None, "INSUFFICIENT", None, None)
    assert report["insufficient"] == ["d2"]
    assert report["steps"][2]["expired_exposures"] == []
    assert report["steps"][2]["active_exposures"] == ["held"]
    assert "account_id" not in report
    assert report["account_fingerprint"] == fingerprint({"account_id": "acct-1"})


def test_exposure_ttl_reevaluated_each_step_and_candidate_ttl_denied():
    held = ActivePortfolioExposure("pending", "XAUUSD", "BUY", D(10))
    expiry = NOW + timedelta(minutes=10)
    pending = PinnedExposure(held, "PENDING", expiry)
    first = snap("d1", NOW, (cand("c1"),), exposures=(pending,))
    second = snap("d2", NOW + timedelta(minutes=5), (cand("c2"),), exposures=(pending,))
    third = snap("d3", expiry, (cand("c3"),), exposures=(pending,))
    expired_candidate = snap("d4", expiry + timedelta(minutes=1),
                             (cand("c4", expires=expiry + timedelta(minutes=1)),))
    report = compare_steward_chronology((first, second, third, expired_candidate), as_of=AS_OF)
    assert [step["reason"] for step in report["steps"]] == [
        "FULL_SLOT", "FULL_SLOT", "SAME_SELECTION", "NO_ADMISSION"]
    assert report["steps"][2]["expired_exposures"] == ["pending"]
    assert report["steps"][2]["active_exposures"] == []
    assert report["steps"][0]["expired_exposures"] == []
    assert report["steps"][3]["baseline_rejections"]["c4"] == ("CANDIDATE_EXPIRED",)
    assert report["denials"]["baseline"]["CANDIDATE_EXPIRED"] == 1


def test_no_simulated_fills_or_cross_snapshot_state_reuse():
    s1 = snap("d1", NOW, POOL, deltas={"beta": D(5)},
              outcomes={"alpha": BASE, "beta": replace(BASE, net_after_costs=D(2))})
    s2 = snap("d2", NOW + timedelta(minutes=1), (cand("gamma"),),
              outcomes={"gamma": replace(BASE, known_at=NOW + timedelta(minutes=2),
                                         net_after_costs=D(100))})
    report = compare_steward_chronology((s1, s2), as_of=AS_OF)
    assert report["steps"][0]["steward"] == ["beta"]
    assert report["steps"][1]["baseline"] == report["steps"][1]["steward"] == ["gamma"]
    assert report["steps"][1]["reason"] == "SAME_SELECTION"
    assert report["steps"][1]["active_exposures"] == []
    assert report["no_ops"] == [{"decision_id": "d2", "reason": "SAME_SELECTION"}]
    assert report["net_delta"] == "5" and report["matured_net"] == {"SHADOW": {"USD": "5"}}
    assert report["matured_complete"] is True


def test_matured_sources_and_currencies_stay_separated():
    s1 = snap("d1", NOW, POOL, deltas={"beta": D(5)},
              outcomes={"alpha": BASE, "beta": replace(BASE, net_after_costs=D(2))})
    pool2 = (cand("alpha2", score=51), cand("beta2", score=49))
    real = replace(BASE, source="REAL", currency="EUR", known_at=NOW + timedelta(minutes=2))
    s2 = snap("d2", NOW + timedelta(minutes=1), pool2, deltas={"beta2": D(5)},
              outcomes={"alpha2": real, "beta2": replace(real, net_after_costs=D(4))})
    report = compare_steward_chronology((s1, s2), as_of=AS_OF)
    assert report["matured_net"] == {"REAL": {"EUR": "7"}, "SHADOW": {"USD": "5"}}
    assert report["matured_complete"] is True
    assert report["net_delta"] is None and report["evidence"] == "MIXED"
    assert report["currency"] is None and report["effect"] is None


def test_known_at_and_provenance_insufficient_steps_not_counted():
    s1 = snap("d1", NOW, POOL, deltas={"beta": D(5)},
              outcomes={"alpha": BASE, "beta": replace(BASE, known_at=NOW)})
    pool2 = (cand("alpha2", score=51), cand("beta2", score=49))
    real = replace(BASE, source="REAL", known_at=NOW + timedelta(minutes=2))
    s2 = snap("d2", NOW + timedelta(minutes=1), pool2, deltas={"beta2": D(5)},
              outcomes={"alpha2": real, "beta2": replace(real, net_after_costs=D(2))})
    pool3 = (cand("alpha3", score=51), cand("beta3", score=49))
    mixed = replace(BASE, known_at=NOW + timedelta(minutes=3))
    s3 = snap("d3", NOW + timedelta(minutes=2), pool3, deltas={"beta3": D(5)},
              outcomes={"alpha3": replace(mixed, source="REAL"),
                        "beta3": replace(mixed, net_after_costs=D(2))})
    report = compare_steward_chronology((s1, s2, s3), as_of=AS_OF)
    assert report["insufficient"] == ["d1", "d3"]
    assert report["matured_net"] == {"REAL": {"USD": "5"}}
    assert report["matured_complete"] is False
    assert report["net_delta"] is None and report["effect"] is None
    assert report["evidence"] == "INSUFFICIENT"


def test_open_exposure_never_expires_by_ttl_but_pending_does():
    exp = ActivePortfolioExposure("open", "XAUUSD", "BUY", D(10))
    pinned = PinnedExposure(exp, "OPEN", NOW - timedelta(minutes=1))
    report = compare_steward_chronology(
        (snap("d1", NOW, (cand("c1"),), exposures=(pinned,)),), as_of=AS_OF)
    assert report["steps"][0]["reason"] == "FULL_SLOT"
    assert report["steps"][0]["active_exposures"] == ["open"]
    assert report["steps"][0]["expired_exposures"] == []


def test_multi_slot_loss_is_not_changed_winner_and_replacement_is():
    policy = replace(POLICY, max_active_orders=2)
    pool1 = (cand("a1", score=60), cand("b1", score=50))
    loss = snap("loss", NOW, pool1, policy=policy, demoted=frozenset({"b1"}))
    pool2 = (cand("a2", score=60), cand("b2", score=50), cand("c2", score=40))
    swap = snap("swap", NOW + timedelta(minutes=1), pool2, policy=policy,
                deltas={"c2": D(15)})
    report = compare_steward_chronology((loss, swap), as_of=AS_OF)
    assert [(s["decision_id"], s["replacements"], s["lost"], s["gained"])
            for s in report["steps"]] == [("loss", 0, 1, 0), ("swap", 1, 0, 0)]
    assert [row["decision_id"] for row in report["changed_winners"]] == ["swap"]
    assert [row["decision_id"] for row in report["lost_slots"]] == ["loss"]
    assert report["missed_slots"] == []


def test_chronology_validates_pinned_scope_ids_and_clocks():
    first = snap("d1", NOW, (cand("c1"),))
    second = snap("d2", NOW + timedelta(minutes=1), (cand("c2"),))
    assert compare_steward_chronology((first, second), as_of=AS_OF)["changed_winners"] == []
    cases = [
        ((first, replace(second, revision="rev-2")), "REVISION_MISMATCH"),
        ((first, replace(second, account_id="acct-2")), "ACCOUNT_MISMATCH"),
        ((first, replace(second, policy=replace(POLICY, max_active_orders=2))), "POLICY_MISMATCH"),
        ((first, replace(second, decision_id="d1")), "DUPLICATE_DECISION_ID"),
        ((first, replace(second, candidates=(cand("c1"),))), "DUPLICATE_CANDIDATE_ID"),
        ((first, replace(second, decision_at=NOW)), "INVALID_DECISION_CLOCK"),
        ((second, first), "INVALID_DECISION_CLOCK"),
        ((replace(first, decision_at=datetime(2026, 1, 1)),), "INVALID_DECISION_CLOCK"),
        ((replace(first, decision_id=" "),), "MISSING_DECISION_ID"),
    ]
    for snapshots, code in cases:
        with pytest.raises(ValueError, match=code):
            compare_steward_chronology(snapshots, as_of=AS_OF)
    with pytest.raises(ValueError, match="EMPTY_REPLAY"):
        compare_steward_chronology((), as_of=AS_OF)
    with pytest.raises(ValueError, match="INVALID_DECISION_CLOCK"):
        compare_steward_chronology((first,), as_of=datetime(2026, 1, 1))
    with pytest.raises(ValueError, match="INVALID_DECISION_CLOCK"):
        compare_steward_chronology((first,), as_of=NOW - timedelta(seconds=1))
    with pytest.raises(ValueError, match="DUPLICATE_CANDIDATE_ID"):
        compare_steward_chronology((snap("d1", NOW, (cand("c1"), cand("c1"))),), as_of=AS_OF)


def test_exposure_validation_and_duplicate_ids_fail_closed():
    exp = ActivePortfolioExposure("held", "XAUUSD", "BUY", D(10))
    good = PinnedExposure(exp, "PENDING", NOW + timedelta(minutes=1))
    ok = snap("d1", NOW, (cand("c1"),), exposures=(good,))
    assert compare_steward_chronology((ok,), as_of=AS_OF)["steps"][0]["reason"] == "FULL_SLOT"
    for exposure, code in [
        (replace(good, state="FILLED"), "INVALID_EXPOSURE_STATE"),
        (replace(good, expires_at_utc=datetime(2026, 1, 1)), "INVALID_EXPOSURE_TTL"),
    ]:
        with pytest.raises(ValueError, match=code):
            compare_steward_chronology(
                (snap("d1", NOW, (cand("c1"),), exposures=(exposure,)),), as_of=AS_OF)
    with pytest.raises(ValueError, match="DUPLICATE_RECEIPT"):
        compare_steward_chronology(
            (snap("d1", NOW, (cand("c1"),), exposures=(good, PinnedExposure(exp, "OPEN"))),),
            as_of=AS_OF)
