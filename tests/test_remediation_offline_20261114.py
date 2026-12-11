"""Offline remediation fixtures: no campaigns, downloads, broker or MT5 calls."""
import ast
import importlib.util
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
UTC = timezone.utc


def load_function(relative, name, **namespace):
    """Load only a pure function, not campaign module-level side effects."""
    tree = ast.parse((ROOT / relative).read_text(encoding="utf-8"))
    node = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == name)
    env = dict(namespace)
    exec(compile(ast.Module(body=[node], type_ignores=[]), relative, "exec"), env)
    return env[name]


def test_wrapper_imports_and_hashed_source_paths_exist():
    failures = []
    for path in (ROOT / "research").glob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module and node.module.startswith("forex_ai.strategy.v2."):
                relative = ROOT / "src" / (node.module.replace(".", "/") + ".py")
                if not relative.is_file():
                    failures.append(f"{path.name}: {node.module}")
            if isinstance(node, ast.Constant) and isinstance(node.value, str) and node.value.startswith("src/forex_ai/strategy/v2/") and node.value.endswith(".py"):
                if not (ROOT / node.value).is_file():
                    failures.append(f"{path.name}: {node.value}")
        # Path composition used by individual R1-R4 provenance.
        for node in ast.walk(tree):
            if isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id == "source_file" for t in node.targets):
                value = eval(compile(ast.Expression(node.value), str(path), "eval"), {"ROOT": ROOT})
                if not value.is_file():
                    failures.append(f"{path.name}: {value}")
    assert not failures, failures


def test_d1_snapshot_checks_closed_daily_bars():
    from research.snapshot_checks import audit_snapshots
    start = datetime(2026, 11, 9, tzinfo=UTC)
    bar = SimpleNamespace(time_utc=start, open=1., high=2., low=1., close=2.)
    snap = SimpleNamespace(bid=1., ask=2., captured_at_utc=start + timedelta(days=1),
                           timeframes={"D1": SimpleNamespace(closed_bars=[bar])})
    assert audit_snapshots([snap])["all_feature_bars_closed_at_decision"] is True
    snap.captured_at_utc -= timedelta(seconds=1)
    assert audit_snapshots([snap])["all_feature_bars_closed_at_decision"] is False
