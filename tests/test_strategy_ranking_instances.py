"""Ranking scope and per-instance shadow statistics (RANK-01)."""
from __future__ import annotations

from datetime import timedelta

from forex_ai.dashboard.strategy_ranking import RankingPolicy, read_strategy_ranking
from forex_ai.journal.db import initialize
from forex_ai.journal.missed_tracker import (
    MissedSetupStatus, MissedSetupTracker, update_missed_setup,
)
from forex_ai.strategy.contracts import CandidateEnvelope
from test_strategy_ranking import A, ACCOUNT, ACCOUNT_FINGERPRINT, NOW
from test_strategy_ranking_session import reset


def add_instance(db, key, instance, pnl, *, generated=None, known=None, sid=A):
    candidate = CandidateEnvelope(
        key, key, sid, "1", "XAUUSDm", "BUY", 2000, 1999, 2002,
        NOW - timedelta(hours=1), 1, NOW + timedelta(hours=1), "e", "m")
    setup = MissedSetupTracker(db).register_missed_candidate(
        candidate, "ALL_MODES_SHADOW",
        metadata={"ranking_eligible": True, "account_currency": "USD",
                  "account_identity_fingerprint": ACCOUNT_FINGERPRINT,
                  "instance_id": instance})
    setup.status = MissedSetupStatus.TP_HIT
    setup.pnl_net = pnl
    setup.realized_r = None
    setup.closed_at_utc = known or (NOW - timedelta(seconds=1))
    setup.outcome_known_at_utc = known or (NOW - timedelta(seconds=1))
    if generated is not None:
        setup.generated_at_utc = generated
    setup.payload["sizing"] = {"feasible": True}
    update_missed_setup(db, setup)
    if generated is not None:
        from forex_ai.journal.db import session
        with session(db) as con:
            con.execute(
                "UPDATE missed_setups_v1 SET generated_at_utc=? WHERE candidate_id=?",
                (generated.isoformat(), setup.candidate_id))
    return setup


def test_session_scope_keeps_history_older_than_24h(tmp_path):
    db = tmp_path / "scope.db"
    initialize(db)
    add_instance(db, "old", "gold-a", 10,
                 generated=NOW - timedelta(hours=30), known=NOW - timedelta(hours=29))

    whole = read_strategy_ranking(db, account=ACCOUNT, now=NOW)
    assert whole["history_scope"] == "SESSION"
    assert whole["effective_start_at"] is None
    row = next(r for r in whole["strategies"] if r["strategy_id"] == A)
    assert row["net_pnl"] == 10 and row["closed"] == 1

    windowed = read_strategy_ranking(
        db, account=ACCOUNT, now=NOW,
        policy=RankingPolicy(history_scope="WINDOW"))
    assert windowed["history_scope"] == "WINDOW"
    assert windowed["effective_start_at"] is not None
    wrow = next(r for r in windowed["strategies"] if r["strategy_id"] == A)
    assert wrow["closed"] == 0 and wrow["net_pnl"] is None


def test_instance_statistics_are_separate_from_strategy_aggregate(tmp_path):
    db = tmp_path / "instances.db"
    initialize(db)
    add_instance(db, "a1", "gold-1", 5)
    add_instance(db, "a2", "gold-1", -2)
    add_instance(db, "b1", "gold-2", 7)

    result = read_strategy_ranking(db, account=ACCOUNT, now=NOW)
    assert result["instance_statistics_available"] is True
    aggregate = next(r for r in result["strategies"] if r["strategy_id"] == A)
    assert aggregate["closed"] == 3 and aggregate["net_pnl"] == 10
    instances = {row["instance_id"]: row for row in result["instances"]}
    assert instances["gold-1"]["closed"] == 2
    assert instances["gold-1"]["net_pnl"] == 3
    assert instances["gold-1"]["wins"] == 1 and instances["gold-1"]["losses"] == 1
    assert instances["gold-2"]["closed"] == 1 and instances["gold-2"]["net_pnl"] == 7
    assert instances["gold-2"]["rank"] == 1 and instances["gold-1"]["rank"] == 2


def test_session_reset_is_respected_but_all_retained_ignores_it(tmp_path):
    db = tmp_path / "reset.db"
    initialize(db)
    boundary = NOW - timedelta(minutes=30)
    add_instance(db, "old", "gold-1", 100,
                 generated=boundary - timedelta(seconds=1),
                 known=boundary + timedelta(seconds=1))
    add_instance(db, "new", "gold-1", 3,
                 generated=boundary + timedelta(seconds=1),
                 known=boundary + timedelta(seconds=2))
    reset(db, boundary)

    session = read_strategy_ranking(db, account=ACCOUNT, now=NOW)
    srow = next(r for r in session["strategies"] if r["strategy_id"] == A)
    assert srow["net_pnl"] == 3 and srow["closed"] == 1
    assert session["effective_start_at"] == boundary.isoformat()

    retained = read_strategy_ranking(
        db, account=ACCOUNT, now=NOW,
        policy=RankingPolicy(history_scope="ALL_RETAINED"))
    rrow = next(r for r in retained["strategies"] if r["strategy_id"] == A)
    assert rrow["net_pnl"] == 103 and rrow["closed"] == 2
    assert retained["effective_start_at"] is None
