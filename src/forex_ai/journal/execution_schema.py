"""Dependency-free canonical execution DDL for journal bootstrap."""

_CLAIMS_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS execution_claims_v1 (
    claim_id TEXT PRIMARY KEY,
    account_fingerprint TEXT NOT NULL,
    candidate_id TEXT NOT NULL,
    intent_id TEXT NOT NULL UNIQUE,
    idempotency_key TEXT NOT NULL UNIQUE,
    worker_id TEXT NOT NULL,
    fence_digest TEXT NOT NULL,
    state TEXT NOT NULL CHECK(state IN (
        'CLAIMED', 'SEND_STARTED', 'ACCEPTED', 'PARTIALLY_FILLED', 'FILLED',
        'PROTECTION_VERIFIED', 'RECONCILED', 'REJECTED', 'CANCELLED', 'CLOSED', 'UNKNOWN', 'RELEASED'
    )),
    lease_expires_at_utc TEXT NOT NULL,
    claimed_at_utc TEXT NOT NULL,
    updated_at_utc TEXT NOT NULL,
    broker_order_ticket INTEGER,
    broker_position_ticket INTEGER,
    last_reason TEXT,
    payload_json TEXT NOT NULL DEFAULT '{}',
    UNIQUE(account_fingerprint, candidate_id)
);
CREATE INDEX IF NOT EXISTS idx_execution_claims_state
    ON execution_claims_v1(state, account_fingerprint);

CREATE TABLE IF NOT EXISTS execution_mutations_v1 (
    mutation_id TEXT PRIMARY KEY,
    intent_id TEXT NOT NULL,
    account_fingerprint TEXT NOT NULL,
    operation_type TEXT NOT NULL CHECK(operation_type IN ('ENTRY', 'CLOSE', 'MODIFY', 'CANCEL')),
    idempotency_key TEXT NOT NULL UNIQUE,
    state TEXT NOT NULL CHECK(state IN (
        'CREATED', 'PREFLIGHT_PASSED', 'SEND_STARTED',
        'ACK_ACCEPTED', 'ACK_PARTIAL', 'REJECTED', 'UNKNOWN',
        'READBACK_VERIFIED', 'RECONCILED', 'FAILED_READBACK', 'CANCELLED'
    )),
    request_sha256 TEXT NOT NULL,
    request_json TEXT NOT NULL,
    response_sha256 TEXT,
    response_json TEXT,
    retcode INTEGER,
    broker_order_ticket INTEGER,
    broker_position_ticket INTEGER,
    expected_sl TEXT,
    expected_tp TEXT,
    expected_volume TEXT,
    attempt_seq INTEGER NOT NULL DEFAULT 1,
    last_reason TEXT,
    created_at_utc TEXT NOT NULL,
    updated_at_utc TEXT NOT NULL,
    verified_at_utc TEXT
);
CREATE INDEX IF NOT EXISTS idx_execution_mutations_intent
    ON execution_mutations_v1(intent_id, operation_type, state);
CREATE UNIQUE INDEX IF NOT EXISTS idx_execution_mutations_inflight
    ON execution_mutations_v1(intent_id, operation_type)
    WHERE state IN ('CREATED', 'PREFLIGHT_PASSED', 'SEND_STARTED', 'ACK_ACCEPTED', 'ACK_PARTIAL', 'UNKNOWN');

CREATE TABLE IF NOT EXISTS execution_risk_reservations_v1 (
    reservation_id TEXT PRIMARY KEY,
    account_fingerprint TEXT NOT NULL,
    candidate_id TEXT NOT NULL,
    intent_id TEXT NOT NULL UNIQUE,
    symbol TEXT NOT NULL,
    side TEXT NOT NULL CHECK(side IN ('BUY', 'SELL')),
    reserved_volume TEXT NOT NULL,
    reserved_risk_amount TEXT NOT NULL,
    reserved_margin TEXT NOT NULL,
    correlation_group TEXT,
    status TEXT NOT NULL CHECK(status IN ('RESERVED', 'ACTIVE', 'RELEASED', 'EXPIRED')),
    expires_at_utc TEXT NOT NULL,
    created_at_utc TEXT NOT NULL,
    updated_at_utc TEXT NOT NULL,
    UNIQUE(account_fingerprint, candidate_id)
);
CREATE INDEX IF NOT EXISTS idx_risk_reservations_active
    ON execution_risk_reservations_v1(account_fingerprint, status);

CREATE TABLE IF NOT EXISTS execution_lifecycle_v1 (
    intent_id TEXT PRIMARY KEY,
    account_fingerprint TEXT NOT NULL,
    candidate_id TEXT NOT NULL,
    symbol TEXT NOT NULL,
    side TEXT NOT NULL CHECK(side IN ('BUY', 'SELL')),
    original_entry TEXT NOT NULL,
    original_stop_loss TEXT NOT NULL,
    original_take_profit TEXT NOT NULL,
    original_risk_distance TEXT NOT NULL,
    current_stop_loss TEXT NOT NULL,
    current_take_profit TEXT NOT NULL,
    expected_volume TEXT NOT NULL,
    filled_volume TEXT NOT NULL DEFAULT '0',
    broker_order_ticket INTEGER,
    broker_position_ticket INTEGER,
    protection_verified INTEGER NOT NULL DEFAULT 0 CHECK(protection_verified IN (0, 1)),
    protection_verified_at_utc TEXT,
    protection_repair_attempts INTEGER NOT NULL DEFAULT 0,
    lifecycle_state TEXT NOT NULL,
    config_fingerprint TEXT,
    contract_fingerprint TEXT,
    mapping_fingerprint TEXT,
    snapshot_fingerprint TEXT,
    release_id TEXT,
    last_reason TEXT,
    created_at_utc TEXT NOT NULL,
    updated_at_utc TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_execution_lifecycle_account_state
    ON execution_lifecycle_v1(account_fingerprint, lifecycle_state);

CREATE TRIGGER IF NOT EXISTS trg_execution_lifecycle_immutable_r
BEFORE UPDATE ON execution_lifecycle_v1
FOR EACH ROW
WHEN NEW.original_entry != OLD.original_entry
  OR NEW.original_stop_loss != OLD.original_stop_loss
  OR NEW.original_risk_distance != OLD.original_risk_distance
BEGIN
    SELECT RAISE(ABORT, 'ORIGINAL_R_IS_IMMUTABLE');
END;
"""

_DDL = """
CREATE TABLE IF NOT EXISTS risk_baskets_v1 (
    basket_id TEXT PRIMARY KEY,
    account_fingerprint TEXT NOT NULL,
    canonical_symbol TEXT NOT NULL,
    strategy_id TEXT NOT NULL,
    side TEXT NOT NULL CHECK(side IN ('BUY', 'SELL')),
    state TEXT NOT NULL CHECK(state IN ('OPEN', 'CLOSING', 'CLOSED')),
    max_orders INTEGER NOT NULL CHECK(max_orders > 0),
    max_risk_amount TEXT NOT NULL,
    opening_equity TEXT NOT NULL,
    account_currency TEXT NOT NULL,
    created_at_utc TEXT NOT NULL,
    updated_at_utc TEXT NOT NULL,
    closed_at_utc TEXT
);
CREATE INDEX IF NOT EXISTS idx_risk_baskets_acct_state
    ON risk_baskets_v1(account_fingerprint, state);

CREATE TABLE IF NOT EXISTS risk_reservations_v1 (
    reservation_id TEXT PRIMARY KEY,
    account_fingerprint TEXT NOT NULL,
    account_currency TEXT NOT NULL,
    opportunity_id TEXT NOT NULL,
    candidate_id TEXT NOT NULL,
    idempotency_key TEXT NOT NULL,
    strategy_id TEXT NOT NULL,
    canonical_symbol TEXT NOT NULL,
    broker_symbol TEXT NOT NULL,
    side TEXT NOT NULL CHECK(side IN ('BUY', 'SELL')),
    correlation_group TEXT NOT NULL,
    basket_id TEXT REFERENCES risk_baskets_v1(basket_id),
    volume TEXT NOT NULL,
    risk_amount TEXT NOT NULL,
    margin_required TEXT NOT NULL,
    state TEXT NOT NULL CHECK(state IN ('PENDING', 'INFLIGHT', 'OPEN', 'RELEASED', 'EXPIRED', 'REJECTED')),
    created_at_utc TEXT NOT NULL,
    updated_at_utc TEXT NOT NULL,
    lease_expires_at_utc TEXT,
    lease_expires_epoch_ms INTEGER,
    inflight_at_utc TEXT,
    opened_at_utc TEXT,
    released_at_utc TEXT,
    release_reason TEXT,
    broker_order_ticket INTEGER,
    broker_position_ticket INTEGER,
    conversion_metadata_json TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    UNIQUE(account_fingerprint, idempotency_key)
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_risk_res_active_opp
    ON risk_reservations_v1(account_fingerprint, opportunity_id)
    WHERE state IN ('PENDING', 'INFLIGHT', 'OPEN');
CREATE INDEX IF NOT EXISTS idx_risk_res_acct_state
    ON risk_reservations_v1(account_fingerprint, state);
CREATE INDEX IF NOT EXISTS idx_risk_res_basket_state
    ON risk_reservations_v1(basket_id, state);

CREATE TABLE IF NOT EXISTS account_cooldown_events_v1 (
    event_id TEXT PRIMARY KEY,
    account_fingerprint TEXT NOT NULL,
    scope TEXT NOT NULL CHECK(scope IN ('ACCOUNT', 'SYMBOL', 'STRATEGY')),
    canonical_symbol TEXT NOT NULL DEFAULT '',
    strategy_id TEXT NOT NULL DEFAULT '',
    reason TEXT NOT NULL,
    event_time_utc TEXT NOT NULL,
    event_epoch_ms INTEGER NOT NULL,
    cooldown_until_utc TEXT NOT NULL,
    cooldown_until_epoch_ms INTEGER NOT NULL,
    source_reservation_id TEXT,
    created_at_utc TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_cooldown_acct_window
    ON account_cooldown_events_v1(account_fingerprint, event_epoch_ms, cooldown_until_epoch_ms);
"""
