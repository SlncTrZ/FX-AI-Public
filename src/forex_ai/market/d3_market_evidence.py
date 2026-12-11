"""Shim re-exporting from forex_ai.market.decision_market_evidence for backward compatibility."""
from __future__ import annotations

import functools
from forex_ai.market.decision_market_evidence import (
    D3_EVENT as EVENT,
    D3_SCHEMA_VERSION as SCHEMA_VERSION,
    DURATIONS,
    MAX_AGE,
    ROWS_OUT,
    WARMUP,
    _emas,
    _timeframe,
    load_market_evidence,
)
from forex_ai.market import decision_market_evidence as _dme

build_market_evidence = functools.partial(_dme.build_market_evidence, schema_version=SCHEMA_VERSION)
observe_market_evidence = functools.partial(_dme.observe_market_evidence, event_type=EVENT)

__all__ = [
    "DURATIONS",
    "EVENT",
    "MAX_AGE",
    "ROWS_OUT",
    "SCHEMA_VERSION",
    "WARMUP",
    "_emas",
    "_timeframe",
    "build_market_evidence",
    "load_market_evidence",
    "observe_market_evidence",
]
