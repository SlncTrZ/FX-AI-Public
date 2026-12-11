"""Macro Fundamental Event package: manifest identity, scope rejection, preset binding.

Synthetic scope checks only: no broker, no live config, no new evidence claim.
Evaluator geometry remains covered by its own strategy test suite.
"""
from dataclasses import replace
from datetime import datetime, timezone
from hashlib import sha256
from pathlib import Path

from forex_ai.strategy.contracts import (
    MarketSnapshot, StrategyConfig, StrategyVersion,
)
from forex_ai.strategy.package_manifest import verify_package
from forex_ai.strategy.v3.package_loader import discard_package_modules, load_verified_package

NOW = datetime(2026, 11, 25, 12, tzinfo=timezone.utc)
PACKAGE = Path(__file__).resolve().parents[1]
REPO = PACKAGE.parents[3]
STRATEGY_ID = "xauusd_m5_macro_fundamental_event"


def _verified():
    pin = sha256((PACKAGE / "manifest.yaml").read_bytes()).hexdigest()
    verified = verify_package(PACKAGE.parents[1], PACKAGE,
                              approved_fingerprints=(pin,), dependency_root=REPO)
    return pin, verified


def _bind(package, pin):
    return StrategyConfig(
        StrategyVersion(package.descriptor.strategy_id, package.descriptor.version),
        package.original_parameters(), instance_id="pkg_test", symbols=("XAUUSD",),
        package_fingerprint=pin,
        preset_fingerprint=package.descriptor.preset_fingerprint)


def test_manifest_identity_and_unapproved_by_default():
    pin, verified = _verified()
    descriptor = verified.descriptor
    assert descriptor.strategy_id == STRATEGY_ID
    assert descriptor.version == "2.0.0"
    assert descriptor.instrument == "XAUUSD"
    assert descriptor.decision_timeframe == "M5"
    assert descriptor.fingerprint == pin
    assert descriptor.approved is True  # test-only pin; production allowlist untouched
    unpinned = verify_package(PACKAGE.parents[1], PACKAGE, dependency_root=REPO)
    assert unpinned.descriptor.approved is False


def test_preset_binds_to_package_scope():
    pin, verified = _verified()
    package = load_verified_package(verified)
    try:
        metadata = package.plugin.metadata
        assert metadata.strategy_id == STRATEGY_ID
        assert metadata.symbols == ("XAUUSD",)
        config = _bind(package, pin)
        assert config.parameters["decision_timeframe"] == "M5"
        assert config.parameters["decision_timeframe"] == package.descriptor.decision_timeframe
        package.validate_original(config.parameters)
    finally:
        discard_package_modules(package.module_names)


def _market(symbol="XAUUSD"):
    return MarketSnapshot(symbol, NOW, int(NOW.timestamp() * 1000), 5000.0, 5000.2, {})


def test_wrong_symbol_and_binding_are_rejected_before_evaluation():
    pin, verified = _verified()
    package = load_verified_package(verified)
    try:
        config = _bind(package, pin)
        plugin = package.plugin()
        result = plugin.evaluate(_market("EURUSD"), config, NOW)
        assert result.candidate is None
        assert "SYMBOL_SCOPE_MISMATCH" in result.no_setup_reason_codes
        missing_clock = replace(config, parameters={
            key: value for key, value in config.parameters.items()
            if key != "decision_timeframe"})
        result = plugin.evaluate(_market(), missing_clock, NOW)
        assert result.candidate is None
        assert "PACKAGE_BINDING_MISMATCH" in result.no_setup_reason_codes
    finally:
        discard_package_modules(package.module_names)
