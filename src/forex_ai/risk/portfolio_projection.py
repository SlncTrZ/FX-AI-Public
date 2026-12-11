"""Read-only bounded Portfolio Dashboard Projection (WP4.1-4.7, WP4.9).

Combines strategy exposures and external/manual positions into account-wide
budget, symbol concentration, same-side, and correlation group telemetry.
External/manual positions count against account budget without seizing
strategy ownership.
"""
from __future__ import annotations

from collections import defaultdict
from decimal import Decimal
from typing import Any, Iterable, Mapping

from forex_ai.mt5.symbols import normalize_symbol
from forex_ai.risk.portfolio_arbiter import DEFAULT_SYMBOL_CORRELATION_GROUPS

D = Decimal


def build_portfolio_projection(
    *,
    account_budget_total: Decimal,
    strategy_exposures: Iterable[Mapping[str, Any]] = (),
    external_exposures: Iterable[Mapping[str, Any]] = (),
    correlation_groups: Mapping[str, str] | None = None,
    label: str = "LIVE",
) -> dict[str, Any]:
    """Compute bounded read-only portfolio allocation, concentration, and headroom."""
    if label not in ("LIVE", "SIMULATED"):
        raise ValueError("INVALID_PORTFOLIO_LABEL")
    total_cap = D(str(account_budget_total))
    if not total_cap.is_finite() or total_cap <= 0:
        raise ValueError("INVALID_ACCOUNT_BUDGET")

    corr_map = dict(DEFAULT_SYMBOL_CORRELATION_GROUPS)
    if correlation_groups:
        corr_map.update({str(k).upper(): str(v).upper() for k, v in correlation_groups.items()})

    strategy_risk = D("0")
    external_risk = D("0")
    external_count = 0
    strategy_count = 0

    by_strategy: dict[str, Decimal] = defaultdict(lambda: D("0"))
    by_symbol: dict[str, dict[str, Any]] = {}
    by_correlation: dict[str, Decimal] = defaultdict(lambda: D("0"))

    def _add_symbol(raw_sym: str, side: str, risk: Decimal) -> str:
        canon = normalize_symbol(raw_sym)
        entry = by_symbol.setdefault(
            canon, {"canonical_symbol": canon, "buy_risk": D("0"), "sell_risk": D("0"), "total_risk": D("0"), "orders": 0}
        )
        if side == "BUY":
            entry["buy_risk"] += risk
        elif side == "SELL":
            entry["sell_risk"] += risk
        entry["total_risk"] += risk
        entry["orders"] += 1
        grp = corr_map.get(canon, "UNMAPPED")
        by_correlation[grp] += risk
        return canon

    for exp in strategy_exposures:
        risk = max(D("0"), D(str(exp.get("risk_amount", 0))))
        sid = str(exp.get("instance_id") or exp.get("strategy_id") or "unknown")
        side = str(exp.get("side") or "").upper()
        sym = str(exp.get("symbol") or "")
        strategy_risk += risk
        strategy_count += 1
        by_strategy[sid] += risk
        if sym:
            _add_symbol(sym, side, risk)

    for ext in external_exposures:
        risk = max(D("0"), D(str(ext.get("risk_amount", 0))))
        side = str(ext.get("side") or "").upper()
        sym = str(ext.get("symbol") or "")
        external_risk += risk
        external_count += 1
        if sym:
            _add_symbol(sym, side, risk)

    used = strategy_risk + external_risk
    remaining = max(D("0"), total_cap - used)

    return {
        "label": label,
        "account_budget_total": float(total_cap),
        "account_budget_used": float(used),
        "account_budget_remaining": float(remaining),
        "strategy_exposure_risk": float(strategy_risk),
        "strategy_order_count": strategy_count,
        "external_exposure_risk": float(external_risk),
        "external_position_count": external_count,
        "external_ownership": "EXTERNAL_UNMANAGED",
        "by_strategy": {k: float(v) for k, v in sorted(by_strategy.items())},
        "by_symbol": {
            k: {
                "canonical_symbol": v["canonical_symbol"],
                "buy_risk": float(v["buy_risk"]),
                "sell_risk": float(v["sell_risk"]),
                "total_risk": float(v["total_risk"]),
                "orders": v["orders"],
            }
            for k, v in sorted(by_symbol.items())
        },
        "by_correlation_group": {k: float(v) for k, v in sorted(by_correlation.items())},
    }
