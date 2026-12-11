"""Check observation/research separation, 2026-11-11 09:15."""
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_default_observer_does_not_run_inline_research():
    service = (ROOT / 'deploy/forex-ai-signal-wall.service').read_text()
    command = next(line for line in service.splitlines() if line.startswith('ExecStart='))
    assert '--no-research' in command
    assert 'FOREX_AI_EXECUTION_ENABLED=0' in command


def test_separate_research_remains_available_and_execution_disabled():
    service = (ROOT / 'deploy/forex-ai-signal-wall-research.service').read_text()
    command = next(line for line in service.splitlines() if line.startswith('ExecStart='))
    assert '--no-research' not in command
    assert 'FOREX_AI_EXECUTION_ENABLED=0' in command
