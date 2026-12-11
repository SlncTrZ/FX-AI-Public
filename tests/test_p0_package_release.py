"""Actual release seal -> registry -> schema4 config -> worker ACK regressions."""
from dataclasses import replace
from datetime import datetime, timezone
from hashlib import sha256
import json
from pathlib import Path

import pytest
import yaml

from forex_ai.strategy import config as config_module
from forex_ai.strategy.package_release import (
    PACKAGE_ROOT, PIN_INDEX, PIN_FIELD, PackageReleaseError, read_reviewed_pin_index,
    read_sealed_pin_index, validate_release_pin_index, validate_reviewed_packages,
)
from forex_ai.strategy.v3 import registry as registry_module
from forex_ai.strategy.v3.registry import StrategyRegistry, StrategyRegistryError
from forex_ai.integration.engine import production_strategy_bindings
from test_p0_package_registry import package, sealed_release


@pytest.fixture
def registry(monkeypatch):
    result = StrategyRegistry()
    monkeypatch.setattr(registry_module, "REGISTRY", result)
    yield result
    result.clear()


def make_release(tmp_path, *, include_unconfigured=False):
    root = tmp_path / "release"
    rel, pin = package(root / PACKAGE_ROOT)
    pins = {rel: pin}
    if include_unconfigured:
        other, other_pin = package(root / PACKAGE_ROOT, "M15_BTC",
                                   sid="btc_test_package", symbol="BTCUSD")
        pins[other] = other_pin
    # Unpinned executable is inert even in a sealed test release.
    package(root / PACKAGE_ROOT, "M15_Unpinned", sid="unreviewed_package",
            code='raise RuntimeError("must not import")')
    bundle, venv = sealed_release(root, pins)
    return root, pins, bundle, venv


def write_active(path, reg, *, empty=False):
    p = reg.registered_package("example_package")
    raw = {"schema_version": 4, "strategies": {} if empty else {
        "gold_test": p.shadow_instance_spec(),
    }}
    path.write_text(yaml.safe_dump(raw))
    return raw


def test_reviewed_index_and_bundle_agree(tmp_path):
    from scripts.release_bundle import verify_artifacts
    from scripts.ci_release import check_package_pin_index
    root, pins, bundle, venv = make_release(tmp_path)
    index, fp = read_sealed_pin_index(root)
    assert dict(index.pins) == pins
    assert bundle[PIN_FIELD] == index.fingerprint
    assert fp == bundle["bundle_fingerprint"]
    assert verify_artifacts(root, venv) == bundle
    release = json.loads((root / "release_manifest.json").read_text())
    check_package_pin_index(root, release)
    with pytest.raises(TypeError):
        index.pins["XAUUSD/M15_Other"] = "f" * 64


@pytest.mark.parametrize("mutation,reason", [
    ("index", "PACKAGE_RELEASE_PIN_INDEX_MISMATCH"),
    ("source", "PACKAGE_RELEASE_SEAL_MISMATCH"),
    ("package", "PACKAGE_RELEASE_SEAL_MISMATCH"),
    ("bundle", "PACKAGE_RELEASE_SEAL_MISMATCH"),
])
def test_tampered_release_refused_before_registration(tmp_path, registry, mutation, reason):
    root, pins, bundle, venv = make_release(tmp_path)
    if mutation == "index":
        (root / PIN_INDEX).write_text('{"schema_version":1,"packages":{}}')
    elif mutation == "source":
        (root / "src/forex_ai/example.py").write_text("# changed shared source")
    elif mutation == "package":
        (root / PACKAGE_ROOT / next(iter(pins)) / "strategy.py").write_text("raise RuntimeError()")
    else:
        bundle[PIN_FIELD] = "0" * 64
        (root / "release_bundle.json").write_text(json.dumps(bundle))
    from forex_ai.strategy.package_release import read_sealed_pin_index
    with pytest.raises(PackageReleaseError, match=reason):
        read_sealed_pin_index(root)
    assert registry.release_catalog() == ()
    assert registry.release_catalog_fingerprint is None


@pytest.mark.parametrize("raw,reason", [
    ('{"schema_version":1,"packages":{},"packages":{}}', "PACKAGE_INDEX_DUPLICATE_KEY"),
    ('{"schema_version":true,"packages":{}}', "PACKAGE_PIN_INDEX_SCHEMA_INVALID"),
    ('{"schema_version":1,"packages":{"../M15_bad":"bad"}}', "PACKAGE_PIN_INDEX_ENTRY_INVALID"),
    ('{"schema_version":1,"packages":{},"approved":true}', "PACKAGE_PIN_INDEX_SCHEMA_INVALID"),
])
def test_invalid_pin_index(tmp_path, raw, reason):
    (tmp_path / "deploy").mkdir()
    (tmp_path / PIN_INDEX).write_text(raw)
    with pytest.raises(PackageReleaseError, match=reason):
        read_reviewed_pin_index(tmp_path)


def test_missing_index_is_not_discovery(tmp_path, registry):
    root = tmp_path / "release"
    package(root / PACKAGE_ROOT, code="raise RuntimeError()")
    with pytest.raises(PackageReleaseError, match="PACKAGE_PIN_INDEX_MISSING"):
        read_reviewed_pin_index(root)
    assert registry.release_catalog() == ()


def test_wrong_reviewed_pin_does_not_self_approve(tmp_path):
    root = tmp_path / "release"
    rel, _ = package(root / PACKAGE_ROOT, code="raise RuntimeError()")
    with pytest.raises(PackageReleaseError, match="PACKAGE_NOT_APPROVED"):
        sealed_release(root, {rel: "0" * 64})
    assert not (root / "release_bundle.json").exists()


def test_release_pin_index_cannot_be_resealed_after_mutation(tmp_path):
    from scripts.release_bundle import seal
    root, _, _, venv = make_release(tmp_path)
    (root / PIN_INDEX).write_text('{"schema_version":1,"packages":{}}')
    with pytest.raises(PackageReleaseError, match="PACKAGE_RELEASE_PIN_INDEX_MISMATCH"):
        seal(root, venv)


def test_startup_only_immutable_catalog_and_exact_binding(tmp_path, registry, monkeypatch):
    root, pins, bundle, _ = make_release(tmp_path, include_unconfigured=True)
    monkeypatch.setattr(config_module, "PROJECT_ROOT", root)
    # First real config load, no manually registered package.
    relative = next(k for k in pins if k.startswith("XAUUSD/"))
    raw = {"schema_version":4,"strategies":{"gold_test":{
        "strategy_type":"example_package","version":"1.0.0",
        "package_fingerprint":pins[relative],"run_mode":"shadow",
        "symbols":["XAUUSD"],"parameters":{"decision_timeframe":"M15","risk":2.0},
    }}}
    active = tmp_path / "strategy.yaml"
    active.write_text(yaml.safe_dump(raw))
    snapshot = config_module.load_strategy_snapshot(active)
    assert snapshot.package_catalog_fingerprint == read_reviewed_pin_index(root).fingerprint
    assert len(registry.release_catalog()) == 2
    assert registry.registered_package("unreviewed_package") is None
    binding, = production_strategy_bindings(snapshot)
    assert binding.config.resolved_instance_id == "gold_test"
    # Normal config reload does not re-open or re-execute the release.
    import forex_ai.strategy.package_release as release_module
    def not_called(*args, **kwargs):
        raise AssertionError("catalog must not reverify on normal reload")
    monkeypatch.setattr(release_module, "read_sealed_pin_index", not_called)
    assert config_module.load_strategy_snapshot(active).fingerprint == snapshot.fingerprint
    with pytest.raises(StrategyRegistryError, match="PACKAGE_CATALOG_ALREADY_SEALED"):
        registry.register_approved_packages(root / PACKAGE_ROOT, pins)
    with pytest.raises(StrategyRegistryError, match="PACKAGE_RELEASE_RESTART_REQUIRED"):
        registry.load_release_packages(tmp_path / "another_release")
    with pytest.raises(RuntimeError, match="PACKAGE_CATALOG_BINDING_MISMATCH"):
        production_strategy_bindings(replace(snapshot, package_catalog_fingerprint="f" * 64))


def test_unsealed_schema4_cannot_fallback_to_legacy(tmp_path, registry, monkeypatch):
    root = tmp_path / "release"
    root.mkdir()
    monkeypatch.setattr(config_module, "PROJECT_ROOT", root)
    active = tmp_path / "strategy.yaml"
    active.write_text("schema_version: 4\nstrategies: {}\n")
    (tmp_path / "strategy.last-good.yaml").write_text("schema_version: 3\nstrategies: {}\n")
    with pytest.raises(ValueError, match="PACKAGE_LAST_GOOD_SCHEMA_MISMATCH"):
        config_module.load_strategy_snapshot(active, allow_last_good=True)
    assert registry.release_catalog_fingerprint is None


def test_empty_sealed_catalog_is_valid_no_backfill(tmp_path, registry, monkeypatch):
    root = tmp_path / "release"
    bundle, _ = sealed_release(root, {})
    monkeypatch.setattr(config_module, "PROJECT_ROOT", root)
    active = tmp_path / "strategy.yaml"
    active.write_text("schema_version: 4\nstrategies: {}\n")
    snap = config_module.load_strategy_snapshot(active)
    assert snap.package_catalog_fingerprint == read_reviewed_pin_index(root).fingerprint
    assert production_strategy_bindings(snap) == ()
    assert not snap.strategies and not registry.release_catalog()
    from forex_ai.integration import engine
    from forex_ai.journal.db import initialize
    def forbidden_default():
        raise AssertionError("explicit empty catalog must not load bundled strategies")
    monkeypatch.setattr(engine, "bundled_strategy_snapshot", forbidden_default)
    db = tmp_path / "empty.db"
    initialize(db)
    orchestrator = engine.DecisionOrchestrator(db_path=db, risk_profile=None,
        strategies=production_strategy_bindings(snap))
    assert orchestrator.strategies == ()


def test_catalog_and_worker_ack_without_builtin_types(tmp_path, registry, monkeypatch):
    from forex_ai.dashboard import strategy_controls as controls
    from forex_ai.journal.db import initialize
    root, pins, bundle, _ = make_release(tmp_path, include_unconfigured=True)
    monkeypatch.setattr(config_module, "PROJECT_ROOT", root)
    monkeypatch.setattr(controls, "load_execution_enabled", lambda: False)
    registry.load_release_packages(root)
    active = tmp_path / "strategy.yaml"
    write_active(active, registry)
    snap = config_module.load_strategy_snapshot(active)
    db = tmp_path / "journal.db"
    initialize(db)
    before = controls.read_strategy_controls(db_path=db, path=active)
    assert not before["applied"]
    catalog = before["package_catalog"]
    assert catalog["state"] == "SEALED_VERIFIED_PINS"
    assert catalog["fingerprint"] == read_reviewed_pin_index(root).fingerprint
    assert len(catalog["packages"]) == 2
    rows = {r["instrument"]:r for r in catalog["packages"]}
    assert rows["BTCUSD"]["state"] == "REGISTERED"
    assert rows["XAUUSD"]["configured_instances"] == ["gold_test"]
    assert all(not r["trade_allowed"] and r["qualification"] == "NOT_ESTABLISHED"
               for r in rows.values())
    assert all("directory" not in r and "parameters" not in r and "files" not in r
               for r in rows.values())
    controls.record_strategy_applied(db, snap, worker="candidate_scanner")
    assert not controls.read_strategy_controls(db_path=db, path=active)["applied"]
    controls.record_strategy_applied(db, replace(snap, package_catalog_fingerprint="0"*64),
                                     worker="execution_worker")
    stale = controls.read_strategy_controls(db_path=db, path=active)
    assert not stale["applied"] and not stale["compatible"]
    controls.record_strategy_applied(db, snap, worker="execution_worker")
    after = controls.read_strategy_controls(db_path=db, path=active)
    assert after["applied"] and after["compatible"]
    assert after["strategies"][0]["effective_mode"] == "shadow"
    assert after["strategies"][0]["trade_allowed"] is True
    rows = {r["instrument"]:r for r in after["package_catalog"]["packages"]}
    assert rows["XAUUSD"]["worker_applied"] is True
    assert rows["BTCUSD"]["worker_applied"] is False


def test_schema4_fallback_keeps_same_sealed_catalog(tmp_path, registry, monkeypatch):
    root, pins, bundle, _ = make_release(tmp_path)
    monkeypatch.setattr(config_module, "PROJECT_ROOT", root)
    registry.load_release_packages(root)
    active = tmp_path / "strategy.yaml"
    raw = write_active(active, registry)
    before = config_module.load_strategy_snapshot(active, allow_last_good=True)
    raw["strategies"]["gold_test"]["symbols"] = ["EURUSD"]
    active.write_text(yaml.safe_dump(raw))
    fallback = config_module.load_strategy_snapshot(active, allow_last_good=True)
    assert fallback.loaded_from_last_good
    assert fallback.fingerprint == before.fingerprint
    assert fallback.package_catalog_fingerprint == read_reviewed_pin_index(root).fingerprint
    assert fallback.config_for("gold_test").symbols == ("XAUUSD",)


def test_schema4_refuses_observe_and_unknown_run_mode(tmp_path, registry, monkeypatch):
    root, *_ = make_release(tmp_path)
    monkeypatch.setattr(config_module, "PROJECT_ROOT", root)
    registry.load_release_packages(root)
    active = tmp_path / "strategy.yaml"
    raw = write_active(active, registry)
    spec = raw["strategies"]["gold_test"]
    for mode in ("observe", "enabled", "TRADE"):
        active.write_text(yaml.safe_dump(
            {"schema_version": 4, "strategies": {"gold_test": {**spec, "run_mode": mode}}}))
        with pytest.raises(ValueError, match="PACKAGE_RUN_MODE_INVALID"):
            config_module.load_strategy_snapshot(active, allow_last_good=False)


def test_manifest_generation_commits_to_independent_index(tmp_path, monkeypatch):
    from forex_ai import release as manifest_module
    root = tmp_path / "source"
    root.mkdir()
    config = root / "config"
    config.mkdir()
    for name in ("app.yaml","risk.yaml","llm.yaml","strategy.yaml",
                 "sizing-policy.json","observation-worker.json","scan-archive.json"):
        (config / name).write_text("{}")
    (config / "mt5_image.txt").write_text("fixture@sha256:"+"a"*64)
    (root / "requirements.lock").write_text("# fixture")
    rel, pin = package(root / PACKAGE_ROOT)
    (root / PIN_INDEX).write_text(json.dumps({"schema_version":1,"packages":{rel:pin}}))
    monkeypatch.setattr(manifest_module, "git_output", lambda *a: "a"*40)
    monkeypatch.setattr(manifest_module, "release_tag_or_empty", lambda *a: "v0.2.18")
    when = datetime(2026,11,25,tzinfo=timezone.utc)
    manifest = manifest_module.build_release_manifest(root, now_utc=when)
    assert manifest.as_dict()[PIN_FIELD] == sha256((root/PIN_INDEX).read_bytes()).hexdigest()
    prior = manifest.fingerprint
    (root / PIN_INDEX).write_text('{"schema_version":1,"packages":{}}')
    assert manifest_module.build_release_manifest(root,now_utc=when).fingerprint != prior


def test_ci_archive_retains_pin_index_and_checks_manifest(tmp_path, monkeypatch):
    # Exercise the real archive pack/verify; fake only tag/checkout and git archive.
    import io
    import tarfile
    from scripts import ci_release
    from test_ci_release import make_build
    root = tmp_path / "source"
    ui = root / "dashboard/ui"
    (ui/"src").mkdir(parents=True)
    for name in ci_release._FIXED_UI:
        (ui/name).write_text("fixture")
    (ui/"src/App.tsx").write_text("export const App=1")
    rel, pin = package(root/PACKAGE_ROOT)
    (root/PIN_INDEX).write_text(json.dumps({"schema_version":1,"packages":{rel:pin}}))
    tag, git_sha = "v0.2.18", "a"*40
    dist, wheel, manifest = make_build(tmp_path, root, tag, git_sha)
    monkeypatch.setattr(ci_release, "check_tag", lambda *a:git_sha)
    archive_bytes = io.BytesIO()
    with tarfile.open(fileobj=archive_bytes,mode="w") as tar:
        for path in sorted(root.iterdir()):
            tar.add(path,arcname=path.name)
    monkeypatch.setattr(ci_release.subprocess, "check_output", lambda *a,**k:archive_bytes.getvalue())
    archive=tmp_path/"release.tar.gz"
    with pytest.raises(ValueError,match="CI_RELEASE_PACKAGE_INDEX_MISMATCH"):
        ci_release.pack(root,tag,git_sha,dist,wheel,manifest,archive)
    assert not archive.exists()
    payload=json.loads(manifest.read_text())
    payload[PIN_FIELD]=sha256((root/PIN_INDEX).read_bytes()).hexdigest()
    manifest.write_text(json.dumps(payload))
    ci_release.pack(root,tag,git_sha,dist,wheel,manifest,archive)
    destination=tmp_path/"verified"
    receipt=ci_release.verify(archive,archive.with_name(archive.name+".sha256"),tag,git_sha,destination)
    assert receipt["release_id"]==f"{tag}:{git_sha}"
    assert (destination/PIN_INDEX).read_bytes()==(root/PIN_INDEX).read_bytes()
    index=validate_release_pin_index(destination,json.loads((destination/"release_manifest.json").read_text()))
    assert dict(index.pins)=={rel:pin}
