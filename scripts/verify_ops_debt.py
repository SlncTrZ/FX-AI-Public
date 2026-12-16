#!/usr/bin/env python3
"""Offline, read-only, redacted verification for ops-debt receipts.

Wing: ops | Topic: ops_debt_verify | Updated: 2026-12-16 21:54

Checks the exact 17 distinct reviewed XAUUSD package pins, active-config pin
bindings, latest XAUUSD scan receipt SL geometry only (0 < |entry - stop| < 12)
or accepted no-setup reason, and the presence of the adaptive-exit reason
marker ``XAU_SWING_EXIT``. The marker is not an adaptive TP value check and no
runtime activation/ACK is verified. It never writes the journal, calls a
broker/provider or proves runtime behavior.
"""
from __future__ import annotations

import argparse
import json
import math
import sqlite3
from decimal import Decimal
from pathlib import Path
from typing import Any

import yaml

from forex_ai.dashboard.observation_health import read_observation_health
from forex_ai.strategy.common.xau_exits import LIMIT as XAU_SL_LIMIT
from forex_ai.strategy.contracts import StrategyConfig, StrategyVersion
from forex_ai.strategy.package_manifest import PackageManifestError, verify_package

_REPO_ROOT = Path(__file__).resolve().parents[1]
_DEFAULT_PINS = _REPO_ROOT / "deploy" / "strategy-package-pins.json"
_DEFAULT_STRATEGIES = _REPO_ROOT / "deploy" / "strategies"
_ACCEPTED_NO_SETUP = frozenset({"XAU_STOP_STRUCTURE_TOO_WIDE", "XAU_STOP_BELOW_BROKER_FLOOR"})
_EXPECTED_XAU_PINS = 17
_SCOPE = "OFFLINE_SL_GEOMETRY_ONLY_ADAPTIVE_TP_MARKER_ONLY_RUNTIME_UNVERIFIED"
_BAD_BINDINGS = frozenset({"NO_ACTIVE_ENTRY", "RECEIPT_HASH_MISMATCH"})


def _load_pin_entries(pins_file: Path) -> dict[str, Any]:
    raw = json.loads(pins_file.read_text(encoding="utf-8"))
    pins = raw.get("packages") if isinstance(raw, dict) else None
    if not isinstance(pins, dict):
        raise TypeError("PINS_SCHEMA_INVALID")
    return {
        relative: pin
        for relative, pin in pins.items()
        if isinstance(relative, str) and relative.startswith("XAUUSD/")
    }


def load_pinned_xau(
    pins_path: Path | None = None,
    strategies_root: Path | None = None,
    *,
    project_root: Path | None = None,
) -> tuple[dict[str, dict[str, Any]], list[dict[str, str]]]:
    """Verify reviewed XAUUSD package bytes and return strategy_id -> metadata."""
    pins_file = Path(pins_path or _DEFAULT_PINS)
    root = Path(strategies_root or _DEFAULT_STRATEGIES)
    repo = Path(project_root or _REPO_ROOT)
    entries = _load_pin_entries(pins_file)
    packages: dict[str, dict[str, Any]] = {}
    errors: list[dict[str, str]] = []
    for relative, pin in sorted(entries.items()):
        if not isinstance(pin, str):
            errors.append({"package": relative, "error": "PIN_NOT_STRING"})
            continue
        try:
            verified = verify_package(
                root,
                root / relative,
                approved_fingerprints=(pin,),
                dependency_root=repo,
            )
        except (PackageManifestError, OSError, ValueError) as exc:
            errors.append({"package": relative, "error": type(exc).__name__})
            continue
        desc = verified.descriptor
        if desc.strategy_id in packages:
            errors.append({"package": relative, "error": "DUPLICATE_STRATEGY_ID"})
            continue
        packages[desc.strategy_id] = {
            "package": relative,
            "pin": desc.fingerprint,
            "version": desc.version,
            "preset_fingerprint": desc.preset_fingerprint,
            "verified": True,
        }
    return packages, errors


def _expected_hashes(
    active_config: Path,
    packages: dict[str, dict[str, Any]],
) -> tuple[dict[str, set[str]], list[str]]:
    raw = yaml.safe_load(Path(active_config).read_text(encoding="utf-8"))
    entries = raw.get("strategies") if isinstance(raw, dict) else None
    if not isinstance(entries, dict):
        return {}, ["ACTIVE_CONFIG_SCHEMA_INVALID"]
    expected: dict[str, set[str]] = {}
    errors: list[str] = []
    for instance_id, item in entries.items():
        if not isinstance(item, dict) or item.get("strategy_type") not in packages:
            continue
        sid = str(item["strategy_type"])
        meta = packages[sid]
        if item.get("package_fingerprint") != meta["pin"]:
            errors.append(f"ACTIVE_CONFIG_PIN_MISMATCH:{instance_id}")
            continue
        try:
            cfg = StrategyConfig(
                StrategyVersion(sid, str(item["version"])),
                item["parameters"],
                instance_id=str(instance_id),
                symbols=tuple(item.get("symbols") or ()),
                package_fingerprint=meta["pin"],
                preset_fingerprint=meta["preset_fingerprint"],
            )
        except (KeyError, TypeError, ValueError):
            errors.append(f"ACTIVE_CONFIG_ENTRY_INVALID:{instance_id}")
            continue
        expected.setdefault(sid, set()).add(cfg.fingerprint)
    return expected, errors


def _json_obj(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, str) or not raw:
        return {}
    try:
        value = json.loads(raw)
    except (ValueError, TypeError, RecursionError):
        return {}
    return value if isinstance(value, dict) else {}


def _finite_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(float(value))


def _evaluate_row(
    strategy_id: str,
    row: sqlite3.Row | None,
    candidate: dict[str, Any] | None,
    expected: set[str] | None,
) -> dict[str, Any]:
    item: dict[str, Any] = {
        "strategy_id": strategy_id,
        "receipt_present": row is not None,
        "status": "MISSING_RECEIPT",
        "swing_exit_receipt": False,
        "adaptive_tp_marker_present": False,
        "sl_geometry_only": True,
        "runtime_verified": False,
        "scope": _SCOPE,
        "pin_binding": "NOT_CHECKED",
    }
    if row is None:
        return item
    payload = _json_obj(row["payload_json"])
    raw_evidence = payload.get("evidence")
    evidence: dict[str, Any] = raw_evidence if isinstance(raw_evidence, dict) else {}
    raw_codes = evidence.get("reason_codes")
    codes: list[Any] = raw_codes if isinstance(raw_codes, list) else []
    item["swing_exit_receipt"] = "XAU_SWING_EXIT" in codes
    item["adaptive_tp_marker_present"] = "XAU_SWING_EXIT" in codes
    item["run_mode"] = str(row["run_mode"] or "")
    if expected is not None:
        cfg_hash = str(row["strategy_params_hash"] or "")
        if not expected:
            item["pin_binding"] = "NO_ACTIVE_ENTRY"
        elif cfg_hash in expected:
            item["pin_binding"] = "MATCH"
        else:
            item["pin_binding"] = "RECEIPT_HASH_MISMATCH"
    if not bool(row["has_setup"]):
        reason = str(row["reason"] or "")
        item["reason_code"] = reason
        item["status"] = "PASS_NO_SETUP_REASON" if reason in _ACCEPTED_NO_SETUP else "FAIL_NO_SETUP_REASON"
        return item
    if candidate is None:
        item["status"] = "FAIL_CANDIDATE_MISSING"
        return item
    entry, stop = candidate.get("reference_entry"), candidate.get("stop_loss")
    if not (_finite_number(entry) and _finite_number(stop)):
        item["status"] = "FAIL_INVALID_GEOMETRY"
        return item
    distance = abs(Decimal(str(entry)) - Decimal(str(stop)))
    ok = Decimal(0) < distance < XAU_SL_LIMIT
    item["sl_under_limit"] = ok
    item["status"] = "PASS_SL_LIMIT" if ok else "FAIL_SL_LIMIT"
    return item


def _verify_receipts(
    db_path: Path,
    packages: dict[str, dict[str, Any]],
    expected: dict[str, set[str]] | None,
) -> dict[str, Any]:
    base = {
        "status": "UNAVAILABLE",
        "checked": 0,
        "passed": 0,
        "sl_geometry_only": True,
        "adaptive_tp_marker_only": True,
        "runtime_verified": False,
        "bindings_checked": False,
        "matched_pin_bindings": 0,
        "not_checked_bindings": 0,
        "sl_limit_passed": 0,
        "no_setup_passed": 0,
        "swing_exit_receipts": 0,
        "failures": [],
        "missing": sorted(packages),
        "by_strategy": [],
    }
    if not db_path.is_file():
        return base
    uri = db_path.resolve().as_uri() + "?mode=ro"
    try:
        con = sqlite3.connect(uri, uri=True, timeout=2)
    except sqlite3.Error:
        return base
    with con:
        con.row_factory = sqlite3.Row
        tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if "scan_records_v1" not in tables:
            return base
        items = []
        for sid in sorted(packages):
            row = con.execute(
                """SELECT strategy_id, strategy_params_hash, symbol, observed_at_utc,
                          run_mode, has_setup, reason, candidate_id, payload_json
                   FROM scan_records_v1
                   WHERE strategy_id=? AND upper(symbol) LIKE 'XAUUSD%'
                   ORDER BY observed_at_utc DESC, scan_id DESC LIMIT 1""",
                (sid,),
            ).fetchone()
            candidate = None
            if (
                row is not None
                and bool(row["has_setup"])
                and row["candidate_id"]
                and "candidate_decisions" in tables
            ):
                crow = con.execute(
                    "SELECT payload_json FROM candidate_decisions WHERE candidate_id=?",
                    (row["candidate_id"],),
                ).fetchone()
                if crow is not None:
                    candidate = _json_obj(crow["payload_json"])
            items.append(
                _evaluate_row(
                    sid,
                    row,
                    candidate,
                    expected.get(sid, set()) if expected is not None else None,
                )
            )
    present = [item for item in items if item["receipt_present"]]
    failures = [
        item
        for item in present
        if not item["status"].startswith("PASS_")
        or item.get("pin_binding") in _BAD_BINDINGS
    ]
    missing = [item["strategy_id"] for item in items if not item["receipt_present"]]
    passed = [
        item
        for item in items
        if item["receipt_present"]
        and item["status"].startswith("PASS_")
        and item.get("pin_binding") == "MATCH"
    ]
    bindings_checked = expected is not None and all(
        item.get("pin_binding") != "NOT_CHECKED" for item in present
    )
    if failures:
        status = "FAIL"
    elif missing or not bindings_checked or len(passed) != len(items) or expected is None:
        status = "INCOMPLETE"
    else:
        status = "PASS"
    return {
        "status": status,
        "checked": len(items),
        "passed": len(passed),
        "sl_geometry_only": True,
        "adaptive_tp_marker_only": True,
        "runtime_verified": False,
        "bindings_checked": bindings_checked,
        "matched_pin_bindings": sum(1 for item in present if item.get("pin_binding") == "MATCH"),
        "not_checked_bindings": sum(1 for item in present if item.get("pin_binding") == "NOT_CHECKED"),
        "sl_limit_passed": sum(1 for item in items if item["status"] == "PASS_SL_LIMIT"),
        "no_setup_passed": sum(1 for item in items if item["status"] == "PASS_NO_SETUP_REASON"),
        "swing_exit_receipts": sum(1 for item in items if item["swing_exit_receipt"]),
        "failures": failures,
        "missing": missing,
        "by_strategy": items,
    }


def _d3_queue_summary(db_path: Path) -> dict[str, Any]:
    health = read_observation_health(db_path)
    return {
        "status": health.get("status"),
        "worker_liveness": health.get("worker_liveness"),
        "d3": health.get("d3", {}),
        "d3_queue_by_model": health.get("d3_queue_by_model", {}),
    }


def _active_config_state(
    active_config: Path | None,
    packages: dict[str, dict[str, Any]],
) -> tuple[dict[str, set[str]] | None, list[str], str]:
    if active_config is None:
        return None, [], "NOT_SUPPLIED"
    path = Path(active_config)
    if not path.is_file():
        return None, ["ACTIVE_CONFIG_UNAVAILABLE"], "UNAVAILABLE"
    try:
        expected, errors = _expected_hashes(path, packages)
    except (OSError, ValueError, TypeError, yaml.YAMLError):
        return None, ["ACTIVE_CONFIG_INVALID"], "INVALID"
    return expected, errors, ("INVALID" if errors else "CHECKED")


def verify_ops_evidence(
    db_path: Path,
    *,
    pins_path: Path | None = None,
    strategies_root: Path | None = None,
    active_config: Path | None = None,
    project_root: Path | None = None,
) -> dict[str, Any]:
    """Return a redacted offline verification report; raises on invalid pins."""
    pins_file = Path(pins_path or _DEFAULT_PINS)
    entries = _load_pin_entries(pins_file)
    packages, pin_errors = load_pinned_xau(pins_path, strategies_root, project_root=project_root)
    distinct_pins = len({pin for pin in entries.values() if isinstance(pin, str)})
    inventory_errors: list[str] = []
    if len(entries) != _EXPECTED_XAU_PINS:
        inventory_errors.append(f"XAU_PIN_COUNT_MISMATCH:{len(entries)}")
    if distinct_pins != _EXPECTED_XAU_PINS:
        inventory_errors.append(f"XAU_DISTINCT_PIN_COUNT_MISMATCH:{distinct_pins}")
    pin_inventory_ok = (
        len(entries) == _EXPECTED_XAU_PINS
        and len(packages) == _EXPECTED_XAU_PINS
        and distinct_pins == _EXPECTED_XAU_PINS
        and not pin_errors
        and not inventory_errors
        and all(meta.get("verified") is True for meta in packages.values())
    )
    expected, config_errors, config_status = _active_config_state(active_config, packages)
    receipts = _verify_receipts(Path(db_path), packages, expected)
    config_failures = [
        item for item in receipts["by_strategy"] if item.get("pin_binding") in _BAD_BINDINGS
    ]
    if config_failures:
        receipts["status"] = "FAIL"
    config_hard_fail = config_status == "INVALID" or (
        config_status == "CHECKED" and bool(config_errors)
    )
    if config_hard_fail:
        receipts["status"] = "FAIL"
    d3_queue = _d3_queue_summary(Path(db_path))
    active_bindings_ok = (
        config_status == "CHECKED"
        and not config_errors
        and receipts["bindings_checked"]
        and receipts["matched_pin_bindings"] == _EXPECTED_XAU_PINS
        and all(
            item.get("pin_binding") == "MATCH"
            for item in receipts["by_strategy"]
            if item["receipt_present"]
        )
    )
    if not pin_inventory_ok or config_hard_fail or receipts["status"] == "FAIL":
        overall = "FAIL"
    elif (
        config_status != "CHECKED"
        or config_errors
        or receipts["status"] != "PASS"
        or receipts["passed"] != _EXPECTED_XAU_PINS
        or not active_bindings_ok
        or d3_queue["status"] != "OBSERVED"
    ):
        overall = "INCOMPLETE"
    else:
        overall = "PASS"
    return {
        "scope": _SCOPE,
        "verification_limits": {
            "sl_geometry_only": True,
            "adaptive_tp_marker_only": True,
            "runtime_verified": False,
            "sl_geometry": "ABS_ENTRY_MINUS_STOP_DISTANCE_ONLY",
            "adaptive_tp": "XAU_SWING_EXIT_REASON_MARKER_ONLY_NO_TP_VALUE_OR_RUNTIME_CHECK",
            "runtime": "UNVERIFIED_OFFLINE_NO_RUNTIME_ACK",
        },
        "overall": overall,
        "pins": {
            "expected_xau_count": _EXPECTED_XAU_PINS,
            "xau_count": len(entries),
            "distinct_pins": distinct_pins,
            "distinct_strategy_ids": len(packages),
            "verified_count": sum(1 for meta in packages.values() if meta.get("verified") is True),
            "exact_and_verified": pin_inventory_ok,
            "errors": [*pin_errors, *inventory_errors],
        },
        "active_config": {
            "supplied": active_config is not None,
            "checked": config_status == "CHECKED",
            "status": config_status,
            "errors": config_errors,
        },
        "active_config_errors": config_errors,
        "receipts": receipts,
        "d3_queue": d3_queue,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Offline redacted ops-debt receipt verification")
    parser.add_argument("--db", required=True, type=Path, help="existing journal SQLite path (read-only)")
    parser.add_argument("--pins", type=Path, default=_DEFAULT_PINS)
    parser.add_argument("--strategies-root", type=Path, default=_DEFAULT_STRATEGIES)
    parser.add_argument("--active-config", type=Path, default=None)
    parser.add_argument("--detailed", action="store_true")
    args = parser.parse_args(argv)
    try:
        report = verify_ops_evidence(
            args.db,
            pins_path=args.pins,
            strategies_root=args.strategies_root,
            active_config=args.active_config,
        )
    except (OSError, ValueError) as exc:
        print(json.dumps({"overall": "FAIL", "error": type(exc).__name__}))
        return 1
    if not args.detailed:
        receipts = report["receipts"]
        report["receipts"] = {
            key: value for key, value in receipts.items() if key != "by_strategy"
        }
    print(json.dumps(report, sort_keys=True))
    return 0 if report["overall"] == "PASS" else (1 if report["overall"] == "FAIL" else 2)


if __name__ == "__main__":
    raise SystemExit(main())
