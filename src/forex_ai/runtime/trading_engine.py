from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Callable

from forex_ai.config import RuntimeConfig, load_execution_enabled, load_risk_profile
from forex_ai.integration.engine import DecisionOrchestrator, production_strategy_bindings
from forex_ai.integration.execution import GuardedExecutionService
from forex_ai.journal.db import initialize
from forex_ai.strategy.config import StrategyConfigSnapshot, load_strategy_snapshot


@dataclass(frozen=True)
class IntegrationServices:
    decisions: DecisionOrchestrator
    execution: GuardedExecutionService


def build_integration_services(
    cfg: RuntimeConfig,
    *,
    identity_guard: Callable[[], None] | None = None,
    strategy_snapshot: StrategyConfigSnapshot | Callable[[], StrategyConfigSnapshot] | None = None,
) -> IntegrationServices:
    """Build the production-v1 integration graph without arming execution.

    Database initialization is additive/idempotent. The execution service reads
    the persistent arming/kill-switch state immediately before broker preflight
    and send; merely building this graph can never arm trading.
    """
    initialize(cfg.db_path)
    profile = load_risk_profile()
    execution_enabled = load_execution_enabled()
    provider = strategy_snapshot or (lambda: load_strategy_snapshot(allow_last_good=False))
    snapshot = provider() if callable(provider) else provider
    return IntegrationServices(
        decisions=DecisionOrchestrator(db_path=cfg.db_path, risk_profile=profile,
                                       risk_profile_for_symbol=lambda symbol, canonical_symbol=None: load_risk_profile(symbol=symbol, canonical_symbol=canonical_symbol),
                                       strategies=production_strategy_bindings(snapshot),
                                       inactive_shadow_configs=tuple(
                                           record.spec.config
                                           for record in snapshot.inactive_instances.values()),
                                       initial_sizing_headroom=Decimal("0.90")),
        execution=GuardedExecutionService(
            db_path=cfg.db_path,
            execution_enabled=execution_enabled,
            identity_guard=identity_guard,
            strategy_snapshot=provider,
        ),
    )
