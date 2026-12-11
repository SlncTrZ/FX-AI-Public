"""Journal physical schema inventory, transactional 16->17 migration,
binary/manifest compatibility guards, and recovery tooling (stdlib-only).

Updated: 2026-11-10 11:57
"""
from __future__ import annotations

from contextlib import closing
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
import hashlib
import json
import os
from pathlib import Path
import sqlite3
from typing import Any, Callable


V17_SCHEMA_VERSION = 17

LEGACY_V16_BASE_TABLES: tuple[str, ...] = (
    "schema_meta",
    "accounts",
    "market_snapshots",
    "signals",
    "signal_keys",
    "llm_runs",
    "llm_decisions",
    "risk_decisions",
    "orders",
    "trades",
    "lessons",
    "shadow_decisions",
    "mt5_deals",
    "mt5_account_deals",
    "mt5_account_deal_coverage",
    "mt5_orders_history",
    "position_snapshots",
    "external_position_state_v1",
    "audit_events",
    "candidate_decisions",
    "strategy_opportunities_v1",
    "safety_snapshots_v1",
    "risk_decisions_v1",
    "advisories_v1",
    "advisory_budget_v1",
    "order_intents_v1",
    "execution_transitions_v1",
    "execution_broker_events_v1",
    "trade_closures_v1",
    "counterfactuals_v1",
    "trading_control_state",
    "runtime_heartbeats",
    "system_events",
    "scan_records_v1",
    "admissibility_decisions_v1",
    "missed_setups_v1",
    "missed_corrections_v1",
    "d3_requests_queue_v1",
    "d3_cache_v1",
)

IMPLICIT_RUNTIME_TABLES: tuple[str, ...] = (
    "grid_baskets_v1",
    "grid_reservations_v1",
    "grid_basket_lifecycle_v1",
    "grid_basket_valuation_v1",
    "grid_resolved_reservations_v1",
    "missed_quote_cursor_v1",
    "observation_jobs_v1",
    "observation_worker_health_v1",
    "missed_broker_cursors_v1",
)

GRID_LEDGER_TABLES: tuple[str, ...] = (
    "grid_baskets_v1",
    "grid_reservations_v1",
    "grid_basket_lifecycle_v1",
    "grid_basket_valuation_v1",
    "grid_resolved_reservations_v1",
)

V17_ADDITIVE_TABLES: tuple[str, ...] = (
    "schema_migrations_v1",
    "strategy_instances_v1",
    "candidate_provenance_v1",
    "account_candidate_claims_v1",
    "grid_basket_policies_v1",
)

OFFICIAL_V17_TABLES: tuple[str, ...] = (
    *LEGACY_V16_BASE_TABLES,
    *IMPLICIT_RUNTIME_TABLES,
    *V17_ADDITIVE_TABLES,
)

DONOR_V17_TABLES: tuple[str, ...] = (
    "grid_protections_v1",
    "grid_management_v1",
    "grid_managed_members_v1",
)

REQUIRED_V17_INDEXES: tuple[str, ...] = (
    "idx_grid_reservation_basket",
    "idx_schema_migrations_versions",
    "idx_strategy_instances_active_unique",
    "idx_strategy_instances_type",
    "idx_candidate_provenance_account_opp_unique",
    "idx_candidate_provenance_instance",
    "idx_account_candidate_active_claim",
    "idx_account_candidate_claim_intent_unique",
    "idx_account_candidate_claims_state",
    "idx_grid_basket_policies_active_unique",
    "idx_grid_basket_policies_basket",
)

DURABLE_EVIDENCE_TABLES: tuple[str, ...] = (
    # Optional additive evidence: preserve when present; do not require for v17.
    "mt5_account_deal_intervals_v1",
    "mt5_account_orders_v1",
    "execution_protection_fences_v1",
    "execution_fill_risk_v1",
    "execution_fill_risk_evidence_v1",
    "execution_fill_risk_dispatch_v1",
    "execution_unsent_rejection_proofs_v1",
    "accounts",
    "mt5_deals",
    "mt5_account_deals",
    "mt5_account_deal_coverage",
    "mt5_orders_history",
    "external_position_state_v1",
    "audit_events",
    "candidate_decisions",
    "strategy_opportunities_v1",
    "risk_decisions_v1",
    "advisories_v1",
    "order_intents_v1",
    "execution_transitions_v1",
    "execution_broker_events_v1",
    "trade_closures_v1",
    "trades",
    "trading_control_state",
    "missed_setups_v1",
    "missed_corrections_v1",
    "grid_baskets_v1",
    "grid_reservations_v1",
    "grid_basket_lifecycle_v1",
    "grid_basket_valuation_v1",
    "grid_resolved_reservations_v1",
    "strategy_instances_v1",
    "candidate_provenance_v1",
    "account_candidate_claims_v1",
    "grid_basket_policies_v1",
)


class SchemaCompatibilityError(RuntimeError):
    """Raised when DB physical schema or schema_version is incompatible with runtime."""


class SchemaMigrationError(RuntimeError):
    """Raised when transactional schema migration fails or violates baseline invariants."""


class ReleaseManifestError(RuntimeError):
    """Raised when release manifest validation detects bypass, drift, or missing entry fence."""


@dataclass(frozen=True)
class PhysicalSchemaInventory:
    """Physical schema inventory snapshot of a SQLite journal database."""

    db_path: str | None
    schema_version: int | None
    classification: str
    tables: tuple[str, ...]
    indexes: tuple[str, ...]
    columns_by_table: dict[str, tuple[str, ...]]
    row_counts: dict[str, int]
    implicit_runtime_tables_present: tuple[str, ...]
    implicit_runtime_tables_missing: tuple[str, ...]
    v17_tables_present: tuple[str, ...]
    v17_tables_missing: tuple[str, ...]
    donor17_only_tables_present: tuple[str, ...]
    foreign_key_violations: int
    integrity_status: str
    physical_digest: str
    unresolved_intents: tuple[str, ...]
    applied_migrations: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _open_readonly(path: Path) -> sqlite3.Connection:
    if not path.is_file():
        raise FileNotFoundError(path)
    con = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=10)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA busy_timeout=5000")
    return con


def _normalize_sql(sql: str | None) -> str:
    if not sql:
        return ""
    return " ".join(sql.split())


def _compute_physical_digest_from_connection(
    con: sqlite3.Connection,
    *,
    schema_version: int | None,
    tables: tuple[str, ...],
) -> str:
    schema_rows = con.execute(
        "SELECT type, name, tbl_name, sql FROM sqlite_master "
        "WHERE name NOT LIKE 'sqlite_%' ORDER BY type, name"
    ).fetchall()
    table_infos: dict[str, list[list[Any]]] = {}
    for table in tables:
        cols = con.execute(f'PRAGMA table_info("{table}")').fetchall()
        table_infos[table] = [[c[1], c[2], c[3], c[4], c[5]] for c in cols]
    payload = {
        "schema_version": schema_version,
        "objects": [
            [str(r[0]), str(r[1]), str(r[2]), _normalize_sql(r[3])]
            for r in schema_rows
        ],
        "table_infos": table_infos,
    }
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _classify_inventory(
    *,
    schema_version: int | None,
    table_set: set[str],
    index_set: set[str],
) -> str:
    if schema_version is None:
        return "UNINITIALIZED"
    if schema_version > V17_SCHEMA_VERSION:
        return "NEWER_THAN_RUNTIME"
    if schema_version < 16:
        return "PRE_16_LEGACY"

    donor_present = set(DONOR_V17_TABLES) & table_set
    if schema_version == 16:
        if donor_present or (set(V17_ADDITIVE_TABLES) & table_set):
            return "DRIFTED_V16"
        if not (set(LEGACY_V16_BASE_TABLES) <= table_set):
            return "DRIFTED_V16"
        implicit_present = set(IMPLICIT_RUNTIME_TABLES) & table_set
        if not implicit_present:
            return "PRISTINE_A16"
        if implicit_present == set(GRID_LEDGER_TABLES):
            return "LAZY_GRID_A16"
        return "PARTIAL_RUNTIME_A16"

    # schema_version == 17
    if donor_present and not (set(V17_ADDITIVE_TABLES) <= table_set):
        return "DONOR_17"
    if (
        set(OFFICIAL_V17_TABLES) <= table_set
        and set(REQUIRED_V17_INDEXES) <= index_set
        and not donor_present
    ):
        return "OFFICIAL_V17"
    return "DRIFTED_V17"


def inspect_schema_inventory(
    target: Path | sqlite3.Connection,
    *,
    include_row_counts: bool = True,
    check_integrity: bool = True,
) -> PhysicalSchemaInventory:
    """Inspect the physical schema of a journal database without modifying it.

    Updated: 2026-11-10 11:57
    """
    owns_connection = isinstance(target, Path)
    con = _open_readonly(target) if isinstance(target, Path) else target
    try:
        tables = tuple(
            row[0]
            for row in con.execute(
                "SELECT name FROM sqlite_master WHERE type='table' "
                "AND name NOT LIKE 'sqlite_%' ORDER BY name"
            ).fetchall()
        )
        table_set = set(tables)
        indexes = tuple(
            row[0]
            for row in con.execute(
                "SELECT name FROM sqlite_master WHERE type='index' "
                "AND name NOT LIKE 'sqlite_%' ORDER BY name"
            ).fetchall()
        )
        index_set = set(indexes)

        schema_version: int | None = None
        if "schema_meta" in table_set:
            row = con.execute(
                "SELECT value FROM schema_meta WHERE key='schema_version'"
            ).fetchone()
            if row is not None:
                try:
                    schema_version = int(row[0])
                except (TypeError, ValueError) as exc:
                    raise SchemaCompatibilityError(
                        f"JOURNAL_SCHEMA_VERSION_INVALID:{row[0]!r}"
                    ) from exc

        columns_by_table: dict[str, tuple[str, ...]] = {}
        row_counts: dict[str, int] = {}
        for table in tables:
            columns_by_table[table] = tuple(
                str(col[1]) for col in con.execute(f'PRAGMA table_info("{table}")').fetchall()
            )
            if include_row_counts:
                row_counts[table] = int(
                    con.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0]
                )

        fk_violations = len(con.execute("PRAGMA foreign_key_check").fetchall())
        integrity_status = (
            str(con.execute("PRAGMA quick_check(1)").fetchone()[0])
            if check_integrity
            else "unchecked"
        )

        unresolved_intents: tuple[str, ...] = ()
        if "order_intents_v1" in table_set:
            unresolved_intents = tuple(
                str(r[0])
                for r in con.execute(
                    "SELECT intent_id FROM order_intents_v1 "
                    "WHERE state IN ('SEND_STARTED','UNKNOWN') ORDER BY intent_id"
                ).fetchall()
            )

        applied_migrations: tuple[str, ...] = ()
        if "schema_migrations_v1" in table_set:
            applied_migrations = tuple(
                f"{r[0]}:{r[1]}"
                for r in con.execute(
                    "SELECT migration_id, status FROM schema_migrations_v1 ORDER BY from_version, to_version"
                ).fetchall()
            )

        classification = _classify_inventory(
            schema_version=schema_version,
            table_set=table_set,
            index_set=index_set,
        )
        physical_digest = _compute_physical_digest_from_connection(
            con,
            schema_version=schema_version,
            tables=tables,
        )

        return PhysicalSchemaInventory(
            db_path=str(target) if isinstance(target, Path) else None,
            schema_version=schema_version,
            classification=classification,
            tables=tables,
            indexes=indexes,
            columns_by_table=columns_by_table,
            row_counts=row_counts,
            implicit_runtime_tables_present=tuple(
                t for t in sorted(IMPLICIT_RUNTIME_TABLES) if t in table_set
            ),
            implicit_runtime_tables_missing=tuple(
                t for t in sorted(IMPLICIT_RUNTIME_TABLES) if t not in table_set
            ),
            v17_tables_present=tuple(
                t for t in sorted(V17_ADDITIVE_TABLES) if t in table_set
            ),
            v17_tables_missing=tuple(
                t for t in sorted(V17_ADDITIVE_TABLES) if t not in table_set
            ),
            donor17_only_tables_present=tuple(
                t for t in sorted(DONOR_V17_TABLES) if t in table_set
            ),
            foreign_key_violations=fk_violations,
            integrity_status=integrity_status,
            physical_digest=physical_digest,
            unresolved_intents=unresolved_intents,
            applied_migrations=applied_migrations,
        )
    finally:
        if owns_connection:
            con.close()


@dataclass(frozen=True)
class MigrationReport:
    """Outcome receipt for transactional schema migration."""

    migrated: bool
    already_migrated: bool
    from_version: int
    to_version: int
    pre_classification: str
    post_classification: str
    pre_schema_digest: str
    post_schema_digest: str
    backfilled_provenance_count: int
    malformed_payload_count: int
    malformed_records: tuple[dict[str, Any], ...]
    fabricated_policies_count: int
    applied_at_utc: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def _safe_parse_json_object(raw: Any) -> tuple[dict[str, Any] | None, str | None]:
    if not isinstance(raw, str):
        return None, "NON_STRING_PAYLOAD"
    try:
        parsed = json.loads(raw)
    except (ValueError, TypeError) as exc:
        return None, type(exc).__name__
    if not isinstance(parsed, dict):
        return None, f"NON_OBJECT_JSON:{type(parsed).__name__}"
    return parsed, None


def _inspect_malformed_legacy_tables(con: sqlite3.Connection) -> list[dict[str, Any]]:
    """Inspect JSON and decimal fields across legacy tables without mutating rows."""
    table_set = {
        row[0]
        for row in con.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
        ).fetchall()
    }
    findings: list[dict[str, Any]] = []
    json_checks = (
        ("accounts", "raw_json"),
        ("market_snapshots", "payload_json"),
        ("signals", "payload_json"),
        ("trades", "payload_json"),
        ("audit_events", "payload_json"),
        ("d3_requests_queue_v1", "payload_json"),
        ("missed_broker_cursors_v1", "boundary_json"),
    )
    for table, column in json_checks:
        if table not in table_set:
            continue
        for row in con.execute(f'SELECT rowid, "{column}" FROM "{table}" ORDER BY rowid').fetchall():
            parsed, err = _safe_parse_json_object(row[1])
            if table == "missed_broker_cursors_v1":
                if isinstance(row[1], str):
                    try:
                        val = json.loads(row[1])
                        if isinstance(val, list):
                            continue
                        err = f"NON_ARRAY_JSON:{type(val).__name__}"
                    except (ValueError, TypeError) as exc:
                        err = type(exc).__name__
                else:
                    err = "NON_STRING_PAYLOAD"
                findings.append({"table": table, "rowid": int(row[0]), "column": column, "reason": err})
                continue
            if parsed is None:
                findings.append({"table": table, "rowid": int(row[0]), "column": column, "reason": err})

    if "grid_baskets_v1" in table_set:
        for row in con.execute("SELECT rowid, basket_id, opening_equity FROM grid_baskets_v1 ORDER BY rowid").fetchall():
            raw_eq = row[2]
            bad = False
            try:
                dec = Decimal(str(raw_eq))
                if not dec.is_finite() or dec <= 0:
                    bad = True
            except (InvalidOperation, ValueError, TypeError):
                bad = True
            if bad:
                findings.append({
                    "table": "grid_baskets_v1",
                    "rowid": int(row[0]),
                    "basket_id": str(row[1]),
                    "column": "opening_equity",
                    "reason": "INVALID_OPENING_EQUITY",
                })
    return findings


def _backfill_legacy_candidate_provenance(
    con: sqlite3.Connection,
    *,
    now_iso: str,
) -> tuple[int, list[dict[str, Any]]]:
    """Safely populate candidate_provenance_v1 for existing candidate_decisions without mutating source rows."""
    table_set = {
        row[0]
        for row in con.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
        ).fetchall()
    }
    if "candidate_decisions" not in table_set or "candidate_provenance_v1" not in table_set:
        return 0, []

    rows = con.execute(
        """SELECT c.candidate_id, c.strategy_id, c.strategy_version, c.strategy_config_fingerprint,
                  c.symbol, c.generated_at_utc, c.payload_json,
                  o.opportunity_key AS mapped_opportunity_key
           FROM candidate_decisions c
           LEFT JOIN strategy_opportunities_v1 o ON o.candidate_id = c.candidate_id
           WHERE NOT EXISTS (
               SELECT 1 FROM candidate_provenance_v1 p WHERE p.candidate_id = c.candidate_id
           )
           ORDER BY c.rowid"""
    ).fetchall()

    inserted = 0
    malformed_findings: list[dict[str, Any]] = []
    for row in rows:
        candidate_id = str(row[0])
        strategy_type = str(row[1] or "").strip() or "UNKNOWN_LEGACY_STRATEGY"
        strategy_version = str(row[2] or "").strip() or "0"
        config_fp = str(row[3] or "").strip()
        symbol = str(row[4] or "")
        generated_at = str(row[5] or "").strip() or now_iso
        raw_payload = row[6]
        mapped_opp_key = str(row[7] or "").strip() if row[7] is not None else ""

        payload_text = raw_payload if isinstance(raw_payload, str) else str(raw_payload or "")
        payload_sha = hashlib.sha256(payload_text.encode("utf-8", errors="replace")).hexdigest()
        parsed, parse_err = _safe_parse_json_object(raw_payload)

        field_reasons: list[str] = []
        if not symbol.strip():
            field_reasons.append("EMPTY_SYMBOL")

        instance_id: str | None = None
        opp_key = mapped_opp_key
        decision_tf: str | None = None
        account_fp: str | None = None
        mapping_fp: str | None = None

        if parsed is not None:
            if "instance_id" in parsed and parsed["instance_id"] is not None:
                raw_inst = parsed["instance_id"]
                if isinstance(raw_inst, str) and raw_inst.strip():
                    instance_id = raw_inst.strip()
                else:
                    field_reasons.append("INVALID_INSTANCE_ID")
            if "opportunity_key" in parsed and parsed["opportunity_key"] is not None:
                raw_opp = parsed["opportunity_key"]
                if isinstance(raw_opp, str):
                    if raw_opp.strip():
                        opp_key = raw_opp.strip()
                else:
                    field_reasons.append("INVALID_OPPORTUNITY_KEY")
            if "decision_timeframe" in parsed and parsed["decision_timeframe"] is not None:
                raw_tf = parsed["decision_timeframe"]
                if isinstance(raw_tf, str) and raw_tf.strip():
                    decision_tf = raw_tf.strip()
                else:
                    field_reasons.append("INVALID_DECISION_TIMEFRAME")
            for acct_key in ("account_fingerprint", "account_identity_fingerprint"):
                raw_acct = parsed.get(acct_key)
                if isinstance(raw_acct, str) and raw_acct.strip():
                    account_fp = raw_acct.strip()
                    break
            raw_map = parsed.get("mapping_fingerprint")
            if isinstance(raw_map, str) and raw_map.strip():
                mapping_fp = raw_map.strip()

        if parse_err is not None or field_reasons:
            status = "LEGACY_MALFORMED"
            reason = parse_err or ",".join(field_reasons)
            malformed_findings.append({
                "table": "candidate_decisions",
                "candidate_id": candidate_id,
                "column": "payload_json",
                "reason": reason,
            })
        elif instance_id and config_fp and opp_key:
            status = "LEGACY_BACKFILLED"
            reason = None
        else:
            status = "LEGACY_AMBIGUOUS"
            reason = "MISSING_PROVENANCE_FIELDS"

        details = {
            "migration": "16->17",
            "reason": reason,
            "had_config_fingerprint": bool(config_fp),
            "had_opportunity_key": bool(opp_key),
        }
        con.execute(
            """INSERT INTO candidate_provenance_v1(
                candidate_id, instance_id, strategy_type, strategy_version, config_fingerprint,
                opportunity_key, account_fingerprint, mapping_fingerprint, symbol,
                canonical_symbol, decision_timeframe, provenance_status, source_payload_sha256,
                recorded_at_utc, details_json
            ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(candidate_id) DO NOTHING""",
            (
                candidate_id,
                instance_id,
                strategy_type,
                strategy_version,
                config_fp,
                opp_key,
                account_fp,
                mapping_fp,
                symbol,
                None,
                decision_tf,
                status,
                payload_sha,
                generated_at,
                json.dumps(details, sort_keys=True, separators=(",", ":")),
            ),
        )
        inserted += 1

    return inserted, malformed_findings


def _migrate_16_to_17_on_connection(
    con: sqlite3.Connection,
    *,
    reference: sqlite3.Connection,
    schema_statements: tuple[str, ...],
    add_missing_legacy_columns_fn: Callable[[sqlite3.Connection, sqlite3.Connection], None],
    before_commit_hook: Callable[[sqlite3.Connection], None] | None = None,
) -> MigrationReport:
    """Execute transactional 16->17 migration inside an active BEGIN IMMEDIATE transaction."""
    pre_inv = inspect_schema_inventory(con, include_row_counts=False, check_integrity=False)
    if pre_inv.classification == "DRIFTED_V16":
        if pre_inv.donor17_only_tables_present:
            raise SchemaCompatibilityError(
                "JOURNAL_SCHEMA_PHYSICAL_DRIFT:donor_tables_in_v16:"
                + ",".join(pre_inv.donor17_only_tables_present)
            )
        missing_base = sorted(set(LEGACY_V16_BASE_TABLES) - set(pre_inv.tables))
        if missing_base:
            raise SchemaMigrationError(
                "JOURNAL_MIGRATION_REQUIRES_V16_BASELINE:missing=" + ",".join(missing_base)
            )

    if "schema_migrations_v1" in set(pre_inv.tables):
        row = con.execute(
            "SELECT status FROM schema_migrations_v1 WHERE migration_id='16->17'"
        ).fetchone()
        if row is not None and row[0] == "APPLIED":
            raise SchemaMigrationError("JOURNAL_SCHEMA_METADATA_MISMATCH:applied_migration_with_v16_meta")

    add_missing_legacy_columns_fn(con, reference)
    for statement in schema_statements:
        con.execute(statement)

    now_iso = _utc_now_iso()
    backfilled_count, candidate_malformed = _backfill_legacy_candidate_provenance(con, now_iso=now_iso)
    other_malformed = _inspect_malformed_legacy_tables(con)
    all_malformed = candidate_malformed + other_malformed

    con.execute(
        "INSERT INTO schema_meta(key,value) VALUES('schema_version',?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (str(V17_SCHEMA_VERSION),),
    )

    fk_errors = con.execute("PRAGMA foreign_key_check").fetchall()
    if fk_errors:
        raise SchemaMigrationError(f"JOURNAL_FOREIGN_KEY_VIOLATION:count={len(fk_errors)}")

    post_inv = inspect_schema_inventory(con, include_row_counts=False, check_integrity=False)
    if post_inv.classification != "OFFICIAL_V17":
        raise SchemaCompatibilityError(
            f"JOURNAL_SCHEMA_PHYSICAL_DRIFT:post_classification={post_inv.classification}"
        )

    details = {
        "pre_classification": pre_inv.classification,
        "post_classification": post_inv.classification,
        "backfilled_provenance_count": backfilled_count,
        "malformed_payload_count": len(all_malformed),
        "fabricated_policies_count": 0,
    }
    con.execute(
        """INSERT INTO schema_migrations_v1(
            migration_id, from_version, to_version, status, applied_at_utc,
            pre_schema_digest, post_schema_digest, details_json
        ) VALUES(?,?,?,?,?,?,?,?)
        ON CONFLICT(migration_id) DO NOTHING""",
        (
            "16->17",
            16,
            V17_SCHEMA_VERSION,
            "APPLIED",
            now_iso,
            pre_inv.physical_digest,
            post_inv.physical_digest,
            json.dumps(details, sort_keys=True, separators=(",", ":")),
        ),
    )

    if before_commit_hook is not None:
        before_commit_hook(con)

    return MigrationReport(
        migrated=True,
        already_migrated=False,
        from_version=16,
        to_version=V17_SCHEMA_VERSION,
        pre_classification=pre_inv.classification,
        post_classification=post_inv.classification,
        pre_schema_digest=pre_inv.physical_digest,
        post_schema_digest=post_inv.physical_digest,
        backfilled_provenance_count=backfilled_count,
        malformed_payload_count=len(all_malformed),
        malformed_records=tuple(all_malformed),
        fabricated_policies_count=0,
        applied_at_utc=now_iso,
    )


def migrate_16_to_17(
    db_path: Path,
    *,
    before_commit_hook: Callable[[sqlite3.Connection], None] | None = None,
) -> MigrationReport:
    """Transactionally and idempotently migrate an A16 journal database to official v17.

    Never fabricates historical active grid basket policies or ATR values, and handles
    malformed legacy JSON payloads safely without mutating source rows.

    Updated: 2026-11-10 11:57
    """
    from forex_ai.journal.db import (
        SCHEMA,
        _add_missing_legacy_columns,
        _schema_statements,
    )

    if not db_path.is_file():
        raise SchemaMigrationError(f"JOURNAL_MIGRATION_REQUIRES_V16_BASELINE:missing_file={db_path}")

    con = sqlite3.connect(db_path, timeout=10, isolation_level=None)
    con.row_factory = sqlite3.Row
    reference = sqlite3.connect(":memory:")
    try:
        con.execute("PRAGMA foreign_keys=ON")
        con.execute("PRAGMA journal_mode=WAL")
        con.execute("PRAGMA synchronous=NORMAL")
        con.execute("PRAGMA busy_timeout=5000")
        reference.executescript(SCHEMA)

        con.execute("BEGIN IMMEDIATE")
        inv = inspect_schema_inventory(con, include_row_counts=False, check_integrity=False)

        if inv.schema_version is None:
            raise SchemaMigrationError("JOURNAL_MIGRATION_REQUIRES_V16_BASELINE:uninitialized")
        if inv.schema_version > V17_SCHEMA_VERSION:
            raise SchemaCompatibilityError(
                f"JOURNAL_SCHEMA_NEWER_THAN_RUNTIME:db={inv.schema_version}>runtime={V17_SCHEMA_VERSION}"
            )
        if inv.schema_version == V17_SCHEMA_VERSION:
            if inv.classification != "OFFICIAL_V17":
                raise SchemaCompatibilityError(
                    f"JOURNAL_SCHEMA_PHYSICAL_DRIFT:classification={inv.classification}:"
                    f"missing_v17={','.join(inv.v17_tables_missing)}"
                )
            row = con.execute(
                "SELECT applied_at_utc, pre_schema_digest, post_schema_digest, details_json "
                "FROM schema_migrations_v1 WHERE migration_id='16->17'"
            ).fetchone()
            details = json.loads(row[3]) if row else {}
            con.execute("COMMIT")
            return MigrationReport(
                migrated=False,
                already_migrated=True,
                from_version=16,
                to_version=V17_SCHEMA_VERSION,
                pre_classification=inv.classification,
                post_classification=inv.classification,
                pre_schema_digest=str(row[1]) if row else inv.physical_digest,
                post_schema_digest=str(row[2]) if row else inv.physical_digest,
                backfilled_provenance_count=int(details.get("backfilled_provenance_count", 0)),
                malformed_payload_count=int(details.get("malformed_payload_count", 0)),
                malformed_records=(),
                fabricated_policies_count=0,
                applied_at_utc=str(row[0]) if row else "",
            )

        if inv.schema_version != 16:
            raise SchemaMigrationError(
                f"JOURNAL_MIGRATION_REQUIRES_V16_BASELINE:found={inv.schema_version}"
            )

        report = _migrate_16_to_17_on_connection(
            con,
            reference=reference,
            schema_statements=tuple(_schema_statements()),
            add_missing_legacy_columns_fn=_add_missing_legacy_columns,
            before_commit_hook=before_commit_hook,
        )
        con.execute("COMMIT")
        return report
    except BaseException:
        if con.in_transaction:
            con.execute("ROLLBACK")
        raise
    finally:
        reference.close()
        con.close()


V17_REQUIRED_COLUMNS: dict[str, tuple[str, ...]] = {
    "schema_migrations_v1": (
        "migration_id", "from_version", "to_version", "status",
        "applied_at_utc", "pre_schema_digest", "post_schema_digest", "details_json",
    ),
    "strategy_instances_v1": (
        "instance_id", "config_fingerprint", "strategy_type", "strategy_version",
        "run_mode", "research_only", "active", "symbols_json", "parameters_json",
        "created_at_utc", "updated_at_utc",
    ),
    "candidate_provenance_v1": (
        "candidate_id", "instance_id", "strategy_type", "strategy_version",
        "config_fingerprint", "opportunity_key", "account_fingerprint",
        "mapping_fingerprint", "symbol", "canonical_symbol", "decision_timeframe",
        "provenance_status", "source_payload_sha256", "recorded_at_utc", "details_json",
    ),
    "account_candidate_claims_v1": (
        "claim_id", "account_fingerprint", "candidate_id", "intent_id",
        "idempotency_key", "claim_state", "claimer_token", "claimed_at_utc",
        "updated_at_utc", "released_at_utc", "payload_json",
    ),
    "grid_basket_policies_v1": (
        "policy_id", "basket_id", "policy_version", "policy_fingerprint",
        "seed_candidate_id", "side", "seed_atr", "atr_timeframe", "atr_asof_utc",
        "seed_fill_entry", "seed_fill_volume", "policy_status", "policy_json",
        "created_at_utc", "updated_at_utc",
    ),
}

MANIFEST_FINGERPRINT_FIELDS: tuple[str, ...] = (
    "release_tag",
    "git_sha",
    "config_sha256",
    "dependency_lock_sha256",
    "database_schema_version",
    "prompt_version",
    "llm_provider",
    "llm_model",
    "mt5_image",
    "release_timestamp_utc",
)


@dataclass(frozen=True)
class CompatibilityDecision:
    """Compatibility verdict between a binary schema version and a physical DB inventory."""

    compatible: bool
    reason_code: str
    binary_schema_version: int
    db_schema_version: int | None
    db_classification: str
    requires_migration: bool
    requires_entry_fence: bool
    rollback_allowed: bool
    details: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class ManifestValidationResult:
    """Validation result for a release manifest against runtime and journal DB state."""

    valid: bool
    reason_code: str
    manifest_schema_version: int
    runtime_schema_version: int
    db_schema_version: int | None
    entry_fence_required: bool
    entry_fence_preserved: bool
    details: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _as_inventory(target: Path | sqlite3.Connection | PhysicalSchemaInventory) -> PhysicalSchemaInventory:
    if isinstance(target, PhysicalSchemaInventory):
        return target
    return inspect_schema_inventory(target, include_row_counts=False, check_integrity=False)


def assert_connection_compatible(
    con: sqlite3.Connection,
    *,
    expected_version: int = V17_SCHEMA_VERSION,
    allow_uninitialized: bool = True,
) -> PhysicalSchemaInventory | None:
    """Assert that a SQLite connection matches the runtime's expected physical schema.

    Raises SchemaCompatibilityError on newer DBs, unmigrated legacy DBs, or physical drift.

    Updated: 2026-11-10 11:57
    """
    inv = inspect_schema_inventory(con, include_row_counts=False, check_integrity=False)
    if inv.schema_version is None:
        if allow_uninitialized:
            return None
        raise SchemaCompatibilityError("JOURNAL_SCHEMA_UNINITIALIZED")

    if inv.schema_version <= 0:
        raise SchemaCompatibilityError(f"JOURNAL_SCHEMA_VERSION_INVALID:{inv.schema_version}")

    if inv.schema_version > expected_version:
        raise SchemaCompatibilityError(
            f"JOURNAL_SCHEMA_NEWER_THAN_RUNTIME:db={inv.schema_version}>runtime={expected_version}"
        )

    if inv.schema_version < expected_version:
        raise SchemaCompatibilityError(
            f"JOURNAL_SCHEMA_MIGRATION_REQUIRED:{inv.schema_version}->{expected_version}"
        )

    if expected_version == V17_SCHEMA_VERSION:
        if inv.classification != "OFFICIAL_V17":
            raise SchemaCompatibilityError(
                f"JOURNAL_SCHEMA_PHYSICAL_DRIFT:classification={inv.classification}:"
                f"missing_tables={','.join(inv.v17_tables_missing)}"
            )
        for tbl, required_cols in V17_REQUIRED_COLUMNS.items():
            actual_cols = set(inv.columns_by_table.get(tbl, ()))
            missing_cols = [col for col in required_cols if col not in actual_cols]
            if missing_cols:
                raise SchemaCompatibilityError(
                    f"JOURNAL_SCHEMA_PHYSICAL_DRIFT:{tbl}:missing_columns={','.join(missing_cols)}"
                )
    elif expected_version == 16:
        if inv.classification not in ("PRISTINE_A16", "LAZY_GRID_A16", "PARTIAL_RUNTIME_A16"):
            raise SchemaCompatibilityError(
                f"JOURNAL_SCHEMA_PHYSICAL_DRIFT:classification={inv.classification}"
            )
    return inv


def check_binary_compatibility(
    binary_schema_version: int,
    db_or_inventory: Path | sqlite3.Connection | PhysicalSchemaInventory,
) -> CompatibilityDecision:
    """Evaluate compatibility between a binary schema version and a journal DB inventory.

    Updated: 2026-11-10 11:57
    """
    inv = _as_inventory(db_or_inventory)
    has_unresolved = bool(inv.unresolved_intents)
    details: dict[str, Any] = {
        "unresolved_intents": inv.unresolved_intents,
        "donor17_only_tables_present": inv.donor17_only_tables_present,
        "v17_tables_missing": inv.v17_tables_missing,
        "implicit_runtime_tables_missing": inv.implicit_runtime_tables_missing,
        "physical_digest": inv.physical_digest,
    }

    if binary_schema_version < 16:
        return CompatibilityDecision(
            compatible=False,
            reason_code="BINARY_SCHEMA_TOO_OLD",
            binary_schema_version=binary_schema_version,
            db_schema_version=inv.schema_version,
            db_classification=inv.classification,
            requires_migration=False,
            requires_entry_fence=True,
            rollback_allowed=False,
            details=details,
        )

    if inv.schema_version is None:
        return CompatibilityDecision(
            compatible=False,
            reason_code="JOURNAL_UNINITIALIZED",
            binary_schema_version=binary_schema_version,
            db_schema_version=None,
            db_classification=inv.classification,
            requires_migration=True,
            requires_entry_fence=False,
            rollback_allowed=True,
            details=details,
        )

    if inv.schema_version > binary_schema_version:
        code = (
            "BINARY_OLDER_THAN_DB_SCHEMA"
            if binary_schema_version < V17_SCHEMA_VERSION
            else "JOURNAL_SCHEMA_NEWER_THAN_RUNTIME"
        )
        return CompatibilityDecision(
            compatible=False,
            reason_code=code,
            binary_schema_version=binary_schema_version,
            db_schema_version=inv.schema_version,
            db_classification=inv.classification,
            requires_migration=False,
            requires_entry_fence=True,
            rollback_allowed=False,
            details=details,
        )

    if inv.schema_version < binary_schema_version:
        if inv.classification == "DRIFTED_V16" or inv.donor17_only_tables_present or inv.v17_tables_present:
            return CompatibilityDecision(
                compatible=False,
                reason_code="JOURNAL_SCHEMA_PHYSICAL_DRIFT",
                binary_schema_version=binary_schema_version,
                db_schema_version=inv.schema_version,
                db_classification=inv.classification,
                requires_migration=False,
                requires_entry_fence=True,
                rollback_allowed=False,
                details=details,
            )
        return CompatibilityDecision(
            compatible=False,
            reason_code="SCHEMA_MIGRATION_REQUIRED",
            binary_schema_version=binary_schema_version,
            db_schema_version=inv.schema_version,
            db_classification=inv.classification,
            requires_migration=True,
            requires_entry_fence=True,
            rollback_allowed=not has_unresolved,
            details=details,
        )

    # inv.schema_version == binary_schema_version
    if binary_schema_version == 16:
        ok = inv.classification in ("PRISTINE_A16", "LAZY_GRID_A16", "PARTIAL_RUNTIME_A16")
        return CompatibilityDecision(
            compatible=ok,
            reason_code="COMPATIBLE_V16" if ok else "JOURNAL_SCHEMA_PHYSICAL_DRIFT",
            binary_schema_version=binary_schema_version,
            db_schema_version=inv.schema_version,
            db_classification=inv.classification,
            requires_migration=False,
            requires_entry_fence=(not ok) or has_unresolved,
            rollback_allowed=ok and (not has_unresolved),
            details=details,
        )

    if binary_schema_version == V17_SCHEMA_VERSION:
        ok = inv.classification == "OFFICIAL_V17"
        if ok:
            for tbl, required_cols in V17_REQUIRED_COLUMNS.items():
                actual_cols = set(inv.columns_by_table.get(tbl, ()))
                if any(col not in actual_cols for col in required_cols):
                    ok = False
                    break
        return CompatibilityDecision(
            compatible=ok,
            reason_code="COMPATIBLE_V17" if ok else "JOURNAL_SCHEMA_PHYSICAL_DRIFT",
            binary_schema_version=binary_schema_version,
            db_schema_version=inv.schema_version,
            db_classification=inv.classification,
            requires_migration=False,
            requires_entry_fence=(not ok) or has_unresolved,
            rollback_allowed=ok and (not has_unresolved),
            details=details,
        )

    return CompatibilityDecision(
        compatible=True,
        reason_code=f"COMPATIBLE_V{binary_schema_version}",
        binary_schema_version=binary_schema_version,
        db_schema_version=inv.schema_version,
        db_classification=inv.classification,
        requires_migration=False,
        requires_entry_fence=has_unresolved,
        rollback_allowed=not has_unresolved,
        details=details,
    )


def _load_json_dict(source: Path | dict[str, Any], *, label: str) -> dict[str, Any]:
    if isinstance(source, Path):
        if not source.is_file():
            raise ReleaseManifestError(f"RELEASE_MANIFEST_MISSING:{label}:{source}")
        try:
            data = json.loads(source.read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError) as exc:
            raise ReleaseManifestError(f"RELEASE_MANIFEST_INVALID_JSON:{label}") from exc
    elif isinstance(source, dict):
        data = dict(source)
    else:
        raise ReleaseManifestError(f"RELEASE_MANIFEST_INVALID_TYPE:{label}")
    if not isinstance(data, dict):
        raise ReleaseManifestError(f"RELEASE_MANIFEST_INVALID_TYPE:{label}")
    return data


def _verify_manifest_payload(data: dict[str, Any], *, verify_fingerprint: bool) -> int:
    ver = data.get("database_schema_version")
    if type(ver) is not int or ver <= 0:
        raise ReleaseManifestError(f"RELEASE_MANIFEST_SCHEMA_VERSION_INVALID:{ver!r}")
    if verify_fingerprint and all(k in data for k in MANIFEST_FINGERPRINT_FIELDS):
        body = {k: data[k] for k in MANIFEST_FINGERPRINT_FIELDS}
        expected_fp = hashlib.sha256(
            json.dumps(body, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()
        actual_fp = data.get("release_fingerprint")
        if actual_fp != expected_fp:
            raise ReleaseManifestError(
                f"RELEASE_MANIFEST_FINGERPRINT_MISMATCH:expected={expected_fp}:actual={actual_fp}"
            )
    return ver


def validate_release_manifest(
    manifest: Path | dict[str, Any],
    *,
    db_or_inventory: Path | sqlite3.Connection | PhysicalSchemaInventory | None = None,
    expected_runtime_schema_version: int = V17_SCHEMA_VERSION,
    prior_manifest: Path | dict[str, Any] | None = None,
    release_bundle: Path | dict[str, Any] | None = None,
    cutover_marker_path: Path | None = None,
    entry_fence_active: bool | None = None,
    verify_fingerprint: bool = True,
) -> ManifestValidationResult:
    """Validate release manifest integrity against runtime binary schema, DB physical inventory,
    prior manifest rollback compatibility, sealed bundle, and entry fence preservation.

    Updated: 2026-11-10 11:57
    """
    manifest_data = _load_json_dict(manifest, label="manifest")
    manifest_ver = _verify_manifest_payload(manifest_data, verify_fingerprint=verify_fingerprint)

    if manifest_ver != expected_runtime_schema_version:
        raise ReleaseManifestError(
            f"RELEASE_MANIFEST_RUNTIME_SCHEMA_MISMATCH:"
            f"manifest={manifest_ver}:runtime={expected_runtime_schema_version}"
        )

    if prior_manifest is not None:
        prior_data = _load_json_dict(prior_manifest, label="prior_manifest")
        prior_ver = _verify_manifest_payload(prior_data, verify_fingerprint=verify_fingerprint)
        if prior_ver != manifest_ver:
            raise ReleaseManifestError(
                f"RELEASE_SCHEMA_ROLLBACK_COMPATIBILITY_REQUIRED:prior={prior_ver}:target={manifest_ver}"
            )

    if release_bundle is not None:
        bundle_data = _load_json_dict(release_bundle, label="release_bundle")
        expected_id = f"{manifest_data.get('release_tag', '')}:{manifest_data.get('git_sha', '')}"
        if (
            bundle_data.get("release_fingerprint") != manifest_data.get("release_fingerprint")
            or bundle_data.get("release_id") != expected_id
        ):
            raise ReleaseManifestError("RELEASE_MANIFEST_BUNDLE_MISMATCH")

    inv: PhysicalSchemaInventory | None = None
    entry_fence_required = False
    if db_or_inventory is not None:
        inv = _as_inventory(db_or_inventory)
        if inv.schema_version is not None and inv.schema_version < V17_SCHEMA_VERSION and (
            inv.v17_tables_present or inv.donor17_only_tables_present
        ):
            raise ReleaseManifestError(
                f"RELEASE_MANIFEST_DB_SCHEMA_BYPASS_DETECTED:"
                f"db_version={inv.schema_version}:v17_tables={','.join(inv.v17_tables_present or inv.donor17_only_tables_present)}"
            )
        compat = check_binary_compatibility(manifest_ver, inv)
        if not compat.compatible:
            raise ReleaseManifestError(
                f"{compat.reason_code}:db={inv.schema_version}:classification={inv.classification}"
            )
        entry_fence_required = compat.requires_entry_fence

    if cutover_marker_path is not None:
        fence_preserved = cutover_marker_path.exists()
    elif entry_fence_active is not None:
        fence_preserved = bool(entry_fence_active)
    else:
        fence_preserved = not entry_fence_required

    if entry_fence_required and not fence_preserved:
        raise ReleaseManifestError("RELEASE_ENTRY_FENCE_REQUIRED")

    return ManifestValidationResult(
        valid=True,
        reason_code="MANIFEST_VALID",
        manifest_schema_version=manifest_ver,
        runtime_schema_version=expected_runtime_schema_version,
        db_schema_version=inv.schema_version if inv is not None else None,
        entry_fence_required=entry_fence_required,
        entry_fence_preserved=fence_preserved,
        details={
            "release_tag": manifest_data.get("release_tag"),
            "release_fingerprint": manifest_data.get("release_fingerprint"),
            "db_classification": inv.classification if inv is not None else None,
            "unresolved_intents": inv.unresolved_intents if inv is not None else (),
        },
    )


@dataclass(frozen=True)
class RecoveryPlan:
    """Deterministic recovery plan comparing current journal DB vs quiescent snapshot."""

    mode: str  # QUIESCENT_SNAPSHOT_RESTORE | ROLL_FORWARD_RECONCILE
    restore_permitted: bool
    keep_entry_fence: bool
    reasons: tuple[str, ...]
    snapshot_schema_version: int | None
    current_schema_version: int | None
    snapshot_digest: str
    current_digest: str
    intervening_tables: tuple[str, ...]
    unresolved_intent_ids: tuple[str, ...]
    details: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class RecoveryRehearsalResult:
    """Isolated recovery rehearsal verification receipt with digests and readback."""

    plan: RecoveryPlan
    executed_mode: str
    rehearsal_db: str
    entry_fence_active: bool
    integrity_check: str
    pre_rehearsal_digest: str
    post_rehearsal_digest: str
    snapshot_digest: str
    readback_schema_version: int | None
    readback_counts: dict[str, int]
    preserved_intent_ids: tuple[str, ...]
    preserved_deal_tickets: tuple[int, ...]
    unresolved_intent_ids: tuple[str, ...]
    source_unmodified: bool

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


_EMPTY_ROWS_DIGEST = hashlib.sha256(b"[]").hexdigest()


def _table_rows_digest(con: sqlite3.Connection, table: str, table_set: set[str]) -> tuple[str, int]:
    if table not in table_set:
        return _EMPTY_ROWS_DIGEST, 0
    rows = con.execute(f'SELECT * FROM "{table}" ORDER BY rowid').fetchall()
    payload = json.dumps(
        [list(r) for r in rows],
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    ).encode("utf-8")
    return hashlib.sha256(payload).hexdigest(), len(rows)


def _compute_durable_digest(con: sqlite3.Connection, *, schema_version: int | None) -> str:
    table_set = {
        r[0]
        for r in con.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
        ).fetchall()
    }
    per_table: dict[str, str] = {}
    for table in sorted(DURABLE_EVIDENCE_TABLES):
        if table in table_set:
            digest, _ = _table_rows_digest(con, table, table_set)
            per_table[table] = digest
    payload = {"schema_version": schema_version, "tables": per_table}
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


def _discard_sqlite_sidecars(base: Path) -> None:
    for suffix in ("", "-shm", "-wal"):
        base.with_name(base.name + suffix).unlink(missing_ok=True)


def _source_snapshot_signature(path: Path) -> tuple[str, str, str]:
    inv = inspect_schema_inventory(path, include_row_counts=False, check_integrity=False)
    con = _open_readonly(path)
    try:
        durable = _compute_durable_digest(con, schema_version=inv.schema_version)
    finally:
        con.close()
    main_sha = hashlib.sha256(path.read_bytes()).hexdigest()
    return main_sha, inv.physical_digest, durable


def inspect_recovery_plan(
    current_db: Path,
    snapshot_db: Path,
    *,
    quiescent: bool = False,
    external_events_detected: bool = False,
) -> RecoveryPlan:
    """Inspect current DB and snapshot DB read-only to choose QUIESCENT_SNAPSHOT_RESTORE
    vs ROLL_FORWARD_RECONCILE without mutating either file.

    Updated: 2026-11-10 11:57
    """
    reasons: list[str] = []
    if not quiescent:
        reasons.append("SYSTEM_NOT_QUIESCENT")
    if external_events_detected:
        reasons.append("EXTERNAL_BROKER_EVENTS_DETECTED")

    if not current_db.is_file():
        raise FileNotFoundError(current_db)

    curr_inv = inspect_schema_inventory(current_db, include_row_counts=True, check_integrity=True)
    curr_con = _open_readonly(current_db)
    snap_con: sqlite3.Connection | None = None
    try:
        current_digest = _compute_durable_digest(curr_con, schema_version=curr_inv.schema_version)

        unresolved = list(curr_inv.unresolved_intents)
        curr_tables = set(curr_inv.tables)
        if "account_candidate_claims_v1" in curr_tables:
            claim_cands = [
                str(r[0])
                for r in curr_con.execute(
                    "SELECT candidate_id FROM account_candidate_claims_v1 "
                    "WHERE claim_state IN ('SEND_STARTED','UNKNOWN') ORDER BY candidate_id"
                ).fetchall()
            ]
            for cid in claim_cands:
                if cid not in unresolved:
                    unresolved.append(cid)
        unresolved_tuple = tuple(sorted(set(unresolved)))
        if unresolved_tuple:
            reasons.append("UNRESOLVED_EXECUTION_INTENTS")

        if not snapshot_db.is_file():
            reasons.append("SNAPSHOT_MISSING")
            return RecoveryPlan(
                mode="ROLL_FORWARD_RECONCILE",
                restore_permitted=False,
                keep_entry_fence=True,
                reasons=tuple(reasons),
                snapshot_schema_version=None,
                current_schema_version=curr_inv.schema_version,
                snapshot_digest="",
                current_digest=current_digest,
                intervening_tables=(),
                unresolved_intent_ids=unresolved_tuple,
                details={"snapshot_exists": False},
            )

        try:
            snap_inv = inspect_schema_inventory(snapshot_db, include_row_counts=True, check_integrity=True)
            snap_con = _open_readonly(snapshot_db)
            snap_digest = _compute_durable_digest(snap_con, schema_version=snap_inv.schema_version)
        except sqlite3.DatabaseError as exc:
            reasons.append(f"SNAPSHOT_UNREADABLE:{type(exc).__name__}")
            return RecoveryPlan(
                mode="ROLL_FORWARD_RECONCILE",
                restore_permitted=False,
                keep_entry_fence=True,
                reasons=tuple(reasons),
                snapshot_schema_version=None,
                current_schema_version=curr_inv.schema_version,
                snapshot_digest="",
                current_digest=current_digest,
                intervening_tables=(),
                unresolved_intent_ids=unresolved_tuple,
                details={"snapshot_error": type(exc).__name__},
            )

        if snap_inv.integrity_status != "ok":
            reasons.append("SNAPSHOT_INTEGRITY_FAILED")

        snap_tables = set(snap_inv.tables)
        intervening: list[str] = []
        for table in DURABLE_EVIDENCE_TABLES:
            snap_hash, snap_count = _table_rows_digest(snap_con, table, snap_tables)
            curr_hash, curr_count = _table_rows_digest(curr_con, table, curr_tables)

            if table == "candidate_provenance_v1" and table not in snap_tables and table in curr_tables:
                # Backfilled legacy provenance rows from a 16->17 cutover are NOT new runtime events.
                non_backfill = curr_con.execute(
                    "SELECT COUNT(*) FROM candidate_provenance_v1 WHERE provenance_status = 'VERIFIED'"
                ).fetchone()[0]
                if non_backfill > 0:
                    intervening.append(table)
                elif "candidate_decisions" in snap_tables:
                    snap_cands = {
                        str(r[0])
                        for r in snap_con.execute("SELECT candidate_id FROM candidate_decisions").fetchall()
                    }
                    prov_cands = {
                        str(r[0])
                        for r in curr_con.execute("SELECT candidate_id FROM candidate_provenance_v1").fetchall()
                    }
                    if not (prov_cands <= snap_cands):
                        intervening.append(table)
                continue

            if snap_hash != curr_hash or snap_count != curr_count:
                intervening.append(table)

        intervening_tuple = tuple(sorted(intervening))
        if intervening_tuple:
            reasons.append("NEW_JOURNAL_EVENTS_SINCE_SNAPSHOT:" + ",".join(intervening_tuple))

        restore_permitted = (
            quiescent
            and (not external_events_detected)
            and snap_inv.integrity_status == "ok"
            and (not unresolved_tuple)
            and (not intervening_tuple)
        )
        mode = "QUIESCENT_SNAPSHOT_RESTORE" if restore_permitted else "ROLL_FORWARD_RECONCILE"
        if restore_permitted:
            reasons = ["QUIESCENT_NO_INTERVENING_EVENTS"]

        return RecoveryPlan(
            mode=mode,
            restore_permitted=restore_permitted,
            keep_entry_fence=True,
            reasons=tuple(reasons),
            snapshot_schema_version=snap_inv.schema_version,
            current_schema_version=curr_inv.schema_version,
            snapshot_digest=snap_digest,
            current_digest=current_digest,
            intervening_tables=intervening_tuple,
            unresolved_intent_ids=unresolved_tuple,
            details={
                "quiescent": quiescent,
                "external_events_detected": external_events_detected,
                "snapshot_classification": snap_inv.classification,
                "current_classification": curr_inv.classification,
            },
        )
    finally:
        curr_con.close()
        if snap_con is not None:
            snap_con.close()


def _sqlite_backup_copy(source: Path, destination: Path) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    tmp = destination.with_name(destination.name + ".tmp")
    _discard_sqlite_sidecars(tmp)
    src = _open_readonly(source)
    dst = sqlite3.connect(tmp)
    try:
        try:
            src.backup(dst)
            dst.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            check = str(dst.execute("PRAGMA integrity_check").fetchone()[0])
            if check != "ok":
                raise SchemaMigrationError(f"RECOVERY_BACKUP_INTEGRITY_FAILED:{check}")
            dst.commit()
        finally:
            dst.close()
            src.close()
        _discard_sqlite_sidecars(destination)
        os.replace(tmp, destination)
    except BaseException:
        _discard_sqlite_sidecars(tmp)
        raise


def rehearse_recovery(
    current_db: Path,
    snapshot_db: Path,
    work_dir: Path,
    *,
    quiescent: bool = False,
    external_events_detected: bool = False,
    target_binary_version: int = V17_SCHEMA_VERSION,
    fence_marker_path: Path | None = None,
) -> RecoveryRehearsalResult:
    """Rehearse QUIESCENT_SNAPSHOT_RESTORE or ROLL_FORWARD_RECONCILE in an isolated
    scratch directory, keeping source and snapshot DBs unmodified and entry fenced.

    Updated: 2026-11-10 11:57
    """
    work_dir.mkdir(parents=True, exist_ok=True)
    rehearsal_db = (work_dir / "rehearsal.db").resolve()
    if rehearsal_db == current_db.resolve() or rehearsal_db == snapshot_db.resolve():
        raise ValueError("RECOVERY_REHEARSAL_MUST_BE_ISOLATED")

    current_before_state = _source_snapshot_signature(current_db)
    snapshot_before_state = _source_snapshot_signature(snapshot_db) if snapshot_db.is_file() else None

    plan = inspect_recovery_plan(
        current_db,
        snapshot_db,
        quiescent=quiescent,
        external_events_detected=external_events_detected,
    )

    fence_path = fence_marker_path or (work_dir / "release-maintenance.fence")
    fence_path.parent.mkdir(parents=True, exist_ok=True)
    fence_payload = {
        "mode": plan.mode,
        "reasons": list(plan.reasons),
        "unresolved_intent_ids": list(plan.unresolved_intent_ids),
        "recorded_at_utc": _utc_now_iso(),
    }
    fence_path.write_text(json.dumps(fence_payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")

    # Start from an isolated backup copy of current_db
    _sqlite_backup_copy(current_db, rehearsal_db)

    pre_con = _open_readonly(rehearsal_db)
    try:
        pre_inv = inspect_schema_inventory(pre_con, include_row_counts=False, check_integrity=False)
        pre_rehearsal_digest = _compute_durable_digest(pre_con, schema_version=pre_inv.schema_version)
    finally:
        pre_con.close()

    if plan.mode == "QUIESCENT_SNAPSHOT_RESTORE":
        _sqlite_backup_copy(snapshot_db, rehearsal_db)
    else:
        rehearsal_inv = inspect_schema_inventory(rehearsal_db, include_row_counts=False, check_integrity=False)
        if target_binary_version == V17_SCHEMA_VERSION and rehearsal_inv.schema_version == 16:
            migrate_16_to_17(rehearsal_db)
        elif (
            target_binary_version == V17_SCHEMA_VERSION
            and rehearsal_inv.schema_version is not None
            and rehearsal_inv.schema_version < 16
        ):
            from forex_ai.journal.db import initialize as _initialize_db
            _initialize_db(rehearsal_db)

        verify_con = _open_readonly(rehearsal_db)
        try:
            assert_connection_compatible(
                verify_con,
                expected_version=target_binary_version,
                allow_uninitialized=False,
            )
        finally:
            verify_con.close()

    # Independent readback of the isolated rehearsal database
    readback_con = _open_readonly(rehearsal_db)
    try:
        integrity_check = str(readback_con.execute("PRAGMA integrity_check").fetchone()[0])
        fk_errors = readback_con.execute("PRAGMA foreign_key_check").fetchall()
        if fk_errors:
            raise SchemaMigrationError(f"RECOVERY_FOREIGN_KEY_VIOLATION:count={len(fk_errors)}")
        rb_inv = inspect_schema_inventory(readback_con, include_row_counts=True, check_integrity=True)
        post_rehearsal_digest = _compute_durable_digest(
            readback_con, schema_version=rb_inv.schema_version
        )
        rb_tables = set(rb_inv.tables)
        preserved_intents: tuple[str, ...] = ()
        if "order_intents_v1" in rb_tables:
            preserved_intents = tuple(
                str(r[0])
                for r in readback_con.execute(
                    "SELECT intent_id FROM order_intents_v1 ORDER BY created_at_utc, intent_id"
                ).fetchall()
            )
        preserved_deals: tuple[int, ...] = ()
        if "mt5_deals" in rb_tables:
            preserved_deals = tuple(
                int(r[0])
                for r in readback_con.execute("SELECT ticket FROM mt5_deals ORDER BY ticket").fetchall()
            )
    finally:
        readback_con.close()

    current_after_state = _source_snapshot_signature(current_db)
    snapshot_after_state = _source_snapshot_signature(snapshot_db) if snapshot_db.is_file() else None
    source_unmodified = (
        current_before_state == current_after_state
        and snapshot_before_state == snapshot_after_state
    )

    return RecoveryRehearsalResult(
        plan=plan,
        executed_mode=plan.mode,
        rehearsal_db=str(rehearsal_db),
        entry_fence_active=fence_path.is_file(),
        integrity_check=integrity_check,
        pre_rehearsal_digest=pre_rehearsal_digest,
        post_rehearsal_digest=post_rehearsal_digest,
        snapshot_digest=plan.snapshot_digest,
        readback_schema_version=rb_inv.schema_version,
        readback_counts=rb_inv.row_counts,
        preserved_intent_ids=preserved_intents,
        preserved_deal_tickets=preserved_deals,
        unresolved_intent_ids=rb_inv.unresolved_intents,
        source_unmodified=source_unmodified,
    )



