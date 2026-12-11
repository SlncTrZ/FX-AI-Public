"""Golden snapshots of the retired V2 evaluators (frozen 2026-11-16, HEAD e74dfeb).

The V2 evaluator modules were deleted in the V3 cutover completion; these
JSON files preserve their exact outputs on the fixtures the signal-authority
and parity tests used, so the v3 == v2 parity claim stays testable without
the V2 code. A golden file is a verbatim StrategyResult (candidate,
invalidation, evidence, no-setup codes) with datetimes / tuples / Decimals
round-tripped exactly. Each file carries a SHA-256 of its result payload;
load_v2_golden() verifies it before reconstructing, so a tampered or stale
golden fails loudly instead of passing silently.
"""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Mapping
from dataclasses import fields, is_dataclass
from datetime import datetime
from decimal import Decimal
from pathlib import Path

from forex_ai.strategy.contracts import (
    CandidateEnvelope,
    DecisionEvidence,
    Invalidation,
    StrategyResult,
)

_GOLDEN_DIR = Path(__file__).resolve().parent / "fixtures" / "v2_golden"


def _encode(value):
    """Recursively convert a StrategyResult to JSON-safe plain data."""
    if isinstance(value, datetime):
        return {"$datetime": value.isoformat()}
    if isinstance(value, Decimal):
        return {"$decimal": str(value)}
    if isinstance(value, tuple):
        return {"$tuple": [_encode(v) for v in value]}
    if isinstance(value, Mapping):
        return {str(k): _encode(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_encode(v) for v in value]
    if is_dataclass(value) and not isinstance(value, type):
        return {f.name: _encode(getattr(value, f.name)) for f in fields(value)}
    if isinstance(value, (str, int, float, bool)) or value is None:
        if isinstance(value, float) and not math.isfinite(value):
            raise ValueError("non-finite float cannot be stored in a golden file")
        return value
    raise TypeError(f"golden encoder cannot handle {type(value).__name__}")


def _decode(value):
    """Inverse of _encode: restore datetimes / tuples / Decimals exactly."""
    if isinstance(value, dict):
        if set(value) == {"$datetime"}:
            return datetime.fromisoformat(value["$datetime"])
        if set(value) == {"$decimal"}:
            return Decimal(value["$decimal"])
        if set(value) == {"$tuple"}:
            return tuple(_decode(v) for v in value["$tuple"])
        return {k: _decode(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_decode(v) for v in value]
    return value


def result_to_golden_dict(result: StrategyResult) -> dict:
    """Serialize a StrategyResult to the JSON-safe dict stored in a golden file.

    Uses _encode directly (not dataclasses.asdict): asdict deep-copies the
    MappingProxyType in DecisionEvidence.values, which cannot be pickled."""
    return _encode(result)


def golden_dict_to_result(data: dict) -> StrategyResult:
    """Reconstruct the exact StrategyResult stored in a golden file."""
    raw = _decode(data)
    cand = raw.get("candidate")
    inv = raw.get("invalidation")
    ev = raw["evidence"]
    return StrategyResult(
        candidate=CandidateEnvelope(**cand) if cand is not None else None,
        invalidation=Invalidation(**inv) if inv is not None else None,
        evidence=DecisionEvidence(
            reason_codes=tuple(ev["reason_codes"]),
            values=ev["values"],
        ),
        no_setup_reason_codes=tuple(raw.get("no_setup_reason_codes", ())),
    )


def golden_payload_sha256(result_dict: dict) -> str:
    canonical = json.dumps(
        result_dict, sort_keys=True, ensure_ascii=False, separators=(",", ":")
    ).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


def load_v2_golden(plugin: str, scenario: str) -> StrategyResult:
    """Load and integrity-check the frozen V2 output for (plugin, scenario)."""
    path = _GOLDEN_DIR / f"{plugin}__{scenario}.json"
    doc = json.loads(path.read_text(encoding="utf-8"))
    result_dict = doc["result"]
    if golden_payload_sha256(result_dict) != doc["result_sha256"]:
        raise ValueError(f"golden file tampered or stale: {path}")
    return golden_dict_to_result(result_dict)
