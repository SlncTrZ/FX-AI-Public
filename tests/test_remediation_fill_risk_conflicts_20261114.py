"""Offline fill-risk conflict regressions (temporary SQLite only)."""
from datetime import datetime, timedelta, timezone
from decimal import Decimal as D
import sqlite3

import pytest
from forex_ai.journal import integration_repository as journal
from forex_ai.journal.db import initialize, session

NOW = datetime(2026, 11, 14, tzinfo=timezone.utc)

@pytest.fixture
def db(tmp_path):
    path = tmp_path / 'journal.db'
    initialize(path)
    return path

def record(db, actual='9', approved='10', when=NOW, evidence=None):
    return journal.persist_fill_risk_reconciliation(
        db, account_fingerprint='account-a', intent_id='intent-1',
        approved_loss=D(approved), actual_loss=D(actual), timestamp_utc=when,
        evidence=evidence or {'ticket': 77})

def guarded_fixture(db):
    from forex_ai.risk.broker_engine import BrokerRiskResult
    from forex_ai.strategy.contracts import CandidateEnvelope
    from forex_ai.execution.state import ExecutionState, OrderIntent
    from forex_ai.execution.claims import ClaimState, claim_dispatch
    from forex_ai.risk.reservations import RiskReservationStore
    candidate = CandidateEnvelope(candidate_id='candidate-1', correlation_id='c', strategy_id='fixture',
        strategy_version='1', strategy_config_fingerprint='cfg', symbol='EURUSD', side='BUY',
        reference_entry=1.1, market_time_msc=1, stop_loss=1.09, take_profit=1.12,
        generated_at_utc=NOW, expires_at_utc=NOW + timedelta(minutes=10), evidence_hash='e',
        market_snapshot_fingerprint='m')
    journal.persist_candidate(db, candidate)
    intent = OrderIntent(intent_id='intent-1', candidate_id='candidate-1', idempotency_key='key',
        symbol='EURUSD', side='BUY', volume=D('.1'), entry=D('1.1'), stop_loss=D('1.09'),
        take_profit=D('1.12'), state=ExecutionState.PREFLIGHT_PASSED, created_at_utc=NOW)
    journal.SQLiteIntentRepository(db).save(intent)
    RiskReservationStore(db)
    outcome = claim_dispatch(
        db, account_fingerprint='account-a', candidate_id='candidate-1',
        intent_id='intent-1', idempotency_key='key', worker_id='fixture-worker',
        fence_digest='fixture-fence', now_utc=NOW, claim_id='claim',
    )
    assert outcome.acquired
    assert outcome.claim is not None
    assert outcome.claim.account_fingerprint == 'account-a'
    assert outcome.claim.state is ClaimState.CLAIMED
    with session(db) as con:
        con.execute("""INSERT INTO risk_reservations_v1(reservation_id,account_fingerprint,
            account_currency,opportunity_id,candidate_id,idempotency_key,strategy_id,canonical_symbol,
            broker_symbol,side,correlation_group,volume,risk_amount,margin_required,state,
            created_at_utc,updated_at_utc,conversion_metadata_json,payload_json)
            VALUES('reservation','account-a','USD','opp','candidate-1','key','fixture','EURUSD',
            'EURUSD','BUY','fx','.1','10','20','INFLIGHT',?,?,'{}','{}')""", (NOW.isoformat(),NOW.isoformat()))
    return BrokerRiskResult(candidate_id='candidate-1', side='BUY', approved=True, reason_codes=(),
        normalized_symbol='EURUSD', normalized_volume=D('.1'), executable_entry=D('1.1'),
        stop_loss=D('1.09'), take_profit=D('1.12'), projected_loss_account_currency=D('10'),
        margin_required=D('20'), risk_profile_fingerprint='profile', safety_snapshot_fingerprint='safety',
        expires_at_utc=NOW + timedelta(minutes=5), risk_entry=D('1.101'))


def receipt(db, risk):
    return journal.persist_fill_risk_dispatch_receipt(db, account_fingerprint='account-a',
        intent_id='intent-1', reservation_id='reservation', risk_result=risk, timestamp_utc=NOW)


def test_dispatch_receipt_is_insert_once_and_controls_allowance(db):
    from dataclasses import replace
    risk = guarded_fixture(db)
    assert receipt(db, risk) == D('10')
    assert receipt(db, risk) == D('10')
    with pytest.raises(ValueError, match='DISPATCH_RECEIPT_CONFLICT'):
        receipt(db, replace(risk, projected_loss_account_currency=D('9')))
    assert record(db, actual='12', approved='100') is not None
    with session(db) as con:
        row = con.execute('SELECT approved_loss FROM execution_fill_risk_v1').fetchone()
        assert row[0] == '10'


@pytest.mark.parametrize('column,value', [('state','RELEASED'), ('account_fingerprint','other')])
def test_receipt_rejects_non_owned_claim(db, column, value):
    risk = guarded_fixture(db)
    with session(db) as con:
        changed = con.execute(f"UPDATE execution_claims_v1 SET {column}=? WHERE claim_id='claim'",
            (value,))
        assert changed.rowcount == 1
        row = con.execute("SELECT account_fingerprint, state FROM execution_claims_v1 "
            "WHERE claim_id='claim'").fetchone()
        assert row[column] == value
    with pytest.raises(ValueError, match='GUARDED_ENTRY_MISMATCH'):
        receipt(db, risk)
    with session(db) as con:
        assert con.execute('SELECT COUNT(*) FROM execution_fill_risk_dispatch_v1').fetchone()[0] == 0


def test_replay_deduplicates_and_newer_valid_readback_clears(db):
    receipt(db, guarded_fixture(db))
    assert record(db, actual='12') == 'ACTUAL_FILL_RISK_EXCEEDS_APPROVAL'
    assert record(db, actual='12') == 'ACTUAL_FILL_RISK_EXCEEDS_APPROVAL'
    with session(db) as con:
        assert con.execute('SELECT COUNT(*) FROM execution_fill_risk_evidence_v1').fetchone()[0] == 1
    assert record(db, when=NOW + timedelta(seconds=1)) is None
    assert journal.load_fill_risk_blockers(db, account_fingerprint='account-a') == ()
    assert record(db, actual='12') is None  # retained, stale evidence cannot supersede newer proof


def test_reverse_equal_time_conflict_stays_blocked_on_replay(db):
    receipt(db, guarded_fixture(db))
    record(db, actual='12')
    assert record(db) == 'ACTUAL_FILL_RISK_EVIDENCE_CONFLICT'
    assert record(db, actual='12') == 'ACTUAL_FILL_RISK_EVIDENCE_CONFLICT'


def test_dispatch_receipt_sql_update_and_delete_are_forbidden(db):
    receipt(db, guarded_fixture(db))
    for sql in ('UPDATE execution_fill_risk_dispatch_v1 SET approved_loss=100',
                'DELETE FROM execution_fill_risk_dispatch_v1'):
        with pytest.raises(sqlite3.IntegrityError, match='DISPATCH_RECEIPT_IMMUTABLE'):
            with session(db) as con:
                con.execute(sql)


def test_existing_legacy_evidence_is_preserved_before_superseding(db):
    with session(db) as con:
        con.execute("INSERT INTO execution_fill_risk_v1 VALUES(?,?,?,?,?,?,?)",
            ('account-a','intent-1',NOW.isoformat(),'10','12','ACTUAL_FILL_RISK_EXCEEDS_APPROVAL','{"legacy":true}'))
    record(db, when=NOW + timedelta(seconds=1))
    with session(db) as con:
        rows = con.execute('SELECT evidence_json FROM execution_fill_risk_evidence_v1').fetchall()
    assert len(rows) == 2
    assert any('legacy' in row[0] for row in rows)


def test_legacy_safe_row_without_receipt_is_not_trusted(db):
    with session(db) as con:
        con.execute("INSERT INTO execution_fill_risk_v1 VALUES(?,?,?,?,?,?,?)",
            ('account-a','intent-1',NOW.isoformat(),'10','9',None,'{}'))
    assert journal.load_fill_risk_blockers(db, account_fingerprint='account-a') == (
        ('intent-1','ACTUAL_FILL_RISK_APPROVAL_UNAVAILABLE'),)


def test_missing_receipt_cannot_certify_safe_or_raise_allowance(db):
    assert record(db) == 'ACTUAL_FILL_RISK_APPROVAL_UNAVAILABLE'
    assert record(db, actual='12', approved='100', when=NOW + timedelta(seconds=1))


def test_initialized_schema_and_durable_inventory(db):
    from forex_ai.journal.migrations import DURABLE_EVIDENCE_TABLES, OFFICIAL_V17_TABLES
    tables = {'execution_fill_risk_v1', 'execution_fill_risk_evidence_v1', 'execution_fill_risk_dispatch_v1'}
    with session(db) as con:
        present = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert tables <= present
    assert tables <= set(DURABLE_EVIDENCE_TABLES)
    assert not tables.intersection(OFFICIAL_V17_TABLES)


def test_legacy_lookup_is_readonly_and_absence_is_explicit(tmp_path):
    path = tmp_path / 'legacy.db'
    with sqlite3.connect(path) as con:
        con.execute('CREATE TABLE legacy(marker)')
    with pytest.raises(ValueError, match='FILL_RISK_SCHEMA_UNAVAILABLE'):
        journal.load_fill_risk_blockers(path, account_fingerprint='account-a')
    with sqlite3.connect(path) as con:
        assert con.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall() == [('legacy',)]


def test_equal_time_contradiction_cannot_remain_safe(db):
    receipt(db, guarded_fixture(db))
    assert record(db) is None
    assert record(db, actual='12') == 'ACTUAL_FILL_RISK_EVIDENCE_CONFLICT'
    assert journal.load_fill_risk_blockers(db, account_fingerprint='account-a')
    with session(db) as con:
        assert con.execute('SELECT COUNT(*) FROM execution_fill_risk_evidence_v1').fetchone()[0] == 2

@pytest.mark.parametrize('account', [' account-a', 'account-a ', ' __unscoped__ ', '\taccount-a'])
def test_padded_accounts_are_rejected_not_normalized(db, account):
    with pytest.raises(ValueError, match='FILL_RISK_ACCOUNT_REQUIRED'):
        journal.load_fill_risk_blockers(db, account_fingerprint=account)
    with pytest.raises(ValueError, match='FILL_RISK_ACCOUNT_REQUIRED'):
        journal.persist_fill_risk_reconciliation(db, account_fingerprint=account,
            intent_id='intent-1', approved_loss=D('10'), actual_loss=D('9'),
            timestamp_utc=NOW, evidence={})
