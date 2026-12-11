"""Offline actual-fill journal contracts; temporary SQLite, no broker imports/calls."""
from datetime import datetime, timedelta, timezone
from decimal import Decimal as D

import pytest

from forex_ai.journal import integration_repository as journal
from forex_ai.journal.db import initialize, session

NOW = datetime(2026, 11, 14, tzinfo=timezone.utc)


@pytest.fixture
def db(tmp_path):
    path = tmp_path / 'fills.db'
    initialize(path)
    return path


def record(db, *, account='account-a', actual=D('12'), approved=D('10'), when=NOW):
    return journal.persist_fill_risk_reconciliation(
        db, account_fingerprint=account, intent_id='intent-1',
        approved_loss=approved, actual_loss=actual, timestamp_utc=when,
        evidence={'position_ticket': 77, 'entry': '1.102', 'volume': '.1', 'sl': '1.09'},
    )


def test_excess_actual_risk_is_durable_account_scoped_blocker(db):
    assert record(db) == 'ACTUAL_FILL_RISK_EXCEEDS_APPROVAL'
    # Reopen through a separate read connection: not in-memory state.
    assert journal.load_fill_risk_blockers(db, account_fingerprint='account-a') == (
        ('intent-1', 'ACTUAL_FILL_RISK_EXCEEDS_APPROVAL'),)
    assert journal.load_fill_risk_blockers(db, account_fingerprint='account-b') == ()
    with session(db) as con:
        row = con.execute('SELECT * FROM execution_fill_risk_v1').fetchone()
    assert row['approved_loss'] == '10'
    assert row['actual_loss'] == '12'
    assert '1.102' in row['evidence_json']


@pytest.mark.parametrize('actual,approved', [
    (None, D('10')), (D('NaN'), D('10')), (D('Infinity'), D('10')),
    (D('-1'), D('10')), (D('1'), None), (D('1'), D('0')),
])
def test_unavailable_or_invalid_calculation_is_durable_blocker(db, actual, approved):
    assert record(db, actual=actual, approved=approved) == 'ACTUAL_FILL_RISK_UNAVAILABLE'
    assert journal.load_fill_risk_blockers(db, account_fingerprint='account-a') == (
        ('intent-1', 'ACTUAL_FILL_RISK_UNAVAILABLE'),)


def test_risk_entry_survives_approval_sqlite_roundtrip_as_decimal(db):
    from forex_ai.risk.broker_engine import BrokerRiskResult
    from forex_ai.strategy.contracts import CandidateEnvelope
    candidate = CandidateEnvelope(
        candidate_id='candidate-1', correlation_id='correlation-1', strategy_id='fixture',
        strategy_version='1', strategy_config_fingerprint='cfg', symbol='EURUSD', side='BUY',
        reference_entry=1.1, market_time_msc=1, stop_loss=1.09, take_profit=1.12, generated_at_utc=NOW,
        expires_at_utc=NOW + timedelta(minutes=10), evidence_hash='evidence',
        market_snapshot_fingerprint='market',
    )
    journal.persist_candidate(db, candidate)
    risk = BrokerRiskResult(
        candidate_id='candidate-1', side='BUY', approved=True, reason_codes=(),
        normalized_symbol='EURUSD', normalized_volume=D('.1'), executable_entry=D('1.1'),
        stop_loss=D('1.09'), take_profit=D('1.12'), projected_loss_account_currency=D('10'),
        margin_required=D('20'), risk_profile_fingerprint='profile', safety_snapshot_fingerprint='safety',
        expires_at_utc=NOW + timedelta(minutes=5), risk_entry=D('1.101'),
    )
    journal.persist_risk_result(db, risk, created_at_utc=NOW)
    restored = journal.latest_approved_risk_result(db, now_utc=NOW)
    assert restored is not None
    assert restored.risk_entry == D('1.101')
    assert restored.executable_entry == D('1.1')


def test_stale_safe_readback_cannot_clear_newer_blocker(db):
    record(db)
    record(db, actual=D('9'), when=NOW - timedelta(seconds=1))
    assert journal.load_fill_risk_blockers(db, account_fingerprint='account-a')


@pytest.mark.parametrize('account', ['', ' ', '__unscoped__'])
def test_unbound_account_cannot_write_or_read_proof(db, account):
    with pytest.raises(ValueError, match='FILL_RISK_ACCOUNT_REQUIRED'):
        record(db, account=account)
    with pytest.raises(ValueError, match='FILL_RISK_ACCOUNT_REQUIRED'):
        journal.load_fill_risk_blockers(db, account_fingerprint=account)


def test_naive_timestamp_cannot_clear_blocker(db):
    record(db)
    with pytest.raises(ValueError, match='timezone-aware'):
        record(db, actual=D('9'), when=NOW.replace(tzinfo=None))


@pytest.fixture
def dispatched_fill(db):
    """Create guarded dispatch lineage; never insert a receipt around its validator.

    G1 (2026-11-21): the intent ends in SEND_STARTED -- it did dispatch.
    The receipt anchors account-a; the dispatched state is the cross-account
    signal, so the account-b leg of the readback test needs it too.
    """
    from forex_ai.execution.state import ExecutionState, OrderIntent
    from forex_ai.execution.claims import ClaimState, claim_dispatch
    from forex_ai.risk.broker_engine import BrokerRiskResult
    from forex_ai.risk.reservations import RiskReservationStore
    from forex_ai.strategy.contracts import CandidateEnvelope

    candidate = CandidateEnvelope(
        candidate_id='candidate-1', correlation_id='correlation-1', strategy_id='fixture',
        strategy_version='1', strategy_config_fingerprint='cfg', symbol='EURUSD', side='BUY',
        reference_entry=1.1, market_time_msc=1, stop_loss=1.09, take_profit=1.12,
        generated_at_utc=NOW, expires_at_utc=NOW + timedelta(minutes=10),
        evidence_hash='evidence', market_snapshot_fingerprint='market',
    )
    journal.persist_candidate(db, candidate)
    journal.SQLiteIntentRepository(db).save(OrderIntent(
        intent_id='intent-1', candidate_id='candidate-1', idempotency_key='key',
        symbol='EURUSD', side='BUY', volume=D('.1'), entry=D('1.1'),
        stop_loss=D('1.09'), take_profit=D('1.12'),
        state=ExecutionState.PREFLIGHT_PASSED, created_at_utc=NOW,
    ))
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
        con.execute(
            """INSERT INTO risk_reservations_v1(reservation_id,account_fingerprint,
            account_currency,opportunity_id,candidate_id,idempotency_key,strategy_id,canonical_symbol,
            broker_symbol,side,correlation_group,volume,risk_amount,margin_required,state,
            created_at_utc,updated_at_utc,conversion_metadata_json,payload_json)
            VALUES('reservation','account-a','USD','opp','candidate-1','key','fixture','EURUSD',
            'EURUSD','BUY','fx','.1','10','20','INFLIGHT',?,?,'{}','{}')""",
            (NOW.isoformat(), NOW.isoformat()),
        )
    risk = BrokerRiskResult(
        candidate_id='candidate-1', side='BUY', approved=True, reason_codes=(),
        normalized_symbol='EURUSD', normalized_volume=D('.1'), executable_entry=D('1.1'),
        stop_loss=D('1.09'), take_profit=D('1.12'), projected_loss_account_currency=D('10'),
        margin_required=D('20'), risk_profile_fingerprint='profile', safety_snapshot_fingerprint='safety',
        expires_at_utc=NOW + timedelta(minutes=5), risk_entry=D('1.101'),
    )
    assert journal.persist_fill_risk_dispatch_receipt(
        db, account_fingerprint='account-a', intent_id='intent-1',
        reservation_id='reservation', risk_result=risk, timestamp_utc=NOW,
    ) == D('10')
    with session(db) as con:
        con.execute("UPDATE order_intents_v1 SET state='SEND_STARTED' WHERE intent_id='intent-1'")
    return db


@pytest.mark.parametrize('actual', [D('0'), D('9'), D('10')])
def test_fresh_bounded_readback_clears_only_same_account_blocker(dispatched_fill, actual):
    db = dispatched_fill
    assert record(db) == 'ACTUAL_FILL_RISK_EXCEEDS_APPROVAL'
    assert record(db, account='account-b') == 'ACTUAL_FILL_RISK_EXCEEDS_APPROVAL'
    assert record(db, actual=actual, when=NOW + timedelta(seconds=1)) is None
    assert journal.load_fill_risk_blockers(db, account_fingerprint='account-a') == ()
    assert journal.load_fill_risk_blockers(db, account_fingerprint='account-b')

