"""Execution Workflow distinguishes signal quality from execution gating.

All evidence is synthetic, read-only queries run against a temporary journal.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json

from forex_ai.dashboard.execution_workflow import read_execution_workflow
from forex_ai.journal.db import initialize, session
from forex_ai.journal.missed_tracker import MissedSetupTracker
from forex_ai.strategy.contracts import CandidateEnvelope
from scripts.check_shadow_worker import inspect_missed_worker

T = datetime(2026, 11, 17, 12, tzinfo=timezone.utc)


def _candidate():
    return CandidateEnvelope(
        candidate_id="blocked-signal", correlation_id="correlation",
        strategy_id="range_liquidity_trap", strategy_version="3.0",
        symbol="XAUUSDc", side="SELL", reference_entry=100.0,
        stop_loss=110.123456, take_profit=90.123456,
        generated_at_utc=T, market_time_msc=int(T.timestamp()*1000),
        expires_at_utc=T+timedelta(hours=1), evidence_hash="e",
        market_snapshot_fingerprint="m",
    )


def _seed(db):
    initialize(db)
    tracker = MissedSetupTracker(db)
    tracker.register_missed_candidate(_candidate(), "PRICE_TICK_ALIGNMENT",
                                      metadata={"account_identity_fingerprint": "acct",
                                                "ranking_eligible": True})
    with session(db) as con:
        con.execute("""INSERT INTO risk_decisions_v1(
            candidate_id,created_at_utc,approved,risk_profile_fingerprint,
            safety_snapshot_fingerprint,expires_at_utc,reason_codes_json,payload_json
        ) VALUES(?,?,?,?,?,?,?,?)""", (
            "blocked-signal", (T+timedelta(seconds=1)).isoformat(), 0,
            "rp", "safety", (T+timedelta(hours=1)).isoformat(),
            json.dumps(["PRICE_TICK_ALIGNMENT"]), "{}",
        ))
    return tracker


def test_risk_rejected_candidate_has_no_signal_shadow_field(tmp_path):
    # SIGNAL SHADOW panel removed 2026-11-19 by owner order: the API must no
    # longer emit the field; the risk gate itself is unchanged.
    db=tmp_path/"journal.db"
    tracker=_seed(db)
    now=T+timedelta(seconds=5)
    before=db.read_bytes()
    projection=read_execution_workflow(db,cohort="acct",now=now)
    assert db.read_bytes()==before, "Dashboard must never mutate journal"
    assert projection["candidate"]["candidate_id"]=="blocked-signal"
    assert projection["stages"][3]["status"]=="blocked"
    assert projection["risk_reasons"]==["PRICE_TICK_ALIGNMENT"]
    assert not projection["send_observed"]
    assert "signal_shadow" not in projection
    assert projection["shadow_replay"]["worker"]=="NO_HEARTBEAT"
    assert projection["shadow_replay"]["cursor_symbols"]==0

    tracker.on_tick("XAUUSDc",bid=100,ask=100.1,time_utc=T+timedelta(seconds=2))
    tracker.on_tick("XAUUSDc",bid=90,ask=90.1,time_utc=T+timedelta(seconds=3))
    resolved=read_execution_workflow(db,cohort="acct",now=now)
    assert resolved["stages"][3]["status"]=="blocked"
    assert "signal_shadow" not in resolved
    assert not resolved["send_observed"]

    # A different bound MT5 account cannot access the historical outcome.
    other=read_execution_workflow(db,cohort="different",now=now)
    assert other["candidate"] is None
    assert "signal_shadow" not in other


def test_unit_path_preflight_detects_existing_worker_failure_without_mutation(tmp_path):
    journal=tmp_path/"data/forex.db"
    journal.parent.mkdir()
    tracker=_seed(journal)
    home=tmp_path/"home";home.mkdir()
    unit=home/"forex-ai-missed-quotes.service"
    script=home/"run_missed_quote_worker.py";script.write_text("print('no run')\n")
    python=home/"bin/python"
    python.parent.mkdir()
    python.touch()
    # Actual production bug: WorkingDirectory points at a nonexistent tree.
    # Systemd units are POSIX; use slash paths even with WindowsPath fixtures.
    unit.write_text(
        f"[Service]\nWorkingDirectory={(home/'apps/current').as_posix()}\n"
        "ExecStart=/usr/bin/env FOREX_AI_EXECUTION_ENABLED=0 "
        f'"{python.as_posix()}" "{script.as_posix()}"\n',
        encoding="utf-8",
    )
    before=(unit.read_bytes(),journal.read_bytes())
    result=inspect_missed_worker(unit_path=unit,db_path=journal,home=home,now=T)
    assert result["status"]=="UNIT_INVALID"
    assert result["working_directory_present"] is False
    assert result["worker_script_present"] is True
    assert result["python_present"] is True
    assert result["shadow_worker"]["worker"]=="NO_HEARTBEAT"
    assert result["candidate_states"]["WAITING_ENTRY"]==1
    assert (unit.read_bytes(),journal.read_bytes())==before



def test_flat_and_release_installer_render_correct_worker_directory(tmp_path):
    from scripts.first_install import _product_root_for_install, _current_alias_for_install, _render_unit_content
    template="""[Service]
WorkingDirectory=%h/apps/forex-ai/current
ExecStart=/usr/bin/env FOREX_AI_EXECUTION_ENABLED=0 %h/.venvs/forex-ai-runtime/bin/python %h/apps/forex-ai/current/scripts/run_missed_quote_worker.py
"""
    python=tmp_path/"venv/bin/python"
    python.parent.mkdir(parents=True)
    python.write_bytes(b"synthetic")
    for app in (tmp_path/"apps/forex-ai", tmp_path/"apps/forex-ai/releases/v0.2.3"):
        product=_product_root_for_install(app)
        current=_current_alias_for_install(app)
        if app.parent.name == "releases":
            assert product == tmp_path/"apps/forex-ai"
            assert current == tmp_path/"apps/forex-ai/current"
        else:
            assert product == tmp_path/"apps"
            assert current == tmp_path/"forex-ai/current"
        for script_name in ("run_missed_quote_worker.py", "run_observation_worker.py"):
            unit_source = template.replace("run_missed_quote_worker.py", script_name)
            rendered=_render_unit_content(unit_source,runtime_python=python,app_current=current)
            assert "WorkingDirectory="+str(current) in rendered
            # ExecStart scripts are rendered with POSIX separators because
            # systemd units target Linux. WindowsPath.__str__ uses backslashes.
            assert current.as_posix()+"/scripts/"+script_name in rendered
            assert str(tmp_path/"apps/current") not in rendered
            assert "%h/apps/forex-ai/current" not in rendered



def test_execution_workflow_reports_audited_broker_price_adjustment_without_rewriting_signal(tmp_path):
    db=tmp_path/"journal.db"
    _seed(db)
    price={
        "changed":True,"step_source":"BROKER_TRADE_TICK_SIZE",
        "tick_size":"0.01","point":"0.001",
        "raw_stop_loss":"110.123456","normalized_stop_loss":"110.13",
        "raw_take_profit":"90.123456","normalized_take_profit":"90.13",
        "raw_executable_entry":"100.001","normalized_executable_entry":"100.00",
    }
    with session(db) as con:
        con.execute(
            "UPDATE risk_decisions_v1 SET payload_json=? WHERE candidate_id=?",
            (json.dumps({"price_normalization":price}),"blocked-signal"),
        )
    projection=read_execution_workflow(db,cohort="acct",now=T+timedelta(seconds=5))
    assert projection["price_normalization"]["changed"] is True
    assert projection["price_normalization"]["tick_size"]=="0.01"
    assert projection["price_normalization"]["raw_stop_loss"]=="110.123456"
    assert projection["price_normalization"]["normalized_stop_loss"]=="110.13"
    assert projection["candidate"]["sl"]==110.123456, "Immutable signal JSON must remain original"

    # Old risk payloads and invalid adjustment data must not invent audit evidence.
    price["raw_stop_loss"]="NaN"
    with session(db) as con:
        con.execute("UPDATE risk_decisions_v1 SET payload_json=? WHERE candidate_id=?",
                    (json.dumps({"price_normalization":price}),"blocked-signal"))
    invalid=read_execution_workflow(db,cohort="acct",now=T+timedelta(seconds=5))
    assert invalid["price_normalization"] is None



def test_observation_worker_health_is_read_only_and_independent_of_shadow(tmp_path):
    db=tmp_path/"advisory-health.db"
    initialize(db)
    now=T+timedelta(seconds=20)
    before=db.read_bytes()
    unknown=read_execution_workflow(db,cohort="acct",now=now)
    assert unknown["observation_worker"]["worker"] == "NO_HEARTBEAT"
    assert db.read_bytes()==before
    with session(db) as con:
        con.execute("""INSERT INTO observation_worker_health_v1(worker,updated_at_utc)
                       VALUES('d3',?)""",((now-timedelta(seconds=5)).isoformat(),))
    recent=read_execution_workflow(db,cohort="acct",now=now)
    assert recent["observation_worker"]["worker"] == "RECENT"
    stale=read_execution_workflow(db,cohort="acct",now=now+timedelta(minutes=2))
    assert stale["observation_worker"]["worker"] == "STALE"
