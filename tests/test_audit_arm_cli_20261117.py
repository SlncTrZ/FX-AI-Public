"""Owner-observed revision must survive the CLI boundary (2026-11-17 12:45)."""
import importlib.util
from pathlib import Path
import sys


def test_arm_cli_preserves_owner_supplied_revision(monkeypatch):
    path = Path(__file__).resolve().parents[1] / 'scripts/arm_trading.py'
    spec = importlib.util.spec_from_file_location('audit_arm_cli', path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    calls = []
    monkeypatch.setattr(module, 'change_control', lambda action, payload: calls.append((action, payload)) or {})
    monkeypatch.setattr(sys, 'argv', ['arm_trading.py', '--arm', '--confirm', 'ARM', '--revision', 'observed-revision'])
    assert module.main() == 0
    assert calls == [('arm', {'confirmation': 'ARM', 'revision': 'observed-revision'})]
