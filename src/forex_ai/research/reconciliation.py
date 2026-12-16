"""Parity & Stream Reconciliation Engine.
Wing: research | Topic: reconciliation | Updated: 2026-12-16 11:40

Đối chiếu các dòng dữ liệu độc lập:
1. Research Replay
2. Forward Observe Journal (missed_setups_v1)
3. Broker intents (order_intents_v1), không đối chiếu lệnh khớp.

Nguyên tắc bắt buộc:
- TUYỆT ĐỐI KHÔNG CỘNG DỒN returns/PnL của các tài khoản độc lập.
- Giải thích missingness rõ ràng (risk cap, run mode, slippage, data age).
- Không suy số lần gửi broker từ intent ghi trong DB.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping

from forex_ai.journal.db import session

UTC = timezone.utc


class AccountingAggregationError(ValueError):
    """Lỗi khi vi phạm nguyên tắc cấm cộng dồn returns của các tài khoản độc lập."""
    pass


@dataclass(frozen=True)
class CandidateMatch:
    candidate_id: str
    symbol: str
    strategy_id: str
    in_research: bool
    in_observe: bool
    in_broker: bool
    observe_status: str | None = None
    broker_intent_state: str | None = None
    missingness_reason: str | None = None


@dataclass(frozen=True)
class ReconciliationReport:
    """Đối soát Research, Observe Journal và bản ghi intent."""
    timestamp_utc: datetime
    total_research_candidates: int
    total_observe_candidates: int
    total_broker_intents: int
    matched_candidate_count: int
    missingness_breakdown: dict[str, int]
    broker_calls_in_observe: int | None
    accounting_residuals: dict[str, float | None]
    audit_pass: bool | None
    notes: list[str] = field(default_factory=list)


def reconcile_streams(
    *,
    db_path: Path,
    research_candidates: list[dict[str, Any]] | None = None,
    allow_sum_independent_returns: bool = False,
) -> ReconciliationReport:
    """Đối chiếu candidate IDs giữa research, observe journal và broker intents."""
    if allow_sum_independent_returns:
        raise AccountingAggregationError(
            "CẤM CỘNG DỒN PnL hoặc returns của các tài khoản/chiến lược độc lập theo quy tắc Forex-AI AGENTS.md"
        )

    now = datetime.now(UTC)
    research_cands = research_candidates or []
    research_ids = {str(c["candidate_id"]): c for c in research_cands if "candidate_id" in c}

    observe_setups: dict[str, dict[str, Any]] = {}
    broker_candidate_ids: set[str] = set()
    broker_intent_count = 0
    errors: list[str] = []

    if db_path.is_file():
        with session(db_path) as con:
            # 1. Đọc observe candidates từ missed_setups_v1
            try:
                rows_obs = con.execute("SELECT * FROM missed_setups_v1").fetchall()
                for ro in rows_obs:
                    cid = str(ro["candidate_id"])
                    observe_setups[cid] = dict(ro)
            except Exception as exc:
                errors.append(type(exc).__name__)

            # 2. Đọc broker intents từ order_intents_v1
            try:
                rows_brk = con.execute("SELECT candidate_id FROM order_intents_v1").fetchall()
                broker_intent_count = len(rows_brk)
                broker_candidate_ids = {str(row["candidate_id"]) for row in rows_brk}
            except Exception as exc:
                errors.append(type(exc).__name__)

    all_candidate_ids = set(research_ids.keys()) | set(observe_setups.keys()) | broker_candidate_ids
    missingness_counts: dict[str, int] = {}
    matched_count = 0

    for cid in all_candidate_ids:
        in_res = cid in research_ids
        in_obs = cid in observe_setups
        in_brk = cid in broker_candidate_ids

        if in_res and (in_obs or in_brk):
            matched_count += 1

        # Phân tích nguyên nhân thiếu hụt (missingness)
        if in_res and not in_brk:
            reason = "NOT_EXECUTED_IN_BROKER"
            if in_obs:
                reason = observe_setups[cid].get("reason", "NOT_EXECUTED_RUN_MODE")
            missingness_counts[reason] = missingness_counts.get(reason, 0) + 1
        elif in_obs and not in_res:
            missingness_counts["FORWARD_OBSERVE_ONLY"] = missingness_counts.get("FORWARD_OBSERVE_ONLY", 0) + 1
        elif in_brk and not in_res:
            missingness_counts["BROKER_EXECUTION_ONLY"] = missingness_counts.get("BROKER_EXECUTION_ONLY", 0) + 1

    notes = ["Legacy BROKER_EXECUTION_ONLY and NOT_EXECUTED_IN_BROKER labels refer only to intent presence or absence.",
             "NOT_TESTED: broker send coverage and cash accounting are not supplied.",
             "NOT_TESTED: observe-mode attribution requires an intent-level, as-of decision join."]
    if not db_path.is_file():
        notes.append("UNKNOWN: DATABASE_ABSENT")
    if errors:
        notes.append("ERROR: " + ",".join(errors))
    audit_pass = False if errors else None

    return ReconciliationReport(
        timestamp_utc=now,
        total_research_candidates=len(research_ids),
        total_observe_candidates=len(observe_setups),
        total_broker_intents=broker_intent_count,
        matched_candidate_count=matched_count,
        missingness_breakdown=missingness_counts,
        broker_calls_in_observe=None,
        accounting_residuals={"residual_usd": None},
        audit_pass=audit_pass,
        notes=notes,
    )
