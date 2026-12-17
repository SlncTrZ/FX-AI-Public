from datetime import UTC, datetime, timedelta

import pytest

from forex_ai.journal.db import initialize, session
from forex_ai.journal.missed_tracker import SimulationPolicy
from forex_ai.learning.lesson_selector import select_lessons
from forex_ai.learning.steward_agent import (
    cold_streak_directives,
    load_active_steward_advisory,
    rank,
    run_steward_agent,
    scan_hooks,
)
from forex_ai.learning.steward_attribution import read_outcomes

NOW = datetime(2026, 1, 2, 12, tzinfo=UTC)


def test_disappeared_bucket_deactivates_rank_lesson(tmp_path):
    db = tmp_path / "steward.db"
    initialize(db)
    with session(db) as con:
        con.executemany("INSERT INTO lessons(timestamp,symbol,setup,regime,lesson_type,lesson_text,evidence_json,confidence) "
                        "VALUES (?,'EURUSD','alpha','TREND',?,'old','{}',1)",
                        [(NOW.isoformat(), kind) for kind in ('STEWARD_RANK_LONDON', 'OTHER')])
    assert run_steward_agent(db, now_utc=NOW)["buckets"] == []
    with session(db) as con:
        assert dict(con.execute("SELECT lesson_type,active FROM lessons")) == {'STEWARD_RANK_LONDON': 0, 'OTHER': 1}


def test_cold_streak_survives_snapshot_refresh_and_recovers_from_new_scoped_shadow(tmp_path):
    import json

    db = tmp_path / "cold.db"
    initialize(db)
    standard_policy = SimulationPolicy().policy_hash()
    configs = {"alpha": "fp", "beta": "b", "gamma": "g", "delta": "d"}

    def record(cid, generated, known, r, *, account="account", policy=standard_policy):
        meta = json.dumps({"account_identity_fingerprint": account, "instance_id": "alpha",
                           "strategy_config_fingerprint": "fp", "ranking_eligible": True})
        with session(db) as con:
            con.execute("""INSERT INTO candidate_decisions VALUES(?,'c','alpha','1','fp','EURUSD','BUY',?,?,'e','m',?)
                ON CONFLICT(candidate_id) DO NOTHING""", (cid, generated.isoformat(), known.isoformat(), meta))
            con.execute("""INSERT INTO missed_setups_v1(candidate_id,simulation_policy_hash,strategy_id,
                symbol,side,status,reason,reference_entry,stop_loss,take_profit,realized_r,generated_at_utc,
                expires_at_utc,outcome_known_at_utc,cost_assumptions_json,payload_json)
                VALUES(?,?,'alpha','EURUSD','BUY',?,'tick',1,0,2,?,?,?,?, '{}',?)""",
                (cid, policy, "SL_HIT" if r < 0 else "TP_HIT", r, generated.isoformat(),
                 known.isoformat(), known.isoformat(), meta))

    for i in range(4):
        when = NOW - timedelta(hours=4 - i)
        record(str(i), when, when + timedelta(minutes=1), -1)
    record("0", NOW, NOW, 5, policy="experiment")
    record("future", NOW - timedelta(minutes=1), NOW + timedelta(minutes=30), 10)
    first = run_steward_agent(db, now_utc=NOW, mode="RANKING_ACTIVE")
    assert cold_streak_directives(first, "EURUSDm", "account", configs) == {"alpha"}
    assert not cold_streak_directives(first, "EURUSD", "other", configs)
    assert not cold_streak_directives(first, "EURUSD", "account", {**configs, "alpha": "new"})
    assert not cold_streak_directives(first, "EURUSD", "account", {k: configs[k] for k in ("alpha", "beta", "gamma")})
    assert load_active_steward_advisory(db, NOW + timedelta(hours=6)) is None

    for i in range(5):
        record(f"wrong-{i}", NOW, NOW + timedelta(hours=1), 1, account="other")
        if i < 4:
            record(f"new-{i}", NOW, NOW + timedelta(hours=1), 1)
    later = NOW + timedelta(hours=4)
    second = run_steward_agent(db, now_utc=later, mode="RANKING_ACTIVE")
    assert cold_streak_directives(second, "EURUSD", "account", configs) == {"alpha"}
    record("new-4", later, later + timedelta(hours=1), 1)
    recovered = run_steward_agent(db, now_utc=later + timedelta(hours=2), mode="RANKING_ACTIVE")
    assert not cold_streak_directives(recovered, "EURUSD", "account", configs)


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("generation", ["current", "revoked", "cold_revoked", "cold_current"])
def test_steward_changes_contested_slot(tmp_path, reverse, generation):
    from tests import test_audit_remediation_20261110 as fixture
    from tests.execution_fixture import certified_test_config

    db = tmp_path / "contest.db"
    initialize(db)
    bindings = []
    buckets = []
    for i, sid in enumerate(("supertrend_stochastic", "supertrend_volume")):
        cfg = certified_test_config(
            db,
            sid=sid,
            version="2.0.0",
            symbol="XAUUSD",
            decision_timeframe="M15",
            parameters={
                "decision_timeframe": "M15",
                "p": i + 1,
                "sizing_mode": "risk_budget",
                "proposed_risk_pct": "1",
            },
            instance_id=sid,
            now=fixture.NOW,
        )
        bindings.append(
            fixture.StrategyBinding(
                fixture._make_eval(side="BUY", score=0.95 - i * 0.5),
                cfg,
                fixture.RunMode.TRADE,
            )
        )
        buckets.append(
            {
                "strategy_id": sid,
                "symbol": "XAUUSD",
                "session": "*",
                "regime": "*",
                "total_samples": 8,
                "expectancy": i,
                "clean_win_score": i,
            }
        )
    mode = "RANKING_ACTIVE"
    priority, shadow = scan_hooks(
        {"effective_mode": mode, "buckets": rank(buckets, mode)},
        "XAUUSD",
        "UNKNOWN",
        fixture.NOW,
        {b.config.version.strategy_id for b in bindings},
    )
    engine = fixture.DecisionOrchestrator(
        db_path=db,
        risk_profile=fixture._profile(max_active_orders=1, max_total_pct="2"),
        strategies=tuple(reversed(bindings) if reverse else bindings),
    )
    equity = fixture.D(10000)
    ctx = fixture.RiskContext(
        daily_reference_equity=equity,
        weekly_reference_equity=equity,
        level_reference_equity=equity,
        proposed_correlation_group="METALS_USD",
    )
    checks = []
    evaluated = []
    original_eval = engine._evaluate_strategy

    def record_eval(binding, *args):
        evaluated.append((binding.config.resolved_instance_id, binding.can_trade))
        return original_eval(binding, *args)

    engine._evaluate_strategy = record_eval

    def fence():
        if generation.startswith("cold"):
            assert ("supertrend_stochastic", True) in evaluated
        else:
            assert len(evaluated) == 2
        checks.append(generation)
        return generation in ("current", "cold_current")

    if generation.startswith("cold"):
        priority = None
        def shadow(binding):
            return "COLD_STREAK" if binding.config.resolved_instance_id == "supertrend_stochastic" else None

    decisions = engine.scan(
        fixture._market("XAUUSDm"),
        account=fixture._account(),
        contract=fixture._contract("XAUUSDm"),
        tick=fixture._tick("XAUUSDm"),
        safety=fixture._safety(),
        risk_context=ctx,
        calc_profit=fixture._calc_profit,
        calc_margin=fixture._calc_margin,
        now_utc=fixture.NOW,
        priority_adjustment_for=priority,
        shadow_directive_for=shadow,
        steward_generation_check=fence,
    )
    assert [
        d.instance_id for d in decisions if d.risk_result and d.risk_result.approved
    ] == (["supertrend_volume"] if generation in ("current", "cold_current") else ["supertrend_stochastic"])
    assert checks == [generation]
    if generation.endswith("revoked"):
        with session(db) as con:
            assert not con.execute(
                "SELECT 1 FROM audit_events WHERE event_type='STEWARD_INTERVENTION'"
            ).fetchone()


@pytest.mark.parametrize("count,quota", [(3, 0), (4, 1), (8, 2)])
def test_quota(count, quota):
    rows = [
        {
            "symbol": "EURUSD",
            "strategy_id": str(i),
            "regime": "*",
            "session": "*",
            "total_samples": 8,
            "expectancy": -1,
            "clean_win_score": i - count,
        }
        for i in range(count)
    ]
    ranked = rank(rows, "RANKING_ACTIVE")
    assert sum(r["shadow_first"] for r in ranked) == quota
    assert ranked[0]["priority_delta"] == -15 and ranked[-1]["priority_delta"] == 15


def test_real_shadow_and_lessons(tmp_path, monkeypatch):
    monkeypatch.delenv("FOREX_AI_STEWARD_MODE", raising=False)
    db = tmp_path / "journal.db"
    assert read_outcomes(db) == [] and not db.exists()
    initialize(db)
    stamp = NOW.isoformat()
    with session(db) as c:
        c.execute(
            "INSERT INTO audit_events(timestamp_utc,epoch_ms,event_type,source,symbol,payload_json) VALUES(?,0,'D3_REGIME_DECISION','d3','EURUSD','{\"regime\":\"TREND\"}')",
            (stamp,),
        )
        for i in range(5):
            cid = str(i)
            c.execute(
                "INSERT INTO candidate_decisions VALUES(?,'c','alpha','1','','EURUSD','BUY',?,?,'e','m','{}')",
                (cid, stamp, stamp),
            )
            c.execute(
                "INSERT INTO missed_setups_v1(candidate_id,simulation_policy_hash,strategy_id,symbol,side,status,reason,reference_entry,stop_loss,take_profit,realized_r,generated_at_utc,expires_at_utc,cost_assumptions_json,payload_json) VALUES(?,'p','alpha','EURUSD','BUY','TP_HIT','tick',1,0,2,1,?,?,'{}','{}')",
                (cid, stamp, stamp),
            )
        c.execute(
            "INSERT INTO order_intents_v1 VALUES('i','0','k','EURUSD','BUY','1','1','0','2','FILLED',?,NULL,42,'1',NULL,?)",
            (stamp, stamp),
        )
        c.execute(
            "INSERT INTO trade_closures_v1 VALUES('i',?,'SL','sha',NULL,'CLOSED',NULL,?,'-10','{}')",
            (stamp, stamp),
        )
        c.execute(
            "INSERT INTO trades(symbol,mt5_position_id,open_time,payload_json) VALUES('EURUSDm',42,?,'{\"initial_risk_amount\":5}')",
            (stamp,),
        )
    (real,) = [o for o in read_outcomes(db) if o["stream"] == "real"]
    assert (
        real["strategy_id"],
        real["regime"],
        real["session"],
        real["realized_r"],
        real["classification"],
    ) == ("alpha", "TREND", "LONDON", -2, "EXECUTION_OR_NEWS_DRAG")
    initial = run_steward_agent(db, now_utc=NOW)
    assert scan_hooks(initial, "EURUSD", "TREND", NOW, []) == (None, None)
    assert load_active_steward_advisory(db, NOW) == initial
    assert load_active_steward_advisory(db, NOW + timedelta(hours=6)) is None
    with session(db) as c:
        for i in range(5):
            c.execute(
                "INSERT INTO audit_events(timestamp_utc,epoch_ms,event_type,source,entity_id,payload_json) VALUES(?,0,'STEWARD_INTERVENTION','decision_orchestrator',?,'{}')",
                (stamp, str(i)),
            )
    first = run_steward_agent(db, mode="RANKING_ACTIVE", now_utc=NOW)
    assert (
        first["effective_mode"] == "RANKING_ACTIVE"
        and first["counterfactual_net"] == -10
    )
    with session(db) as c:
        original = {r[0] for r in c.execute("SELECT id FROM lessons WHERE active=1")}
    assert len(original) == 2
    second = run_steward_agent(db, mode="RANKING_ACTIVE", now_utc=NOW)
    assert (
        second["effective_mode"] == "SHADOW_ONLY"
        and second["reason"] == "COUNTERFACTUAL_PENALTY_AUTO_FALLBACK"
    )
    assert len(select_lessons(db, symbol="EURUSD")) == 2
    with session(db) as c:
        assert {tuple(r) for r in c.execute("SELECT id,active,superseded_by FROM lessons")} == {
            (lesson_id, 1, None) for lesson_id in original
        }
        assert c.execute("SELECT count(*) FROM counterfactuals_v1").fetchone()[0] == 5
        c.execute("UPDATE missed_setups_v1 SET realized_r=2 WHERE candidate_id='1'")
    run_steward_agent(db, mode="RANKING_ACTIVE", now_utc=NOW)
    with session(db) as c:
        replacements = c.execute("""SELECT old.id,new.id FROM lessons old JOIN lessons new
            ON new.id=old.superseded_by AND new.symbol=old.symbol AND new.setup=old.setup
            AND new.regime=old.regime AND new.lesson_type=old.lesson_type
            WHERE old.active=0 AND new.active=1 AND new.evidence_json<>old.evidence_json""").fetchall()
        assert {old for old, _ in replacements} == original
        assert c.execute("SELECT count(*) FROM lessons").fetchone()[0] == 2 * len(original)


def test_steward_attribution_reads_calendar_snapshot_and_history(tmp_path):
    from forex_ai.macro import calendar_snapshot as snapshot

    db = tmp_path / "forex.db"
    initialize(db)
    cal_file = tmp_path / "market-calendar.json"
    event_time = datetime(2026, 12, 10, 13, 30, tzinfo=UTC)
    snapshot.refresh(
        cal_file,
        event_time - timedelta(minutes=15),
        [{"date": "2026-12-10T08:30:00-05:00", "title": "US CPI m/m", "country": "USD", "impact": "High"}],
    )
    inside = (event_time + timedelta(minutes=2)).isoformat()
    outside = (event_time + timedelta(minutes=20)).isoformat()
    with session(db) as con:
        for cid, ts in (("drag_cid", inside), ("struct_cid", outside)):
            con.execute(
                "INSERT INTO candidate_decisions VALUES(?,'c','alpha','1','','XAUUSDm','BUY',?,?,'e','m','{}')",
                (cid, ts, ts),
            )
            con.execute(
                "INSERT INTO missed_setups_v1(candidate_id,simulation_policy_hash,strategy_id,symbol,side,status,reason,"
                "reference_entry,stop_loss,take_profit,realized_r,pnl_net,generated_at_utc,entered_at_utc,expires_at_utc,"
                "cost_assumptions_json,payload_json) VALUES(?,'p','alpha','XAUUSDm','BUY','SL_HIT','tick',2000,1990,2020,-1,-10,?,?,?,'{}','{}')",
                (cid, ts, ts, ts),
            )
    by_cid = {row["candidate_id"]: row["classification"] for row in read_outcomes(db)}
    assert by_cid == {
        "drag_cid": "EXECUTION_OR_NEWS_DRAG",
        "struct_cid": "STRUCTURAL_LOSS",
    }

    # Even after next week's snapshot replaces market-calendar.json, rolling history preserves attribution.
    next_week_time = datetime(2026, 12, 17, 13, 30, tzinfo=UTC)
    snapshot.refresh(
        cal_file,
        next_week_time - timedelta(minutes=15),
        [{"date": "2026-12-17T08:30:00-05:00", "title": "FOMC Statement", "country": "USD", "impact": "High"}],
    )
    assert {row["candidate_id"]: row["classification"] for row in read_outcomes(db)} == {
        "drag_cid": "EXECUTION_OR_NEWS_DRAG",
        "struct_cid": "STRUCTURAL_LOSS",
    }
