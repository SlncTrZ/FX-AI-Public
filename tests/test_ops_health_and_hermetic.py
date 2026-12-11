"""Regression tests for ops-health timer, hermetic test env, and strategy worker sys.path."""
from __future__ import annotations

import os
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_ops_health_timer_uses_calendar_schedule_to_stay_armed_on_failure():
    text = (ROOT / "deploy" / "forex-ai-ops-health.timer").read_text(encoding="utf-8")
    assert "OnCalendar=minutely" in text
    assert "OnUnitActiveSec=" not in text


def test_conftest_isolates_project_root_and_config_dir():
    assert os.getenv("FOREX_AI_PROJECT_ROOT") is None
    assert os.getenv("FOREX_AI_CONFIG_DIR") is None


def test_run_strategy_worker_prepends_src_to_sys_path():
    text = (ROOT / "scripts" / "run_strategy_worker.py").read_text(encoding="utf-8")
    assert 'SRC = ROOT / "src"' in text
    assert "sys.path.insert(0, str(SRC))" in text
    assert text.index("sys.path.insert(0, str(SRC))") < text.index("from forex_ai.runtime.strategy_worker import main")
