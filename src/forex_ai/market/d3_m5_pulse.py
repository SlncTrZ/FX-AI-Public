"""Shim re-exporting from forex_ai.market.decision_m5_pulse for backward compatibility."""
from __future__ import annotations

import functools
from forex_ai.market.decision_m5_pulse import (
    D3_EVENT as EVENT,
    D3_M5_CONFIDENCE_THRESHOLD,
    D3_POLICY_VERSION as POLICY_VERSION,
    DecisionM5PulseVerdict as D3M5PulseVerdict,
    MIN_REQUIRED_BARS,
    _compute_series_ema,
    _parse_decision_pulse_choice as _parse_d3_pulse_choice,
    _serialize_bars,
    _validate_bar_sequence,
    inquire_decision_m5_pulse,
)


def inquire_d3_m5_pulse(*args, **kwargs):
    kwargs.setdefault("legacy_d3_reasons", True)
    kwargs.setdefault("policy_version", POLICY_VERSION)
    kwargs.setdefault("event_type", EVENT)
    return inquire_decision_m5_pulse(*args, **kwargs)


__all__ = [
    "D3M5PulseVerdict",
    "D3_M5_CONFIDENCE_THRESHOLD",
    "MIN_REQUIRED_BARS",
    "POLICY_VERSION",
    "_compute_series_ema",
    "_parse_d3_pulse_choice",
    "_serialize_bars",
    "_validate_bar_sequence",
    "inquire_d3_m5_pulse",
]
