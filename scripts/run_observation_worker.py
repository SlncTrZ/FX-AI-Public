#!/usr/bin/env python3
"""Run observation jobs through the existing authenticated D3 transport."""
from __future__ import annotations

import argparse
from forex_ai.runtime.worker_heartbeat import heartbeat
import os
from pathlib import Path
from datetime import datetime, timezone
from forex_ai.runtime.observation_schedule import schedule_candidates
import json
import math
import time
from typing import Any, Callable

from forex_ai.advisory.decision_provider import DecisionProvider, GateUnavailable, D3DecisionSafetyGate
from forex_ai.config import load_runtime_config, load_observation_config
from forex_ai.journal.db import initialize
from forex_ai.runtime.ops import ensure_runtime_indexes
from forex_ai.runtime.observation_worker import ObservationWorker
from forex_ai.advisory.candidate_advisory import CandidateAdvisoryQueue
from forex_ai.advisory.execution_safety_advisory import ExecutionSafetyAdvisoryQueue
from forex_ai.macro.pass2_advisory_queue import MacroPass2AdvisoryQueue


_CONFIDENCE_LEVELS = ["0.0 no confidence", "0.25 weak", "0.5 moderate", "0.75 strong", "1.0 very strong"]


def _parse_confidence_score(raw_conf: Any) -> float:
    """Decode the fixed ordinal scale without treating index 1 as confidence 1."""
    top = len(_CONFIDENCE_LEVELS) - 1

    def number(value: Any, upper: float) -> float:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise GateUnavailable("D3_INVALID_CONFIDENCE_SCORE")
        if not 0 <= value <= upper:  # Rejects NaN and infinities too.
            raise GateUnavailable("D3_INVALID_CONFIDENCE_SCORE")
        return float(value)

    if isinstance(raw_conf, dict):
        if "probabilities" in raw_conf:
            probs = raw_conf["probabilities"]
            if not isinstance(probs, dict) or not probs or set(probs) - {str(i) for i in range(top + 1)}:
                raise GateUnavailable("D3_INVALID_CONFIDENCE_SCORE")
            weights = {int(key): number(value, 1.0) for key, value in probs.items()}
            total = sum(weights.values())
            if not math.isclose(total, 1.0, abs_tol=0.001):
                raise GateUnavailable("D3_INVALID_CONFIDENCE_SCORE")
            return sum(i * p for i, p in weights.items()) / (top * total)
        raw_conf = raw_conf.get("score", raw_conf.get("value"))
    return number(raw_conf, top) / top


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--once", action="store_true")
    args = parser.parse_args()
    cfg = load_runtime_config()
    initialize(cfg.db_path)
    ensure_runtime_indexes(cfg.db_path)

    retry_delay = 1
    while True:
        try:
            gate = DecisionProvider.from_environment()
            break
        except Exception:
            if args.once:
                gate = None
                break
            heartbeat(cfg.db_path, "d3") if retry_delay >= 15 else None
            time.sleep(retry_delay)
            retry_delay = min(30, 2 * retry_delay)

    client: Callable[[dict[str, Any]], dict[str, Any]] | None = None
    try:
        if gate is None:
            raise GateUnavailable("D3_PROVIDER_UNAVAILABLE")
        model_id = gate.model

        def gate_client(payload: dict[str, Any]) -> dict[str, Any]:
            try:
                raw, meta = gate.decide_questions_with_meta(
                    state=json.dumps(payload, default=str),
                    questions={
                        "action": {
                            "type": "choice",
                            "instructions": "Compare supplied historical evidence only; no broker execution permission.",
                            "criteria": {
                                "NO_CHANGE": "No material historical conflict",
                                "REDUCE_RISK": "Historical concern",
                                "VETO": "Material conflict",
                            },
                        },
                        "confidence": {
                            "type": "score",
                            "instructions": "Score confidence as a level index from 0 to 4; not win probability.",
                            "criteria": _CONFIDENCE_LEVELS,
                        },
                    },
                )
                answers = raw.get("results", raw.get("answers", raw))
                action = answers.get("action")
                if isinstance(action, dict):
                    action = action.get("choice", action.get("value"))
                conf_val = _parse_confidence_score(answers.get("confidence"))

                if action not in {"NO_CHANGE", "REDUCE_RISK", "VETO"}:
                    raise ValueError("INVALID_D3_ACTION")
                act_str = str(action)
                mult_map = {"NO_CHANGE": 1.0, "REDUCE_RISK": 0.5, "VETO": 0.0}
                return {
                    "action": act_str,
                    "confidence": conf_val,
                    "risk_multiplier": mult_map.get(act_str, 0.0),
                    "reason": "D3_HISTORY_ASSESSMENT",
                    "cost_usd": meta["cost_usd"],
                    "input_tokens": meta["input_tokens"],
                    "output_tokens": meta["output_tokens"],
                    "model_id": meta["model"],
                    "fallback_used": meta["fallback_used"],
                    "fallback_reason": meta["fallback_reason"],
                }
            except GateUnavailable as e:
                # Preserve sanitized GateUnavailable code (e.g. D3_PROVIDER_HTTP_400)
                raise GateUnavailable(str(e)) from None
            except Exception as e:
                # Sanitized exception type; no credential or URL leakage
                raise RuntimeError(type(e).__name__)

        client = gate_client

    except (GateUnavailable, Exception) as exc:
        import logging
        reason = str(exc) if isinstance(exc, GateUnavailable) else type(exc).__name__
        logging.getLogger(__name__).warning("d3_observation: provider unavailable at startup: %s", reason)
        gate = None
        client = None
        model_id = os.environ.get("FOREX_AI_SAFETY_GATE_MODEL", "d3:4b")

    # Existing request model IDs must match worker model, never mislabel inference.
    settings = load_observation_config()
    worker = ObservationWorker(cfg.db_path, client=client, model_id=model_id,
        lease_seconds=settings["lease_seconds"],max_attempts=settings["max_attempts"],
        retry_seconds=settings["retry_seconds"])
    candidate_queue = CandidateAdvisoryQueue(cfg.db_path)
    execution_advisory = ExecutionSafetyAdvisoryQueue(cfg.db_path)
    macro_advisory = MacroPass2AdvisoryQueue(cfg.db_path)
    next_heartbeat = next_scan = 0.0
    while True:
        sampled = time.monotonic()
        if sampled >= next_heartbeat:
            heartbeat(cfg.db_path, "d3")
            next_heartbeat = sampled + 15
        if sampled >= next_scan:
            now = datetime.now(timezone.utc)
            candidate_queue.enqueue_missing(now_utc=now)
            execution_advisory.enqueue_missing(now_utc=now)
            schedule_candidates(cfg.db_path, now=now, model_id=model_id,
                interval_seconds=settings["periodic_seconds"], batch_size=settings["batch_size"])
            next_scan = sampled + 15
        macro_task = macro_advisory.run_once(provider=gate)
        candidate_id = candidate_queue.run_once(provider=gate)
        safety_intent_id = execution_advisory.run_once(provider=gate)
        rid = worker.run_once()
        if args.once:
            return 0
        if rid is None and candidate_id is None and safety_intent_id is None and macro_task is None:
            time.sleep(settings["idle_seconds"])


if __name__ == "__main__":
    raise SystemExit(main())
