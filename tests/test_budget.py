from forex_ai.intelligence.budget import get_budget_status
from forex_ai.journal.db import initialize, log_audit_event
from forex_ai.journal.repository import insert_llm_decision


def test_budget_counts_success_and_failed_paid_calls(tmp_path):
    db = tmp_path / "budget.db"
    initialize(db)
    cfg = {"invocation": {"max_calls_per_day": 10, "max_cost_usd_per_day": 1.0}}

    insert_llm_decision(
        db,
        symbol="EURUSDc",
        mode="SHADOW",
        model="deepseek-v4-flash",
        prompt_version="reviewer-v1",
        decision={"action": "NO_TRADE", "confidence": 0.5, "thesis": "x", "risk_flags": []},
        usage={"api_cost_usd": 0.01},
    )
    log_audit_event(
        db,
        event_type="LLM_ERROR",
        source="llm",
        symbol="EURUSDc",
        payload={"usage": {"api_cost_usd": 0.02}, "error": "incomplete"},
    )

    status = get_budget_status(db, cfg)
    assert status.calls_today == 2
    assert abs(status.cost_today_usd - 0.03) < 1e-12
    assert status.allowed is True


def test_unlimited_ai_budget_tracks_costs_without_capping(tmp_path):
    from forex_ai.advisory.provider import BudgetPolicy, BudgetState

    db = tmp_path / "unlimited_budget.db"
    initialize(db)
    insert_llm_decision(
        db,
        symbol="EURUSDc",
        mode="SHADOW",
        model="deepseek-v4-flash",
        prompt_version="reviewer-v1",
        decision={"action": "NO_TRADE", "confidence": 0.5, "thesis": "x", "risk_flags": []},
        usage={"api_cost_usd": 0.75},
    )
    unbounded = get_budget_status(db, {"invocation": {
        "max_calls_per_day": None, "max_cost_usd_per_day": None,
    }})
    assert unbounded.allowed is True
    assert unbounded.reason is None
    assert unbounded.max_calls_per_day is None
    assert unbounded.max_cost_usd_per_day is None
    assert unbounded.calls_today == 1
    assert abs(unbounded.cost_today_usd - 0.75) < 1e-12
    assert get_budget_status(db, {"invocation": {}}).allowed is True
    assert get_budget_status(db, {"invocation": {
        "max_calls_per_day": 1, "max_cost_usd_per_day": None,
    }}).reason == "MAX_CALLS_PER_DAY"
    assert get_budget_status(db, {"invocation": {
        "max_calls_per_day": None, "max_cost_usd_per_day": 0.5,
    }}).reason == "MAX_COST_PER_DAY"

    spent = BudgetState(calls=5000, tokens=3000000, cost=150.0)
    assert spent.can_consume(BudgetPolicy(None, None, None),
                             calls=1, tokens=8000, cost=2.0)
    assert not spent.can_consume(BudgetPolicy(5000, None, None),
                                 calls=1, tokens=0, cost=0.0)
    assert not spent.can_consume(BudgetPolicy(None, 3000000, None),
                                 calls=1, tokens=1, cost=0.0)
    assert not spent.can_consume(BudgetPolicy(None, None, 150.0),
                                 calls=1, tokens=0, cost=0.01)
