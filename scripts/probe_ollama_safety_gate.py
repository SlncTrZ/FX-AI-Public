#!/usr/bin/env python3
"""Backward-compatibility wrapper for probe_decision_provider.py."""
from __future__ import annotations

import json
import sys
from pathlib import Path

# Keep project code ahead of installed runtime releases.
root = Path(__file__).resolve().parent.parent
if str(root) not in sys.path:
    sys.path.insert(0, str(root))
if str(root / "src") not in sys.path:
    sys.path.insert(0, str(root / "src"))

from forex_ai.advisory.decision_provider import DecisionProvider, GateUnavailable, D3DecisionSafetyGate
from scripts.probe_decision_provider import probe_decision, _load_private_execution_env


def main() -> int:
    try:
        res = probe_decision()
        res["status"] = "D3_DECISION_PROTOCOL_VALID"
        print(json.dumps(res))
        return 0
    except GateUnavailable as exc:
        print(json.dumps({"status": "AI_GATE_UNAVAILABLE", "reason": str(exc)}))
        return 3


if __name__ == "__main__":
    raise SystemExit(main())

