#!/usr/bin/env python3
"""Run the Macro Pass 1 worker independent of any news producer.

Wing: macro | Topic: run_macro_pass1 | Updated: 2026-12-04 09:30
"""
from __future__ import annotations

import argparse
import logging
import signal
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from forex_ai.advisory.decision_provider import GateUnavailable, UniversalDecisionProvider
from forex_ai.config import load_runtime_config
from forex_ai.macro.pass1 import run_cycle

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
logger = logging.getLogger("macro_pass1")

STOP = False


def _stop(signum, _frame) -> None:
    global STOP
    STOP = True
    logger.info("Received signal %s, stopping after current cycle", signum)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--once", action="store_true", help="Run one cycle and exit")
    parser.add_argument("--interval", type=float, default=2.0, help="Seconds between cycles")
    args = parser.parse_args(argv)

    cfg = load_runtime_config()
    provider = None
    signal.signal(signal.SIGINT, _stop)
    signal.signal(signal.SIGTERM, _stop)

    while not STOP:
        if provider is None:
            try:
                provider = UniversalDecisionProvider.from_environment()
            except GateUnavailable:
                logger.warning("Pass 1 provider unavailable; skipping cycle")
        try:
            processed = run_cycle(cfg.db_path, provider) if provider is not None else 0
            if processed:
                logger.info("Pass 1 processed %d news item(s)", processed)
        except Exception:
            logger.exception("Pass 1 cycle failed")
        if args.once or STOP:
            break
        deadline = time.monotonic() + max(1.0, args.interval)
        while not STOP and time.monotonic() < deadline:
            time.sleep(0.2)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
