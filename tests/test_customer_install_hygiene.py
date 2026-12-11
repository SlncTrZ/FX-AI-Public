import asyncio
import json
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from forex_ai.execution.manual_watchdog_sweep import run_manual_watchdog_sweep
from forex_ai.journal.db import initialize
from forex_ai.notifications.worker import NotificationWorker
from scripts import first_install, review_pending


def test_missing_key_exits_cleanly(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(review_pending, 'load_runtime_config', lambda: SimpleNamespace(db_path=tmp_path/'db'))
    monkeypatch.setattr(review_pending, 'load_llm_config', lambda: {'enabled': True})
    monkeypatch.setattr(review_pending, 'pending_v1_candidates', lambda *a, **kw: [object()])
    monkeypatch.setattr(review_pending, 'load_api_key', Mock(side_effect=review_pending.DeepSeekError('missing')))
    assert review_pending.main() == 0
    assert json.loads(capsys.readouterr().out) == {'status': 'missing_api_key', 'error': 'missing'}


@pytest.mark.parametrize('timer_enabled', [True, False])
def test_static_service_requires_verified_timer(tmp_path, monkeypatch, timer_enabled):
    timer = 'forex-ai-execute-pending.timer'
    service = 'forex-ai-execute-pending.service'
    units = tmp_path/'units'
    units.mkdir()
    monkeypatch.setattr(first_install.shutil, 'which', lambda _: '/usr/bin/systemctl')

    def run(argv, **kw):
        rc, state = 0, ''
        if 'is-active' in argv:
            rc, state = 3, 'inactive'
        elif 'is-enabled' in argv:
            rc, state = (0, 'static') if argv[-1] == service else (1, 'disabled')
            if argv[-1] == timer and timer_enabled:
                rc, state = 0, 'enabled'
        return SimpleNamespace(returncode=rc, stdout=state)

    monkeypatch.setattr(first_install.subprocess, 'run', run)
    result = first_install.provision_systemd(units_dir=units, systemd_user_dir=tmp_path/'user')
    assert (service in result['disabled_execution_units']) == (not timer_enabled)
    assert (service in result['failed_units']) == timer_enabled
    assert not {'forex-ai-auto-live-week.timer', 'forex-ai-review-pending.timer'}.intersection(first_install.SAFE_ENABLE_TIMERS)


def test_bad_magic_does_not_hide_valid_manual_position(tmp_path):
    db = tmp_path/'db'
    initialize(db)
    valid = {'ticket': 2, 'symbol': 'EURUSD', 'type': 0, 'magic': 0, 'price_open': 1.1, 'price_current': 1.1}
    result = run_manual_watchdog_sweep(db_path=db, broker=Mock(), ticks={}, contracts={}, constants={},
        raw_positions=[dict(valid, ticket=1, magic='bad'), valid], now_utc=datetime.now(UTC))
    assert [s.ticket for s in result.skipped] == [1]
    assert [s.ticket for s in result.held] == [2]


def test_non_object_quarantined_and_next_alert_sent(tmp_path):
    notifier = AsyncMock()
    worker = NotificationWorker(notifier, spool_dir=tmp_path)
    (tmp_path/'1.json').write_text('[]')
    (tmp_path/'2.json').write_text('{"data":{"text":"next"}}')
    assert asyncio.run(worker.process_spool_once()) == 1
    assert (worker.failed_dir/'1.json').read_text() == '[]'
    notifier.send_message.assert_awaited_once()
