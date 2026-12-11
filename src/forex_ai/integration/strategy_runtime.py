"""Typed runtime context for package evaluators.

Wing: code | Topic: decision_engine | Updated: 2026-11-25 14:40

Every configured strategy is a self-contained Strategy Package: the registered
plugin owns its evaluator, typed parameters and geometry. There is no built-in
adapter table and no strategy-ID branch here, so a package always receives the
same explicit runtime context (journal, account, contract, profit calculator)
inside an immutable market snapshot. Decision identity and market scope are
still enforced by ``forex_ai.strategy.scope``.
"""
from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Any, Callable, Mapping

from forex_ai.mt5.contracts import AccountSnapshot, SymbolContract
from forex_ai.strategy.contracts import DecisionEvidence, MarketSnapshot, StrategyResult
from forex_ai.strategy.scope import market_scope_reason, candidate_scope_reason


@dataclass(frozen=True)
class StrategyRuntimeContext:
    db_path: Path
    account: AccountSnapshot
    contract: SymbolContract
    calc_profit: Callable[[str, str, Decimal, Decimal, Decimal], Decimal]


@dataclass(frozen=True)
class RuntimeEvaluation:
    result: StrategyResult
    basket_id: str | None = None


def runtime_context_values(context: StrategyRuntimeContext) -> Mapping[str, Any]:
    """Runtime values a package may read from ``MarketSnapshot.context``.

    Params:
        context: journal/account/contract/profit context of this evaluation.
    Returns:
        Mapping injected into the market snapshot handed to the package.
    """
    return {
        "db_path": context.db_path,
        "account": context.account,
        "contract": context.contract,
        "calc_profit": context.calc_profit,
    }


def evaluate_with_context(binding: Any, market: MarketSnapshot, now: datetime,
                          context: StrategyRuntimeContext) -> RuntimeEvaluation:
    """Evaluate one package binding against the exact market snapshot.

    The snapshot is enriched with the runtime context only; decision identity
    (``decision_fingerprint``) excludes context, so candidate scope checks are
    unaffected. No adapter selection is performed anywhere: the plugin is the
    only evaluator authority.
    """
    reason = market_scope_reason(binding.config, market)
    if reason:
        return RuntimeEvaluation(StrategyResult.no_setup(reason))
    # This is a new-entry boundary shared by every package evaluator.
    session_spec = binding.config.parameters.get("session")
    if session_spec is not None:
        from forex_ai.strategy.v3.session import is_session_open
        allowed, evidence = is_session_open(now, session_spec, market.symbol)
        if not allowed:
            reason = evidence["reason"]
            result = StrategyResult(None, None,
                DecisionEvidence((reason,), {"session": evidence}), (reason,))
            return RuntimeEvaluation(result)
    snapshot = replace(market, context={**market.context, **runtime_context_values(context)})
    evaluation = RuntimeEvaluation(binding.evaluate(snapshot, binding.config, now))
    if evaluation.result.candidate is not None:
        reason = candidate_scope_reason(binding.config, evaluation.result.candidate, market)
        if reason:
            return RuntimeEvaluation(StrategyResult.no_setup(reason))
    return evaluation
