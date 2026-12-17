"""Offline AI-STR-17 coverage check for a pinned LAB matrix and slot summaries.

Request the existing LAB matrix mode regime_session_coverage for exactly the
ordinary reviewed pins. The pre-reviewed matrix byte hash is a caller input.
For that mode each LAB evidence reference is sha256:<digest>, resolving only to
<digest>.json in the approved evidence directory. The normalized summary is
bound to fx_ai_commit, strategy_id and pin_sha256, with one cell per specified
regime/session; see the fixture for its exact shape. Gap cells are not RAN
market evidence. This tool reports structural checks only, not issuer
authenticity, replay-data validity, performance, or activation.
"""

from __future__ import annotations

import argparse
import hashlib
import itertools
import json
import math
import re
import subprocess
from pathlib import Path
from typing import Any

from forex_ai.strategy.package_manifest import verify_package
from forex_ai.strategy.package_release import read_reviewed_pin_index

FORWARD_ONLY = {
    "btcusd_m5_macro_fundamental_event",
    "xauusd_m5_macro_fundamental_event",
    "xauusd_m15_super_nova",
}
REGIMES = ("TREND_UP", "TREND_DOWN", "ORDERED_RANGE", "COMPRESSED", "CHOP", "UNKNOWN")
SESSIONS = ("ASIA", "EUROPE", "US")
CELLS = set(itertools.product(REGIMES, SESSIONS))
COUNTS = ("abstained", "eligible", "admitted", "capacity_blocked", "other_filtered", "shadow_only")
CAPACITY = {"MAX_ACTIVE_ORDERS", "MAX_ORDERS_PER_SYMBOL", "MAX_TOTAL_OPEN_RISK", "MAX_CORRELATED_RISK"}
ABSTENTION = {"NO_SIGNAL", "CHOP_FILTER", "REGIME_ABSTENTION", "UNCERTAIN_REGIME", "MISSING_EVIDENCE"}
GAPS = {"NO_REPRESENTATIVE_DATA", "UNVERIFIED_SESSION", "UNSUPPORTED_REGIME"}
MODE = "regime_session_coverage"
MAX_BYTES = 8 * 1024 * 1024


def require(condition: bool, code: str) -> None:
    if not condition:
        raise ValueError(code)


def pairs(items: list[tuple[str, Any]]) -> dict:
    result = dict(items)
    require(len(items) == len(result), "STR17_DUPLICATE_JSON_KEY")
    return result


def sha(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def read(path: Path, expected: str | None = None) -> tuple[dict, str]:
    with path.open("rb") as fh:
        raw = fh.read(MAX_BYTES + 1)
    require(len(raw) <= MAX_BYTES, "STR17_INPUT_TOO_LARGE")
    digest = sha(raw)
    require(expected is None or expected == digest, "STR17_ARTIFACT_HASH_MISMATCH")
    data = json.loads(raw, object_pairs_hook=pairs)
    require(isinstance(data, dict), "STR17_INPUT_SHAPE")
    return data, digest


def inventory(root: Path) -> tuple[dict, dict]:
    def git(*args: str) -> bytes:
        return subprocess.check_output(["git", "--no-optional-locks", "-C", str(root), *args], stderr=subprocess.DEVNULL)

    require(not git("status", "--porcelain"), "STR17_DIRTY_CHECKOUT")
    head = git("rev-parse", "HEAD").decode().strip()
    index = read_reviewed_pin_index(root)
    require(index is not None and bool(index.pins), "STR17_PIN_INDEX_MISSING")
    assert index is not None
    rows = {}
    for relative, pin in index.pins.items():
        desc = verify_package(
            index.root, index.root / relative, approved_fingerprints=(pin,), dependency_root=root,
        ).descriptor
        require(desc.approved and desc.decision_timeframe in ("M5", "M15")
                and desc.strategy_id not in rows, "STR17_PIN_INVALID")
        rows[desc.strategy_id] = {
            "strategy_id": desc.strategy_id, "relative_path": relative, "pin_sha256": pin,
            "preset_sha256": desc.preset_fingerprint, "symbol": desc.instrument,
            "decision_timeframe": desc.decision_timeframe, "files_sha256": dict(desc.files),
        }
    identity = {"commit": head, "dirty": False, "status_sha256": sha(b""),
                "pins_sha256": index.fingerprint, "template_sha256": sha((root / "config/strategy.yaml").read_bytes())}
    require(not git("status", "--porcelain") and git("rev-parse", "HEAD").decode().strip() == head,
            "STR17_CHECKOUT_CHANGED")
    return identity, rows


def counts(mapping: object, allowed: set[str], expected: int) -> None:
    require(isinstance(mapping, dict), "STR17_REASON_SHAPE")
    assert isinstance(mapping, dict)
    require(set(mapping) <= allowed and all(type(v) is int and v > 0 for v in mapping.values())
            and sum(mapping.values()) == expected, "STR17_REASON_COUNTS_MISMATCH")


def cells_of(document: dict) -> tuple[int, int, int]:
    cells = set()
    gaps = chop = blocked = 0
    for item in document["cells"]:
        key = (item["regime"], item["session"])
        require(key in CELLS and key not in cells, "STR17_DUPLICATE_OR_UNKNOWN_CELL")
        cells.add(key)
        code = item.get("gap_reason")
        if code is not None:
            require(code in GAPS and set(item) == {"regime", "session", "gap_reason"}, "STR17_INVALID_GAP")
            gaps += 1
            continue
        require(set(item) == {"regime", "session", "counts", "capacity_reasons", "abstention_reasons"},
                "STR17_CELL_SHAPE")
        values = item["counts"]
        require(set(values) == set(COUNTS) and all(type(v) is int and v >= 0 for v in values.values())
                and sum(values.values()) > 0, "STR17_INVALID_COUNTS")
        require(values["admitted"] + values["capacity_blocked"] == values["eligible"], "STR17_ELIGIBILITY_SUM")
        counts(item["capacity_reasons"], CAPACITY, values["capacity_blocked"])
        counts(item["abstention_reasons"], ABSTENTION, values["abstained"])
        if key[0] in {"CHOP", "UNKNOWN"}:
            require(values["admitted"] == 0, "STR17_NOISE_ADMISSION_PRESENT")
            chop += item["abstention_reasons"].get("CHOP_FILTER", 0)
        blocked += values["capacity_blocked"]
    require(cells == CELLS, "STR17_CELLS_MISSING")
    require(gaps < len(CELLS), "STR17_ALL_CELLS_GAPS")
    return gaps, chop, blocked


def _has_content(value: object) -> bool:
    """Mirror the LAB replay envelope's JSON content rules independently."""
    if isinstance(value, str):
        return bool(value.strip())
    if isinstance(value, dict):
        return bool(value) and all(_has_content(k) and _has_content(v) for k, v in value.items())
    if isinstance(value, list):
        return bool(value) and all(_has_content(v) for v in value)
    return type(value) is int or (isinstance(value, float) and math.isfinite(value))


def verify(matrix: dict, identity: dict, expected: dict, evidence_dir: Path) -> dict:
    require(matrix.get("schema") == "mei.lab.replay-coverage.v1", "STR17_LAB_SCHEMA_MISMATCH")
    require(all(matrix["revision"].get(k) == v for k, v in identity.items()), "STR17_REVISION_MISMATCH")
    ordinary = set(expected) - FORWARD_ONLY
    require(bool(ordinary) and sorted(matrix["requested_ids"]) == sorted(ordinary), "STR17_SELECTION_MISMATCH")
    gate = matrix["gate"]
    modes = gate["requested_modes"]
    require(all(gate.get(k) is True for k in ("passed", "checkout_clean", "matrix_complete", "envelope_valid"))
            and isinstance(modes, list) and MODE in modes
            and all(isinstance(m, str) and m and m == m.strip() for m in modes)
            and len(set(modes)) == len(modes), "STR17_LAB_GATE_NOT_READY")
    require(isinstance(matrix["envelope"], dict)
            and all(_has_content(matrix["envelope"].get(k)) for k in ("data", "cost", "risk")),
            "STR17_ENVELOPE_MISSING")
    ids, evidence = set(), set()
    totals = [0, 0, 0]
    for row in matrix["rows"]:
        sid = row["strategy_id"]
        require(sid not in ids and sid in expected, "STR17_DUPLICATE_OR_UNKNOWN_PIN")
        ids.add(sid)
        require(all(row.get(k) == v for k, v in expected[sid].items()), "STR17_PIN_BINDING_MISMATCH")
        if sid in FORWARD_ONLY:
            require(row["requested"] is False and row["status"] in {"NOT_RUN", "EXCLUDED_DB_DEPENDENT"}
                    and not row["run_matrix_evidence"], "STR17_FORWARD_ONLY_REPLAY_CLAIM")
            continue
        require(row["requested"] is True and row["status"] == row["run_matrix"].get(MODE) == "RAN",
                "STR17_REQUIRED_MODE_NOT_RUN")
        match = re.fullmatch(r"sha256:([0-9a-f]{64})", row["run_matrix_evidence"][MODE])
        require(match is not None, "STR17_EVIDENCE_REF_INVALID")
        assert match is not None
        digest = match[1]
        require(digest not in evidence, "STR17_DUPLICATE_EVIDENCE_REF")
        evidence.add(digest)
        source = evidence_dir / (digest + ".json")
        require(source.is_file() and not source.is_symlink(), "STR17_EVIDENCE_FILE_MISSING_OR_UNSAFE")
        receipt, _ = read(source, digest)
        require(receipt["fx_ai_commit"] == identity["commit"] and receipt["strategy_id"] == sid
                and receipt["pin_sha256"] == row["pin_sha256"], "STR17_EVIDENCE_SCOPE_MISMATCH")
        for index, value in enumerate(cells_of(receipt)):
            totals[index] += value
    require(ids == set(expected), "STR17_PINS_MISSING")
    require(totals[1] > 0 and totals[2] > 0, "STR17_NO_CHOP_OR_CAPACITY_EVIDENCE")
    return {"ordinary_pins": len(ordinary), "forward_only_pins": sorted(ids & FORWARD_ONLY),
            "recorded_cells": len(ordinary) * len(CELLS) - totals[0], "explicit_gap_cells": totals[0],
            "chop_filtered": totals[1], "capacity_blocked": totals[2]}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--checkout", type=Path, required=True)
    parser.add_argument("--lab-matrix", type=Path, required=True)
    parser.add_argument("--matrix-sha256", required=True)
    parser.add_argument("--evidence-dir", type=Path, required=True)
    args = parser.parse_args()
    try:
        matrix, matrix_sha = read(args.lab_matrix, args.matrix_sha256)
        identity, expected = inventory(args.checkout.resolve())
        summary = verify(matrix, identity, expected, args.evidence_dir)
    except (OSError, ValueError, KeyError, AttributeError, TypeError, RecursionError, subprocess.CalledProcessError):
        print(json.dumps({"status": "STR17_INCOMPLETE_OR_INVALID", "activation_allowed": False}))
        return 2
    print(json.dumps({"status": "COVERAGE_STRUCTURE_VERIFIED", "matrix_sha256": matrix_sha, **summary,
                      "performance_verified": False, "activation_allowed": False}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
