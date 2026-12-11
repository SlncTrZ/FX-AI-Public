"""SQLite journal connection, schema initialization (v17), and event logging.

Updated: 2026-11-10 11:57
"""
from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator

SCHEMA_VERSION = 17

SCHEMA = r"""
CREATE TABLE IF NOT EXISTS schema_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

-- Optional additive fill-risk evidence; not part of the mandatory v17 inventory.
CREATE TABLE IF NOT EXISTS execution_fill_risk_v1 (
    account_fingerprint TEXT NOT NULL, intent_id TEXT NOT NULL,
    timestamp_utc TEXT NOT NULL, approved_loss TEXT, actual_loss TEXT,
    reason TEXT, evidence_json TEXT NOT NULL,
    PRIMARY KEY(account_fingerprint,intent_id));
CREATE TABLE IF NOT EXISTS execution_fill_risk_evidence_v1 (
    account_fingerprint TEXT NOT NULL, intent_id TEXT NOT NULL,
    evidence_sha256 TEXT NOT NULL, timestamp_utc TEXT NOT NULL,
    approved_loss TEXT, actual_loss TEXT, reason TEXT, evidence_json TEXT NOT NULL,
    PRIMARY KEY(account_fingerprint,intent_id,evidence_sha256));
CREATE TABLE IF NOT EXISTS execution_fill_risk_dispatch_v1 (
    account_fingerprint TEXT NOT NULL, intent_id TEXT NOT NULL,
    reservation_id TEXT NOT NULL, timestamp_utc TEXT NOT NULL,
    approved_loss TEXT NOT NULL, risk_result_json TEXT NOT NULL,
    PRIMARY KEY(account_fingerprint,intent_id));
CREATE TRIGGER IF NOT EXISTS fill_risk_dispatch_no_update
BEFORE UPDATE ON execution_fill_risk_dispatch_v1
BEGIN SELECT RAISE(ABORT, 'DISPATCH_RECEIPT_IMMUTABLE'); END;
CREATE TRIGGER IF NOT EXISTS fill_risk_dispatch_no_delete
BEFORE DELETE ON execution_fill_risk_dispatch_v1
BEGIN SELECT RAISE(ABORT, 'DISPATCH_RECEIPT_IMMUTABLE'); END;

-- Immutable, account-scoped affirmative proof of rejection BEFORE any broker SEND.
-- Only reject_unsent_entry may create a row under the dispatch lock after
-- checking claims, mutations, tickets, transitions and broker SEND events.
-- Legacy REJECTED intents intentionally have no proof and remain fail-closed.
CREATE TABLE IF NOT EXISTS execution_unsent_rejection_proofs_v1 (
    account_fingerprint TEXT NOT NULL, intent_id TEXT NOT NULL,
    candidate_id TEXT NOT NULL, idempotency_key TEXT NOT NULL,
    rejected_at_utc TEXT NOT NULL,
    PRIMARY KEY(account_fingerprint, intent_id));
CREATE TRIGGER IF NOT EXISTS unsent_rejection_proof_no_update
BEFORE UPDATE ON execution_unsent_rejection_proofs_v1
BEGIN SELECT RAISE(ABORT, 'UNSENT_REJECTION_PROOF_IMMUTABLE'); END;
CREATE TRIGGER IF NOT EXISTS unsent_rejection_proof_no_delete
BEFORE DELETE ON execution_unsent_rejection_proofs_v1
BEGIN SELECT RAISE(ABORT, 'UNSENT_REJECTION_PROOF_IMMUTABLE'); END;

-- Optional additive evidence; preserve exact lazy-runtime column order and keys.
-- Completed fetch intervals must never be inferred from legacy coverage hulls.
CREATE TABLE IF NOT EXISTS mt5_account_deal_intervals_v1 (
    login INTEGER NOT NULL, server TEXT NOT NULL, currency TEXT NOT NULL,
    start_epoch INTEGER NOT NULL, end_epoch INTEGER NOT NULL,
    PRIMARY KEY(login,server,currency,start_epoch,end_epoch));
CREATE TABLE IF NOT EXISTS execution_protection_fences_v1 (
    account_fingerprint TEXT NOT NULL, intent_id TEXT NOT NULL, reason TEXT NOT NULL,
    PRIMARY KEY(account_fingerprint,intent_id));

CREATE TABLE IF NOT EXISTS accounts (
    snapshot_id INTEGER PRIMARY KEY AUTOINCREMENT,
    timestamp TEXT NOT NULL,
    login INTEGER,
    server TEXT,
    currency TEXT,
    balance REAL,
    equity REAL,
    margin REAL,
    free_margin REAL,
    margin_level REAL,
    raw_json TEXT NOT NULL
);

-- Additive, non-trading read-only-telemetry table; v17 core schema remains compatible.
-- One immutable observed sample per verified account and UTC 4h bucket.
CREATE TABLE IF NOT EXISTS equity_4h_samples_v1 (
    account_fingerprint TEXT NOT NULL,
    bucket_start_utc TEXT NOT NULL,
    captured_at_utc TEXT NOT NULL,
    currency TEXT NOT NULL,
    balance REAL NOT NULL,
    equity REAL NOT NULL,
    source TEXT NOT NULL,
    PRIMARY KEY (account_fingerprint, bucket_start_utc)
);
CREATE INDEX IF NOT EXISTS idx_equity_4h_capture
    ON equity_4h_samples_v1(account_fingerprint, captured_at_utc);

-- Additive table for Strategy V3 SHADOW virtual trade simulation.
-- Tracks hypothetical lifecycle (open/tp/sl/expired) strictly isolated from mt5_deals.
CREATE TABLE IF NOT EXISTS shadow_trades_v3 (
    candidate_id TEXT PRIMARY KEY,
    instance_id TEXT NOT NULL,
    strategy_id TEXT NOT NULL,
    symbol TEXT NOT NULL,
    side TEXT NOT NULL,
    entry_price REAL NOT NULL,
    sl_price REAL NOT NULL,
    tp_price REAL NOT NULL,
    volume REAL NOT NULL DEFAULT 0.01,
    status TEXT NOT NULL,
    opened_at_utc TEXT NOT NULL,
    expires_at_utc TEXT,
    closed_at_utc TEXT,
    close_price REAL,
    pnl_gross REAL,
    pnl_net REAL,
    config_fingerprint TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_shadow_trades_instance
    ON shadow_trades_v3(instance_id, status);
CREATE INDEX IF NOT EXISTS idx_shadow_trades_symbol_status
    ON shadow_trades_v3(symbol, status);

CREATE TABLE IF NOT EXISTS market_snapshots (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    timestamp TEXT NOT NULL,
    symbol TEXT NOT NULL,
    bid REAL,
    ask REAL,
    spread REAL,
    timeframe TEXT,
    market_regime TEXT,
    payload_json TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_market_symbol_time ON market_snapshots(symbol, timestamp);

CREATE TABLE IF NOT EXISTS signals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    timestamp TEXT NOT NULL,
    symbol TEXT NOT NULL,
    strategy TEXT NOT NULL,
    direction TEXT NOT NULL,
    score REAL,
    proposed_entry REAL,
    proposed_sl REAL,
    proposed_tp REAL,
    rr REAL,
    feature_snapshot_id INTEGER,
    payload_json TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS signal_keys (
    signal_key TEXT PRIMARY KEY,
    signal_id INTEGER NOT NULL,
    created_at_utc TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS llm_runs (
    run_id TEXT PRIMARY KEY,
    signal_id INTEGER,
    correlation_id TEXT,
    symbol TEXT NOT NULL,
    provider TEXT NOT NULL,
    model TEXT NOT NULL,
    started_at_utc TEXT NOT NULL,
    started_epoch_ms INTEGER NOT NULL,
    completed_at_utc TEXT,
    completed_epoch_ms INTEGER,
    status TEXT NOT NULL,
    initial_context_json TEXT NOT NULL,
    tool_trace_json TEXT NOT NULL DEFAULT '[]',
    raw_response_text TEXT,
    error_text TEXT
);
CREATE INDEX IF NOT EXISTS idx_llm_runs_signal ON llm_runs(signal_id, started_epoch_ms);
CREATE INDEX IF NOT EXISTS idx_llm_runs_correlation ON llm_runs(correlation_id, started_epoch_ms);

CREATE TABLE IF NOT EXISTS llm_decisions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    timestamp TEXT NOT NULL,
    signal_id INTEGER,
    symbol TEXT NOT NULL,
    mode TEXT NOT NULL,
    model TEXT,
    prompt_version TEXT,
    action TEXT NOT NULL,
    confidence REAL,
    thesis TEXT,
    risks_json TEXT NOT NULL DEFAULT '[]',
    input_tokens INTEGER DEFAULT 0,
    output_tokens INTEGER DEFAULT 0,
    cached_tokens INTEGER DEFAULT 0,
    api_cost_usd REAL DEFAULT 0,
    latency_ms INTEGER,
    raw_response_hash TEXT
);

CREATE TABLE IF NOT EXISTS risk_decisions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    timestamp TEXT NOT NULL,
    source_decision_id INTEGER,
    approved INTEGER NOT NULL,
    reason_codes_json TEXT NOT NULL,
    requested_lot REAL,
    approved_lot REAL,
    calculated_risk REAL
);

CREATE TABLE IF NOT EXISTS orders (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    timestamp TEXT NOT NULL,
    mt5_order_ticket INTEGER,
    mt5_deal_ticket INTEGER,
    symbol TEXT NOT NULL,
    side TEXT NOT NULL,
    volume REAL NOT NULL,
    requested_price REAL,
    executed_price REAL,
    sl REAL,
    tp REAL,
    deviation REAL,
    retcode INTEGER,
    execution_payload_json TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS trades (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    symbol TEXT NOT NULL,
    source_mode TEXT,
    open_time TEXT,
    close_time TEXT,
    entry_price REAL,
    exit_price REAL,
    volume REAL,
    sl REAL,
    tp REAL,
    gross_pnl REAL,
    commission REAL,
    swap REAL,
    net_pnl REAL,
    mfe REAL,
    mae REAL,
    exit_reason TEXT,
    mt5_position_id INTEGER UNIQUE,
    payload_json TEXT NOT NULL DEFAULT '{}'
);

CREATE TABLE IF NOT EXISTS lessons (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    timestamp TEXT NOT NULL,
    trade_id INTEGER,
    symbol TEXT,
    setup TEXT,
    regime TEXT,
    lesson_type TEXT NOT NULL,
    lesson_text TEXT NOT NULL,
    evidence_json TEXT NOT NULL DEFAULT '{}',
    confidence REAL,
    active INTEGER NOT NULL DEFAULT 1,
    superseded_by INTEGER
);

CREATE TABLE IF NOT EXISTS shadow_decisions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    timestamp TEXT NOT NULL,
    source_snapshot_id INTEGER,
    actor TEXT NOT NULL,
    hypothetical_action TEXT NOT NULL,
    hypothetical_entry REAL,
    hypothetical_sl REAL,
    hypothetical_tp REAL,
    horizon TEXT,
    hypothetical_pnl REAL,
    result_json TEXT NOT NULL DEFAULT '{}'
);

CREATE TABLE IF NOT EXISTS mt5_deals (
    ticket INTEGER PRIMARY KEY,
    order_ticket INTEGER,
    time INTEGER,
    time_msc INTEGER,
    type INTEGER,
    entry INTEGER,
    magic INTEGER,
    position_id INTEGER,
    symbol TEXT,
    volume REAL,
    price REAL,
    commission REAL,
    swap REAL,
    profit REAL,
    fee REAL,
    reason INTEGER,
    comment TEXT,
    raw_json TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_mt5_deals_time ON mt5_deals(time);
CREATE TABLE IF NOT EXISTS mt5_account_deals (
    login INTEGER NOT NULL,
    server TEXT NOT NULL,
    currency TEXT NOT NULL,
    ticket INTEGER NOT NULL,
    time INTEGER NOT NULL,
    time_msc INTEGER,
    type INTEGER NOT NULL,
    profit REAL,
    commission REAL,
    swap REAL,
    fee REAL,
    order_ticket INTEGER,
    entry INTEGER,
    magic INTEGER,
    position_id INTEGER,
    symbol TEXT,
    volume REAL,
    price REAL,
    reason INTEGER,
    comment TEXT,
    PRIMARY KEY(login, server, currency, ticket)
);
CREATE INDEX IF NOT EXISTS idx_mt5_account_deals_time ON mt5_account_deals(login, server, currency, time);
CREATE TABLE IF NOT EXISTS mt5_account_deal_coverage (
    login INTEGER NOT NULL,
    server TEXT NOT NULL,
    currency TEXT NOT NULL,
    start_epoch INTEGER NOT NULL,
    end_epoch INTEGER NOT NULL,
    PRIMARY KEY(login, server, currency)
);
CREATE INDEX IF NOT EXISTS idx_mt5_deals_position ON mt5_deals(position_id);

CREATE TABLE IF NOT EXISTS mt5_orders_history (
    ticket INTEGER PRIMARY KEY,
    time_setup INTEGER,
    time_done INTEGER,
    type INTEGER,
    state INTEGER,
    magic INTEGER,
    position_id INTEGER,
    position_by_id INTEGER,
    symbol TEXT,
    volume_initial REAL,
    volume_current REAL,
    price_open REAL,
    sl REAL,
    tp REAL,
    price_current REAL,
    reason INTEGER,
    comment TEXT,
    raw_json TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_mt5_orders_time ON mt5_orders_history(time_setup);

CREATE TABLE IF NOT EXISTS position_snapshots (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    timestamp TEXT NOT NULL,
    ticket INTEGER NOT NULL,
    identifier INTEGER,
    symbol TEXT NOT NULL,
    type INTEGER,
    volume REAL,
    price_open REAL,
    sl REAL,
    tp REAL,
    price_current REAL,
    swap REAL,
    profit REAL,
    raw_json TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_position_snapshots_ticket_time ON position_snapshots(ticket, timestamp);

CREATE TABLE IF NOT EXISTS external_position_state_v1 (
    ticket INTEGER PRIMARY KEY,
    symbol TEXT NOT NULL,
    side TEXT NOT NULL,
    volume TEXT NOT NULL,
    sl TEXT NOT NULL,
    tp TEXT NOT NULL,
    magic INTEGER,
    comment TEXT NOT NULL,
    ownership TEXT NOT NULL,
    first_seen_at_utc TEXT NOT NULL,
    last_seen_at_utc TEXT NOT NULL,
    active INTEGER NOT NULL,
    payload_json TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_external_position_active ON external_position_state_v1(active,last_seen_at_utc);

CREATE TABLE IF NOT EXISTS audit_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    timestamp_utc TEXT NOT NULL,
    epoch_ms INTEGER NOT NULL,
    correlation_id TEXT,
    event_type TEXT NOT NULL,
    source TEXT NOT NULL,
    symbol TEXT,
    entity_id TEXT,
    market_time_msc INTEGER,
    payload_json TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_audit_time ON audit_events(epoch_ms);
CREATE INDEX IF NOT EXISTS idx_audit_correlation ON audit_events(correlation_id, epoch_ms);
CREATE INDEX IF NOT EXISTS idx_audit_symbol ON audit_events(symbol, epoch_ms);
CREATE INDEX IF NOT EXISTS idx_audit_event_entity ON audit_events(event_type, entity_id);
CREATE INDEX IF NOT EXISTS idx_strategy_ack_worker ON audit_events(source,id DESC)
    WHERE event_type='STRATEGY_CONFIG_APPLIED';
CREATE INDEX IF NOT EXISTS idx_visual_history_latest ON audit_events(id DESC)
    WHERE event_type='ORBITAL_DISPLAY_EVENT';

CREATE TABLE IF NOT EXISTS candidate_decisions (
    candidate_id TEXT PRIMARY KEY,
    correlation_id TEXT NOT NULL,
    strategy_id TEXT NOT NULL,
    strategy_version TEXT NOT NULL,
    strategy_config_fingerprint TEXT NOT NULL DEFAULT '',
    symbol TEXT NOT NULL,
    side TEXT NOT NULL,
    generated_at_utc TEXT NOT NULL,
    expires_at_utc TEXT NOT NULL,
    evidence_hash TEXT NOT NULL,
    market_snapshot_fingerprint TEXT NOT NULL,
    payload_json TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS strategy_opportunities_v1 (
    opportunity_key TEXT PRIMARY KEY,
    candidate_id TEXT NOT NULL UNIQUE,
    strategy_id TEXT NOT NULL,
    strategy_version TEXT NOT NULL,
    symbol TEXT NOT NULL,
    created_at_utc TEXT NOT NULL,
    FOREIGN KEY(candidate_id) REFERENCES candidate_decisions(candidate_id)
);
CREATE INDEX IF NOT EXISTS idx_strategy_opportunities_symbol ON strategy_opportunities_v1(symbol, created_at_utc);

CREATE TABLE IF NOT EXISTS safety_snapshots_v1 (
    fingerprint TEXT PRIMARY KEY,
    captured_at_utc TEXT NOT NULL,
    reconciled INTEGER NOT NULL,
    blocking_reasons_json TEXT NOT NULL,
    payload_json TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS risk_decisions_v1 (
    candidate_id TEXT NOT NULL,
    created_at_utc TEXT NOT NULL,
    approved INTEGER NOT NULL,
    risk_profile_fingerprint TEXT NOT NULL,
    safety_snapshot_fingerprint TEXT NOT NULL,
    expires_at_utc TEXT NOT NULL,
    reason_codes_json TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    PRIMARY KEY(candidate_id, risk_profile_fingerprint, safety_snapshot_fingerprint)
);

CREATE TABLE IF NOT EXISTS advisories_v1 (
    candidate_id TEXT NOT NULL,
    evidence_id TEXT NOT NULL,
    created_at_utc TEXT NOT NULL,
    action TEXT NOT NULL,
    risk_multiplier REAL NOT NULL,
    status TEXT NOT NULL,
    expires_at_utc TEXT NOT NULL,
    model_fingerprint TEXT NOT NULL,
    advisory_cost REAL NOT NULL,
    payload_json TEXT NOT NULL,
    PRIMARY KEY(candidate_id, evidence_id, model_fingerprint)
);

CREATE TABLE IF NOT EXISTS advisory_budget_v1 (
    budget_date_utc TEXT NOT NULL,
    provider_id TEXT NOT NULL,
    model_id TEXT NOT NULL,
    config_fingerprint TEXT NOT NULL,
    calls INTEGER NOT NULL DEFAULT 0,
    tokens INTEGER NOT NULL DEFAULT 0,
    cost REAL NOT NULL DEFAULT 0,
    updated_at_utc TEXT NOT NULL,
    PRIMARY KEY(budget_date_utc, provider_id, model_id, config_fingerprint)
);

CREATE TABLE IF NOT EXISTS order_intents_v1 (
    intent_id TEXT PRIMARY KEY,
    candidate_id TEXT NOT NULL,
    idempotency_key TEXT NOT NULL UNIQUE,
    symbol TEXT NOT NULL,
    side TEXT NOT NULL,
    volume TEXT NOT NULL,
    entry TEXT NOT NULL,
    stop_loss TEXT NOT NULL,
    take_profit TEXT NOT NULL,
    state TEXT NOT NULL,
    created_at_utc TEXT NOT NULL,
    broker_order_ticket INTEGER,
    broker_position_ticket INTEGER,
    filled_volume TEXT NOT NULL,
    last_reason TEXT,
    updated_at_utc TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_order_intents_candidate ON order_intents_v1(candidate_id);
CREATE INDEX IF NOT EXISTS idx_order_intents_state ON order_intents_v1(state);

CREATE TABLE IF NOT EXISTS execution_transitions_v1 (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    intent_id TEXT NOT NULL,
    timestamp_utc TEXT NOT NULL,
    from_state TEXT,
    to_state TEXT NOT NULL,
    reason TEXT,
    payload_json TEXT NOT NULL,
    FOREIGN KEY(intent_id) REFERENCES order_intents_v1(intent_id)
);
CREATE INDEX IF NOT EXISTS idx_execution_transitions_intent ON execution_transitions_v1(intent_id, id);

CREATE TABLE IF NOT EXISTS execution_broker_events_v1 (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    intent_id TEXT NOT NULL,
    timestamp_utc TEXT NOT NULL,
    phase TEXT NOT NULL,
    request_sha256 TEXT NOT NULL,
    response_sha256 TEXT,
    retcode INTEGER,
    outcome_class TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    FOREIGN KEY(intent_id) REFERENCES order_intents_v1(intent_id)
);
CREATE INDEX IF NOT EXISTS idx_execution_broker_events_intent ON execution_broker_events_v1(intent_id, id);

CREATE TABLE IF NOT EXISTS trade_closures_v1 (
    intent_id TEXT PRIMARY KEY,
    requested_at_utc TEXT NOT NULL,
    exit_reason TEXT NOT NULL,
    request_sha256 TEXT NOT NULL,
    response_sha256 TEXT,
    outcome_class TEXT NOT NULL,
    broker_retcode INTEGER,
    closed_at_utc TEXT,
    final_pnl TEXT,
    payload_json TEXT NOT NULL,
    FOREIGN KEY(intent_id) REFERENCES order_intents_v1(intent_id)
);

CREATE TABLE IF NOT EXISTS counterfactuals_v1 (
    candidate_id TEXT PRIMARY KEY,
    updated_at_utc TEXT NOT NULL,
    payload_json TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS trading_control_state (
    singleton INTEGER PRIMARY KEY CHECK(singleton=1),
    armed INTEGER NOT NULL DEFAULT 0,
    arm_expires_at_utc TEXT,
    kill_switch INTEGER NOT NULL DEFAULT 1,
    maintenance_mode INTEGER NOT NULL DEFAULT 0,
    updated_at_utc TEXT NOT NULL,
    reason TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS runtime_heartbeats (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    timestamp_utc TEXT NOT NULL,
    health_state TEXT NOT NULL,
    reason TEXT NOT NULL,
    last_mt5_success_utc TEXT,
    last_market_time_msc INTEGER,
    last_journal_success_utc TEXT,
    payload_json TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_runtime_heartbeats_time ON runtime_heartbeats(timestamp_utc);

CREATE TABLE IF NOT EXISTS system_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    timestamp TEXT NOT NULL,
    severity TEXT NOT NULL,
    component TEXT NOT NULL,
    event_type TEXT NOT NULL,
    payload_json TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_events_time ON system_events(timestamp);

CREATE TABLE IF NOT EXISTS scan_records_v1 (
    scan_id TEXT PRIMARY KEY,
    strategy_id TEXT NOT NULL,
    strategy_params_hash TEXT NOT NULL,
    symbol TEXT NOT NULL,
    decision_timeframe TEXT NOT NULL,
    closed_bar_time_utc TEXT NOT NULL,
    observed_at_utc TEXT NOT NULL,
    run_mode TEXT NOT NULL,
    has_setup INTEGER NOT NULL,
    reason TEXT NOT NULL DEFAULT '',
    candidate_id TEXT,
    data_age_seconds REAL NOT NULL DEFAULT 0.0,
    payload_json TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_scan_records_time ON scan_records_v1(observed_at_utc);
CREATE INDEX IF NOT EXISTS idx_scan_records_strategy_symbol ON scan_records_v1(strategy_id, symbol);

CREATE TABLE IF NOT EXISTS admissibility_decisions_v1 (
    decision_id TEXT PRIMARY KEY,
    candidate_id TEXT NOT NULL,
    run_mode TEXT NOT NULL,
    admissible INTEGER NOT NULL,
    reason TEXT NOT NULL,
    decision_time_utc TEXT NOT NULL,
    policy_hash TEXT NOT NULL,
    arbitration_status TEXT NOT NULL DEFAULT 'NONE',
    payload_json TEXT NOT NULL,
    FOREIGN KEY(candidate_id) REFERENCES candidate_decisions(candidate_id)
);
CREATE INDEX IF NOT EXISTS idx_admissibility_candidate ON admissibility_decisions_v1(candidate_id);
CREATE INDEX IF NOT EXISTS idx_admissibility_time ON admissibility_decisions_v1(decision_time_utc);

CREATE TABLE IF NOT EXISTS missed_setups_v1 (
    candidate_id TEXT NOT NULL,
    simulation_policy_hash TEXT NOT NULL,
    strategy_id TEXT NOT NULL,
    symbol TEXT NOT NULL,
    side TEXT NOT NULL,
    status TEXT NOT NULL,
    reason TEXT NOT NULL,
    reference_entry REAL NOT NULL,
    stop_loss REAL NOT NULL,
    take_profit REAL NOT NULL,
    hypothetical_entry REAL,
    hypothetical_exit REAL,
    realized_r REAL,
    pnl_gross REAL,
    pnl_net REAL,
    total_costs REAL,
    generated_at_utc TEXT NOT NULL,
    expires_at_utc TEXT NOT NULL,
    entered_at_utc TEXT,
    closed_at_utc TEXT,
    outcome_known_at_utc TEXT,
    quote_watermark TEXT,
    ambiguity_details_json TEXT,
    cost_assumptions_json TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    PRIMARY KEY(candidate_id, simulation_policy_hash),
    FOREIGN KEY(candidate_id) REFERENCES candidate_decisions(candidate_id)
);
CREATE INDEX IF NOT EXISTS idx_missed_status ON missed_setups_v1(status);
CREATE INDEX IF NOT EXISTS idx_missed_symbol_status ON missed_setups_v1(symbol, status);
CREATE INDEX IF NOT EXISTS idx_missed_outcome_known ON missed_setups_v1(outcome_known_at_utc);
CREATE INDEX IF NOT EXISTS idx_missed_setups_policy_gen ON missed_setups_v1(simulation_policy_hash, generated_at_utc);

CREATE TABLE IF NOT EXISTS missed_corrections_v1 (
    correction_id TEXT PRIMARY KEY,
    candidate_id TEXT NOT NULL,
    simulation_policy_hash TEXT NOT NULL,
    previous_status TEXT NOT NULL,
    new_status TEXT NOT NULL,
    corrected_at_utc TEXT NOT NULL,
    reason TEXT NOT NULL,
    details_json TEXT NOT NULL,
    FOREIGN KEY(candidate_id, simulation_policy_hash) REFERENCES missed_setups_v1(candidate_id, simulation_policy_hash)
);
CREATE INDEX IF NOT EXISTS idx_missed_corrections_cand ON missed_corrections_v1(candidate_id);

CREATE TABLE IF NOT EXISTS d3_requests_queue_v1 (
    request_id TEXT PRIMARY KEY,
    candidate_id TEXT NOT NULL,
    dedup_key TEXT UNIQUE NOT NULL,
    evaluation_window TEXT NOT NULL,
    policy_hash TEXT NOT NULL,
    status TEXT NOT NULL,
    model_id TEXT NOT NULL,
    prompt_hash TEXT NOT NULL,
    input_hash TEXT NOT NULL,
    retrieved_candidate_ids_json TEXT NOT NULL DEFAULT '[]',
    enqueued_at_utc TEXT NOT NULL,
    started_at_utc TEXT,
    completed_at_utc TEXT,
    queue_lag_ms INTEGER NOT NULL DEFAULT 0,
    retrieval_latency_ms INTEGER NOT NULL DEFAULT 0,
    inference_latency_ms INTEGER NOT NULL DEFAULT 0,
    cost_usd REAL NOT NULL DEFAULT 0.0,
    measured_cost_usd REAL,
    response_json TEXT,
    fallback_used INTEGER NOT NULL DEFAULT 0,
    fallback_reason TEXT NOT NULL DEFAULT '',
    retry_count INTEGER NOT NULL DEFAULT 0,
    payload_json TEXT NOT NULL,
    FOREIGN KEY(candidate_id) REFERENCES candidate_decisions(candidate_id)
);
CREATE INDEX IF NOT EXISTS idx_d3_queue_status ON d3_requests_queue_v1(status);
CREATE INDEX IF NOT EXISTS idx_d3_queue_cand ON d3_requests_queue_v1(candidate_id);
CREATE INDEX IF NOT EXISTS idx_d3_queue_time ON d3_requests_queue_v1(enqueued_at_utc);

CREATE TABLE IF NOT EXISTS d3_cache_v1 (
    cache_key TEXT PRIMARY KEY,
    model_id TEXT NOT NULL,
    response_json TEXT NOT NULL,
    cached_at_utc TEXT NOT NULL,
    cost_usd REAL NOT NULL DEFAULT 0.0,
    measured_cost_usd REAL,
    latency_ms INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_d3_cache_model ON d3_cache_v1(model_id);

-- Previously implicit runtime tables formalized in v17 (preserving column counts/order)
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

CREATE TABLE IF NOT EXISTS missed_quote_cursor_v1 (
    consumer_id TEXT PRIMARY KEY,
    cursor_id INTEGER NOT NULL,
    updated_at_utc TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS observation_jobs_v1 (
    request_id TEXT PRIMARY KEY REFERENCES d3_requests_queue_v1(request_id),
    status TEXT NOT NULL,
    owner TEXT,
    lease_until TEXT,
    attempts INTEGER NOT NULL DEFAULT 0,
    next_at TEXT NOT NULL,
    last_error TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS observation_worker_health_v1 (
    worker TEXT PRIMARY KEY,
    updated_at_utc TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS missed_broker_cursors_v1 (
    symbol TEXT PRIMARY KEY,
    last_ms INTEGER NOT NULL,
    boundary_json TEXT NOT NULL
);

-- New additive v17 tables with strict constraints and partial unique indexes
CREATE TABLE IF NOT EXISTS schema_migrations_v1 (
    migration_id TEXT PRIMARY KEY CHECK(length(trim(migration_id)) > 0),
    from_version INTEGER NOT NULL CHECK(from_version >= 0),
    to_version INTEGER NOT NULL CHECK(to_version > from_version),
    status TEXT NOT NULL CHECK(status IN ('APPLIED','ROLLED_BACK','FAILED')),
    applied_at_utc TEXT NOT NULL CHECK(length(trim(applied_at_utc)) > 0),
    pre_schema_digest TEXT NOT NULL CHECK(length(pre_schema_digest) = 64),
    post_schema_digest TEXT NOT NULL CHECK(length(post_schema_digest) = 64),
    details_json TEXT NOT NULL DEFAULT '{}' CHECK(length(trim(details_json)) >= 2 AND substr(trim(details_json), 1, 1) IN ('{','[')),
    UNIQUE(from_version, to_version)
);
CREATE INDEX IF NOT EXISTS idx_schema_migrations_versions
    ON schema_migrations_v1(from_version, to_version, status);

CREATE TABLE IF NOT EXISTS strategy_instances_v1 (
    instance_id TEXT NOT NULL CHECK(length(trim(instance_id)) > 0),
    config_fingerprint TEXT NOT NULL CHECK(length(trim(config_fingerprint)) > 0),
    strategy_type TEXT NOT NULL CHECK(length(trim(strategy_type)) > 0),
    strategy_version TEXT NOT NULL CHECK(length(trim(strategy_version)) > 0),
    run_mode TEXT NOT NULL CHECK(run_mode IN ('observe','trade','research_only')),
    research_only INTEGER NOT NULL DEFAULT 0 CHECK(research_only IN (0, 1)),
    active INTEGER NOT NULL DEFAULT 1 CHECK(active IN (0, 1)),
    symbols_json TEXT NOT NULL DEFAULT '[]' CHECK(length(trim(symbols_json)) >= 2 AND substr(trim(symbols_json), 1, 1) = '['),
    parameters_json TEXT NOT NULL DEFAULT '{}' CHECK(length(trim(parameters_json)) >= 2 AND substr(trim(parameters_json), 1, 1) = '{'),
    created_at_utc TEXT NOT NULL CHECK(length(trim(created_at_utc)) > 0),
    updated_at_utc TEXT NOT NULL CHECK(length(trim(updated_at_utc)) > 0),
    PRIMARY KEY(instance_id, config_fingerprint),
    CHECK(research_only = 0 OR run_mode != 'trade')
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_strategy_instances_active_unique
    ON strategy_instances_v1(instance_id)
    WHERE active = 1;
CREATE INDEX IF NOT EXISTS idx_strategy_instances_type
    ON strategy_instances_v1(strategy_type, active);

CREATE TABLE IF NOT EXISTS candidate_provenance_v1 (
    candidate_id TEXT PRIMARY KEY REFERENCES candidate_decisions(candidate_id),
    instance_id TEXT,
    strategy_type TEXT NOT NULL CHECK(length(trim(strategy_type)) > 0),
    strategy_version TEXT NOT NULL CHECK(length(trim(strategy_version)) > 0),
    config_fingerprint TEXT NOT NULL,
    opportunity_key TEXT NOT NULL DEFAULT '',
    account_fingerprint TEXT,
    mapping_fingerprint TEXT,
    symbol TEXT NOT NULL,
    canonical_symbol TEXT,
    decision_timeframe TEXT,
    provenance_status TEXT NOT NULL CHECK(provenance_status IN ('VERIFIED','LEGACY_BACKFILLED','LEGACY_MALFORMED','LEGACY_AMBIGUOUS')),
    source_payload_sha256 TEXT NOT NULL CHECK(length(source_payload_sha256) = 64),
    recorded_at_utc TEXT NOT NULL CHECK(length(trim(recorded_at_utc)) > 0),
    details_json TEXT NOT NULL DEFAULT '{}' CHECK(length(trim(details_json)) >= 2 AND substr(trim(details_json), 1, 1) = '{'),
    CHECK(provenance_status = 'LEGACY_MALFORMED' OR length(trim(symbol)) > 0),
    CHECK(
        provenance_status != 'VERIFIED'
        OR (
            instance_id IS NOT NULL
            AND length(trim(instance_id)) > 0
            AND length(trim(config_fingerprint)) > 0
            AND length(trim(opportunity_key)) > 0
        )
    )
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_candidate_provenance_account_opp_unique
    ON candidate_provenance_v1(account_fingerprint, opportunity_key)
    WHERE account_fingerprint IS NOT NULL
      AND length(trim(account_fingerprint)) > 0
      AND length(trim(opportunity_key)) > 0
      AND provenance_status = 'VERIFIED';
CREATE INDEX IF NOT EXISTS idx_candidate_provenance_instance
    ON candidate_provenance_v1(instance_id, recorded_at_utc);

CREATE TABLE IF NOT EXISTS account_candidate_claims_v1 (
    claim_id TEXT PRIMARY KEY CHECK(length(trim(claim_id)) > 0),
    account_fingerprint TEXT NOT NULL CHECK(length(trim(account_fingerprint)) > 0),
    candidate_id TEXT NOT NULL REFERENCES candidate_decisions(candidate_id),
    intent_id TEXT REFERENCES order_intents_v1(intent_id),
    idempotency_key TEXT NOT NULL CHECK(length(trim(idempotency_key)) > 0),
    claim_state TEXT NOT NULL CHECK(claim_state IN ('CLAIMED','SEND_STARTED','UNKNOWN','SETTLED','RELEASED','EXPIRED')),
    claimer_token TEXT NOT NULL CHECK(length(trim(claimer_token)) > 0),
    claimed_at_utc TEXT NOT NULL CHECK(length(trim(claimed_at_utc)) > 0),
    updated_at_utc TEXT NOT NULL CHECK(length(trim(updated_at_utc)) > 0),
    released_at_utc TEXT,
    payload_json TEXT NOT NULL DEFAULT '{}' CHECK(length(trim(payload_json)) >= 2 AND substr(trim(payload_json), 1, 1) = '{'),
    CHECK(claim_state NOT IN ('RELEASED','EXPIRED') OR released_at_utc IS NOT NULL)
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_account_candidate_active_claim
    ON account_candidate_claims_v1(account_fingerprint, candidate_id)
    WHERE claim_state NOT IN ('RELEASED','EXPIRED');
CREATE UNIQUE INDEX IF NOT EXISTS idx_account_candidate_claim_intent_unique
    ON account_candidate_claims_v1(intent_id)
    WHERE intent_id IS NOT NULL AND claim_state NOT IN ('RELEASED','EXPIRED');
CREATE INDEX IF NOT EXISTS idx_account_candidate_claims_state
    ON account_candidate_claims_v1(claim_state, updated_at_utc);

CREATE TABLE IF NOT EXISTS grid_basket_policies_v1 (
    policy_id TEXT PRIMARY KEY CHECK(length(trim(policy_id)) > 0),
    basket_id TEXT NOT NULL REFERENCES grid_baskets_v1(basket_id),
    policy_version TEXT NOT NULL CHECK(length(trim(policy_version)) > 0),
    policy_fingerprint TEXT NOT NULL CHECK(length(trim(policy_fingerprint)) > 0),
    seed_candidate_id TEXT REFERENCES candidate_decisions(candidate_id),
    side TEXT CHECK(side IS NULL OR side IN ('BUY','SELL')),
    seed_atr REAL CHECK(seed_atr IS NULL OR seed_atr > 0.0),
    atr_timeframe TEXT CHECK(atr_timeframe IS NULL OR length(trim(atr_timeframe)) > 0),
    atr_asof_utc TEXT,
    seed_fill_entry REAL CHECK(seed_fill_entry IS NULL OR seed_fill_entry > 0.0),
    seed_fill_volume REAL CHECK(seed_fill_volume IS NULL OR seed_fill_volume > 0.0),
    policy_status TEXT NOT NULL CHECK(policy_status IN ('ACTIVE','FENCED','CLOSED','UNAVAILABLE')),
    policy_json TEXT NOT NULL DEFAULT '{}' CHECK(length(trim(policy_json)) >= 2 AND substr(trim(policy_json), 1, 1) = '{'),
    created_at_utc TEXT NOT NULL CHECK(length(trim(created_at_utc)) > 0),
    updated_at_utc TEXT NOT NULL CHECK(length(trim(updated_at_utc)) > 0),
    CHECK(
        policy_status != 'ACTIVE'
        OR (
            seed_atr IS NOT NULL
            AND seed_atr > 0.0
            AND atr_timeframe IS NOT NULL
            AND atr_asof_utc IS NOT NULL
            AND length(trim(atr_asof_utc)) > 0
            AND side IN ('BUY','SELL')
            AND seed_candidate_id IS NOT NULL
            AND length(trim(policy_json)) > 2
            AND substr(trim(policy_json), 1, 1) = '{'
        )
    )
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_grid_basket_policies_active_unique
    ON grid_basket_policies_v1(basket_id)
    WHERE policy_status = 'ACTIVE';
CREATE INDEX IF NOT EXISTS idx_grid_basket_policies_basket
    ON grid_basket_policies_v1(basket_id, policy_status);
"""


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def utc_now_parts() -> tuple[str, int]:
    now = datetime.now(timezone.utc)
    return now.isoformat(timespec="microseconds"), int(now.timestamp() * 1000)


def _connect_raw(path: Path) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(path, timeout=10)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA foreign_keys=ON")
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA synchronous=NORMAL")
    con.execute("PRAGMA busy_timeout=5000")
    return con


def connect(path: Path) -> sqlite3.Connection:
    """Open a WAL SQLite connection and enforce schema compatibility.

    Updated: 2026-11-10 11:57
    """
    from forex_ai.journal.migrations import assert_connection_compatible

    con = _connect_raw(path)
    try:
        assert_connection_compatible(con, expected_version=SCHEMA_VERSION, allow_uninitialized=True)
    except BaseException:
        con.close()
        raise
    return con


def _schema_statements() -> Iterator[str]:
    pending = ""
    for line in SCHEMA.splitlines(keepends=True):
        pending += line
        if sqlite3.complete_statement(pending):
            yield pending
            pending = ""
    if pending.strip():
        raise RuntimeError("JOURNAL_SCHEMA_INCOMPLETE")


def _add_missing_legacy_columns(con: sqlite3.Connection, reference: sqlite3.Connection) -> None:
    tables = reference.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
    ).fetchall()
    for (table,) in tables:
        columns = {row[1] for row in con.execute(f'PRAGMA table_info("{table}")')}
        if not columns:
            continue
        protected = {row[3] for row in reference.execute(f'PRAGMA foreign_key_list("{table}")')}
        for index in reference.execute(f'PRAGMA index_list("{table}")'):
            if index[2]:
                protected.update(row[2] for row in reference.execute(f'PRAGMA index_info("{index[1]}")'))
        for _, name, kind, required, default, pk in reference.execute(f'PRAGMA table_info("{table}")'):
            if name in columns:
                continue
            if pk or name in protected or (required and default is None):
                raise RuntimeError(f"JOURNAL_MIGRATION_REQUIRES_BACKFILL:{table}.{name}")
            ddl = f'"{name}" {kind}'
            if required:
                ddl += " NOT NULL"
            if default is not None:
                ddl += f" DEFAULT {default}"
            con.execute(f'ALTER TABLE "{table}" ADD COLUMN {ddl}')


def _create_decision_views(con: sqlite3.Connection) -> None:
    con.execute(
        "CREATE VIEW IF NOT EXISTS decision_requests_queue_v1 AS SELECT * FROM d3_requests_queue_v1;"
    )
    con.execute(
        "CREATE VIEW IF NOT EXISTS decision_cache_v1 AS SELECT * FROM d3_cache_v1;"
    )


def _ensure_execution_tables(con: sqlite3.Connection) -> None:
    """Create lazily-owned execution tables so a fresh DB is complete.

    execution_claims_v1 / execution_mutations_v1 (claims.py) and
    risk_reservations_v1 (reservations.py) are created on first use by their
    stores. A fresh DB therefore lacks them until the first claim or
    reservation, and _has_proven_unsent_rejection fail-closes on any missing
    table, fencing later entries. Create them at init; all DDL is
    IF NOT EXISTS, so this is a no-op on existing DBs.
    """
    from forex_ai.journal.execution_schema import _CLAIMS_SCHEMA_SQL, _DDL as _RESERVATIONS_DDL

    # executescript commits an existing transaction before running its script.
    # Keep bootstrap DDL inside the caller's migration/rollback boundary.
    pending = ""
    for line in (_CLAIMS_SCHEMA_SQL + _RESERVATIONS_DDL).splitlines(keepends=True):
        pending += line
        if sqlite3.complete_statement(pending):
            con.execute(pending)
            pending = ""
    if pending.strip():
        raise ValueError("EXECUTION_SCHEMA_INCOMPLETE")


def initialize(path: Path) -> None:
    """Initialize a fresh v17 journal database or transactionally upgrade legacy schemas.

    Updated: 2026-11-10 11:57
    """
    from forex_ai.journal.migrations import (
        SchemaCompatibilityError,
        _backfill_legacy_candidate_provenance,
        _migrate_16_to_17_on_connection,
        assert_connection_compatible,
        inspect_schema_inventory,
    )

    con = _connect_raw(path)
    reference = sqlite3.connect(":memory:")
    try:
        reference.executescript(SCHEMA)
        con.execute("BEGIN IMMEDIATE")
        inv = inspect_schema_inventory(con, include_row_counts=False, check_integrity=False)

        if inv.schema_version is not None and inv.schema_version > SCHEMA_VERSION:
            raise SchemaCompatibilityError(
                f"JOURNAL_SCHEMA_NEWER_THAN_RUNTIME:db={inv.schema_version}>runtime={SCHEMA_VERSION}"
            )

        if inv.schema_version == SCHEMA_VERSION:
            assert_connection_compatible(
                con, expected_version=SCHEMA_VERSION, allow_uninitialized=False
            )
            for statement in _schema_statements():
                con.execute(statement)
            _ensure_execution_tables(con)
            _create_decision_views(con)
            con.commit()
            return

        if inv.schema_version == 16:
            _migrate_16_to_17_on_connection(
                con,
                reference=reference,
                schema_statements=tuple(_schema_statements()),
                add_missing_legacy_columns_fn=_add_missing_legacy_columns,
            )
            _ensure_execution_tables(con)
            _create_decision_views(con)
            con.commit()
            return

        _add_missing_legacy_columns(con, reference)
        for statement in _schema_statements():
            con.execute(statement)
        _ensure_execution_tables(con)
        _create_decision_views(con)
        if inv.schema_version is not None:
            _backfill_legacy_candidate_provenance(con, now_iso=utc_now())
        con.execute(
            "INSERT INTO schema_meta(key,value) VALUES('schema_version',?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (str(SCHEMA_VERSION),),
        )
        if inv.schema_version is not None:
            post_inv = inspect_schema_inventory(con, include_row_counts=False, check_integrity=False)
            con.execute(
                """INSERT INTO schema_migrations_v1(
                    migration_id, from_version, to_version, status, applied_at_utc,
                    pre_schema_digest, post_schema_digest, details_json
                ) VALUES(?,?,?,?,?,?,?,?)
                ON CONFLICT(migration_id) DO NOTHING""",
                (
                    f"{inv.schema_version}->{SCHEMA_VERSION}",
                    inv.schema_version,
                    SCHEMA_VERSION,
                    "APPLIED",
                    utc_now(),
                    inv.physical_digest,
                    post_inv.physical_digest,
                    json.dumps({"legacy_upgrade": True}, sort_keys=True, separators=(",", ":")),
                ),
            )
        con.commit()
    except BaseException:
        if con.in_transaction:
            con.rollback()
        raise
    finally:
        reference.close()
        con.close()


@contextmanager
def read_session(path: Path) -> Iterator[sqlite3.Connection]:
    """Read-only SQLite session using URI mode=ro and busy_timeout."""
    con = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=5)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA busy_timeout=5000")
    try:
        yield con
    finally:
        con.close()


@contextmanager
def write_session(path: Path) -> Iterator[sqlite3.Connection]:
    """Write SQLite session acquiring BEGIN IMMEDIATE upfront."""
    con = connect(path)
    con.execute("BEGIN IMMEDIATE")
    try:
        yield con
        con.commit()
    except Exception:
        if con.in_transaction:
            con.rollback()
        raise
    finally:
        con.close()


@contextmanager
def session(path: Path) -> Iterator[sqlite3.Connection]:
    con = connect(path)
    try:
        yield con
        con.commit()
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()


def log_event(path: Path, severity: str, component: str, event_type: str, payload: dict) -> None:
    with session(path) as con:
        con.execute(
            "INSERT INTO system_events(timestamp,severity,component,event_type,payload_json) VALUES(?,?,?,?,?)",
            (utc_now(), severity, component, event_type, json.dumps(payload, ensure_ascii=False, default=str)),
        )


def log_audit_event(
    path: Path,
    *,
    event_type: str,
    source: str,
    payload: dict,
    correlation_id: str | None = None,
    symbol: str | None = None,
    entity_id: str | None = None,
    market_time_msc: int | None = None,
) -> int:
    timestamp_utc, epoch_ms = utc_now_parts()
    with session(path) as con:
        cur = con.execute(
            """INSERT INTO audit_events(
                timestamp_utc,epoch_ms,correlation_id,event_type,source,symbol,entity_id,market_time_msc,payload_json
            ) VALUES(?,?,?,?,?,?,?,?,?)""",
            (
                timestamp_utc, epoch_ms, correlation_id, event_type, source, symbol,
                entity_id, market_time_msc, json.dumps(payload, ensure_ascii=False, default=str),
            ),
        )
        return int(cur.lastrowid)
