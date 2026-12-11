"""Shim re-exporting from forex_ai.market.signal_wall_decision for backward compatibility."""
from __future__ import annotations

import functools
from forex_ai.market.signal_wall_decision import (
    D3_EVENT as EVENT,
    D3_POLICY as POLICY,
    EVENT_KEYS,
    VALID_CHOICES,
    _parse,
    evidence_packet,
)
from forex_ai.market import signal_wall_decision as _swd

observe_review = functools.partial(_swd.observe_review, policy=POLICY, event_type=EVENT)

__all__ = [
    "EVENT",
    "EVENT_KEYS",
    "POLICY",
    "VALID_CHOICES",
    "_parse",
    "evidence_packet",
    "observe_review",
]
