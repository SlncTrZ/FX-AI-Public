"""Normalize provider-reported counters without estimating missing measurements.

Wing: advisory | Topic: provider_usage | Updated: 2026-12-03 17:52
"""
from __future__ import annotations

from typing import Any


def measured_usage(raw: dict[str, Any], *, source: str = 'PROVIDER_UNREPORTED') -> dict[str, Any]:
    def count(value: Any) -> int | None:
        return value if type(value) is int and 0 <= value <= 2**53 - 1 else None

    raw_cost = raw.get('cost_usd')
    cost = (float(raw_cost) if isinstance(raw_cost, (int, float)) and not isinstance(raw_cost, bool)
            and 0 <= raw_cost <= 2**53 - 1 else None)
    input_tokens = count(raw.get('input_tokens'))
    output_tokens = count(raw.get('output_tokens'))
    if source == 'PROVIDER_UNREPORTED' and any(v is not None for v in (input_tokens, output_tokens, cost)):
        source = 'PROVIDER_REPORTED'
    return {'input_tokens': input_tokens, 'output_tokens': output_tokens, 'cost_usd': cost, 'usage_source': source}


def provider_usage(raw: dict[str, Any], *, protocol: str) -> dict[str, Any]:
    usage = raw.get('usage')
    fields = usage if isinstance(usage, dict) else {}
    return measured_usage({
        'input_tokens': (raw.get('prompt_eval_count') if protocol == 'ollama_chat'
                         else fields.get('input_tokens', fields.get('prompt_tokens'))),
        'output_tokens': (raw.get('eval_count') if protocol == 'ollama_chat'
                          else fields.get('output_tokens', fields.get('completion_tokens'))),
        'cost_usd': fields.get('cost_usd', raw.get('cost_usd')),
    })
