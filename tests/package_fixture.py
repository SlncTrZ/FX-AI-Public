"""Test helper for loading verified self-contained Strategy Packages."""
from __future__ import annotations

from functools import lru_cache
from hashlib import sha256
from pathlib import Path

from forex_ai.config import PROJECT_ROOT
from forex_ai.strategy.config import RunMode, StrategyConfigSnapshot, StrategySpec
from forex_ai.strategy.contracts import StrategyConfig, StrategyVersion
from forex_ai.strategy.package_manifest import verify_package
from forex_ai.strategy.v3.package_loader import RegisteredPackage, load_verified_package


@lru_cache(maxsize=None)
def load_package(rel_path: str) -> RegisteredPackage:
    """Verify and load a Strategy Package under deploy/strategies/."""
    package_dir = PROJECT_ROOT / rel_path
    pin = sha256((package_dir / "manifest.yaml").read_bytes()).hexdigest()
    verified = verify_package(
        package_dir.parents[1],
        package_dir,
        approved_fingerprints=(pin,),
        dependency_root=PROJECT_ROOT,
    )
    return load_verified_package(verified)


def load_strategy(rel_path: str):
    """Instantiate a verified package's Strategy evaluator."""
    return load_package(rel_path).plugin()


def load_parameters_model(rel_path: str):
    """Return a verified package's Pydantic Parameters model class."""
    return load_package(rel_path).plugin.metadata.parameter_model


def all_package_dirs() -> list[Path]:
    """Return every Strategy Package directory under deploy/strategies."""
    root = PROJECT_ROOT / "deploy" / "strategies"
    return sorted(p.parent for p in root.rglob("manifest.yaml"))


def package_spec(
    rel_path: str,
    *,
    run_mode: RunMode = RunMode.SHADOW,
    instance_id: str | None = None,
    symbols: tuple[str, ...] | None = None,
    parameters: dict | None = None,
) -> StrategySpec:
    """Build a schema-4 StrategySpec from a verified Strategy Package."""
    pkg = load_package(rel_path)
    desc = pkg.descriptor
    params = pkg.original_parameters()
    if parameters:
        params.update(parameters)
    validated = pkg.plugin.metadata.parameter_model.model_validate(params).model_dump(mode="json")
    return StrategySpec(
        run_mode=run_mode,
        config=StrategyConfig(
            version=StrategyVersion(desc.strategy_id, desc.version),
            parameters=validated,
            symbols=symbols or (desc.instrument,),
            instance_id=instance_id or desc.strategy_id,
            package_fingerprint=desc.fingerprint,
            preset_fingerprint=desc.preset_fingerprint,
        ),
    )


def package_snapshot(rel_paths: list[str] | None = None, *, run_mode: RunMode = RunMode.SHADOW) -> StrategyConfigSnapshot:
    """Build a schema-4 StrategyConfigSnapshot from Strategy Packages."""
    paths = rel_paths or [
        str(p.relative_to(PROJECT_ROOT)).replace("\\", "/") for p in all_package_dirs()
    ]
    strategies = {}
    for rel in paths:
        spec = package_spec(rel, run_mode=run_mode)
        strategies[spec.config.instance_id or spec.config.version.strategy_id] = spec
    from forex_ai.strategy.v3.registry import REGISTRY
    return StrategyConfigSnapshot(
        schema_version=4,
        strategies=strategies,
        fingerprint="fixture-package-snapshot",
        source_path=None,
        package_catalog_fingerprint=REGISTRY.release_catalog_fingerprint,
    )
