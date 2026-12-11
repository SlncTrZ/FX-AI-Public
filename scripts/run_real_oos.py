#!/usr/bin/env python3
"""RETIRED (V3 cutover, 2026-11-16).

This script evaluated the V1 strategies 'trend_pullback' and
'volatility_breakout' through the research replay engine. Those V1
modules no longer exist (forex_ai.strategy.v1 ships only the shared
contracts), and neither strategy has a V3 plugin counterpart, so there
is nothing to port: the script was already unimportable at HEAD 2323f8d
(ImportError: cannot import name 'trend_pullback').

Do NOT resurrect it by re-adding a V1 import. The supported research
replay paths use the Strategy Package evaluators under ``deploy/strategies/``
via ``forex_ai.strategy.v3.package_loader``.
"""
from __future__ import annotations

import sys


def main() -> int:
    print(
        "run_real_oos.py is RETIRED: the V1 strategies it evaluated "
        "(trend_pullback, volatility_breakout) no longer exist and have "
        "no V3 counterpart. See the module docstring for the supported "
        "research replay paths.",
        file=sys.stderr,
    )
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
