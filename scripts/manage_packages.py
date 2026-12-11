#!/usr/bin/env python3
"""Unified Strategy Package lifecycle CLI (Plug-and-Play single standard).

Commands:
  verify       Verify LF normalization, shared dependency pins, manifest hashes,
               deploy/strategy-package-pins.json, and config/strategy*.yaml sync.
  seal         Normalize LF -> refresh evidence/shared_dependencies.json ->
               recompute manifest.yaml -> update deploy/strategy-package-pins.json.
  sync-config  Sync strategy.yaml & strategy.last-good.yaml from pinned packages
               (preserves existing run_mode/operating_profile; new = shadow).
  remove       Remove a package from pins and active/last-good configs
               (dry-run unless --apply; optional --delete-files). Refuses
               sealed bundles (REMOVE_REQUIRES_RELEASE_MIGRATION) and non-shadow
               instances (REMOVE_REQUIRES_DRAIN) unless explicitly overridden.
"""
from __future__ import annotations

import argparse
import ast
import hashlib
import json
import shutil
import sys
from pathlib import Path
from typing import Any

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))

from forex_ai.strategy.package_manifest import verify_package
from forex_ai.strategy.package_release import (
    PACKAGE_ROOT,
    PIN_INDEX,
    read_reviewed_pin_index,
)

REPO = Path(__file__).resolve().parents[1]
_TEXT_SUFFIXES = {".py", ".yaml", ".yml", ".json", ".md", ".txt", ".set"}

# Only the exact source version-manifest shape is safe to treat as a checkout.
_SOURCE_MANIFEST_FIELDS = {"release_tag", "version", "package_version"}
_STRATEGY_CONFIGS = ("config/strategy.yaml", "config/strategy.last-good.yaml")
_SHADOW_RUN_MODE = "shadow"

REMOVE_REQUIRES_RELEASE_MIGRATION = "REMOVE_REQUIRES_RELEASE_MIGRATION"
REMOVE_REQUIRES_DRAIN = "REMOVE_REQUIRES_DRAIN"


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _write_lf(path: Path, text: str) -> None:
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    if normalized and not normalized.endswith("\n"):
        normalized += "\n"
    path.write_bytes(normalized.encode("utf-8"))


def _remove_directory(path: Path) -> None:
    try:
        shutil.rmtree(path)
    except OSError as exc:
        raise SystemExit(f'Could not remove directory: {path}') from exc


def _read_json_object(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError) as exc:
        raise SystemExit(f'Could not read JSON: {path}') from exc
    if not isinstance(data, dict):
        raise SystemExit(f'Expected a JSON object: {path}')
    return data


def _normalize_package_lf(pkg_dir: Path) -> list[str]:
    changed: list[str] = []
    for p in sorted(pkg_dir.rglob("*")):
        if p.is_dir():
            if p.name == "__pycache__":
                _remove_directory(p)
            continue
        if p.suffix.lower() in _TEXT_SUFFIXES:
            raw = p.read_bytes()
            if b"\r" in raw:
                text = raw.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n")
                p.write_bytes(text.encode("utf-8"))
                changed.append(p.relative_to(pkg_dir).as_posix())
    return changed


def _imported_forex_ai_files(pkg_dir: Path, repo_root: Path) -> set[str]:
    mods: set[str] = set()
    for py in (pkg_dir / "strategy.py", pkg_dir / "parameters.py"):
        if not py.is_file():
            continue
        tree = ast.parse(py.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name.startswith("forex_ai."):
                        mods.add(alias.name)
            elif isinstance(node, ast.ImportFrom) and node.module and node.module.startswith("forex_ai."):
                mods.add(node.module)
    paths: set[str] = set()
    for mod in mods:
        rel = Path("src", *mod.split("."))
        cand_py = repo_root / (str(rel) + ".py")
        cand_init = repo_root / rel / "__init__.py"
        if cand_py.is_file():
            paths.add(cand_py.relative_to(repo_root).as_posix())
        elif cand_init.is_file():
            paths.add(cand_init.relative_to(repo_root).as_posix())
    return paths


def _refresh_shared_dependencies(pkg_dir: Path, repo_root: Path) -> None:
    dep_path = pkg_dir / "evidence" / "shared_dependencies.json"
    if not dep_path.is_file():
        return
    existing = _read_json_object(dep_path)
    files = dict(existing.get("files") or {})
    for discovered in _imported_forex_ai_files(pkg_dir, repo_root):
        files.setdefault(discovered, "")
    refreshed: dict[str, str] = {}
    for rel in sorted(files):
        target = repo_root / rel
        if not target.is_file():
            raise FileNotFoundError(f"Missing shared dependency {rel} for {pkg_dir.name}")
        refreshed[rel] = _sha256_bytes(target.read_bytes())
    payload = {"schema_version": 1, "files": refreshed}
    _write_lf(dep_path, json.dumps(payload, indent=2, sort_keys=True))


def seal_package(pkg_dir: Path, repo_root: Path) -> tuple[str, str]:
    """Normalize LF, refresh shared deps, rebuild manifest.yaml, verify and return (rel, pin)."""
    pkg_root = (repo_root / PACKAGE_ROOT).resolve()
    pkg_dir = pkg_dir.resolve()
    rel = pkg_dir.relative_to(pkg_root).as_posix()

    _normalize_package_lf(pkg_dir)
    _refresh_shared_dependencies(pkg_dir, repo_root)

    manifest_path = pkg_dir / "manifest.yaml"
    old_manifest = yaml.safe_load(manifest_path.read_text(encoding="utf-8"))

    files_map: dict[str, str] = {}
    for p in sorted(pkg_dir.rglob("*")):
        if not p.is_file():
            continue
        r = p.relative_to(pkg_dir).as_posix()
        if r == "manifest.yaml":
            continue
        files_map[r] = _sha256_bytes(p.read_bytes())

    new_manifest = {
        "schema_version": 1,
        "strategy_id": old_manifest["strategy_id"],
        "version": str(old_manifest["version"]),
        "instrument": old_manifest["instrument"],
        "decision_timeframe": old_manifest["decision_timeframe"],
        "signal_clock": old_manifest.get("signal_clock", "closed_bar"),
        "files": files_map,
    }
    _write_lf(manifest_path, yaml.safe_dump(new_manifest, sort_keys=True, allow_unicode=True))
    pin = _sha256_bytes(manifest_path.read_bytes())

    verify_package(pkg_root, pkg_dir, approved_fingerprints=(pin,), dependency_root=repo_root)
    return rel, pin


def _load_pins(repo_root: Path) -> dict[str, str]:
    pins_file = repo_root / PIN_INDEX
    data = _read_json_object(pins_file)
    return dict(data.get("packages") or {})


def _save_pins(repo_root: Path, packages: dict[str, str]) -> None:
    pins_file = repo_root / PIN_INDEX
    payload = {"schema_version": 1, "packages": dict(sorted(packages.items()))}
    _write_lf(pins_file, json.dumps(payload, indent=2))


def sync_configs(
    repo_root: Path,
    *,
    target_rels: set[str] | None = None,
    default_mode: str = "shadow",
    add_missing: bool = False,
) -> list[str]:
    pins = _load_pins(repo_root)
    pkg_root = repo_root / PACKAGE_ROOT
    updated_ids: list[str] = []

    pkg_records: dict[str, dict[str, Any]] = {}
    for rel, pin in sorted(pins.items()):
        if target_rels is not None and rel not in target_rels:
            continue
        pkg_dir = pkg_root / rel
        man = yaml.safe_load((pkg_dir / "manifest.yaml").read_text(encoding="utf-8"))
        cfg = yaml.safe_load((pkg_dir / "config.yaml").read_text(encoding="utf-8"))
        sid = str(man["strategy_id"])
        pkg_records[sid] = {
            "strategy_type": sid,
            "version": str(man["version"]),
            "package_fingerprint": pin,
            "symbols": [str(man["instrument"])],
            "parameters": dict(cfg["parameters"]),
        }

    for cfg_name in ("config/strategy.yaml", "config/strategy.last-good.yaml"):
        cfg_path = repo_root / cfg_name
        if not cfg_path.is_file():
            continue
        raw = yaml.safe_load(cfg_path.read_text(encoding="utf-8"))
        strategies = dict(raw.get("strategies") or {})
        for inst_id, existing in list(strategies.items()):
            stype = existing.get("strategy_type", inst_id)
            rec = pkg_records.get(stype)
            if rec is None:
                continue
            entry: dict[str, Any] = {
                "strategy_type": rec["strategy_type"],
                "version": rec["version"],
                "package_fingerprint": rec["package_fingerprint"],
                "run_mode": existing.get("run_mode", default_mode),
                "symbols": list(rec["symbols"]),
                "parameters": dict(rec["parameters"]),
            }
            if "operating_profile" in existing:
                entry["operating_profile"] = existing["operating_profile"]
            strategies[inst_id] = entry
            if stype not in updated_ids:
                updated_ids.append(stype)
        if add_missing:
            for sid, rec in pkg_records.items():
                if sid not in strategies:
                    strategies[sid] = {
                        "strategy_type": rec["strategy_type"],
                        "version": rec["version"],
                        "package_fingerprint": rec["package_fingerprint"],
                        "run_mode": default_mode,
                        "symbols": list(rec["symbols"]),
                        "parameters": dict(rec["parameters"]),
                    }
                    if sid not in updated_ids:
                        updated_ids.append(sid)
        raw["strategies"] = strategies
        _write_lf(cfg_path, yaml.safe_dump(raw, sort_keys=False, allow_unicode=True))
    return updated_ids


def cmd_verify(repo_root: Path) -> int:
    index = read_reviewed_pin_index(repo_root)
    if index is None:
        print("ERROR: strategy-package-pins.json missing", file=sys.stderr)
        return 2
    crlf_files: list[str] = []
    seen_ids: dict[str, str] = {}
    for rel, pin in sorted(index.pins.items()):
        pkg_dir = index.root / rel
        snap = verify_package(index.root, pkg_dir, approved_fingerprints=(pin,), dependency_root=repo_root)
        seen_ids[snap.descriptor.strategy_id] = pin
        for p in pkg_dir.rglob("*"):
            if p.is_file() and p.suffix.lower() in _TEXT_SUFFIXES and b"\r" in p.read_bytes():
                crlf_files.append(f"{rel}/{p.relative_to(pkg_dir).as_posix()}")
    if crlf_files:
        print("ERROR: CRLF detected in:", ", ".join(crlf_files[:10]), file=sys.stderr)
        return 2
    for cfg_name in ("config/strategy.yaml", "config/strategy.last-good.yaml"):
        cfg_path = repo_root / cfg_name
        if not cfg_path.is_file():
            continue
        raw = yaml.safe_load(cfg_path.read_text(encoding="utf-8"))
        for inst_id, item in (raw.get("strategies") or {}).items():
            stype = item.get("strategy_type", inst_id)
            expected_pin = seen_ids.get(stype)
            if expected_pin is None:
                print(f"ERROR: {cfg_name}:{inst_id} references unpinned strategy_type={stype}", file=sys.stderr)
                return 2
            if item.get("package_fingerprint") != expected_pin:
                print(f"ERROR: {cfg_name}:{inst_id} fingerprint drift", file=sys.stderr)
                return 2
    print(f"VERIFY OK: {len(index.pins)} pinned LF packages, configs synchronized.")
    return 0


def cmd_seal(repo_root: Path, packages: list[str], seal_all: bool, do_sync: bool) -> int:
    pkg_root = repo_root / PACKAGE_ROOT
    targets: list[Path] = []
    if seal_all:
        targets = sorted(p.parent for p in pkg_root.rglob("manifest.yaml"))
    else:
        for item in packages:
            cand = pkg_root / item
            if not cand.is_dir():
                raise SystemExit(f"Package directory not found: {cand}")
            targets.append(cand)
    if not targets:
        raise SystemExit("Specify --all or at least one --package INSTRUMENT/TF_Name")

    pins = _load_pins(repo_root)
    sealed_rels: set[str] = set()
    for pkg_dir in targets:
        rel, pin = seal_package(pkg_dir, repo_root)
        pins[rel] = pin
        sealed_rels.add(rel)
        print(f"[sealed] {rel} -> {pin[:12]}...")
    _save_pins(repo_root, pins)
    if do_sync:
        synced = sync_configs(repo_root, target_rels=sealed_rels)
        print(f"[synced] {len(synced)} instances in config/strategy*.yaml")
    return 0


def _sealed_bundle_markers(repo_root: Path) -> list[str]:
    """Refuse sealed and packaged releases without misclassifying source metadata."""
    markers = [name for name in ("release_bundle.json", "ci-artifact.json")
               if (repo_root / name).exists() or (repo_root / name).is_symlink()]
    manifest = repo_root / "release_manifest.json"
    if manifest.is_symlink():
        return [*markers, manifest.name]
    if manifest.exists():
        try:
            data = json.loads(manifest.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return [*markers, manifest.name]
        if not isinstance(data, dict) or data.keys() != _SOURCE_MANIFEST_FIELDS:
            markers.append(manifest.name)
    return markers


def _config_remove_blockers(repo_root: Path, remove_ids: set[str]) -> list[tuple[str, str]]:
    """Retained lifecycle origins cannot be overridden by either CLI flag."""
    blockers: list[tuple[str, str]] = []
    for cfg_name in _STRATEGY_CONFIGS:
        cfg_path = repo_root / cfg_name
        if not cfg_path.is_file():
            continue
        raw = yaml.safe_load(cfg_path.read_text(encoding="utf-8")) or {}
        lifecycle = raw.get('lifecycle', {})
        for sid in lifecycle.get('retired_packages', {}):
            if sid in remove_ids:
                blockers.append(('REMOVE_LIFECYCLE_REFERENCE', f'{cfg_name}:retired_packages:{sid}'))
        for inst_id, record in lifecycle.get('inactive_instances', {}).items():
            if inst_id in remove_ids or record['spec']['strategy_type'] in remove_ids:
                blockers.append(('REMOVE_LIFECYCLE_REFERENCE', f'{cfg_name}:inactive_instances:{inst_id}'))
        for inst_id, item in (raw.get("strategies") or {}).items():
            item = item or {}
            stype = item.get("strategy_type", inst_id)
            if inst_id not in remove_ids and stype not in remove_ids:
                continue
            run_mode = str(item.get("run_mode", _SHADOW_RUN_MODE) or "")
            if run_mode != _SHADOW_RUN_MODE:
                blockers.append((REMOVE_REQUIRES_DRAIN, f"{cfg_name}:{inst_id} run_mode={run_mode}"))
    return blockers


def _remove_blockers(repo_root: Path, remove_ids: set[str]) -> list[tuple[str, str]]:
    """Collect (error_code, detail) blockers that forbid ``remove --apply``."""
    blockers: list[tuple[str, str]] = []
    sealed = _sealed_bundle_markers(repo_root)
    if sealed:
        blockers.append((
            REMOVE_REQUIRES_RELEASE_MIGRATION,
            f"sealed bundle markers present ({', '.join(sealed)}); use release migration",
        ))
    blockers.extend(_config_remove_blockers(repo_root, remove_ids))
    return blockers


def cmd_remove(
    repo_root: Path,
    targets: list[str],
    *,
    delete_files: bool,
    apply: bool,
    allow_sealed_write: bool = False,
    force_trade: bool = False,
) -> int:
    pins = _load_pins(repo_root)
    pkg_root = repo_root / PACKAGE_ROOT
    by_id: dict[str, str] = {}
    for rel in pins:
        man_p = pkg_root / rel / "manifest.yaml"
        if man_p.is_file():
            man = yaml.safe_load(man_p.read_text(encoding="utf-8"))
            by_id[str(man["strategy_id"])] = rel

    to_remove: list[tuple[str, str]] = []
    for t in targets:
        if t in pins:
            sid = next((k for k, v in by_id.items() if v == t), None)
            if sid is None:
                raise SystemExit(f"Cannot verify strategy_id for pinned package: {t}")
            to_remove.append((t, sid))
        elif t in by_id:
            to_remove.append((by_id[t], t))
        else:
            raise SystemExit(f"Unknown package or strategy_id: {t}")

    print(f"Target removals ({'APPLY' if apply else 'DRY-RUN'}): {to_remove}")

    remove_ids = {sid for _, sid in to_remove}
    blockers = _remove_blockers(repo_root, remove_ids)
    for code, detail in blockers:
        print(f"BLOCKER {code}: {detail}", file=sys.stderr)

    if not apply:
        if blockers:
            print("DRY-RUN: no files written; --apply would be refused until blockers are cleared.")
        return 0

    override_flags = {
        REMOVE_REQUIRES_RELEASE_MIGRATION: ("--allow-sealed-write", allow_sealed_write),
        REMOVE_REQUIRES_DRAIN: ("--force-trade", force_trade),
    }
    enabled_overrides = {code for code, (_, enabled) in override_flags.items() if enabled}
    for code, detail in blockers:
        if code in enabled_overrides:
            print(f"WARNING: {override_flags[code][0]} overrides {code} ({detail})", file=sys.stderr)
    refused = [(code, detail) for code, detail in blockers if code not in enabled_overrides]
    if refused:
        for code, _ in refused:
            print(f"ERROR: {code} — refusing to apply remove.", file=sys.stderr)
        return 2

    for rel, _ in to_remove:
        pins.pop(rel, None)
    _save_pins(repo_root, pins)

    for cfg_name in _STRATEGY_CONFIGS:
        cfg_path = repo_root / cfg_name
        if not cfg_path.is_file():
            continue
        raw = yaml.safe_load(cfg_path.read_text(encoding="utf-8"))
        strategies = dict(raw.get("strategies") or {})
        kept = {
            k: v for k, v in strategies.items()
            if k not in remove_ids and v.get("strategy_type") not in remove_ids
        }
        raw["strategies"] = kept
        _write_lf(cfg_path, yaml.safe_dump(raw, sort_keys=False, allow_unicode=True))

    if delete_files:
        for rel, _ in to_remove:
            target_dir = pkg_root / rel
            if target_dir.is_dir():
                _remove_directory(target_dir)
    print("REMOVED OK.")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Manage FX-AI unified Strategy Packages")
    parser.add_argument("--root", type=Path, default=REPO)
    sub = parser.add_subparsers(dest="cmd", required=True)

    sub.add_parser("verify", help="Verify LF, manifests, pins, and config sync")

    p_seal = sub.add_parser("seal", help="Normalize LF, refresh shared deps, seal manifest & pin")
    p_seal.add_argument("--package", action="append", default=[])
    p_seal.add_argument("--all", action="store_true")
    p_seal.add_argument("--sync", action="store_true", help="Also sync config/strategy*.yaml")

    p_sync = sub.add_parser("sync-config", help="Sync strategy.yaml & strategy.last-good.yaml from pins")
    p_sync.add_argument("--package", action="append", default=[])
    p_sync.add_argument("--all", action="store_true")
    p_sync.add_argument("--add-missing", action="store_true")

    p_rem = sub.add_parser("remove", help="Remove package(s) from pins and config")
    p_rem.add_argument("targets", nargs="+")
    p_rem.add_argument("--delete-files", action="store_true")
    p_rem.add_argument("--apply", action="store_true")
    p_rem.add_argument(
        "--allow-sealed-write",
        action="store_true",
        help="Override REMOVE_REQUIRES_RELEASE_MIGRATION for sealed bundles (warns loudly)",
    )
    p_rem.add_argument(
        "--force-trade",
        action="store_true",
        help="Override REMOVE_REQUIRES_DRAIN for non-shadow instances (warns loudly)",
    )

    args = parser.parse_args(argv)
    root = args.root.resolve()
    if args.cmd == "verify":
        return cmd_verify(root)
    if args.cmd == "seal":
        return cmd_seal(root, args.package, args.all, args.sync)
    if args.cmd == "sync-config":
        rels = None if (args.all or not args.package) else set(args.package)
        synced = sync_configs(root, target_rels=rels, add_missing=args.add_missing)
        print(f"SYNCED {len(synced)} packages.")
        return 0
    if args.cmd == "remove":
        return cmd_remove(
            root,
            args.targets,
            delete_files=args.delete_files,
            apply=args.apply,
            allow_sealed_write=args.allow_sealed_write,
            force_trade=args.force_trade,
        )
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
