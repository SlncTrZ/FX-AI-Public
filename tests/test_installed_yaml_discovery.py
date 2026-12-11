"""Real YAML loader discovery; installed-prefix seeds are the last resort."""
from pathlib import Path
import shutil
import sys

import pytest

from forex_ai import config
from forex_ai.strategy import config as strategy
from forex_ai.market import context_config as market
from forex_ai.research import scalping_config as scalping

SEEDS = Path(__file__).resolve().parents[1] / "config"


@pytest.fixture
def isolated_seeds(tmp_path, monkeypatch):
    for key in tuple(__import__("os").environ):
        if key.startswith(("FOREX_AI_", "MT5_")):
            monkeypatch.delenv(key)
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    monkeypatch.chdir(tmp_path)
    for module in (config, strategy, market, scalping):
        monkeypatch.setattr(module, "PROJECT_ROOT", tmp_path / "absent-source")
    prefix = tmp_path / "prefix"
    monkeypatch.setattr(sys, "prefix", str(prefix))
    packaged = prefix / "share" / "forex-ai" / "config"
    packaged.mkdir(parents=True)
    for name in ("app.yaml", "risk.yaml", "llm.yaml", "strategy.yaml", "market-context.yaml", "scalping-strategies.yaml"):
        shutil.copy2(SEEDS / name, packaged / name)
    return tmp_path, home, packaged


def test_app_risk_llm_installed_seed_discovery(isolated_seeds):
    _, _, packaged = isolated_seeds
    assert config.load_runtime_config() == config.load_runtime_config(packaged / "app.yaml")
    assert config.load_runtime_config().mode == "OBSERVE"
    assert config.load_risk_config() == config.load_risk_config(packaged / "risk.yaml")
    assert config.load_risk_profile() == config.load_risk_profile(packaged / "risk.yaml")
    assert config.load_execution_enabled() is False
    assert config.load_llm_config() == config.load_llm_config(packaged / "llm.yaml")


def test_strategy_installed_seed_discovery(isolated_seeds):
    _, home, packaged = isolated_seeds
    # Schema 4 fails closed when no active strategy.yaml exists (no implicit seed copy).
    with pytest.raises(ValueError, match="PACKAGE_ACTIVE_CONFIG_MISSING"):
        strategy.load_strategy_snapshot()


def test_market_installed_seed_discovery(isolated_seeds):
    _, home, packaged = isolated_seeds
    actual = market.load_market_context_snapshot()
    assert actual.fingerprint == market.load_market_context_snapshot(packaged / "market-context.yaml").fingerprint
    assert actual.source_path == home / ".config/forex-ai/market-context.yaml"


def test_scalping_installed_seed_discovery(isolated_seeds):
    _, _, packaged = isolated_seeds
    actual = scalping.load_scalping_research_config()
    assert actual.fingerprint == scalping.load_scalping_research_config(packaged / "scalping-strategies.yaml").fingerprint
    assert actual.source_path == packaged / "scalping-strategies.yaml"


def test_core_existing_precedence_and_missing_explicit(isolated_seeds, monkeypatch):
    root, home, packaged = isolated_seeds
    source = root / "absent-source/config"
    source.mkdir(parents=True)
    shutil.copy2(packaged / "app.yaml", source / "app.yaml")
    assert config._default_config_path("app.yaml") == source / "app.yaml"
    monkeypatch.setenv("FOREX_AI_PROJECT_ROOT", str(root / "selected"))
    selected = root / "selected/config"
    selected.mkdir(parents=True)
    shutil.copy2(packaged / "app.yaml", selected / "app.yaml")
    assert config._default_config_path("app.yaml") == selected / "app.yaml"
    monkeypatch.setenv("FOREX_AI_CONFIG_DIR", str(root / "missing"))
    with pytest.raises(FileNotFoundError):
        config.load_runtime_config()
    with pytest.raises(FileNotFoundError):
        config.load_runtime_config(root / "explicit-missing.yaml")


@pytest.mark.parametrize("module,loader,env,name", [
    (market, market.load_market_context_snapshot, "FOREX_AI_MARKET_CONTEXT_CONFIG", "market-context.yaml"),
])
def test_persistent_and_env_selection_preserved(isolated_seeds, monkeypatch, module, loader, env, name):
    root, home, packaged = isolated_seeds
    persistent = home / ".config/forex-ai" / name
    persistent.parent.mkdir(parents=True)
    shutil.copy2(packaged / name, persistent)
    assert loader().source_path == persistent
    explicit = root / name
    shutil.copy2(packaged / name, explicit)
    monkeypatch.setenv(env, str(explicit))
    assert loader().source_path == explicit
    with pytest.raises(FileNotFoundError):
        loader(root / "explicit-missing.yaml")


@pytest.mark.parametrize("module,filename,resolver", [
    (market, "market-context.yaml", market._bundled_path),
    (scalping, "scalping-strategies.yaml", scalping.default_scalping_config_path),
])
def test_source_and_legacy_home_precede_prefix(isolated_seeds, module, filename, resolver):
    root, home, _ = isolated_seeds
    legacy = home / "apps/forex-ai/current/config" / filename
    legacy.parent.mkdir(parents=True)
    legacy.write_bytes((SEEDS / filename).read_bytes())
    assert resolver() == legacy
    source = root / "absent-source/config" / filename
    source.parent.mkdir(parents=True)
    source.write_bytes(legacy.read_bytes())
    assert resolver() == source
