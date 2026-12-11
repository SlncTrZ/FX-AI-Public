"""Per-instance Strategy History Planner â€” bounded conservative warm-up requirements.

Wing: strategy | Topic: history-planner | Updated: 2026-11-25 13:54

Requirements are declarative: a verified Strategy Package owns
``history_requirements(typed_parameters)``. There is no strategy-ID table here.
A config without a package binding (library-level fixture) is planned generically
from its own parameters so the planner still fails closed on missing timeframes.
"""
from __future__ import annotations

from typing import Iterable

from forex_ai.strategy.config import StrategyConfigSnapshot, VALID_TIMEFRAMES
from forex_ai.strategy.contracts import StrategyConfig


def compute_instance_requirements(config: StrategyConfig) -> dict[str, int]:
    """Compute minimum closed-bar requirements per timeframe for one instance."""
    if config.package_fingerprint is not None:
        from forex_ai.strategy.config import PROJECT_ROOT
        from forex_ai.strategy.v3.registry import REGISTRY

        REGISTRY.ensure_loaded(PROJECT_ROOT)
        package = REGISTRY.bound_package(config)
        typed = package.validate_original(config.parameters)
        reqs = package.plugin().history_requirements(typed)
        decision_timeframe = config.parameters.get("decision_timeframe")
        if (not isinstance(reqs, dict) or decision_timeframe not in reqs
                or any(tf not in VALID_TIMEFRAMES or type(count) is not int or count < 1
                       for tf, count in reqs.items())):
            raise ValueError("PACKAGE_HISTORY_REQUIREMENTS_INVALID")
        return dict(reqs)
    return _provisional_requirements(config.parameters)


def _provisional_requirements(parameters: dict) -> dict[str, int]:
    """Generic parameter-derived plan for a config without a verified package binding."""
    p = parameters
    decision_timeframe = p.get("decision_timeframe")
    if decision_timeframe not in VALID_TIMEFRAMES:
        raise ValueError("decision_timeframe is required for history planning")
    period_candidates = [
        int(val)
        for k, val in p.items()
        if isinstance(val, (int, float))
        and not isinstance(val, bool)
        and (k.endswith("_period") or k.endswith("_bars"))
        and not k.startswith("h1_")
        and not k.startswith("h4_")
    ]
    left_right = int(p.get("left_bars", 0)) + int(p.get("right_bars", 0))
    if left_right > 0:
        period_candidates.append(left_right + 10)
    decision_bars = max([60, *(c + 30 for c in period_candidates)])
    reqs: dict[str, int] = {str(decision_timeframe): decision_bars}

    if bool(p.get("require_h1_trend", False)):
        fast_p = int(p.get("h1_ema_fast_period", 20))
        slow_p = int(p.get("h1_ema_slow_period", 50))
        adx_p = int(p.get("h1_adx_period", 14)) * 2
        bias_timeframe = str(p.get("bias_timeframe", "H1"))
        if bias_timeframe not in VALID_TIMEFRAMES:
            raise ValueError("bias_timeframe is invalid for history planning")
        reqs[bias_timeframe] = max(reqs.get(bias_timeframe, 0), max(55, fast_p, slow_p, adx_p) + 20)
    return reqs


def compute_history_requirements(
    source: StrategyConfigSnapshot | Iterable[StrategyConfig],
    *,
    only_active: bool = False,
) -> dict[str, int]:
    """Aggregate conservative bar warm-up requirements across configured instances."""
    if isinstance(source, StrategyConfigSnapshot):
        configs = [
            spec.config
            for spec in source.strategies.values()
            if not only_active or spec.can_trade
        ]
    else:
        configs = list(source)

    merged: dict[str, int] = {}
    for cfg in configs:
        inst_reqs = compute_instance_requirements(cfg)
        for tf, count in inst_reqs.items():
            merged[tf] = max(merged.get(tf, 0), count)
    if isinstance(source, StrategyConfigSnapshot) and not only_active:
        # Frozen SHADOW origins need their decision bars for reduce-only replay,
        # not evaluator warmup calls. Keep a bounded replay window.
        for record in source.inactive_instances.values():
            tf = str(record.spec.config.parameters["decision_timeframe"])
            merged[tf] = max(merged.get(tf, 0), 261)
    return merged
