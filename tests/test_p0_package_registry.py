"""End-to-end staging contract for the existing V3 registry and compiler."""
from copy import deepcopy
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
from pathlib import Path
from types import SimpleNamespace
import sys

import pytest
import yaml

from forex_ai.strategy.package_manifest import inspect_package, verify_package
from forex_ai.strategy.v3 import registry as registry_module
from forex_ai.strategy.v3.registry import StrategyRegistry, StrategyRegistryError
from forex_ai.strategy.v3.package_loader import load_verified_package, discard_package_modules
from forex_ai.strategy.config import _compile, RunMode, StrategyConfigSnapshot, StrategySpec
from forex_ai.strategy.contracts import Candle, MarketSnapshot, TimeframeSnapshot
from forex_ai.integration.engine import production_strategy_bindings
from forex_ai.integration.strategy_runtime import evaluate_with_context
from forex_ai.strategy.history_planner import compute_history_requirements


PARAMETERS = """from pydantic import BaseModel, ConfigDict
class Params(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    decision_timeframe: str
    risk: float
"""

STRATEGY = '''from forex_ai.strategy.v3.base import BaseStrategy, register_strategy
from forex_ai.strategy.contracts import StrategyResult, DecisionEvidence, build_candidate
from datetime import timedelta
from .parameters import Params
@register_strategy("{sid}", "1.0.0", Params, symbols=("{symbol}",), {lab})
class Example(BaseStrategy):
    def history_requirements(self, params):
        return {{params.decision_timeframe: 73, "H1": 40}}

    def evaluate(self, snapshot, config, now_utc):
        evidence = DecisionEvidence(("EXAMPLE",), {{}})
        candidate = build_candidate(
            snapshot=snapshot, config=config, side="BUY", entry=snapshot.ask,
            stop_loss=snapshot.ask - 0.1, take_profit=snapshot.ask + 0.2,
            generated_at_utc=now_utc, expires_at_utc=now_utc + timedelta(minutes=15),
            evidence=evidence, decision_timeframe=config.parameters["decision_timeframe"])
        return StrategyResult(candidate, None, evidence)
'''


def package(root, folder="M15_Example", *, sid="example_package", symbol="XAUUSD",
            metadata_symbol=None, code=None, lab=False):
    directory = root / symbol / folder
    directory.mkdir(parents=True)
    files = {
        "strategy.py": (code if code is not None else STRATEGY.format(
            sid=sid, symbol=metadata_symbol or symbol,
            lab='lab_certification_id="fake"' if lab else "")).encode(),
        "parameters.py": PARAMETERS.encode(),
        "config.yaml": b"parameters:\n  decision_timeframe: M15\n  risk: 2.0\n",
        "tests/test_strategy.py": b"# inert fixture\n",
        "evidence/README.md": b"Test fixture, not certification.\n",
    }
    for name, data in files.items():
        p = directory / name
        p.parent.mkdir(exist_ok=True)
        p.write_bytes(data)
    manifest = {
        "schema_version": 1, "strategy_id": sid, "version": "1.0.0",
        "instrument": symbol, "decision_timeframe": "M15", "signal_clock": "closed_bar",
        "files": {name: sha256(data).hexdigest() for name, data in files.items()},
    }
    data = yaml.safe_dump(manifest).encode()
    (directory / "manifest.yaml").write_bytes(data)
    return directory.relative_to(root).as_posix(), sha256(data).hexdigest()


def sealed_release(root, pins):
    """Fake immutable release tree using the actual bundle sealer; no services."""
    from scripts.release_bundle import seal
    from forex_ai.strategy.package_release import PIN_INDEX, PIN_FIELD
    for relative in ("src/forex_ai", "scripts", "config", "deploy", "dashboard/ui/dist/assets"):
        (root / relative).mkdir(parents=True, exist_ok=True)
    (root / "src/forex_ai/example.py").write_text("# fake shared source")
    index = root / PIN_INDEX
    index.write_text(json.dumps({"schema_version": 1, "packages": pins}, sort_keys=True))
    tag, git_sha = "v0.2.18", "a" * 40
    rid = f"{tag}:{git_sha}"
    (root / "release_manifest.json").write_text(json.dumps({
        "release_tag": tag, "git_sha": git_sha, "release_fingerprint": "b" * 64,
        PIN_FIELD: sha256(index.read_bytes()).hexdigest(),
    }))
    ui = root / "dashboard/ui/dist"
    (ui / "index.html").write_text("<html></html>")
    (ui / "build-integrity.json").write_text(json.dumps({"release_id": rid}))
    (ui / "assets/index.js").write_text(f"const release = '{rid}';")
    venv = root.parent / (root.name + "-venv")
    site = venv / "lib/python3.12/site-packages/forex_ai"
    site.mkdir(parents=True)
    (site / "example.py").write_text("# fake shared source")
    return seal(root, venv), venv


@pytest.fixture
def registry():
    inst = registry_module.REGISTRY
    saved_plugins = dict(inst._plugins)
    saved_packages = dict(inst._packages)
    saved_fp = inst._catalog_fingerprint
    saved_root = inst._catalog_root
    saved_failures = dict(inst._catalog_failures)
    inst.clear()
    try:
        yield inst
    finally:
        inst.clear()
        inst._plugins.update(saved_plugins)
        inst._packages.update(saved_packages)
        inst._catalog_fingerprint = saved_fp
        inst._catalog_root = saved_root
        inst._catalog_failures = saved_failures
        from forex_ai.strategy.config import bundled_strategy_snapshot
        bundled_strategy_snapshot.cache_clear()


def installed(registry, root):
    from forex_ai.strategy import config as config_module
    relative, pin = package(root)
    pkg = registry.register_approved_packages(root, {relative: pin})[0]
    registry._catalog_fingerprint = "test-catalog"
    registry._catalog_root = config_module.PROJECT_ROOT
    return pkg


def compile_package(package, tmp_path, **changes):
    spec = package.shadow_instance_spec()
    spec.update(changes)
    raw = {"schema_version": 4, "strategies": {"gold_example": spec}}
    return _compile(raw, source_path=tmp_path / "staging.yaml")


def test_unpinned_folder_ignored_and_exact_registration(registry, tmp_path):
    relative, pin = package(tmp_path)
    package(tmp_path, "M15_Unreviewed", sid="unreviewed_package",
            code='raise RuntimeError("unreviewed code must never execute")')
    result = registry.register_approved_packages(tmp_path, {relative: pin})
    assert len(result) == 1
    p = result[0]
    assert registry.get_plugin("example_package", "1.0.0") is p.plugin
    assert registry.registered_package("unreviewed_package") is None
    assert registry.register_approved_packages(tmp_path, {relative: pin})[0] is p
    assert p.original_parameters() == {"decision_timeframe": "M15", "risk": 2.0}
    p.shadow_instance_spec()["parameters"]["risk"] = 999
    assert p.original_parameters()["risk"] == 2.0


def test_wrong_pin_does_not_import(registry, tmp_path):
    relative, _ = package(tmp_path, code='raise RuntimeError("must never import")')
    with pytest.raises(StrategyRegistryError, match="PACKAGE_NOT_APPROVED"):
        registry.register_approved_packages(tmp_path, {relative: "0" * 64})
    assert not registry.list_plugins()


def test_tampered_bytes_rejected_on_reregistration(registry, tmp_path):
    relative, pin = package(tmp_path)
    registry.register_approved_packages(tmp_path, {relative: pin})
    (tmp_path / relative / "strategy.py").write_text("raise RuntimeError()")
    with pytest.raises(StrategyRegistryError, match="FILE_HASH_MISMATCH"):
        registry.register_approved_packages(tmp_path, {relative: pin})
    assert registry.registered_package("example_package").descriptor.fingerprint == pin


def test_load_uses_verified_bytes_not_mutable_directory(tmp_path):
    relative, pin = package(tmp_path)
    verified = verify_package(tmp_path, tmp_path / relative, approved_fingerprints=(pin,))
    (tmp_path / relative / "strategy.py").write_text("raise RuntimeError()")
    with pytest.raises(TypeError):
        verified.contents["strategy.py"] = b"not allowed"
    loaded = load_verified_package(verified)
    try:
        assert loaded.plugin.metadata.strategy_id == "example_package"
        assert loaded.original_parameters()["risk"] == 2.0
    finally:
        discard_package_modules(loaded.module_names)


def test_duplicate_batch_rejected_before_import(registry, tmp_path):
    a = package(tmp_path, "M15_A", code='raise RuntimeError("must not import")')
    b = package(tmp_path, "M15_B")
    with pytest.raises(StrategyRegistryError, match="PACKAGE_ID_CONFLICT"):
        registry.register_approved_packages(tmp_path, dict((a, b)))
    assert not registry.list_plugins()


def test_invalid_metadata_rolls_back_whole_batch(registry, tmp_path):
    a = package(tmp_path, "M15_A", sid="valid_package")
    b = package(tmp_path, "M15_B", sid="invalid_package", metadata_symbol="BTCUSD")
    before = {k for k in sys.modules if k.startswith("_fxai_pkg_")}
    with pytest.raises(StrategyRegistryError, match="PACKAGE_METADATA_MISMATCH"):
        registry.register_approved_packages(tmp_path, dict((a, b)))
    assert not registry.list_plugins()
    assert {k for k in sys.modules if k.startswith("_fxai_pkg_")} == before


def test_public_package_cannot_claim_lab_authority(registry, tmp_path):
    relative, pin = package(tmp_path, lab=True)
    with pytest.raises(StrategyRegistryError, match="PACKAGE_PRIVATE_LAB_AUTHORITY_FORBIDDEN"):
        registry.register_approved_packages(tmp_path, {relative: pin})
    assert not registry.list_plugins()


def test_new_type_config_registry_evaluator_and_history_without_core_id_list(registry, tmp_path):
    p = installed(registry, tmp_path)
    snapshot = compile_package(p, tmp_path)
    assert set(snapshot.strategies) == {"gold_example"}
    cfg = snapshot.config_for("gold_example")
    assert cfg.package_fingerprint == p.descriptor.fingerprint
    assert cfg.preset_fingerprint == p.descriptor.preset_fingerprint
    assert cfg.fingerprint != replace(cfg, package_fingerprint="0" * 64).fingerprint
    assert compute_history_requirements(snapshot) == {"M15": 73, "H1": 40}
    binding, = production_strategy_bindings(snapshot)
    assert binding.run_mode is RunMode.SHADOW
    assert type(binding.evaluate.__self__) is p.plugin
    now = datetime(2026, 11, 24, 12, tzinfo=timezone.utc)
    bar = Candle(now - timedelta(minutes=15), 1.0, 1.3, 0.9, 1.2, 3.0)
    market = MarketSnapshot("XAUUSDm", now, int(now.timestamp() * 1000), 1.1, 1.2,
        {"M15": TimeframeSnapshot("M15", (bar,))},
        metadata={"canonical_symbol":"XAUUSD","broker_symbol":"XAUUSDm"})
    ctx = SimpleNamespace(db_path=tmp_path / "db", account=None, contract=None, calc_profit=None)
    result = evaluate_with_context(binding, market, now, ctx)
    assert result.result.candidate is not None
    assert result.result.candidate.strategy_config_fingerprint == cfg.fingerprint
    wrong = replace(market, symbol="EURUSDm", metadata={
        "canonical_symbol":"EURUSD","broker_symbol":"EURUSDm"})
    assert evaluate_with_context(binding, wrong, now, ctx).result.candidate is None





def test_package_catalog_does_not_override_instance_run_mode(registry, tmp_path):
    p = installed(registry, tmp_path)
    snapshot = compile_package(p, tmp_path)
    binding, = production_strategy_bindings(snapshot)
    assert binding.run_mode is RunMode.SHADOW
    cfg = snapshot.config_for("gold_example")
    trade_snapshot = replace(snapshot, strategies={
        "gold_example": StrategySpec(RunMode.TRADE, cfg),
    })
    trade_binding, = production_strategy_bindings(trade_snapshot)
    assert trade_binding.run_mode is RunMode.TRADE


@pytest.mark.parametrize("changes,reason", [
    ({"symbols":["EURUSD"]}, "PACKAGE_BINDING_MISMATCH"),
    ({"symbols":["XAUUSD","BTCUSD"]}, "PACKAGE_BINDING_MISMATCH"),
    ({"version":"2.0.0"}, "PACKAGE_BINDING_MISMATCH"),
    ({"package_fingerprint":"0"*64}, "PACKAGE_BINDING_MISMATCH"),
    ({"parameters":{"decision_timeframe":"M5","risk":2.0}}, "PACKAGE_PRESET_MISMATCH"),
    ({"parameters":{"decision_timeframe":"M15","risk":0.5}}, "PACKAGE_PRESET_MISMATCH"),
    ({"parameters":{"decision_timeframe":"M15","risk":2.0,"extra":1}}, "PACKAGE_PARAMETERS_INVALID"),
])
def test_compiler_rejects_invalid_binding_or_preset(registry, tmp_path, changes, reason):
    p = installed(registry, tmp_path)
    with pytest.raises(ValueError, match=reason):
        compile_package(p, tmp_path, **changes)


def test_empty_package_catalog_does_not_backfill(registry, tmp_path):
    from forex_ai.strategy import config as config_module
    registry._catalog_fingerprint = "test-catalog"
    registry._catalog_root = config_module.PROJECT_ROOT
    snapshot = _compile({"schema_version":4, "strategies":{}},
                        source_path=tmp_path / "empty.yaml")
    assert len(snapshot.strategies) == 0
    assert production_strategy_bindings(snapshot) == ()


def test_unregistered_package_fails_closed(registry, tmp_path):
    p = installed(registry, tmp_path)
    spec = p.shadow_instance_spec()
    registry.clear()
    with pytest.raises(ValueError, match="PACKAGE_NOT_REGISTERED"):
        _compile({"schema_version":4,"strategies":{"gold_example":spec}},
                 source_path=tmp_path/"missing.yaml")


def test_stale_fingerprint_rejected_by_binding_even_if_snapshot_forged(registry, tmp_path):
    p = installed(registry, tmp_path)
    snapshot = compile_package(p, tmp_path)
    cfg = replace(snapshot.config_for("gold_example"), package_fingerprint="f"*64)
    forged = replace(snapshot, strategies={"gold_example":StrategySpec(RunMode.SHADOW,cfg)})
    with pytest.raises(RuntimeError, match="STRATEGY_ENABLED_WITHOUT_BINDING"):
        production_strategy_bindings(forged)


def test_package_entry_fence_denies_even_forged_trade_snapshot(registry, tmp_path):
    from forex_ai.integration.execution import GuardedExecutionService, ExecutionDisarmed
    from forex_ai.journal.db import initialize
    from forex_ai.journal.integration_repository import persist_candidate, load_candidate
    p = installed(registry, tmp_path)
    snapshot = compile_package(p, tmp_path)
    cfg = snapshot.config_for("gold_example")
    now = datetime(2026, 11, 24, 12, tzinfo=timezone.utc)
    bar = Candle(now - timedelta(minutes=15), 1.0, 1.3, 0.9, 1.2, 3.0)
    market = MarketSnapshot("XAUUSDm", now, int(now.timestamp() * 1000), 1.1, 1.2,
        {"M15": TimeframeSnapshot("M15", (bar,))},
        metadata={"canonical_symbol":"XAUUSD","broker_symbol":"XAUUSDm"})
    candidate = p.plugin().evaluate(market,cfg,now).candidate
    db = tmp_path/"journal.db"
    initialize(db)
    persist_candidate(db,candidate)
    frozen = load_candidate(db,candidate.candidate_id)
    assert frozen.canonical_symbol == "XAUUSD"
    assert frozen.strategy_config_fingerprint == cfg.fingerprint
    from dataclasses import replace as dc_replace
    unpinned_cfg = dc_replace(cfg, package_fingerprint=None, preset_fingerprint=None)
    unpinned_cand = dc_replace(
        candidate,
        candidate_id="cand-unpinned-test",
        opportunity_key="opp-unpinned-test",
        strategy_config_fingerprint=unpinned_cfg.fingerprint,
    )
    persist_candidate(db, unpinned_cand)
    forged_unpinned = replace(snapshot, strategies={"gold_example": StrategySpec(RunMode.TRADE, unpinned_cfg)})
    service = GuardedExecutionService(db_path=db, execution_enabled=True,
        identity_guard=lambda: None, strategy_snapshot=forged_unpinned)
    with pytest.raises(ExecutionDisarmed, match="PACKAGE_PIN_REQUIRED"):
        service._assert_strategy_can_trade(unpinned_cand.candidate_id, expected_symbol="XAUUSDm")


def test_owner_cannot_toggle_unpinned_or_unacked_package_to_trade(registry, tmp_path, monkeypatch):
    from forex_ai.dashboard.strategy_controls import change_strategy_mode
    from forex_ai.dashboard.control import ControlDenied
    from forex_ai.journal.db import initialize
    from forex_ai.strategy import config as config_module
    from forex_ai.strategy.package_release import PACKAGE_ROOT
    root = tmp_path / "release"
    relative, pin = package(root / PACKAGE_ROOT)
    sealed_release(root, {relative: pin})
    monkeypatch.setattr(config_module, "PROJECT_ROOT", root)
    registry.load_release_packages(root)
    p = registry.registered_package("example_package")
    active = tmp_path / "staging.yaml"
    raw = {"schema_version": 4, "strategies": {"gold_example": p.shadow_instance_spec()}}
    before = yaml.safe_dump(raw).encode()
    active.write_bytes(before)
    snapshot = _compile(raw, source_path=active)
    db = tmp_path / "journal.db"
    initialize(db)
    # Without worker ACK, mode toggle rolls back and never commits TRADE.
    with pytest.raises(ControlDenied, match="WORKER_ACK_MISMATCH_ROLLED_BACK"):
        change_strategy_mode({"strategy_id": "gold_example", "run_mode": "trade",
            "revision": snapshot.fingerprint,
            "instance_fingerprint": snapshot.config_for("gold_example").fingerprint},
            path=active, db_path=db, verify_ack=True, ack_timeout_seconds=0.05)
    assert active.read_bytes() == before
