from contextlib import contextmanager
from datetime import timedelta
from types import SimpleNamespace

from test_missed_tracker_pr2 import NOW, _make_candidate

from forex_ai.journal import missed_tracker as journal
from forex_ai.journal.db import initialize, session
from forex_ai.runtime import quote_replay as replay


def tracker_at(path, count=1):
    initialize(path)
    tracker = journal.MissedSetupTracker(path)
    for i in range(count):
        tracker.register_missed_candidate(_make_candidate(candidate_id=str(i)), 'test')
    return tracker


def test_batch_transition_and_pnl_parity(tmp_path):
    single = tracker_at(tmp_path / 'single.db')
    batch = tracker_at(tmp_path / 'batch.db')
    ticks = [(2790., 2791., NOW, 1), (2749., 2750., NOW, 2), (2766., 2767., NOW, 2),
             (2766., 2767., NOW + timedelta(seconds=1), 3)]
    expected = [s for bid, ask, t, q in ticks for s in single.on_tick(
        'XAUUSDm', bid=bid, ask=ask, time_utc=t, quote_id=q)]
    actual = batch.on_ticks('XAUUSDm', ticks)
    assert actual == expected
    assert [(s.status.value, s.pnl_net) for s in actual] == [('OPEN_SIMULATED', None), ('TP_HIT', 14.93)]
    assert journal.load_missed_setup(batch.db_path, '0', batch.policy_hash) == actual[-1]


def test_noop_batch_write_budget(tmp_path, monkeypatch):
    tracker = tracker_at(tmp_path / 'batch.db', 4)
    traces = []

    @contextmanager
    def traced(path):
        with session(path) as con:
            statements = []
            traces.append(statements)
            con.set_trace_callback(statements.append)
            yield con

    monkeypatch.setattr(journal, 'session', traced)
    ticks = [(2780., 2781., NOW, i) for i in range(500)]
    assert tracker.on_ticks('XAUUSDm', ticks) == []
    assert len(traces) == 2
    writes = [s for log in traces for s in log if s.startswith('UPDATE')]
    assert len(writes) == 4 and all('SET quote_watermark=' in s for s in writes)
    assert sum(s.startswith('COMMIT') for log in traces for s in log) == 1
    assert all(s.quote_watermark.endswith('|499') for s in journal.load_active_missed_setups(tracker.db_path))


def test_equal_boundary_rewind_and_idle_checkpoint(tmp_path, monkeypatch):
    tracker = tracker_at(tmp_path / 'batch.db', 0)
    ms = int(NOW.timestamp() * 1000)
    row = [ms, 2749., 2750., 0]
    monkeypatch.setattr(replay, 'read_tick_history', lambda *_: {'ticks': [row], 'total': 1})
    assert replay.replay_symbol(None, tracker, 'XAUUSDm', ms) == 1
    tracker.register_missed_candidate(_make_candidate(), 'late')
    assert replay.replay_symbol(None, tracker, 'XAUUSDm', ms) == 1
    assert journal.load_active_missed_setups(tracker.db_path)[0].status.value == 'OPEN_SIMULATED'
    with session(tracker.db_path) as con:
        assert con.execute('SELECT seed_ms FROM missed_replay_seeds_v1').fetchall()[0][0] == ms
    monkeypatch.setattr(replay, '_checkpoint', lambda *_: (_ for _ in ()).throw(AssertionError()))
    assert replay.replay_symbol(None, tracker, 'XAUUSDm', ms) == 0


def test_history_gap_flushes_before_legacy_gap_callback(tmp_path, monkeypatch):
    events = []
    tracker = SimpleNamespace(db_path=tmp_path / 'legacy.db', on_tick=lambda *a, **k: events.append('tick'),
                              on_gap=lambda **k: events.append('gap'))
    monkeypatch.setattr(replay, '_complete_ticks', lambda *a, **k: iter((
        [1, 1., 2., 0], replay._HistoryGap(2, replay.MAX_BATCH + 1), [3, 1., 2., 0])))
    assert replay.replay_symbol(None, tracker, 'X', 3) == 2
    assert events == ['tick', 'gap', 'tick']
