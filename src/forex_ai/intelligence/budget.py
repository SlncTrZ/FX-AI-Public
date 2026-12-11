from __future__ import annotations

from dataclasses import dataclass
from math import isfinite
from datetime import datetime, timezone
from typing import Any

from forex_ai.journal.db import connect


@dataclass(frozen=True)
class BudgetStatus:
    allowed: bool
    calls_today: int
    cost_today_usd: float
    max_calls_per_day: int | None
    max_cost_usd_per_day: float | None
    reason: str | None = None


def get_budget_status(db_path, llm_config: dict[str, Any]) -> BudgetStatus:
    invocation = llm_config.get("invocation", {})
    raw_calls = invocation.get("max_calls_per_day")
    raw_cost = invocation.get("max_cost_usd_per_day")
    # None / absent means unlimited. Consumption remains journaled.
    max_calls = None if raw_calls is None else int(raw_calls)
    max_cost = None if raw_cost is None else float(raw_cost)
    if max_calls is not None and max_calls < 1:
        raise ValueError("INVALID_AI_CALLS_BUDGET")
    if max_cost is not None and (not isfinite(max_cost) or max_cost <= 0):
        raise ValueError("INVALID_AI_COST_BUDGET")
    day_prefix = datetime.now(timezone.utc).date().isoformat() + "%"
    with connect(db_path) as con:
        decision_row = con.execute(
            """SELECT count(*) AS calls, COALESCE(sum(api_cost_usd),0) AS cost
               FROM llm_decisions WHERE timestamp LIKE ? AND model LIKE 'deepseek-%'""",
            (day_prefix,),
        ).fetchone()
        error_row = con.execute(
            """SELECT count(*) AS calls,
                      COALESCE(sum(CAST(json_extract(payload_json,'$.usage.api_cost_usd') AS REAL)),0) AS cost
               FROM audit_events
               WHERE event_type='LLM_ERROR' AND timestamp_utc LIKE ?""",
            (day_prefix,),
        ).fetchone()
    calls = int(decision_row["calls"]) + int(error_row["calls"])
    cost = float(decision_row["cost"]) + float(error_row["cost"])
    reason = None
    if max_calls is not None and calls >= max_calls:
        reason = "MAX_CALLS_PER_DAY"
    elif max_cost is not None and cost >= max_cost:
        reason = "MAX_COST_PER_DAY"
    return BudgetStatus(
        allowed=reason is None,
        calls_today=calls,
        cost_today_usd=cost,
        max_calls_per_day=max_calls,
        max_cost_usd_per_day=max_cost,
        reason=reason,
    )
