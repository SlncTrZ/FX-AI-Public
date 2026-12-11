"""Wave-3 smoke: dynamic schema-4 config -> package catalog -> production bindings.

Wing: code | Topic: smoke | Updated: 2026-12-01 14:45

No broker, no network, no live DB. Proves dynamic invariants across whatever
pinned packages and configured instances currently exist in the catalog.
"""
from __future__ import annotations

import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))

from forex_ai.config import PROJECT_ROOT  # noqa: E402
from forex_ai.integration.engine import production_strategy_bindings  # noqa: E402
from forex_ai.strategy.config import SCHEMA_VERSION, load_strategy_snapshot  # noqa: E402
from forex_ai.strategy.v3.registry import REGISTRY  # noqa: E402


def main() -> int:
    fingerprint = REGISTRY.ensure_loaded(PROJECT_ROOT, strict=True)
    catalog = REGISTRY.release_catalog()
    ids = sorted(package.descriptor.strategy_id for package in catalog)
    print(f"catalog_fingerprint={fingerprint}")
    print(f"registered_packages={len(catalog)}")
    assert len(catalog) > 0, "expected at least 1 pinned package"
    assert not REGISTRY.catalog_failures(), REGISTRY.catalog_failures()

    snapshot = load_strategy_snapshot(
        PROJECT_ROOT / "config" / "strategy.yaml", allow_last_good=False,
    )
    assert snapshot.schema_version == SCHEMA_VERSION, snapshot.schema_version
    assert len(snapshot.strategies) > 0, "expected at least 1 configured instance"
    assert snapshot.package_catalog_fingerprint == fingerprint
    print(f"config_revision={snapshot.fingerprint}")
    print(f"instances={len(snapshot.strategies)}")

    bindings = production_strategy_bindings(snapshot)
    assert len(bindings) == len(snapshot.strategies), (len(bindings), len(snapshot.strategies))
    instances = {binding.config.resolved_instance_id for binding in bindings}
    assert instances == set(snapshot.strategies), instances ^ set(snapshot.strategies)
    catalog_ids = set(ids)
    for binding in bindings:
        assert binding.config.version.strategy_id in catalog_ids
        assert binding.evaluate.__self__.metadata.strategy_id == binding.config.version.strategy_id
    modes = sorted(binding.run_mode.value for binding in bindings)
    print(f"bindings={len(bindings)} modes={sorted(set(modes))}")
    print("package_ids=" + ",".join(ids))
    print("SMOKE OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
