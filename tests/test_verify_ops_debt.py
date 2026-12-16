import json
from datetime import UTC, datetime, timedelta

from forex_ai.journal.db import initialize, session
from forex_ai.runtime.worker_heartbeat import heartbeat
from forex_ai.strategy.contracts import StrategyConfig, StrategyVersion
from scripts.verify_ops_debt import (
    _DEFAULT_PINS,
    load_pinned_xau,
    main,
    verify_ops_evidence,
)


def _write_active_config(tmp_path, packages, *, skip=()):
    entries = {}
    expected = {}
    params = {"test_marker": "verify_ops_debt"}
    for sid, meta in sorted(packages.items()):
        if sid in skip:
            continue
        entries[sid] = {
            "strategy_type": sid,
            "version": meta["version"],
            "package_fingerprint": meta["pin"],
            "symbols": ["XAUUSD"],
            "parameters": params,
        }
        cfg = StrategyConfig(
            StrategyVersion(sid, meta["version"]),
            params,
            instance_id=sid,
            symbols=("XAUUSD",),
            package_fingerprint=meta["pin"],
            preset_fingerprint=meta["preset_fingerprint"],
        )
        expected[sid] = cfg.fingerprint
    path = tmp_path / "strategy.yaml"
    path.write_text(json.dumps({"schema_version": 4, "strategies": entries}), encoding="utf-8")
    return path, expected


def _seed(tmp_path, packages, hashes=None):
    db = tmp_path / "journal.db"
    initialize(db)
    heartbeat(db, "d3")
    heartbeat(db, "missed")
    now = datetime.now(UTC)
    old = (now - timedelta(hours=30)).isoformat()
    recent = (now - timedelta(minutes=5)).isoformat()
    with session(db) as con:
        rows = []
        scans = []
        for index, sid in enumerate(sorted(packages)):
            cid = f"cand-{index}"
            stamp = (now - timedelta(minutes=index)).isoformat()
            rows.append((
                cid, "corr", sid, "1.0.0", "XAUUSDm", "BUY", stamp,
                recent, "e" * 64, "m" * 64,
                json.dumps({"reference_entry": 3000.0, "stop_loss": 2995.0, "take_profit": 3010.0}),
            ))
            scans.append((
                f"scan-{index}", sid, hashes[sid] if hashes is not None else "h" * 64,
                "XAUUSDm", "M15", stamp, stamp, "shadow", 1, "SETUP_PRODUCED", cid, 0.0,
                json.dumps({"evidence": {"reason_codes": ["SETUP", "XAU_SWING_EXIT"], "values": {}}}),
            ))
        con.executemany(
            """INSERT INTO candidate_decisions(
               candidate_id,correlation_id,strategy_id,strategy_version,symbol,side,
               generated_at_utc,expires_at_utc,evidence_hash,market_snapshot_fingerprint,
               payload_json) VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
            rows,
        )
        con.executemany(
            """INSERT INTO scan_records_v1(
               scan_id,strategy_id,strategy_params_hash,symbol,decision_timeframe,
               closed_bar_time_utc,observed_at_utc,run_mode,has_setup,reason,candidate_id,
               data_age_seconds,payload_json) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            scans,
        )
        con.executemany(
            """INSERT INTO candidate_decisions(
               candidate_id,correlation_id,strategy_id,strategy_version,symbol,side,
               generated_at_utc,expires_at_utc,evidence_hash,market_snapshot_fingerprint,
               payload_json) VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
            [
                ("q1", "corr", "example_package", "1.0.0", "XAUUSDm", "BUY", old, recent, "e", "m", "{}"),
                ("q2", "corr", "example_package", "1.0.0", "XAUUSDm", "BUY", old, recent, "e", "m", "{}"),
            ],
        )
        con.executemany(
            """INSERT INTO d3_requests_queue_v1(
               request_id,candidate_id,dedup_key,evaluation_window,policy_hash,status,
               model_id,prompt_hash,input_hash,enqueued_at_utc,payload_json)
               VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
            [
                ("r1", "q1", "d1", "initial", "p", "QUEUED", "d3:4b", "", "", old, "{}"),
                ("r2", "q2", "d2", "initial", "p", "COMPLETED", "d3:2b", "", "", recent, "{}"),
            ],
        )
    return db


def test_verify_ops_evidence_reports_17_passing_receipts_and_queue_metrics(tmp_path):
    packages, errors = load_pinned_xau()
    assert len(packages) == 17 and errors == []
    config, hashes = _write_active_config(tmp_path, packages)
    db = _seed(tmp_path, packages, hashes)
    report = verify_ops_evidence(db, active_config=config)
    assert report["pins"]["expected_xau_count"] == 17
    assert report["pins"]["xau_count"] == 17
    assert report["pins"]["distinct_pins"] == 17
    assert report["pins"]["distinct_strategy_ids"] == 17
    assert report["pins"]["verified_count"] == 17
    assert report["pins"]["exact_and_verified"] is True
    assert report["pins"]["errors"] == []
    assert report["active_config"] == {
        "supplied": True, "checked": True, "status": "CHECKED", "errors": [],
    }
    assert report["receipts"]["status"] == "PASS"
    assert report["receipts"]["checked"] == 17
    assert report["receipts"]["passed"] == 17
    assert report["receipts"]["sl_limit_passed"] == 17
    assert report["receipts"]["swing_exit_receipts"] == 17
    assert report["receipts"]["bindings_checked"] is True
    assert report["receipts"]["matched_pin_bindings"] == 17
    assert report["receipts"]["not_checked_bindings"] == 0
    assert report["receipts"]["sl_geometry_only"] is True
    assert report["receipts"]["adaptive_tp_marker_only"] is True
    assert report["receipts"]["runtime_verified"] is False
    assert report["verification_limits"]["sl_geometry_only"] is True
    assert report["verification_limits"]["adaptive_tp_marker_only"] is True
    assert report["verification_limits"]["runtime_verified"] is False
    first = report["receipts"]["by_strategy"][0]
    assert first["sl_geometry_only"] is True
    assert first["adaptive_tp_marker_present"] is True
    assert first["sl_under_limit"] is True
    assert first["runtime_verified"] is False
    legacy = report["d3_queue"]["d3_queue_by_model"]["d3:4b"]
    assert legacy["pending"] == 1
    assert legacy["oldest_pending_age_seconds"] >= 30 * 3600 - 5
    assert report["d3_queue"]["worker_liveness"] == "RECENT"
    assert report["overall"] == "PASS"
    # Redacted: no journal path, candidate ids, scan ids or raw payload values.
    rendered = json.dumps(report)
    assert str(tmp_path) not in rendered
    assert "cand-" not in rendered and "scan-" not in rendered
    assert "3000.0" not in rendered
    assert main([
        "--db", str(db),
        "--pins", str(_DEFAULT_PINS),
        "--active-config", str(config),
    ]) == 0


def test_verify_ops_evidence_requires_active_config_bindings_never_not_checked(tmp_path):
    packages, _ = load_pinned_xau()
    db = _seed(tmp_path, packages)
    report = verify_ops_evidence(db)
    assert report["overall"] == "INCOMPLETE"
    assert report["active_config"]["status"] == "NOT_SUPPLIED"
    assert report["active_config"]["checked"] is False
    assert report["receipts"]["status"] == "INCOMPLETE"
    assert report["receipts"]["passed"] == 0
    assert report["receipts"]["bindings_checked"] is False
    assert report["receipts"]["matched_pin_bindings"] == 0
    assert report["receipts"]["not_checked_bindings"] == 17
    assert all(
        item["pin_binding"] == "NOT_CHECKED"
        for item in report["receipts"]["by_strategy"]
    )


def test_verify_ops_evidence_subset_pin_bindings_never_passes(tmp_path):
    packages, _ = load_pinned_xau()
    config, hashes = _write_active_config(tmp_path, packages)
    bad_sid = max(packages)
    hashes[bad_sid] = "0" * 64
    db = _seed(tmp_path, packages, hashes)
    report = verify_ops_evidence(db, active_config=config)
    assert report["overall"] == "FAIL"
    assert report["receipts"]["status"] == "FAIL"
    assert report["receipts"]["passed"] == 16
    assert report["receipts"]["matched_pin_bindings"] == 16
    by_id = {item["strategy_id"]: item for item in report["receipts"]["by_strategy"]}
    assert by_id[bad_sid]["pin_binding"] == "RECEIPT_HASH_MISMATCH"


def test_verify_ops_evidence_exact_17_distinct_pins_required(tmp_path):
    raw = json.loads(_DEFAULT_PINS.read_text(encoding="utf-8"))
    xau_keys = sorted(key for key in raw["packages"] if key.startswith("XAUUSD/"))
    dropped = xau_keys[-1]
    del raw["packages"][dropped]
    subset_pins = tmp_path / "pins-subset.json"
    subset_pins.write_text(json.dumps(raw), encoding="utf-8")
    packages, errors = load_pinned_xau(pins_path=subset_pins)
    assert len(packages) == 16 and errors == []
    config, hashes = _write_active_config(tmp_path, packages)
    db = _seed(tmp_path, packages, hashes)
    report = verify_ops_evidence(db, pins_path=subset_pins, active_config=config)
    assert report["pins"]["xau_count"] == 16
    assert report["pins"]["exact_and_verified"] is False
    assert any(error.startswith("XAU_PIN_COUNT_MISMATCH") for error in report["pins"]["errors"])
    assert report["overall"] == "FAIL"


def test_verify_ops_evidence_missing_receipt_stays_incomplete(tmp_path):
    packages, _ = load_pinned_xau()
    config, hashes = _write_active_config(tmp_path, packages)
    db = _seed(tmp_path, packages, hashes)
    missing_sid = min(packages)
    with session(db) as con:
        con.execute("DELETE FROM scan_records_v1 WHERE strategy_id=?", (missing_sid,))
    report = verify_ops_evidence(db, active_config=config)
    assert report["overall"] == "INCOMPLETE"
    assert report["receipts"]["status"] == "INCOMPLETE"
    assert report["receipts"]["missing"] == [missing_sid]
    assert report["receipts"]["failures"] == []
    assert report["receipts"]["passed"] == 16
    by_id = {item["strategy_id"]: item for item in report["receipts"]["by_strategy"]}
    assert by_id[missing_sid]["status"] == "MISSING_RECEIPT"


def test_verify_ops_separates_sl_geometry_adaptive_tp_marker_and_runtime(tmp_path):
    packages, _ = load_pinned_xau()
    config, hashes = _write_active_config(tmp_path, packages)
    db = _seed(tmp_path, packages, hashes)
    marker_absent = min(packages)
    with session(db) as con:
        con.execute(
            "UPDATE scan_records_v1 SET payload_json=? WHERE strategy_id=?",
            (json.dumps({"evidence": {"reason_codes": ["SETUP"], "values": {}}}), marker_absent),
        )
    report = verify_ops_evidence(db, active_config=config)
    assert report["overall"] == "PASS"
    assert report["receipts"]["swing_exit_receipts"] == 16
    assert report["verification_limits"]["runtime_verified"] is False
    by_id = {item["strategy_id"]: item for item in report["receipts"]["by_strategy"]}
    item = by_id[marker_absent]
    assert item["status"] == "PASS_SL_LIMIT"
    assert item["adaptive_tp_marker_present"] is False
    assert item["sl_geometry_only"] is True
    assert item["runtime_verified"] is False


def test_verify_ops_evidence_fails_closed_on_wide_stop_bad_reason_and_missing(tmp_path):
    packages, _ = load_pinned_xau()
    config, hashes = _write_active_config(tmp_path, packages)
    db = _seed(tmp_path, packages, hashes)
    first, second, third = sorted(packages)[:3]
    with session(db) as con:
        row = con.execute(
            "SELECT candidate_id FROM scan_records_v1 WHERE strategy_id=?", (first,),
        ).fetchone()
        bad = json.loads(con.execute(
            "SELECT payload_json FROM candidate_decisions WHERE candidate_id=?",
            (row["candidate_id"],),
        ).fetchone()["payload_json"])
        bad["stop_loss"] = 2987.0
        con.execute(
            "UPDATE candidate_decisions SET payload_json=? WHERE candidate_id=?",
            (json.dumps(bad), row["candidate_id"]),
        )
        con.execute(
            "UPDATE scan_records_v1 SET has_setup=0, reason='NO_SETUP', candidate_id=NULL "
            "WHERE strategy_id=?", (second,),
        )
        con.execute("DELETE FROM scan_records_v1 WHERE strategy_id=?", (third,))
    report = verify_ops_evidence(db, active_config=config)
    assert report["overall"] == "FAIL"
    by_id = {item["strategy_id"]: item for item in report["receipts"]["by_strategy"]}
    assert by_id[first]["status"] == "FAIL_SL_LIMIT"
    assert by_id[second]["status"] == "FAIL_NO_SETUP_REASON"
    assert by_id[third]["status"] == "MISSING_RECEIPT"
    assert report["receipts"]["status"] == "FAIL"
    assert report["receipts"]["missing"] == [third]
    assert [item["strategy_id"] for item in report["receipts"]["failures"]] == [first, second]


def test_verify_ops_evidence_missing_db_is_incomplete_and_creates_nothing(tmp_path):
    missing = tmp_path / "absent.db"
    report = verify_ops_evidence(missing)
    assert report["overall"] == "INCOMPLETE"
    assert report["receipts"]["status"] == "UNAVAILABLE"
    assert report["d3_queue"]["status"] == "UNAVAILABLE"
    assert not missing.exists()


def test_verify_ops_evidence_active_config_flags_pinned_strategy_without_active_entry(tmp_path):
    packages, _ = load_pinned_xau()
    db = _seed(tmp_path, packages)
    config = tmp_path / "strategy.yaml"
    config.write_text("schema_version: 4\nstrategies: {}\n", encoding="utf-8")
    report = verify_ops_evidence(db, active_config=config)
    assert report["overall"] == "FAIL"
    assert report["receipts"]["status"] == "FAIL"
    assert report["receipts"]["passed"] == 0
    assert all(
        item["pin_binding"] == "NO_ACTIVE_ENTRY"
        for item in report["receipts"]["by_strategy"]
    )
