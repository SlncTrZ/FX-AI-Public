#!/usr/bin/env python3
"""Standardized read-only DecisionProvider connectivity and structured-decision smoke test. No MT5 calls."""
from __future__ import annotations

import json
import os
import stat
import sys
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

# Keep project code ahead of installed runtime releases.
root = Path(__file__).resolve().parent.parent
if str(root) not in sys.path:
    sys.path.insert(0, str(root))
if str(root / "src") not in sys.path:
    sys.path.insert(0, str(root / "src"))

from forex_ai.advisory.decision_provider import DecisionProvider, GateUnavailable
from forex_ai.execution.state import ExecutionState, OrderIntent


def _load_private_execution_env() -> None:
    """Read existing owner-private config; never print or copy secrets."""
    file = Path.home() / ".config/forex-ai/execution.env"
    if not file.is_file():
        return
    if stat.S_IMODE(file.stat().st_mode) & 0o077:
        raise GateUnavailable("D3_PRIVATE_ENV_PERMISSIONS")
    names = {
        "DECISION_MODEL_URL",
        "DECISION_MODEL_KEY",
        "DECISION_MODEL_API_KEY",
        "OLLAMA_KEY",
        "DECISION_MODEL_NAME",
        "DECISION_PROVIDER_TYPE",
        "DECISION_MODEL_PROTOCOL",
        "DECISION_MODEL_REVISION",
        "DECISION_MODEL_TIMEOUT_SECONDS",
        "FOREX_AI_SAFETY_GATE_MODEL",
        "FOREX_AI_SAFETY_GATE_TIMEOUT_SECONDS",
    }
    for raw in file.read_text().splitlines():
        line = raw.strip()
        if line.startswith("export "):
            line = line[7:]
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        if key in names and key not in os.environ:
            os.environ[key] = value.strip().strip('"').strip("'")


def probe_decision() -> dict:
    _load_private_execution_env()
    model = DecisionProvider.from_environment()
    now = datetime.now(timezone.utc)
    intent = OrderIntent(
        intent_id="probe-decision-provider",
        candidate_id="synthetic-safety-probe",
        idempotency_key="probe-no-trading",
        symbol="EURUSD",
        side="BUY",
        volume=Decimal("0.01"),
        entry=Decimal("1.10000"),
        stop_loss=Decimal("1.09000"),
        take_profit=Decimal("1.12000"),
        state=ExecutionState.PREFLIGHT_PASSED,
        created_at_utc=now,
    )
    verdict = model(
        intent,
        {
            "symbol": "EURUSD",
            "volume": 0.01,
            "price": 1.1,
            "sl": 1.09,
            "tp": 1.12,
        },
        context={"strategy_id": "SYNTHETIC_PROBE", "account_trade_mode": "DEMO"},
    )
    return {
        "status": "DECISION_PROVIDER_PROTOCOL_VALID",
        "allowed": verdict.allowed,
        "reason_code": verdict.reason_code,
        "latency_ms": verdict.latency_ms,
        "model_fingerprint": verdict.model_fingerprint,
        "sent_broker_orders": 0,
    }


def main() -> int:
    try:
        res = probe_decision()
        print(json.dumps(res))
        return 0
    except GateUnavailable as exc:
        print(json.dumps({"status": "DECISION_PROVIDER_UNAVAILABLE", "reason": str(exc)}))
        return 3


if __name__ == "__main__":
    raise SystemExit(main())
