"""Enforce the M5/M15 decision-clock boundary in both package editions."""
import json
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]


def test_distribution_has_no_removed_decision_packages():
    root = ROOT / "deploy/strategies"
    pins = json.loads((ROOT / "deploy/strategy-package-pins.json").read_bytes())["packages"]
    public = json.loads((ROOT / "config/update-channel.json").read_bytes())["edition"] == "public"
    assert len(pins) == (3 if public else 22)
    folders = {
        package.relative_to(root).as_posix()
        for symbol in root.iterdir() if symbol.is_dir()
        for package in symbol.iterdir() if package.is_dir()
    }
    assert set(pins) <= folders
    assert all(rel.split("/")[1].split("_")[0] in {"M5", "M15"} for rel in folders)
    for manifest in root.glob("*/*/manifest.yaml"):
        assert yaml.safe_load(manifest.read_bytes())["decision_timeframe"] in {"M5", "M15"}


@pytest.mark.parametrize("name", ["strategy.yaml", "strategy.last-good.yaml"])
def test_distribution_has_only_pinned_m5_m15_defaults(name):
    raw = yaml.safe_load((ROOT / "config" / name).read_bytes())
    public = json.loads((ROOT / "config/update-channel.json").read_bytes())["edition"] == "public"
    pins = json.loads((ROOT / "deploy/strategy-package-pins.json").read_bytes())["packages"]
    assert len(raw["strategies"]) == (3 if public else 14)
    active = {row["package_fingerprint"] for row in raw["strategies"].values()}
    assert len(active) == len(raw["strategies"]) and active <= set(pins.values())
    assert len(set(pins.values()) - active) == (0 if public else 8)
    assert "lifecycle" not in raw
    for row in raw["strategies"].values():
        assert row["parameters"]["decision_timeframe"] in {"M5", "M15"}
        assert row["run_mode"] == "shadow"


def test_archived_package_cannot_be_configured_as_a_new_instance(tmp_path):
    from forex_ai.config import PROJECT_ROOT
    from forex_ai.strategy.config import compile_loaded

    raw = yaml.safe_load((ROOT / "config/strategy.yaml").read_bytes())
    instance = dict(raw["strategies"]["xauusd_m5_macro_fundamental_event"])
    instance["strategy_type"] = "xauusd_m30_keylevel_breakout"
    raw["strategies"]["legacy_reintroduced"] = instance
    assert PROJECT_ROOT == ROOT
    with pytest.raises(ValueError, match="PACKAGE_NOT_REGISTERED"):
        compile_loaded(raw, source_path=tmp_path / "strategy.yaml")
