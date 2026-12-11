"""Strategy Registry & Binding Invariant Tests for Strategy Packages."""
import pytest

from forex_ai.config import PROJECT_ROOT
from forex_ai.integration.engine import (
    instance_eligible_for_symbol,
    production_strategy_bindings,
    strategy_eligible_for_symbol,
)
from forex_ai.strategy.config import RunMode, StrategyConfigSnapshot, StrategySpec
from forex_ai.strategy.contracts import StrategyConfig, StrategyVersion
from forex_ai.strategy.package_release import PACKAGE_ROOT, read_reviewed_pin_index
from forex_ai.strategy.v3.registry import REGISTRY, StrategyRegistryError
from tests.package_fixture import load_package, package_snapshot


def test_reviewed_packages_have_production_bindings(monkeypatch):
    index = read_reviewed_pin_index(PROJECT_ROOT)
    assert index is not None
    packages = {}
    for relative in index.pins:
        pkg = load_package(f"{PACKAGE_ROOT}/{relative}")
        packages[pkg.descriptor.strategy_id] = pkg

    monkeypatch.setattr(REGISTRY, "ensure_loaded", lambda _root=None: None)
    monkeypatch.setattr(REGISTRY, "bound_package", lambda config: packages[config.version.strategy_id])

    snapshot = package_snapshot(run_mode=RunMode.TRADE)
    bindings = production_strategy_bindings(snapshot)
    bound_ids = {b.config.version.strategy_id for b in bindings}
    assert bound_ids == set(packages)


def test_unbound_enabled_strategy_raises_invariant_error(monkeypatch):
    monkeypatch.setattr(REGISTRY, "ensure_loaded", lambda _root=None: None)

    def _missing(config):
        raise StrategyRegistryError(f"PACKAGE_NOT_REGISTERED: {config.version.strategy_id}")

    monkeypatch.setattr(REGISTRY, "bound_package", _missing)
    fake_spec = StrategySpec(
        run_mode=RunMode.TRADE,
        config=StrategyConfig(
            StrategyVersion("synthetic_unbound_v1", "1.0.0"),
            {"decision_timeframe": "M15"},
            symbols=("XAUUSD",),
            instance_id="synthetic_unbound_v1",
        ),
    )
    bad_snapshot = StrategyConfigSnapshot(
        schema_version=4,
        strategies={"synthetic_unbound_v1": fake_spec},
        fingerprint="bad_fp",
        source_path=None,
        package_catalog_fingerprint=REGISTRY.release_catalog_fingerprint,
    )
    with pytest.raises(RuntimeError, match="STRATEGY_ENABLED_WITHOUT_BINDING:synthetic_unbound_v1"):
        production_strategy_bindings(bad_snapshot)


def test_strategy_symbol_eligibility_partition():
    """Only explicitly scoped instances qualify, not strategy types."""
    for sid, symbol in (
        ("btcusd_m15_squeeze_breakout", "BTCUSD"),
        ("xauusd_m15_supertrend_volume", "XAUUSD"),
        ("xauusd_m15_smc_pro_fvg", "XAUUSD"),
    ):
        cfg = StrategyConfig(StrategyVersion(sid, "1.0.0"), {"decision_timeframe": "M15"}, symbols=(symbol,))
        assert instance_eligible_for_symbol(cfg, symbol)
        assert instance_eligible_for_symbol(cfg, f"{symbol}m")
        other = "XAUUSD" if symbol == "BTCUSD" else "BTCUSD"
        assert not instance_eligible_for_symbol(cfg, other)
        assert not strategy_eligible_for_symbol(sid, other)
    unscoped = StrategyConfig(StrategyVersion("xauusd_m15_supertrend_volume", "1.0.0"), {"decision_timeframe": "M15"}, symbols=())
    assert not instance_eligible_for_symbol(unscoped, "XAUUSD")
    multi = StrategyConfig(StrategyVersion("xauusd_m15_supertrend_volume", "1.0.0"), {"decision_timeframe": "M15"}, symbols=("XAUUSD", "EURUSD"))
    assert not instance_eligible_for_symbol(multi, "XAUUSD")
