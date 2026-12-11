#!/usr/bin/env python3
"""Generate the frozen V3 strategy matrix manifest for research tick replay.

Reads the live repo state (config/strategy.yaml, V3 plugin sources, shared
code) and writes a manifest that load_frozen_v3_catalog() accepts
(src/forex_ai/research/tick_replay_strategy.py). The manifest is a freeze:
any later change to a pinned file makes the loader fail closed.

The frozen-matrix manifests referenced by earlier notes never existed as
files (no manifest with schema fx-ai-backtest-reset-parameter-matrix-v1 was
ever committed or saved on the host); this script creates the first real one
from the current V3 tree. Historical Nov-2026 campaign evidence JSONs
(research/validation-20261102/p0-source-freeze.json and friends) are NOT
frozen-matrix manifests and must never be rewritten.

Usage:
    python scripts/generate_frozen_matrix.py [--output PATH]
Default output: research/frozen-matrix-v3-<YYYYMMDD>.json (today, UTC).

Deterministic for loader-relevant fields: strategies sorted by id, JSON
sorted keys. Re-running on an unchanged tree reproduces the same pins
(except provenance.generated_at_utc).
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
from datetime import datetime, timezone
from hashlib import sha256
from pathlib import Path

import yaml

SCHEMA = "fx-ai-backtest-reset-parameter-matrix-v1"
SOURCE_CONFIG = "config/strategy.yaml"

SHARED_SOURCES = (
    "src/forex_ai/research/replay.py",
    "src/forex_ai/research/realistic_engine.py",
    "src/forex_ai/strategy/contracts.py",
    "src/forex_ai/market/indicators.py",
    "src/forex_ai/market/candles.py",
    "src/forex_ai/market/smc.py",
    "src/forex_ai/strategy/common/h1_bias.py",
    "src/forex_ai/strategy/common/session_filter.py",
    "src/forex_ai/strategy/common/keylevel_detector.py",
)

def _sha(path: Path) -> str:
    return sha256(path.read_bytes()).hexdigest()


def _canonical_hash(value) -> str:
    canonical = json.dumps(
        value, sort_keys=True, ensure_ascii=False,
        separators=(",", ":"), allow_nan=False,
    ).encode("utf-8")
    return sha256(canonical).hexdigest()


def _git_head(root: Path) -> str:
    return subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=root,
        capture_output=True, text=True, check=True,
    ).stdout.strip()


def _git_dirty(root: Path) -> bool:
    return bool(subprocess.run(
        ["git", "status", "--porcelain"], cwd=root,
        capture_output=True, text=True, check=True,
    ).stdout.strip())


def _package_dependency_kind(package) -> str:
    """Replay dependency a package declares through its own typed schema.

    A package that requires the Point-in-Time Macro signal (its preset carries the
    Pass-2 confidence input) cannot be replayed from broker ticks alone. There is
    no strategy-ID table: the declaration is read from the verified package model.
    """
    fields = package.plugin.metadata.parameter_model.model_fields
    if "pass2_min_confidence" in fields:
        return "point_in_time_macro_signal"
    return "broker_tick_and_closed_bars"


def build_manifest(root: Path) -> dict:
    from forex_ai.config import PROJECT_ROOT
    from forex_ai.strategy.v3.registry import REGISTRY

    REGISTRY.ensure_loaded(PROJECT_ROOT)
    catalog = {package.descriptor.strategy_id: package for package in REGISTRY.release_catalog()}
    config = root / SOURCE_CONFIG
    strategies = yaml.safe_load(config.read_text(encoding="utf-8"))["strategies"]
    rows = []
    for sid, settings in sorted(strategies.items()):
        package = catalog.get(sid)
        if package is None:
            raise SystemExit(f"PACKAGE_NOT_REGISTERED:{sid}")
        parameters = settings["parameters"]
        source = package.descriptor.directory.relative_to(root).as_posix() + "/strategy.py"
        rows.append({
            "strategy_id": sid,
            "template_version": package.descriptor.version,
            "package_fingerprint": package.descriptor.fingerprint,
            "source_file": source,
            "source_sha256": _sha(root / source),
            "baseline_parameters": parameters,
            "parameter_fingerprint_sha256": _canonical_hash(parameters),
            "baseline_timeframe": package.descriptor.decision_timeframe,
            "symbol_candidates": [package.descriptor.instrument],
            "replay_dependency": {
                "kind": _package_dependency_kind(package),
            },
        })
    return {
        "schema": SCHEMA,
        "source_config": SOURCE_CONFIG,
        "source_config_sha256": _sha(config),
        "shared_code_sha256": {s: _sha(root / s) for s in SHARED_SOURCES},
        "strategies": rows,
        "provenance": {
            "generated_at_utc": datetime.now(timezone.utc).isoformat(),
            "git_head": _git_head(root),
            "git_dirty": _git_dirty(root),
            "generator": "scripts/generate_frozen_matrix.py",
        },
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", default=None,
                        help="output path (default: research/frozen-matrix-v3-<YYYYMMDD>.json)")
    args = parser.parse_args()
    root = Path(__file__).resolve().parents[1]
    manifest = build_manifest(root)
    if args.output:
        out = Path(args.output)
    else:
        today = datetime.now(timezone.utc).strftime("%Y%m%d")
        out = root / "research" / f"frozen-matrix-v3-{today}.json"
    out.write_text(json.dumps(manifest, sort_keys=True, indent=2) + "\n", encoding="utf-8")
    print(f"wrote {out} ({len(manifest['strategies'])} strategies)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
