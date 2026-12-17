"""Offline, single-decision Steward counterfactual. Never authorizes activation.

Inputs are risk-eligible proposals before agreement bonus and Steward effects.
Both branches start with identical pending/open exposure. This is a local
selection comparison, not a chronological multi-decision strategy backtest.
"""
from dataclasses import dataclass, replace
from datetime import datetime
from decimal import Decimal

from forex_ai.mt5.symbols import normalize_symbol
from forex_ai.risk.candidate_priority import (
    AGREEMENT_BONUS,
    CONFLICT_MARGIN,
    MAX_STEWARD_DELTA,
    SCORE_RESOLUTION,
    arbitration_score,
)
from forex_ai.risk.portfolio_arbiter import (
    ActivePortfolioExposure,
    PortfolioArbiter,
    PortfolioArbiterPolicy,
    PortfolioCandidate,
)
from forex_ai.strategy.contracts import fingerprint


@dataclass(frozen=True)
class MaturedOutcome:
    source: str
    actor: str
    known_at: datetime
    net_after_costs: Decimal
    currency: str
    executable: bool


def compare_steward_selection(
    candidates: tuple[PortfolioCandidate, ...],
    exposures: tuple[ActivePortfolioExposure, ...],
    policy: PortfolioArbiterPolicy,
    *,
    decision_at: datetime,
    as_of: datetime,
    deltas: dict[str, Decimal],
    demoted: frozenset[str],
    outcomes: dict[str, MaturedOutcome],
) -> dict:
    """Replay the exact portfolio arbiter twice; only match like-for-like net outcomes."""
    if (decision_at.utcoffset() is None or as_of.utcoffset() is None or as_of < decision_at
            or any(c.generated_at_utc > decision_at for c in candidates)):
        raise ValueError("INVALID_DECISION_CLOCK")
    if len({normalize_symbol(c.symbol, symbol_aliases=policy.symbol_aliases) for c in candidates}) > 1:
        raise ValueError("MIXED_SYMBOL_DECISION")
    ids = {c.candidate_id for c in candidates}
    if len(ids) != len(candidates) or len({e.exposure_id for e in exposures}) != len(exposures):
        raise ValueError("DUPLICATE_RECEIPT")
    if not (set(deltas) | demoted | set(outcomes)) <= ids:
        raise ValueError("UNKNOWN_CANDIDATE")
    if any(not d.is_finite() or abs(d) > MAX_STEWARD_DELTA for d in deltas.values()):
        raise ValueError("INVALID_PRIORITY_DELTA")

    arbiter = PortfolioArbiter(policy)

    def branch(with_steward):
        pool = [c for c in candidates if not with_steward or c.candidate_id not in demoted]
        support = {side: {c.strategy_id for c in pool if c.side == side
                          and (c.expires_at_utc is None or c.expires_at_utc > decision_at)}
                   for side in ("BUY", "SELL")}
        ranked = []
        for candidate in pool:
            delta = deltas.get(candidate.candidate_id, Decimal(0)) if with_steward else Decimal(0)
            score = (candidate.score + delta).quantize(SCORE_RESOLUTION)
            if len(support[candidate.side]) >= 2:
                score += AGREEMENT_BONUS
            ranked.append(replace(candidate, score=score))
        originals = {c.candidate_id: c.score for c in ranked}
        ranked = [replace(c, score=arbitration_score(c.score, c.decision_timeframe)) for c in ranked]
        result = arbiter.arbitrate(ranked, existing_exposures=exposures, now_utc=decision_at)
        if all(support.values()):
            assets = {normalize_symbol(c.symbol, symbol_aliases=policy.symbol_aliases) for c in pool}
            if not any(normalize_symbol(e.symbol, symbol_aliases=policy.symbol_aliases) in assets
                       for e in exposures):
                leaders = []
                for side in ("BUY", "SELL"):
                    single = arbiter.arbitrate([c for c in ranked if c.side == side],
                                               existing_exposures=exposures, now_utc=decision_at)
                    if single.admitted:
                        leaders.append(originals[single.admitted[0].candidate_id])
                if len(leaders) == 2 and abs(leaders[0] - leaders[1]) <= CONFLICT_MARGIN:
                    held = tuple(replace(d, admitted=False, reason_codes=("CONFLICT_STAND_ASIDE", *d.reason_codes))
                                 for d in result.decisions)
                    empty = arbiter.arbitrate((), existing_exposures=exposures, now_utc=decision_at)
                    return replace(empty, decisions=held, rejected=held, batch_fingerprint=fingerprint({
                        "policy": "CONFLICT_STAND_ASIDE", "provisional_batch": result.batch_fingerprint,
                    }))
        return result

    before, after = branch(False), branch(True)
    baseline = {r.candidate_id for r in before.admitted}
    advised = {r.candidate_id for r in after.admitted}
    changed = baseline ^ advised
    reason = "CHANGED_SELECTION" if changed else "SAME_SELECTION"
    if not changed and not baseline:
        reason = ("FULL_SLOT" if before.rejected and all(
            "MAX_ACTIVE_ORDERS" in r.reason_codes for r in before.rejected
        ) else "NO_ADMISSION")
    report = {
        "scope": "PAIRED_DECISION_ONLY", "activation_allowed": False,
        "reason": reason, "baseline": sorted(baseline), "steward": sorted(advised),
        "added": sorted(advised - baseline), "removed": sorted(baseline - advised),
        "baseline_hash": before.batch_fingerprint, "steward_hash": after.batch_fingerprint,
        "baseline_rejections": {r.candidate_id: r.reason_codes for r in before.rejected},
        "steward_rejections": {r.candidate_id: r.reason_codes for r in after.rejected},
        "demoted": sorted(demoted), "net_delta": None,
        "evidence": "INSUFFICIENT" if changed else "NO_CHANGE",
    }
    if not changed or not changed <= outcomes.keys():
        return report
    rows = [outcomes[k] for k in changed]
    if any(
        row.known_at.utcoffset() is None or not decision_at < row.known_at <= as_of
        or row.source not in {"REAL", "SHADOW"} or row.actor != "BOT_ONLY"
        or row.executable is not True or not row.net_after_costs.is_finite()
        or not row.currency.strip()
        for row in rows
    ) or len({(row.source, row.currency) for row in rows}) != 1:
        return report
    delta = sum((outcomes[k].net_after_costs if k in advised else -outcomes[k].net_after_costs)
                for k in sorted(changed))
    return {**report, "net_delta": str(delta), "currency": rows[0].currency,
            "evidence": rows[0].source, "effect": "GAIN" if delta > 0 else "LOSS" if delta < 0 else "FLAT"}
