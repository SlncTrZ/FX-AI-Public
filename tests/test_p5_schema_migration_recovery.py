"""P5 Tests: Physical Schema v17, Transactional/Idempotent 16->17 Migration,
Compatibility Guard, Manifest Anti-Bypass, and Recovery/Roll-Forward Rehearsal.

Updated: 2026-11-10 11:57
"""
from __future__ import annotations

import ast
import hashlib
import json
import sqlite3
import sys
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

import pytest

from forex_ai.journal import db
from forex_ai.journal.db import SCHEMA_VERSION, initialize
from forex_ai.journal.migrations import (
    DONOR_V17_TABLES,
    IMPLICIT_RUNTIME_TABLES,
    LEGACY_V16_BASE_TABLES,
    OFFICIAL_V17_TABLES,
    V17_ADDITIVE_TABLES,
    CompatibilityDecision,
    ManifestValidationResult,
    MigrationReport,
    PhysicalSchemaInventory,
    RecoveryPlan,
    RecoveryRehearsalResult,
    ReleaseManifestError,
    SchemaCompatibilityError,
    SchemaMigrationError,
    assert_connection_compatible,
    check_binary_compatibility,
    inspect_recovery_plan,
    inspect_schema_inventory,
    migrate_16_to_17,
    rehearse_recovery,
    validate_release_manifest,
)

UTC = timezone.utc
NOW = datetime(2026, 11, 10, 12, 0, tzinfo=UTC)


def _table_set(path: Path) -> set[str]:
    with closing(sqlite3.connect(path)) as con:
        return {
            row[0]
            for row in con.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
            )
        }


def _seed_candidate(con: sqlite3.Connection, candidate_id: str, *, strategy_id: str = "supertrend_volume",
                    symbol: str = "XAUUSD", config_fp: str = "cfg-fp-1", payload_json: str = "{}") -> None:
    con.execute(
        """INSERT INTO candidate_decisions(
            candidate_id, correlation_id, strategy_id, strategy_version,
            strategy_config_fingerprint, symbol, side, generated_at_utc,
            expires_at_utc, evidence_hash, market_snapshot_fingerprint, payload_json
        ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
        (
            candidate_id, f"corr-{candidate_id}", strategy_id, "2.0.0",
            config_fp, symbol, "BUY", NOW.isoformat(),
            NOW.isoformat(), "ev-hash", "mkt-fp", payload_json,
        ),
    )


def _create_pristine_a16(path: Path) -> None:
    """Create a pristine v16 DB (39 base tables, zero implicit runtime tables)."""
    initialize(path)
    with closing(sqlite3.connect(path)) as con:
        con.execute("PRAGMA foreign_keys=OFF")
        for tbl in (*IMPLICIT_RUNTIME_TABLES, *V17_ADDITIVE_TABLES):
            con.execute(f'DROP TABLE IF EXISTS "{tbl}"')
        con.execute("UPDATE schema_meta SET value='16' WHERE key='schema_version'")
        con.commit()


def _create_lazy_grid_a16(path: Path) -> None:
    """Create a lazy-grid v16 DB (39 base + 5 GridBasketLedger tables)."""
    _create_pristine_a16(path)
    with closing(sqlite3.connect(path)) as con:
        con.executescript(
            """
            CREATE TABLE IF NOT EXISTS grid_baskets_v1 (
                basket_id TEXT PRIMARY KEY,
                cohort TEXT NOT NULL,
                symbol TEXT NOT NULL,
                opening_equity TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS grid_reservations_v1 (
                candidate_id TEXT PRIMARY KEY,
                basket_id TEXT NOT NULL REFERENCES grid_baskets_v1(basket_id)
            );
            CREATE INDEX IF NOT EXISTS idx_grid_reservation_basket
                ON grid_reservations_v1(basket_id);
            CREATE TABLE IF NOT EXISTS grid_basket_lifecycle_v1 (
                basket_id TEXT PRIMARY KEY REFERENCES grid_baskets_v1(basket_id),
                state TEXT NOT NULL CHECK(state IN ('CLOSING','CLOSED'))
            );
            CREATE TABLE IF NOT EXISTS grid_basket_valuation_v1 (
                basket_id TEXT PRIMARY KEY REFERENCES grid_baskets_v1(basket_id),
                status TEXT NOT NULL CHECK(status IN ('OPEN','UNKNOWN')),
                net TEXT
            );
            CREATE TABLE IF NOT EXISTS grid_resolved_reservations_v1 (
                candidate_id TEXT PRIMARY KEY REFERENCES grid_reservations_v1(candidate_id)
            );
            """
        )
        con.commit()


def _create_donor_17(path: Path) -> None:
    """Create a donor-17 shaped DB (schema_version=17 with grid_management_v1, missing P5 tables)."""
    _create_lazy_grid_a16(path)
    with closing(sqlite3.connect(path)) as con:
        con.executescript(
            """
            CREATE TABLE IF NOT EXISTS grid_protections_v1 (
                intent_id TEXT PRIMARY KEY REFERENCES order_intents_v1(intent_id),
                stop_loss TEXT NOT NULL,
                take_profit TEXT NOT NULL,
                verified_at_utc TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS grid_management_v1 (
                basket_id TEXT PRIMARY KEY REFERENCES grid_baskets_v1(basket_id),
                policy_json TEXT NOT NULL,
                policy_fingerprint TEXT NOT NULL,
                seed_candidate_id TEXT NOT NULL,
                side TEXT NOT NULL,
                atr_m15 REAL NOT NULL,
                atr_asof_utc TEXT NOT NULL,
                seed_fill_entry REAL,
                seed_fill_volume REAL
            );
            CREATE TABLE IF NOT EXISTS grid_managed_members_v1 (
                candidate_id TEXT PRIMARY KEY REFERENCES grid_reservations_v1(candidate_id),
                basket_id TEXT NOT NULL REFERENCES grid_baskets_v1(basket_id),
                tier INTEGER NOT NULL CHECK(tier BETWEEN 1 AND 3),
                UNIQUE(basket_id, tier)
            );
            """
        )
        con.execute("UPDATE schema_meta SET value='17' WHERE key='schema_version'")
        con.commit()


def test_p5_db_and_migrations_import_only_stdlib():
    repo_root = Path(__file__).resolve().parents[1]
    stdlib_names = sys.stdlib_module_names
    for rel in ("src/forex_ai/journal/db.py", "src/forex_ai/journal/migrations.py"):
        tree = ast.parse((repo_root / rel).read_text(encoding="utf-8"), filename=rel)
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    top = alias.name.split(".")[0]
                    assert top in stdlib_names or alias.name.startswith("forex_ai.journal."), (
                        f"{rel} imported non-stdlib module: {alias.name}"
                    )
            elif isinstance(node, ast.ImportFrom):
                if node.level > 0:
                    continue
                mod = node.module or ""
                top = mod.split(".")[0]
                assert top in stdlib_names or mod.startswith("forex_ai.journal."), (
                    f"{rel} imported non-stdlib module: {mod}"
                )


def test_p5_official_v17_schema_enumerates_53_tables_and_all_groups(tmp_path):
    assert SCHEMA_VERSION == 17
    assert len(LEGACY_V16_BASE_TABLES) == 39
    assert len(IMPLICIT_RUNTIME_TABLES) == 9
    assert len(V17_ADDITIVE_TABLES) == 5
    assert len(OFFICIAL_V17_TABLES) == 53

    path = tmp_path / "official_v17.db"
    initialize(path)
    tables = _table_set(path)
    assert set(OFFICIAL_V17_TABLES) <= tables
    assert not (set(DONOR_V17_TABLES) & tables)

    inv = inspect_schema_inventory(path)
    assert isinstance(inv, PhysicalSchemaInventory)
    assert inv.schema_version == 17
    assert inv.classification == "OFFICIAL_V17"
    assert inv.v17_tables_missing == ()
    assert inv.implicit_runtime_tables_missing == ()
    assert inv.foreign_key_violations == 0
    assert inv.integrity_status == "ok"


def test_p5_v17_table_constraints_and_partial_unique_indexes(tmp_path):
    path = tmp_path / "constraints.db"
    initialize(path)

    with closing(db.connect(path)) as con:
        con.execute("PRAGMA foreign_keys=ON")
        # 1. strategy_instances_v1: research_only cannot run in trade mode; only 1 active revision per instance_id
        with pytest.raises(sqlite3.IntegrityError):
            con.execute(
                """INSERT INTO strategy_instances_v1(
                    instance_id, config_fingerprint, strategy_type, strategy_version,
                    run_mode, research_only, active, symbols_json, parameters_json,
                    created_at_utc, updated_at_utc
                ) VALUES('kronos_1','fp1','kronos_kline_observe','1.0','trade',1,1,'["XAUUSD"]','{}',?,?)""",
                (NOW.isoformat(), NOW.isoformat()),
            )

        con.execute(
            """INSERT INTO strategy_instances_v1(
                instance_id, config_fingerprint, strategy_type, strategy_version,
                run_mode, research_only, active, symbols_json, parameters_json,
                created_at_utc, updated_at_utc
            ) VALUES('xau_m5','fp1','supertrend_stochastic','2.0','observe',0,1,'["XAUUSD"]','{}',?,?)""",
            (NOW.isoformat(), NOW.isoformat()),
        )
        # Second active revision for same instance_id fails partial unique index
        with pytest.raises(sqlite3.IntegrityError):
            con.execute(
                """INSERT INTO strategy_instances_v1(
                    instance_id, config_fingerprint, strategy_type, strategy_version,
                    run_mode, research_only, active, symbols_json, parameters_json,
                    created_at_utc, updated_at_utc
                ) VALUES('xau_m5','fp2','supertrend_stochastic','2.0','observe',0,1,'["XAUUSD"]','{}',?,?)""",
                (NOW.isoformat(), NOW.isoformat()),
            )
        # Inactive historical revision succeeds
        con.execute(
            """INSERT INTO strategy_instances_v1(
                instance_id, config_fingerprint, strategy_type, strategy_version,
                run_mode, research_only, active, symbols_json, parameters_json,
                created_at_utc, updated_at_utc
            ) VALUES('xau_m5','fp0','supertrend_stochastic','1.0','observe',0,0,'["XAUUSD"]','{}',?,?)""",
            (NOW.isoformat(), NOW.isoformat()),
        )

        # 2. candidate_provenance_v1: FK + VERIFIED requirements + partial unique index on (account, opp_key)
        _seed_candidate(con, "cand-1")
        _seed_candidate(con, "cand-2")
        sha_empty = hashlib.sha256(b"{}").hexdigest()
        with pytest.raises(sqlite3.IntegrityError):
            # VERIFIED without instance_id must fail
            con.execute(
                """INSERT INTO candidate_provenance_v1(
                    candidate_id, instance_id, strategy_type, strategy_version, config_fingerprint,
                    opportunity_key, account_fingerprint, symbol, provenance_status,
                    source_payload_sha256, recorded_at_utc
                ) VALUES('cand-1',NULL,'supertrend_volume','2.0','cfg','opp-1','acct-1','XAUUSD','VERIFIED',?,?)""",
                (sha_empty, NOW.isoformat()),
            )
        con.execute(
            """INSERT INTO candidate_provenance_v1(
                candidate_id, instance_id, strategy_type, strategy_version, config_fingerprint,
                opportunity_key, account_fingerprint, symbol, provenance_status,
                source_payload_sha256, recorded_at_utc
            ) VALUES('cand-1','inst-1','supertrend_volume','2.0','cfg','opp-1','acct-1','XAUUSD','VERIFIED',?,?)""",
            (sha_empty, NOW.isoformat()),
        )
        # Duplicate verified (account_fingerprint, opportunity_key) blocked by partial unique index
        with pytest.raises(sqlite3.IntegrityError):
            con.execute(
                """INSERT INTO candidate_provenance_v1(
                    candidate_id, instance_id, strategy_type, strategy_version, config_fingerprint,
                    opportunity_key, account_fingerprint, symbol, provenance_status,
                    source_payload_sha256, recorded_at_utc
                ) VALUES('cand-2','inst-1','supertrend_volume','2.0','cfg','opp-1','acct-1','XAUUSD','VERIFIED',?,?)""",
                (sha_empty, NOW.isoformat()),
            )

        # 3. account_candidate_claims_v1: partial unique index blocks concurrent active/settled claim
        con.execute(
            """INSERT INTO account_candidate_claims_v1(
                claim_id, account_fingerprint, candidate_id, intent_id, idempotency_key,
                claim_state, claimer_token, claimed_at_utc, updated_at_utc
            ) VALUES('claim-1','acct-1','cand-1',NULL,'idem-1','CLAIMED','tok-1',?,?)""",
            (NOW.isoformat(), NOW.isoformat()),
        )
        with pytest.raises(sqlite3.IntegrityError):
            con.execute(
                """INSERT INTO account_candidate_claims_v1(
                    claim_id, account_fingerprint, candidate_id, intent_id, idempotency_key,
                    claim_state, claimer_token, claimed_at_utc, updated_at_utc
                ) VALUES('claim-2','acct-1','cand-1',NULL,'idem-2','CLAIMED','tok-2',?,?)""",
                (NOW.isoformat(), NOW.isoformat()),
            )
        # Releasing first claim allows new claim; RELEASED requires released_at_utc
        with pytest.raises(sqlite3.IntegrityError):
            con.execute("UPDATE account_candidate_claims_v1 SET claim_state='RELEASED' WHERE claim_id='claim-1'")
        con.execute(
            "UPDATE account_candidate_claims_v1 SET claim_state='RELEASED', released_at_utc=? WHERE claim_id='claim-1'",
            (NOW.isoformat(),),
        )
        con.execute(
            """INSERT INTO account_candidate_claims_v1(
                claim_id, account_fingerprint, candidate_id, intent_id, idempotency_key,
                claim_state, claimer_token, claimed_at_utc, updated_at_utc
            ) VALUES('claim-2','acct-1','cand-1',NULL,'idem-2','SEND_STARTED','tok-2',?,?)""",
            (NOW.isoformat(), NOW.isoformat()),
        )

        # 4. grid_basket_policies_v1: ACTIVE requires real positive seed_atr, atr_timeframe, atr_asof_utc, policy_json; max 1 ACTIVE per basket
        con.execute("INSERT INTO grid_baskets_v1 VALUES('b1','acct-1','XAUUSD','10000')")
        with pytest.raises(sqlite3.IntegrityError):
            # Missing seed_atr / zero ATR rejected
            con.execute(
                """INSERT INTO grid_basket_policies_v1(
                    policy_id, basket_id, policy_version, policy_fingerprint, seed_candidate_id,
                    side, seed_atr, atr_timeframe, atr_asof_utc, policy_status, policy_json,
                    created_at_utc, updated_at_utc
                ) VALUES('pol-bad','b1','v1','pfp1','cand-1','BUY',0.0,'M15',?,'ACTIVE','{"tier2_atr":1.2}',?,?)""",
                (NOW.isoformat(), NOW.isoformat(), NOW.isoformat()),
            )
        con.execute(
            """INSERT INTO grid_basket_policies_v1(
                policy_id, basket_id, policy_version, policy_fingerprint, seed_candidate_id,
                side, seed_atr, atr_timeframe, atr_asof_utc, policy_status, policy_json,
                created_at_utc, updated_at_utc
            ) VALUES('pol-1','b1','v1','pfp1','cand-1','BUY',3.25,'M15',?,'ACTIVE','{"tier2_atr":1.2}',?,?)""",
            (NOW.isoformat(), NOW.isoformat(), NOW.isoformat()),
        )
        # Second ACTIVE policy for same basket fails partial unique index
        with pytest.raises(sqlite3.IntegrityError):
            con.execute(
                """INSERT INTO grid_basket_policies_v1(
                    policy_id, basket_id, policy_version, policy_fingerprint, seed_candidate_id,
                    side, seed_atr, atr_timeframe, atr_asof_utc, policy_status, policy_json,
                    created_at_utc, updated_at_utc
                ) VALUES('pol-2','b1','v1','pfp2','cand-2','BUY',3.50,'M15',?,'ACTIVE','{"tier2_atr":1.2}',?,?)""",
                (NOW.isoformat(), NOW.isoformat(), NOW.isoformat()),
            )
        con.commit()


def test_p5_schema_inventory_distinguishes_pristine_a16_lazy_a16_donor17_and_v17(tmp_path):
    pristine = tmp_path / "pristine_a16.db"
    lazy = tmp_path / "lazy_a16.db"
    donor = tmp_path / "donor_17.db"
    official = tmp_path / "official_v17.db"
    newer = tmp_path / "newer_v18.db"
    blank = tmp_path / "blank.db"

    with closing(sqlite3.connect(blank)) as con:
        con.execute("CREATE TABLE unrelated(id INTEGER PRIMARY KEY)")
        con.commit()

    _create_pristine_a16(pristine)
    _create_lazy_grid_a16(lazy)
    _create_donor_17(donor)
    initialize(official)
    initialize(newer)
    with closing(sqlite3.connect(newer)) as con:
        con.execute("UPDATE schema_meta SET value='18' WHERE key='schema_version'")
        con.commit()

    inv_blank = inspect_schema_inventory(blank)
    inv_pristine = inspect_schema_inventory(pristine)
    inv_lazy = inspect_schema_inventory(lazy)
    inv_donor = inspect_schema_inventory(donor)
    inv_official = inspect_schema_inventory(official)
    inv_newer = inspect_schema_inventory(newer)

    assert inv_blank.classification == "UNINITIALIZED"
    assert inv_pristine.classification == "PRISTINE_A16"
    assert inv_lazy.classification == "LAZY_GRID_A16"
    assert inv_donor.classification == "DONOR_17"
    assert inv_official.classification == "OFFICIAL_V17"
    assert inv_newer.classification == "NEWER_THAN_RUNTIME"

    # Physical digests must distinguish same version numbers with different physical shapes!
    assert inv_pristine.schema_version == inv_lazy.schema_version == 16
    assert inv_pristine.physical_digest != inv_lazy.physical_digest
    assert inv_donor.schema_version == inv_official.schema_version == 17
    assert inv_donor.physical_digest != inv_official.physical_digest
    assert inv_donor.donor17_only_tables_present == tuple(sorted(DONOR_V17_TABLES))


def _all_records(path: Path) -> dict[str, list[tuple]]:
    with closing(sqlite3.connect(path)) as con:
        names = [
            row[0]
            for row in con.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
            )
        ]
        return {
            name: [tuple(r) for r in con.execute(f'SELECT * FROM "{name}" ORDER BY rowid').fetchall()]
            for name in names
        }


def test_p5_migrate_pristine_and_lazy_a16_to_v17_preserves_rows_without_fabricating_policy(tmp_path):
    pristine = tmp_path / "pristine.db"
    lazy = tmp_path / "lazy.db"
    _create_pristine_a16(pristine)
    _create_lazy_grid_a16(lazy)

    for path, with_grid in ((pristine, False), (lazy, True)):
        with closing(sqlite3.connect(path)) as con:
            con.execute(
                "INSERT INTO accounts(timestamp,login,server,currency,balance,equity,raw_json) VALUES(?,?,?,?,?,?,?)",
                (NOW.isoformat(), 1001, "MetaQuotes-Demo", "USD", 5000.0, 5050.0, '{"ok":true}'),
            )
            _seed_candidate(
                con,
                "cand-valid",
                payload_json=json.dumps({
                    "instance_id": "xau_m5_st",
                    "opportunity_key": "opp-valid-1",
                    "decision_timeframe": "M5",
                }),
            )
            con.execute(
                """INSERT INTO order_intents_v1(
                    intent_id,candidate_id,idempotency_key,symbol,side,volume,entry,stop_loss,take_profit,
                    state,created_at_utc,filled_volume,updated_at_utc
                ) VALUES('int-1','cand-valid','idem-1','XAUUSD','BUY','0.01','2500','2490','2515','CLOSED',?,'0.01',?)""",
                (NOW.isoformat(), NOW.isoformat()),
            )
            if with_grid:
                con.execute("INSERT INTO grid_baskets_v1 VALUES('hist-basket','acct-1','XAUUSD','5000.00')")
                con.execute("INSERT INTO grid_reservations_v1 VALUES('cand-valid','hist-basket')")
                con.execute("INSERT INTO grid_basket_lifecycle_v1 VALUES('hist-basket','CLOSING')")
                con.execute("INSERT INTO grid_basket_valuation_v1 VALUES('hist-basket','UNKNOWN',NULL)")
                con.execute("INSERT INTO grid_resolved_reservations_v1 VALUES('cand-valid')")
            con.commit()

        before = _all_records(path)
        report = migrate_16_to_17(path)
        assert isinstance(report, MigrationReport)
        assert report.migrated is True
        assert report.already_migrated is False
        assert report.from_version == 16
        assert report.to_version == 17
        assert report.pre_classification == ("LAZY_GRID_A16" if with_grid else "PRISTINE_A16")
        assert report.post_classification == "OFFICIAL_V17"
        assert report.fabricated_policies_count == 0

        after = _all_records(path)
        assert after["schema_meta"] == [("schema_version", "17")]
        for tbl, rows in before.items():
            if tbl != "schema_meta":
                assert after[tbl] == rows, f"table modified during migration: {tbl}"
        assert after["grid_basket_policies_v1"] == []
        assert after["strategy_instances_v1"] == []
        assert len(after["schema_migrations_v1"]) == 1
        assert len(after["candidate_provenance_v1"]) == 1

        # Idempotent repeat via both migrate_16_to_17 and initialize
        repeat = migrate_16_to_17(path)
        assert repeat.migrated is False
        assert repeat.already_migrated is True
        initialize(path)
        assert _all_records(path) == after


def test_p5_interrupted_migration_rolls_back_atomically_and_retries_cleanly(tmp_path):
    path = tmp_path / "interrupted.db"
    _create_lazy_grid_a16(path)
    with closing(sqlite3.connect(path)) as con:
        _seed_candidate(con, "cand-keep")
        con.execute("INSERT INTO grid_baskets_v1 VALUES('b-keep','cohort','XAUUSD','1000')")
        con.commit()

    before = _all_records(path)
    before_inv = inspect_schema_inventory(path)

    def fail_before_commit(con: sqlite3.Connection) -> None:
        # Confirm DDL ran inside the transaction before the simulated crash
        names = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert "schema_migrations_v1" in names
        raise RuntimeError("SIMULATED_MID_MIGRATION_CRASH")

    with pytest.raises(RuntimeError, match="SIMULATED_MID_MIGRATION_CRASH"):
        migrate_16_to_17(path, before_commit_hook=fail_before_commit)

    # Full rollback verified: schema_version=16, no partial v17 tables, intact v16 data
    after_crash_inv = inspect_schema_inventory(path)
    assert after_crash_inv.schema_version == 16
    assert after_crash_inv.classification == "LAZY_GRID_A16"
    assert after_crash_inv.physical_digest == before_inv.physical_digest
    assert _all_records(path) == before

    # Retry succeeds cleanly
    report = migrate_16_to_17(path)
    assert report.migrated is True
    assert inspect_schema_inventory(path).classification == "OFFICIAL_V17"


def test_p5_migrate_handles_malformed_legacy_payloads_safely_without_fabricating_atr_or_policy(tmp_path):
    path = tmp_path / "malformed.db"
    _create_lazy_grid_a16(path)
    with closing(sqlite3.connect(path)) as con:
        _seed_candidate(con, "cand-bad-json", config_fp="", payload_json="{corrupted json")
        _seed_candidate(con, "cand-list-json", config_fp="", payload_json="[1, 2, 3]")
        _seed_candidate(con, "cand-empty-json", config_fp="", payload_json="{}")
        _seed_candidate(
            con,
            "cand-bad-fields",
            symbol="",
            config_fp="cfg",
            payload_json=json.dumps({"instance_id": 12345, "opportunity_key": None}),
        )
        con.execute(
            "INSERT INTO audit_events(timestamp_utc,epoch_ms,event_type,source,payload_json) VALUES(?,?,?,?,?)",
            (NOW.isoformat(), 1700000000000, "LEGACY_EVENT", "old_worker", "{not-valid-json"),
        )
        con.execute(
            "INSERT INTO trades(symbol,mt5_position_id,payload_json) VALUES(?,?,?)",
            ("XAUUSD", 999, "bad-trade-json"),
        )
        con.execute("INSERT INTO grid_baskets_v1 VALUES('b-malformed','cohort','XAUUSD','NOT_A_DECIMAL')")
        con.commit()

    before_candidates = _all_records(path)["candidate_decisions"]
    before_baskets = _all_records(path)["grid_baskets_v1"]

    report = migrate_16_to_17(path)
    assert report.migrated is True
    assert report.malformed_payload_count >= 5
    assert report.fabricated_policies_count == 0

    after = _all_records(path)
    assert after["candidate_decisions"] == before_candidates
    assert after["grid_baskets_v1"] == before_baskets
    assert after["grid_basket_policies_v1"] == []

    with closing(sqlite3.connect(path)) as con:
        statuses = {
            r[0]: (r[1], r[2])
            for r in con.execute(
                "SELECT candidate_id, provenance_status, source_payload_sha256 FROM candidate_provenance_v1"
            ).fetchall()
        }
        assert statuses["cand-bad-json"][0] == "LEGACY_MALFORMED"
        assert statuses["cand-bad-json"][1] == hashlib.sha256(b"{corrupted json").hexdigest()
        assert statuses["cand-list-json"][0] == "LEGACY_MALFORMED"
        assert statuses["cand-empty-json"][0] == "LEGACY_AMBIGUOUS"
        assert statuses["cand-bad-fields"][0] == "LEGACY_MALFORMED"


def test_p5_migrate_rejects_uninitialized_pre16_donor17_and_newer(tmp_path):
    blank = tmp_path / "blank.db"
    with closing(sqlite3.connect(blank)) as con:
        con.execute("CREATE TABLE t(id INTEGER PRIMARY KEY)")
        con.commit()
    with pytest.raises(SchemaMigrationError, match="JOURNAL_MIGRATION_REQUIRES_V16_BASELINE"):
        migrate_16_to_17(blank)

    donor = tmp_path / "donor.db"
    _create_donor_17(donor)
    with pytest.raises(SchemaCompatibilityError, match="JOURNAL_SCHEMA_PHYSICAL_DRIFT"):
        migrate_16_to_17(donor)

    newer = tmp_path / "newer.db"
    initialize(newer)
    with closing(sqlite3.connect(newer)) as con:
        con.execute("UPDATE schema_meta SET value='18' WHERE key='schema_version'")
        con.commit()
    with pytest.raises(SchemaCompatibilityError, match="JOURNAL_SCHEMA_NEWER_THAN_RUNTIME"):
        migrate_16_to_17(newer)


def _signed_manifest(schema_version: int, *, tag: str = "v0.1.12", sha: str | None = None) -> dict:
    git_sha = sha or ("a" * 40)
    body = {
        "release_tag": tag,
        "git_sha": git_sha,
        "config_sha256": "b" * 64,
        "dependency_lock_sha256": "c" * 64,
        "database_schema_version": schema_version,
        "prompt_version": "v1",
        "llm_provider": "local",
        "llm_model": "model-a",
        "mt5_image": "lprett/mt5linux@sha256:" + ("d" * 64),
        "release_timestamp_utc": "2026-11-10T12:00:00+00:00",
    }
    raw = json.dumps(body, sort_keys=True, separators=(",", ":")).encode("utf-8")
    body["release_fingerprint"] = hashlib.sha256(raw).hexdigest()
    return body


def test_p5_db_connect_session_and_initialize_compatibility_guards(tmp_path):
    # 1. Official v17 passes connect/session/initialize
    v17 = tmp_path / "v17.db"
    initialize(v17)
    with closing(db.connect(v17)) as con:
        assert_connection_compatible(con)
    with db.session(v17) as con:
        assert con.execute("SELECT value FROM schema_meta WHERE key='schema_version'").fetchone()[0] == "17"

    # 2. Unmigrated v16 blocked on connect/session without leaking file handle, upgraded via initialize
    v16 = tmp_path / "v16.db"
    _create_pristine_a16(v16)
    with pytest.raises(SchemaCompatibilityError, match="JOURNAL_SCHEMA_MIGRATION_REQUIRED"):
        db.connect(v16)
    with pytest.raises(SchemaCompatibilityError, match="JOURNAL_SCHEMA_MIGRATION_REQUIRED"):
        with db.session(v16):
            pass
    initialize(v16)
    assert inspect_schema_inventory(v16).classification == "OFFICIAL_V17"

    # 3. Donor 17 and drifted v17 (missing partial unique index) blocked everywhere
    donor = tmp_path / "donor.db"
    _create_donor_17(donor)
    with pytest.raises(SchemaCompatibilityError, match="JOURNAL_SCHEMA_PHYSICAL_DRIFT"):
        db.connect(donor)
    with pytest.raises(SchemaCompatibilityError, match="JOURNAL_SCHEMA_PHYSICAL_DRIFT"):
        initialize(donor)

    drifted = tmp_path / "drifted.db"
    initialize(drifted)
    with closing(sqlite3.connect(drifted)) as con:
        con.execute("DROP INDEX idx_account_candidate_active_claim")
        con.commit()
    with pytest.raises(SchemaCompatibilityError, match="JOURNAL_SCHEMA_PHYSICAL_DRIFT"):
        db.connect(drifted)

    # 4. Newer schema blocked everywhere without leaking handle (file unlink proves closed)
    newer = tmp_path / "newer.db"
    initialize(newer)
    with closing(sqlite3.connect(newer)) as con:
        con.execute("UPDATE schema_meta SET value='18' WHERE key='schema_version'")
        con.commit()
    with pytest.raises(SchemaCompatibilityError, match="JOURNAL_SCHEMA_NEWER_THAN_RUNTIME"):
        db.connect(newer)
    with pytest.raises(SchemaCompatibilityError, match="JOURNAL_SCHEMA_NEWER_THAN_RUNTIME"):
        initialize(newer)
    newer.unlink()
    assert not newer.exists()


def test_p5_binary_compatibility_matrix(tmp_path):
    pristine = tmp_path / "pristine.db"
    lazy = tmp_path / "lazy.db"
    donor = tmp_path / "donor.db"
    v17 = tmp_path / "v17.db"
    v17_unk = tmp_path / "v17_unk.db"
    v18 = tmp_path / "v18.db"

    _create_pristine_a16(pristine)
    _create_lazy_grid_a16(lazy)
    _create_donor_17(donor)
    initialize(v17)
    initialize(v17_unk)
    with closing(sqlite3.connect(v17_unk)) as con:
        con.execute(
            """INSERT INTO order_intents_v1(
                intent_id,candidate_id,idempotency_key,symbol,side,volume,entry,stop_loss,take_profit,
                state,created_at_utc,filled_volume,updated_at_utc
            ) VALUES('int-unk','c1','k1','XAUUSD','BUY','0.01','2500','2490','2515','UNKNOWN',?,'0',?)""",
            (NOW.isoformat(), NOW.isoformat()),
        )
        con.commit()
    initialize(v18)
    with closing(sqlite3.connect(v18)) as con:
        con.execute("UPDATE schema_meta SET value='18' WHERE key='schema_version'")
        con.commit()

    # Old A (16) on 16 vs 17
    d_old_pristine = check_binary_compatibility(16, pristine)
    assert isinstance(d_old_pristine, CompatibilityDecision)
    assert d_old_pristine.compatible is True and d_old_pristine.rollback_allowed is True
    assert check_binary_compatibility(16, lazy).compatible is True

    d_old_on_17 = check_binary_compatibility(16, v17)
    assert d_old_on_17.compatible is False
    assert d_old_on_17.reason_code == "BINARY_OLDER_THAN_DB_SCHEMA"
    assert d_old_on_17.rollback_allowed is False
    assert d_old_on_17.requires_entry_fence is True

    # Current (17) matrix
    d_17_on_16 = check_binary_compatibility(17, lazy)
    assert d_17_on_16.compatible is False
    assert d_17_on_16.requires_migration is True
    assert d_17_on_16.reason_code == "SCHEMA_MIGRATION_REQUIRED"
    assert d_17_on_16.rollback_allowed is True

    d_17_on_donor = check_binary_compatibility(17, donor)
    assert d_17_on_donor.compatible is False
    assert d_17_on_donor.reason_code == "JOURNAL_SCHEMA_PHYSICAL_DRIFT"
    assert d_17_on_donor.rollback_allowed is False

    d_17_on_17 = check_binary_compatibility(17, v17)
    assert d_17_on_17.compatible is True and d_17_on_17.rollback_allowed is True

    d_17_unk = check_binary_compatibility(17, v17_unk)
    assert d_17_unk.compatible is True
    assert d_17_unk.rollback_allowed is False
    assert d_17_unk.requires_entry_fence is True

    d_17_on_18 = check_binary_compatibility(17, v18)
    assert d_17_on_18.compatible is False
    assert d_17_on_18.reason_code == "JOURNAL_SCHEMA_NEWER_THAN_RUNTIME"


def test_p5_validate_release_manifest_anti_bypass_and_entry_fence(tmp_path):
    v17 = tmp_path / "v17.db"
    v16 = tmp_path / "v16.db"
    initialize(v17)
    _create_pristine_a16(v16)

    manifest_17 = _signed_manifest(17, tag="v0.1.12")
    bundle_17 = {
        "release_id": f"{manifest_17['release_tag']}:{manifest_17['git_sha']}",
        "release_tag": manifest_17["release_tag"],
        "git_sha": manifest_17["git_sha"],
        "release_fingerprint": manifest_17["release_fingerprint"],
    }

    res = validate_release_manifest(
        manifest_17,
        db_or_inventory=v17,
        expected_runtime_schema_version=17,
        release_bundle=bundle_17,
    )
    assert isinstance(res, ManifestValidationResult)
    assert res.valid is True

    # Bypass 1: edit database_schema_version 17 -> 16 without re-signing fingerprint
    tampered_unsigned = dict(manifest_17)
    tampered_unsigned["database_schema_version"] = 16
    with pytest.raises(ReleaseManifestError, match="RELEASE_MANIFEST_FINGERPRINT_MISMATCH"):
        validate_release_manifest(tampered_unsigned, db_or_inventory=v16, expected_runtime_schema_version=16)

    # Bypass 2: edit database_schema_version to 16 AND recompute fingerprint to match v16 DB while binary is v17
    forged_16 = _signed_manifest(16, tag="v0.1.12")
    with pytest.raises(ReleaseManifestError, match="RELEASE_MANIFEST_RUNTIME_SCHEMA_MISMATCH"):
        validate_release_manifest(forged_16, db_or_inventory=v16, expected_runtime_schema_version=17)

    # Bypass 3: spoof DB schema_meta down from 17 to 16 while v17 tables remain on disk
    spoofed_db = tmp_path / "spoofed.db"
    initialize(spoofed_db)
    with closing(sqlite3.connect(spoofed_db)) as con:
        con.execute("UPDATE schema_meta SET value='16' WHERE key='schema_version'")
        con.commit()
    with pytest.raises(ReleaseManifestError, match="RELEASE_MANIFEST_DB_SCHEMA_BYPASS_DETECTED"):
        validate_release_manifest(
            _signed_manifest(16, tag="v0.1.11"),
            db_or_inventory=spoofed_db,
            expected_runtime_schema_version=16,
        )

    # Bypass 4: cross-schema rollback blocked
    prior_16 = _signed_manifest(16, tag="v0.1.11")
    with pytest.raises(ReleaseManifestError, match="RELEASE_SCHEMA_ROLLBACK_COMPATIBILITY_REQUIRED"):
        validate_release_manifest(
            manifest_17,
            db_or_inventory=v17,
            expected_runtime_schema_version=17,
            prior_manifest=prior_16,
        )

    # Bypass 5: release bundle fingerprint mismatch
    bad_bundle = dict(bundle_17, release_fingerprint="0" * 64)
    with pytest.raises(ReleaseManifestError, match="RELEASE_MANIFEST_BUNDLE_MISMATCH"):
        validate_release_manifest(
            manifest_17,
            db_or_inventory=v17,
            expected_runtime_schema_version=17,
            release_bundle=bad_bundle,
        )

    # Entry fence preservation when unresolved intent exists
    with closing(sqlite3.connect(v17)) as con:
        con.execute(
            """INSERT INTO order_intents_v1(
                intent_id,candidate_id,idempotency_key,symbol,side,volume,entry,stop_loss,take_profit,
                state,created_at_utc,filled_volume,updated_at_utc
            ) VALUES('int-send','c1','k1','XAUUSD','BUY','0.01','2500','2490','2515','SEND_STARTED',?,'0',?)""",
            (NOW.isoformat(), NOW.isoformat()),
        )
        con.commit()
    fence_marker = tmp_path / "release-maintenance"
    with pytest.raises(ReleaseManifestError, match="RELEASE_ENTRY_FENCE_REQUIRED"):
        validate_release_manifest(
            manifest_17,
            db_or_inventory=v17,
            expected_runtime_schema_version=17,
            cutover_marker_path=fence_marker,
        )
    fence_marker.write_text('{"fenced":true}', encoding="utf-8")
    fenced_ok = validate_release_manifest(
        manifest_17,
        db_or_inventory=v17,
        expected_runtime_schema_version=17,
        cutover_marker_path=fence_marker,
    )
    assert fenced_ok.entry_fence_required is True
    assert fenced_ok.entry_fence_preserved is True


def test_p5_recovery_quiescent_snapshot_restore_rehearsal(tmp_path):
    snapshot_db = tmp_path / "snapshots" / "pre_cutover_a16.db"
    current_db = tmp_path / "active" / "post_cutover_v17.db"
    work_dir = tmp_path / "rehearsal_quiescent"
    snapshot_db.parent.mkdir(parents=True)
    current_db.parent.mkdir(parents=True)

    _create_lazy_grid_a16(snapshot_db)
    with closing(sqlite3.connect(snapshot_db)) as con:
        _seed_candidate(con, "cand-snap-1")
        con.execute(
            """INSERT INTO order_intents_v1(
                intent_id,candidate_id,idempotency_key,symbol,side,volume,entry,stop_loss,take_profit,
                state,created_at_utc,filled_volume,updated_at_utc
            ) VALUES('int-closed','cand-snap-1','k-snap','XAUUSD','BUY','0.01','2500','2490','2515','CLOSED',?,'0.01',?)""",
            (NOW.isoformat(), NOW.isoformat()),
        )
        con.execute("INSERT INTO grid_baskets_v1 VALUES('b-snap','acct-1','XAUUSD','10000')")
        con.commit()

    # Copy quiescent snapshot -> current_db and upgrade 16->17 with zero intervening business events
    with closing(sqlite3.connect(snapshot_db)) as src, closing(sqlite3.connect(current_db)) as dst:
        src.backup(dst)
    migrate_16_to_17(current_db)

    plan = inspect_recovery_plan(
        current_db,
        snapshot_db,
        quiescent=True,
        external_events_detected=False,
    )
    assert isinstance(plan, RecoveryPlan)
    assert plan.mode == "QUIESCENT_SNAPSHOT_RESTORE"
    assert plan.restore_permitted is True
    assert plan.keep_entry_fence is True
    assert plan.intervening_tables == ()
    assert plan.unresolved_intent_ids == ()

    result = rehearse_recovery(
        current_db,
        snapshot_db,
        work_dir,
        quiescent=True,
        external_events_detected=False,
    )
    assert isinstance(result, RecoveryRehearsalResult)
    assert result.executed_mode == "QUIESCENT_SNAPSHOT_RESTORE"
    assert result.source_unmodified is True
    assert result.entry_fence_active is True
    assert result.integrity_check == "ok"
    assert result.readback_schema_version == 16
    assert result.post_rehearsal_digest == result.snapshot_digest
    assert result.preserved_intent_ids == ("int-closed",)
    assert Path(result.rehearsal_db).parent == work_dir
    assert (work_dir / "release-maintenance.fence").is_file()


def test_p5_recovery_roll_forward_preserves_intervening_events_and_fences_unresolved(tmp_path):
    snapshot_db = tmp_path / "snapshots" / "pre_cutover_a16.db"
    current_db = tmp_path / "active" / "intervening_a16.db"
    work_dir = tmp_path / "rehearsal_roll_forward"
    snapshot_db.parent.mkdir(parents=True)
    current_db.parent.mkdir(parents=True)

    _create_lazy_grid_a16(snapshot_db)
    with closing(sqlite3.connect(snapshot_db)) as con:
        _seed_candidate(con, "cand-1")
        con.commit()

    with closing(sqlite3.connect(snapshot_db)) as src, closing(sqlite3.connect(current_db)) as dst:
        src.backup(dst)

    # Intervening broker activity + uncertain SEND_STARTED intent + new MT5 deal in current_db!
    with closing(sqlite3.connect(current_db)) as con:
        con.execute(
            """INSERT INTO order_intents_v1(
                intent_id,candidate_id,idempotency_key,symbol,side,volume,entry,stop_loss,take_profit,
                state,created_at_utc,filled_volume,updated_at_utc
            ) VALUES('int-post-snap','cand-1','k-post','XAUUSD','BUY','0.01','2510','2500','2525','SEND_STARTED',?,'0',?)""",
            (NOW.isoformat(), NOW.isoformat()),
        )
        con.execute(
            """INSERT INTO mt5_deals(
                ticket,order_ticket,time,time_msc,type,entry,magic,position_id,symbol,volume,price,
                commission,swap,profit,fee,reason,comment,raw_json
            ) VALUES(88801,77701,1700000100,1700000100000,0,0,260904,99901,'XAUUSD',0.01,2510.0,0,0,0,0,0,'post','{}')"""
        )
        con.commit()

    # Even if caller passes quiescent=True, intervening events + SEND_STARTED MUST block restore and force ROLL_FORWARD_RECONCILE!
    plan = inspect_recovery_plan(
        current_db,
        snapshot_db,
        quiescent=True,
        external_events_detected=False,
    )
    assert plan.mode == "ROLL_FORWARD_RECONCILE"
    assert plan.restore_permitted is False
    assert plan.keep_entry_fence is True
    assert set(plan.intervening_tables) >= {"order_intents_v1", "mt5_deals"}
    assert plan.unresolved_intent_ids == ("int-post-snap",)

    # Also test non-quiescent and external_events_detected forcing ROLL_FORWARD_RECONCILE
    assert inspect_recovery_plan(snapshot_db, snapshot_db, quiescent=False).mode == "ROLL_FORWARD_RECONCILE"
    assert inspect_recovery_plan(snapshot_db, snapshot_db, quiescent=True, external_events_detected=True).mode == "ROLL_FORWARD_RECONCILE"

    current_before = _all_records(current_db)
    snapshot_before = _all_records(snapshot_db)

    result = rehearse_recovery(
        current_db,
        snapshot_db,
        work_dir,
        quiescent=True,
        external_events_detected=False,
        target_binary_version=17,
    )
    assert result.executed_mode == "ROLL_FORWARD_RECONCILE"
    assert result.source_unmodified is True
    assert result.entry_fence_active is True
    assert result.integrity_check == "ok"
    assert result.readback_schema_version == 17
    assert result.preserved_intent_ids == ("int-post-snap",)
    assert result.preserved_deal_tickets == (88801,)
    assert result.unresolved_intent_ids == ("int-post-snap",)
    assert result.readback_counts["order_intents_v1"] == 1
    assert result.readback_counts["mt5_deals"] == 1

    # Source & snapshot DBs were never mutated by rehearsal
    assert _all_records(current_db) == current_before
    assert _all_records(snapshot_db) == snapshot_before
    assert inspect_schema_inventory(current_db).schema_version == 16



