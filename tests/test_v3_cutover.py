"""Schema-4 package cutover invariants (no V1/V2 imports, no schema 1-3, no unpinned grid)."""
from __future__ import annotations

import ast
import json
from pathlib import Path

import pytest
import yaml

from forex_ai.config import PROJECT_ROOT
from forex_ai.integration import engine as engine_mod
from forex_ai.strategy.config import SCHEMA_VERSION, bundled_strategy_snapshot, load_strategy_snapshot


def test_engine_has_no_v1_or_v2_imports_and_evaluators_are_package_backed():
    src = Path(engine_mod.__file__).read_text(encoding="utf-8")
    tree = ast.parse(src)
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module:
            assert not node.module.startswith("forex_ai.strategy.v1")
            assert not node.module.startswith("forex_ai.strategy.v2")
    evaluators = dict(engine_mod.strategy_evaluators())
    channel = json.loads((PROJECT_ROOT / "config/update-channel.json").read_text(encoding="utf-8"))
    if channel["edition"] == "public":
        assert set(evaluators) == {
            "btcusd_m5_macro_fundamental_event",
            "xauusd_m5_macro_fundamental_event",
            "xauusd_m15_super_nova",
        }
        assert set(evaluators) == {spec.config.version.strategy_id for spec in bundled_strategy_snapshot().strategies.values()}
    else:
        assert len(evaluators) >= 15
    assert all(callable(fn) for fn in evaluators.values())


def test_bundled_config_is_schema4_and_rejects_legacy_schemas(tmp_path):
    snap = bundled_strategy_snapshot()
    assert snap.schema_version == SCHEMA_VERSION == 4
    assert "adaptive_grid_dca" not in snap.strategies
    assert "kronos_kline_observe" not in snap.strategies

    raw = yaml.safe_load((PROJECT_ROOT / "config" / "strategy.yaml").read_text(encoding="utf-8"))
    raw["schema_version"] = 3
    bad = tmp_path / "schema3.yaml"
    bad.write_text(yaml.safe_dump(raw), encoding="utf-8")
    with pytest.raises(ValueError):
        load_strategy_snapshot(bad, allow_last_good=False)


def test_retired_grid_cannot_be_loaded_in_schema4(tmp_path):
    raw = yaml.safe_load((PROJECT_ROOT / "config" / "strategy.yaml").read_text(encoding="utf-8"))
    raw["strategies"]["adaptive_grid_dca"] = {
        "strategy_type": "adaptive_grid_dca",
        "version": "1.0.0",
        "package_fingerprint": "0" * 64,
        "run_mode": "shadow",
        "symbols": ["XAUUSD"],
        "parameters": {},
    }
    bad = tmp_path / "grid.yaml"
    bad.write_text(yaml.safe_dump(raw), encoding="utf-8")
    with pytest.raises(ValueError):
        load_strategy_snapshot(bad, allow_last_good=False)
