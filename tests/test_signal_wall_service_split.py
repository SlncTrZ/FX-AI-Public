"""Check observation/research separation, 2026-11-11 09:15."""
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_external_engine_skips_only_docker_preflight():
    guard = ('ExecStartPre=/bin/sh -lc \'[ "${MT5_ENGINE:-docker}" = "external" ] || '
             '/usr/bin/timeout -k 2s 5s /usr/bin/docker inspect --format={{.State.Running}} '
             'forex-mt5 | /usr/bin/grep -qx true\'')
    for name in ('candidate-scan', 'execute-pending', 'execution-reconcile', 'h1-vision-5min',
                 'manual-watchdog', 'market-intelligence', 'observe', 'signal-wall', 'weekend-close'):
        lines = (ROOT / f'deploy/forex-ai-{name}.service').read_text().splitlines()
        assert [line for line in lines if 'docker inspect' in line] == [guard], name


def test_default_observer_does_not_run_inline_research():
    service = (ROOT / 'deploy/forex-ai-signal-wall.service').read_text()
    command = next(line for line in service.splitlines() if line.startswith('ExecStart='))
    assert '--no-research' in command
    assert 'FOREX_AI_EXECUTION_ENABLED=0' in command


def test_separate_research_remains_available_and_execution_disabled():
    from scripts.observe_signal_wall import DEFAULT_RESEARCH_BUDGET_SECONDS
    service = (ROOT / 'deploy/forex-ai-signal-wall-research.service').read_text()
    timeout = next(line.split('=')[1] for line in service.splitlines() if line.startswith('TimeoutStartSec='))
    assert int(timeout) >= DEFAULT_RESEARCH_BUDGET_SECONDS + 30
    command = next(line for line in service.splitlines() if line.startswith('ExecStart='))
    assert '--no-research' not in command
    assert 'FOREX_AI_EXECUTION_ENABLED=0' in command
