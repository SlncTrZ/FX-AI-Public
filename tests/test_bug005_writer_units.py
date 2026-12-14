import json
from types import SimpleNamespace

import pytest

from forex_ai.dashboard import setup_v2 as setup

WRITER = 'forex-ai-observe.service'
TIMER = 'forex-ai-steward-agent.timer'


@pytest.fixture
def systemd(monkeypatch):
    fake = SimpleNamespace(states={WRITER: 'active'}, calls=[], stopped='inactive', restored='active')

    def command(argv, **kwargs):
        assert argv[:2] == ['systemctl', '--user']
        action, *units = argv[2:]
        fake.calls.append((action, units))
        if action == 'list-units':
            return json.dumps([{'unit': name, 'active': state, 'unit_file_state': 'enabled'}
                               for name, state in fake.states.items()])
        if action == 'show':
            state = fake.states[units[0]]
            if isinstance(state, Exception):
                raise state
            return state
        assert action in ('stop', 'start')
        for unit in units:
            fake.states[unit] = fake.stopped if action == 'stop' else fake.restored

    monkeypatch.setattr(setup, '_is_windows', lambda: False)
    monkeypatch.setattr(setup, 'shutil', SimpleNamespace(which=lambda name: name))
    monkeypatch.setattr(setup.subprocess, 'check_output', command)
    monkeypatch.setattr(setup.subprocess, 'run', command)
    return fake


def test_readback_failure_restores_stopped_units(systemd):
    systemd.stopped = OSError('show failed')
    with pytest.raises(OSError, match='show failed'):
        setup._default_stop_writer_units()
    assert ('start', [WRITER]) in systemd.calls
    assert systemd.states[WRITER] == 'active'


def test_still_active_unit_fails_closed_and_reports_restore(systemd):
    systemd.stopped = 'active'
    systemd.restored = 'failed'
    with pytest.raises(setup.SetupDenied) as failure:
        setup._default_stop_writer_units()
    assert 'SYSTEMD_WRITERS_STILL_ACTIVE' in str(failure.value.__cause__)
    assert failure.value.details['restore_failed_units'] == [WRITER]


def test_activating_unit_is_restored(systemd):
    systemd.states[WRITER] = 'activating'
    restore = setup._default_stop_writer_units()
    assert restore == (WRITER,)
    assert systemd.states[WRITER] == 'inactive'
    assert setup._default_restore_writer_units(restore) == []
    assert systemd.states[WRITER] == 'active'


def test_inactive_enabled_timer_never_started(systemd):
    systemd.states[TIMER] = 'inactive'
    setup._default_restore_writer_units(setup._default_stop_writer_units())
    assert [units for action, units in systemd.calls if action == 'start'] == [[WRITER]]
    assert not {'enable', 'disable'} & {action for action, _ in systemd.calls}


@pytest.mark.parametrize('state', ['active', 'inactive'])
def test_steward_timer_active_restored_inactive_stays_stopped(systemd, state):
    systemd.states[TIMER] = state
    restore = setup._default_stop_writer_units()
    assert systemd.states[TIMER] == 'inactive'
    assert setup._default_restore_writer_units(restore) == []
    assert systemd.states[TIMER] == state
    assert (('start', [TIMER]) in systemd.calls) == (state == 'active')
