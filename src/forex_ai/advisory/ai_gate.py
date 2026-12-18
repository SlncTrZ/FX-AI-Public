"""AI admission gate — H1 regime, D3 confluence and fresh macro bias vetoes.

Wing: advisory | Topic: ai_gate | Updated: 2026-12-18 15:48
"""
from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from pathlib import Path

from forex_ai.advisory.confluence_scoring import ConfluenceDecision
from forex_ai.advisory.regime_router import RegimeDecision, route_candidate


@dataclass(frozen=True)
class AiGateDecision:
    allowed: bool
    risk_multiplier: Decimal
    reason_codes: tuple[str, ...]


def evaluate_ai_admission_gate(
    *,
    strategy_id: str,
    side: str,
    symbol: str,
    regime: RegimeDecision | None,
    confluence: ConfluenceDecision | None,
    evidence_codes: tuple[str, ...] = (),
    macro_bias_direction: str | None = None,
    macro_bias_confidence: float | None = None,
) -> AiGateDecision:
    reasons: list[str] = []
    mult = Decimal(1)
    if regime is not None:
        veto = route_candidate(
            regime,
            strategy_id=strategy_id,
            side=side,
            evidence_codes=evidence_codes,
        )
        if veto is not None:
            reasons.append(veto)
    if confluence is not None:
        if confluence.verdict == "VETO":
            reasons.append("AI_GATE_CONFLUENCE_VETO")
        elif confluence.verdict == "REDUCE":
            mult = min(mult, confluence.multiplier)
    if (
        macro_bias_direction in ("BUY", "SELL")
        and macro_bias_confidence is not None
        and macro_bias_confidence >= 0.75
        and macro_bias_direction != side.upper()
    ):
        reasons.append("AI_GATE_MACRO_BIAS_VETO")
    return AiGateDecision(
        allowed=not reasons,
        risk_multiplier=mult,
        reason_codes=tuple(reasons),
    )


def load_fresh_macro_bias(
    db_path: Path,
    symbol: str,
    now_utc: datetime,
    max_age_minutes: int = 30,
) -> tuple[str | None, float | None]:
    try:
        from forex_ai.macro.two_pass import MacroFlowStore

        flow = MacroFlowStore(db_path).load_active_approved_pass1(
            asset=symbol,
            now_utc=now_utc,
            max_age_minutes=max_age_minutes,
        )
        if flow is None:
            return None, None
        direction = flow.get("direction")
        confidence = flow.get("direction_confidence")
        if direction not in ("BUY", "SELL") or confidence is None:
            return None, None
        return direction, float(confidence)
    except (sqlite3.Error, OSError, ValueError, TypeError):
        return None, None
