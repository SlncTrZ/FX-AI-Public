"""Unavailable source lifecycle must remain captured, never fabricate a fill."""
from datetime import timedelta

import pytest

from forex_ai.journal.db import initialize
from forex_ai.journal.missed_tracker import MissedSetupTracker, load_missed_setup
from forex_ai.strategy.contracts import Candle
from test_integration_phase import NOW, _fixture_strategy
from forex_ai.strategy.contracts import MarketSnapshot, StrategyConfig, StrategyVersion


@pytest.mark.parametrize('feed', ['tick', 'candle'])
def test_unavailable_lifecycle_preserves_signal_without_fill(tmp_path, feed):
    db = tmp_path / 'journal.db'
    initialize(db)
    tracker = MissedSetupTracker(db)
    snapshot = MarketSnapshot('EURUSD', NOW, int(NOW.timestamp()*1000), 1.0999, 1.1, {})
    config = StrategyConfig(StrategyVersion('fixture', '1'), {})
    result = _fixture_strategy(snapshot, config, NOW)
    candidate = result.candidate
    assert candidate is not None
    tracker.register_missed_candidate(candidate, 'CANDIDATE_GENERATED', metadata={
        'simulation_unavailable_reason': 'SOURCE_LIFECYCLE_REQUIRED',
    })
    if feed == 'tick':
        tracker.on_tick('EURUSD', bid=1.0999, ask=1.1, time_utc=NOW+timedelta(seconds=1))
    else:
        tracker.on_candle('EURUSD', Candle(NOW+timedelta(minutes=1), 1.1, 1.12, 1.09, 1.11, 100))
    row = load_missed_setup(db, candidate.candidate_id, tracker.policy_hash)
    assert row is not None
    assert row.status.value == 'WAITING_ENTRY'
    assert row.hypothetical_entry is None
    assert row.pnl_net is None
    assert not row.quote_watermark
