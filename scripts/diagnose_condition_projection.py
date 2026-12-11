#!/usr/bin/env python3
"""Compare condition-evidence encodings on one frozen corpus and one provider.

Runs the same closed-bar case through three projections, in this order:

* ``full`` - the packet already used by the research watcher.
* ``format_only`` - identical evidence, columnar layout (control condition).
* ``compact_context5`` - decision bars plus five contextual bars.

A decision that flips under ``format_only`` cannot be blamed on lost context,
so the pair isolates representation effects from context loss. Read-only for the
source journal, no broker access, no order path; the temporary audit database
lives inside a scratch directory and the only optional write is ``--json-out``.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sqlite3
import tempfile
from datetime import datetime
from pathlib import Path

from forex_ai.advisory.decision_provider import (
    DecisionProviderProtocol,
    UniversalDecisionProvider,
)
from forex_ai.journal.db import initialize
from forex_ai.market.strategy_conditions import review_conditions
from scripts.check_advisory_prompt_budget import encode, verified_market

PROJECTIONS: tuple[str, ...] = ("full", "format_only", "compact_context5")
MAX_CASES = 100
MAX_CORPUS_BYTES = 16 * 1024 * 1024
DEFAULT_LIMIT = 8
KEEP = ("evaluation_policy", "status", "error_code", "choice", "confidence",
        "choice_probability", "confirmed", "input_fingerprint", "input_tokens",
        "output_tokens", "usage_source", "used_model", "latency_ms")


def selected_cases(corpus: dict, limit: int) -> list[dict]:
    """Validate the frozen corpus, then take the first ``limit`` cases."""
    cases = corpus.get("cases")
    if (corpus.get("schema") != "condition-budget-corpus-v1"
            or not isinstance(cases, list) or not 1 <= len(cases) <= MAX_CASES):
        raise ValueError("CORPUS_INVALID_OR_OUT_OF_BOUNDS")
    if type(limit) is not int or not 1 <= limit <= len(cases):
        raise ValueError("INVALID_LIMIT")
    seen = set()
    for case in cases:
        market, evidence = case["market"], case["evidence"]
        key = market["fingerprint"]
        if (key in seen or not verified_market(market, key, evidence["symbol"])
                or not evidence.get("eligible_for_d3")
                or len(evidence.get("checks", [])) != 5
                or set(market["timeframes"]) != {"M5", "M15", "H1"}
                or any(f.get("status") != "FRESH" or len(f["bars"]) != 20
                       for f in market["timeframes"].values())):
            raise ValueError("CORPUS_CASE_NOT_VERIFIED")
        as_of = datetime.fromisoformat(case["as_of"])
        if as_of.tzinfo is None or any(datetime.fromisoformat(bar["closed_utc"]) > as_of
                                       for f in market["timeframes"].values() for bar in f["bars"]):
            raise ValueError("CORPUS_TIME_INVALID")
        seen.add(key)
    return cases[:limit]


def _agrees(item: dict, left: str, right: str) -> bool:
    """Agreement requires two completed decisions."""
    a, b = item[left], item[right]
    if not a["status"] == b["status"] == "REVIEWED":
        return False
    return (a["choice"], a["confirmed"]) == (b["choice"], b["confirmed"])


def run(corpus: dict, provider: DecisionProviderProtocol, *, limit: int = DEFAULT_LIMIT) -> dict:
    """Three projections per case; every case reuses one throwaway audit database."""
    cases = selected_cases(corpus, limit)
    receipt = []
    with tempfile.TemporaryDirectory(prefix="fxai-condition-projection-") as temp:
        db = Path(temp) / "audit.sqlite"
        initialize(db)
        for index, case in enumerate(cases):
            item = {"case": index, "source_fingerprint": case["market"]["fingerprint"]}
            # Fixed order, identical packet inputs: only the encoding differs.
            for projection in PROJECTIONS:
                result = review_conditions(
                    db, evidence=case["evidence"], provider=provider,
                    now_utc=datetime.fromisoformat(case["as_of"]),
                    context={"market_evidence": case["market"]},
                    projection=projection,
                )
                item[projection] = {key: result.get(key) for key in KEEP}
            receipt.append(item)
    matrix = {"full_vs_format_only": sum(_agrees(item, "full", "format_only") for item in receipt),
              "full_vs_compact_context5": sum(_agrees(item, "full", "compact_context5") for item in receipt)}
    same_failure = {f"full_vs_{p}": sum(
        item['full']['status'] == item[p]['status'] != 'REVIEWED'
        and item['full']['error_code'] == item[p]['error_code'] for item in receipt
    ) for p in PROJECTIONS[1:]}
    rows = [{
        "case": item["case"],
        **{f"choice_{p}": item[p]["choice"] for p in PROJECTIONS},
        **{f"input_tokens_{p}": item[p]["input_tokens"] for p in PROJECTIONS},
        **{f"status_{p}": item[p]["status"] for p in PROJECTIONS},
    } for item in receipt]
    reviewed = all(item[p]["status"] == "REVIEWED" for item in receipt for p in PROJECTIONS)
    return {
        "schema": "condition-projection-diagnostic-v1",
        "model": getattr(provider, "model", None),
        "protocol": getattr(provider, "protocol", None),
        "provider_fingerprint": getattr(provider, "fingerprint", None),
        "corpus_sha256": hashlib.sha256(encode(corpus)).hexdigest(),
        "projections": list(PROJECTIONS),
        "sample_count": len(receipt),
        "reviewed_all": reviewed,
        "agreement": matrix,
        "same_failure": same_failure,
        "rows": rows,
        "results": receipt,
    }


def render_table(result: dict) -> str:
    """Fixed-width case table: case index, choice and input tokens per projection."""
    header = f"{'case':>4}  " + "  ".join(
        f"{p:^28}" for p in PROJECTIONS
    )
    lines = [header, "-" * len(header)]
    for row in result["rows"]:
        cells = []
        for projection in PROJECTIONS:
            choice = row[f"choice_{projection}"] or "-"
            tokens = row[f"input_tokens_{projection}"]
            status = row[f"status_{projection}"]
            cells.append(f"{choice:>8} {tokens if tokens is not None else '-'!s:>6} {status:<9}")
        lines.append(f"{row['case']:>4}  " + "  ".join(cells))
    lines.append("")
    lines.append(f"agree full<->format_only        : {result['agreement']['full_vs_format_only']}/{result['sample_count']}")
    lines.append(f"agree full<->compact_context5   : {result['agreement']['full_vs_compact_context5']}/{result['sample_count']}")
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--corpus", type=Path, required=True, help="Frozen condition-budget corpus JSON")
    parser.add_argument("--limit", type=int, default=DEFAULT_LIMIT, help=f"Cases to replay (1-{MAX_CASES})")
    parser.add_argument("--json-out", type=Path, default=None, help="Optional receipt path; must not exist")
    parser.add_argument("--expected-model", default=None, help="Fail unless the configured model matches")
    args = parser.parse_args()
    try:
        if not (1 <= args.limit <= MAX_CASES and args.corpus.stat().st_size <= MAX_CORPUS_BYTES):
            raise ValueError("INVALID_LIMIT_OR_CORPUS_SIZE")
        if args.json_out is not None and args.json_out.exists():
            raise FileExistsError("OUTPUT_MUST_NOT_EXIST")
        # Configuration comes only from the environment already used by the
        # watcher; without it the script stops before any transport is created.
        provider = UniversalDecisionProvider.from_environment()
        if args.expected_model is not None and provider.model != args.expected_model:
            raise ValueError("EXPECTED_PROVIDER_IDENTITY_MISMATCH")
        provider.fallback_providers = ()
        result = run(json.loads(args.corpus.read_bytes()), provider, limit=args.limit)
        print(render_table(result))
        if args.json_out is not None:
            with args.json_out.open("xb") as handle:
                handle.write(encode(result) + b"\n")
        print(json.dumps({"status": "COMPLETE" if result["reviewed_all"] else "INCOMPLETE",
                          "agreement": result["agreement"], "same_failure": result["same_failure"]}))
        return 0 if result['reviewed_all'] else 2
    except (OSError, ValueError, TypeError, KeyError, sqlite3.Error, RuntimeError) as exc:
        # Messages can carry endpoint or data details; report only the class.
        print(json.dumps({"status": "ERROR", "error_type": type(exc).__name__}))
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
