"""Synthetic structure checks; never qualifies a strategy."""
from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

import pytest

from scripts import verify_strategy_coverage as check


def example(tmp_path: Path):
    identity = {"commit": "a" * 40, "dirty": False}
    expected = {
        "regular": {"strategy_id": "regular", "pin_sha256": "b" * 64},
        "xauusd_m15_super_nova": {"strategy_id": "xauusd_m15_super_nova", "pin_sha256": "c" * 64},
    }
    cells: list[dict[str, Any]] = [
        {"regime": regime, "session": session, "gap_reason": "NO_REPRESENTATIVE_DATA"}
        for regime, session in sorted(check.CELLS)
        if (regime, session) != ("CHOP", "ASIA") and (regime, session) != ("TREND_DOWN", "US")
    ]
    cells.extend([
        {"regime": "CHOP", "session": "ASIA", "counts": dict.fromkeys(check.COUNTS, 0) | {"abstained": 2},
         "capacity_reasons": {}, "abstention_reasons": {"CHOP_FILTER": 2}},
        {"regime": "TREND_DOWN", "session": "US", "counts": dict.fromkeys(check.COUNTS, 0)
         | {"eligible": 1, "capacity_blocked": 1}, "capacity_reasons": {"MAX_ACTIVE_ORDERS": 1},
         "abstention_reasons": {}},
    ])
    receipt = {**expected["regular"], "fx_ai_commit": identity["commit"], "cells": cells}
    row = {**expected["regular"], "requested": True, "status": "RAN", "run_matrix": {check.MODE: "RAN"},
           "run_matrix_evidence": {}}
    matrix = {
        "schema": "mei.lab.replay-coverage.v1", "revision": identity, "requested_ids": ["regular"],
        "gate": dict.fromkeys(("passed", "checkout_clean", "matrix_complete", "envelope_valid"), True)
        | {"requested_modes": [check.MODE]},
        "envelope": {key: {"digest": "d" * 64} for key in ("data", "cost", "risk")},
        "rows": [
            row, {**expected["xauusd_m15_super_nova"], "requested": False, "status": "NOT_RUN",
                  "run_matrix_evidence": {}},
        ],
    }

    def publish():
        raw = json.dumps(receipt).encode()
        digest = check.sha(raw)
        (tmp_path / (digest + ".json")).write_bytes(raw)
        row["run_matrix_evidence"][check.MODE] = "sha256:" + digest

    publish()
    return identity, expected, matrix, receipt, publish


def test_lab_handoff_is_complete_but_not_performance(tmp_path):
    identity, expected, matrix, _, _ = example(tmp_path)
    assert check.verify(matrix, identity, expected, tmp_path) == {
        "ordinary_pins": 1, "forward_only_pins": ["xauusd_m15_super_nova"],
        "recorded_cells": 2, "explicit_gap_cells": 16, "chop_filtered": 2, "capacity_blocked": 1,
    }


@pytest.mark.parametrize("section", [True, "  ", {"nested": [None]}, {"cost": float("nan")}])
def test_gate_flags_cannot_override_invalid_lab_envelope(tmp_path, section):
    identity, expected, matrix, _, _ = example(tmp_path)
    matrix["envelope"]["cost"] = section
    with pytest.raises(ValueError, match="STR17_ENVELOPE"):
        check.verify(matrix, identity, expected, tmp_path)


@pytest.mark.parametrize("modes", [check.MODE, [check.MODE, check.MODE], [check.MODE, " "]])
def test_modes_require_a_distinct_list_not_substring_membership(tmp_path, modes):
    identity, expected, matrix, _, _ = example(tmp_path)
    matrix["gate"]["requested_modes"] = modes
    with pytest.raises(ValueError, match="STR17_LAB_GATE_NOT_READY"):
        check.verify(matrix, identity, expected, tmp_path)


@pytest.mark.parametrize("variant", ["revision", "pin", "duplicate", "missing", "forward_only", "placeholder", "sha"])
def test_reject_matrix_mismatch(variant, tmp_path):
    identity, expected, input_matrix, _, _ = example(tmp_path)
    matrix = copy.deepcopy(input_matrix)
    if variant == "revision":
        matrix["revision"]["commit"] = "d" * 40
    elif variant == "pin":
        matrix["rows"][0]["pin_sha256"] = "d" * 64
    elif variant == "duplicate":
        matrix["rows"].append(matrix["rows"][0])
    elif variant == "missing":
        matrix["rows"].pop(0)
    elif variant == "forward_only":
        matrix["rows"][1]["status"] = "RAN"
    elif variant == "placeholder":
        matrix["rows"][0]["run_matrix_evidence"][check.MODE] = "pending"
    else:
        (next(tmp_path.glob("*.json"))).write_text("{}")
    with pytest.raises(ValueError, match="STR17_"):
        check.verify(matrix, identity, expected, tmp_path)


@pytest.mark.parametrize("variant", ["duplicate", "missing", "bad_gap", "chop_admitted", "wrong_reason", "unknown_count"])
def test_reject_bad_coverage(variant, tmp_path):
    identity, expected, matrix, receipt, publish = example(tmp_path)
    cells = receipt["cells"]
    if variant == "duplicate":
        cells.append(cells[-1])
    elif variant == "missing":
        cells.pop()
    elif variant == "bad_gap":
        cells[0]["gap_reason"] = "pending"
    elif variant == "chop_admitted":
        cells[-2]["counts"].update({"admitted": 1, "eligible": 1})
    elif variant == "wrong_reason":
        cells[-1]["capacity_reasons"] = {"OTHER": 1}
    else:
        cells[-1]["counts"]["shadow_only"] = False
    publish()
    with pytest.raises(ValueError, match="STR17_"):
        check.verify(matrix, identity, expected, tmp_path)
