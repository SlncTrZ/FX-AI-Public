"""Offline Steward paired counterfactuals. Never authorizes activation.

Inputs are risk-eligible proposals before agreement bonus and Steward effects.
Both branches start with identical pending/open exposure. Both single-decision
and pinned chronological same-state comparisons are local selection
counterfactuals, not path PnL or simulated fills.
"""
from collections import Counter
from dataclasses import dataclass, field, replace
from datetime import datetime
from decimal import Decimal
from typing import Mapping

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


@dataclass(frozen=True)
class PinnedExposure:
    exposure: ActivePortfolioExposure
    state: str = "OPEN"
    expires_at_utc: datetime | None = None


@dataclass(frozen=True)
class PinnedSnapshot:
    decision_id: str
    revision: str
    account_id: str
    policy: PortfolioArbiterPolicy
    decision_at: datetime
    candidates: tuple[PortfolioCandidate, ...]
    exposures: tuple[PinnedExposure, ...] = ()
    deltas: Mapping[str, Decimal] = field(default_factory=dict)
    demoted: frozenset[str] = frozenset()
    outcomes: Mapping[str, MaturedOutcome] = field(default_factory=dict)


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


def compare_steward_chronology(
    snapshots: tuple[PinnedSnapshot, ...],
    *,
    as_of: datetime,
) -> dict:
    """Replay pinned ordered same-state snapshots via compare_steward_selection.

    Exposure TTL is re-evaluated at each step and admitted candidates are never
    carried forward as simulated fills. Results are same-state selection deltas,
    not path PnL.
    """
    if not snapshots:
        raise ValueError("EMPTY_REPLAY")
    if as_of.utcoffset() is None:
        raise ValueError("INVALID_DECISION_CLOCK")
    first = snapshots[0]
    if not isinstance(first.revision, str) or not first.revision.strip():
        raise ValueError("MISSING_REVISION")
    if not isinstance(first.account_id, str) or not first.account_id.strip():
        raise ValueError("MISSING_ACCOUNT")
    seen_decisions: set[str] = set()
    seen_candidates: set[str] = set()
    previous_at: datetime | None = None
    denial_counts = {"baseline": Counter(), "steward": Counter()}
    changed_winners, missed_slots, added_selections = [], [], []
    lost_slots, gained_slots, no_ops, insufficient = [], [], [], []
    matured: dict[str, dict[str, Decimal]] = {}
    steps = []

    for snapshot in snapshots:
        if not isinstance(snapshot.decision_id, str) or not snapshot.decision_id.strip():
            raise ValueError("MISSING_DECISION_ID")
        if snapshot.decision_id in seen_decisions:
            raise ValueError("DUPLICATE_DECISION_ID")
        seen_decisions.add(snapshot.decision_id)
        if snapshot.revision != first.revision:
            raise ValueError("REVISION_MISMATCH")
        if snapshot.account_id != first.account_id:
            raise ValueError("ACCOUNT_MISMATCH")
        if snapshot.policy != first.policy:
            raise ValueError("POLICY_MISMATCH")
        if snapshot.decision_at.utcoffset() is None or as_of < snapshot.decision_at:
            raise ValueError("INVALID_DECISION_CLOCK")
        if previous_at is not None and snapshot.decision_at <= previous_at:
            raise ValueError("INVALID_DECISION_CLOCK")
        previous_at = snapshot.decision_at

        candidate_ids = [c.candidate_id for c in snapshot.candidates]
        if len(set(candidate_ids)) != len(candidate_ids):
            raise ValueError("DUPLICATE_CANDIDATE_ID")
        for candidate_id in candidate_ids:
            if candidate_id in seen_candidates:
                raise ValueError("DUPLICATE_CANDIDATE_ID")
            seen_candidates.add(candidate_id)

        exposure_ids = [item.exposure.exposure_id for item in snapshot.exposures]
        if len(set(exposure_ids)) != len(exposure_ids):
            raise ValueError("DUPLICATE_RECEIPT")
        active, active_ids, expired = [], [], []
        for item in snapshot.exposures:
            if item.state not in {"PENDING", "OPEN"}:
                raise ValueError("INVALID_EXPOSURE_STATE")
            expiry = item.expires_at_utc
            if expiry is not None and expiry.utcoffset() is None:
                raise ValueError("INVALID_EXPOSURE_TTL")
            if (item.state == "PENDING" and expiry is not None
                    and expiry <= snapshot.decision_at):
                expired.append(item.exposure.exposure_id)
            else:
                active.append(item.exposure)
                active_ids.append(item.exposure.exposure_id)

        report = compare_steward_selection(
            snapshot.candidates, tuple(active), snapshot.policy,
            decision_at=snapshot.decision_at, as_of=as_of,
            deltas=dict(snapshot.deltas), demoted=frozenset(snapshot.demoted),
            outcomes=dict(snapshot.outcomes),
        )
        removed, added = report["removed"], report["added"]
        lost = max(len(removed) - len(added), 0)
        gained = max(len(added) - len(removed), 0)
        replacements = min(len(removed), len(added))
        steps.append({
            "decision_id": snapshot.decision_id,
            "decision_at": snapshot.decision_at.isoformat(),
            "active_exposures": sorted(active_ids),
            "expired_exposures": sorted(expired),
            "lost": lost,
            "gained": gained,
            "replacements": replacements,
            **report,
        })
        for side in ("baseline", "steward"):
            denial_counts[side].update(
                code for codes in report[f"{side}_rejections"].values() for code in codes
            )
        if not removed and not added:
            no_ops.append({"decision_id": snapshot.decision_id, "reason": report["reason"]})
        else:
            detail = {
                "decision_id": snapshot.decision_id, "baseline": report["baseline"],
                "steward": report["steward"], "removed": removed, "added": added,
                "lost": lost, "gained": gained, "replacements": replacements,
            }
            if replacements:
                changed_winners.append(detail)
            if lost:
                lost_slots.append(detail)
            if gained:
                gained_slots.append(detail)
            if report["baseline"] and not report["steward"]:
                missed_slots.append({
                    "decision_id": snapshot.decision_id, "baseline": report["baseline"],
                })
            elif not report["baseline"] and report["steward"]:
                added_selections.append({
                    "decision_id": snapshot.decision_id, "steward": report["steward"],
                })
        if report["evidence"] == "INSUFFICIENT":
            insufficient.append(snapshot.decision_id)
        if report["net_delta"] is not None:
            currencies = matured.setdefault(report["evidence"], {})
            currency = report["currency"]
            currencies[currency] = (
                currencies.get(currency, Decimal(0)) + Decimal(report["net_delta"])
            )

    matured_out = {
        source: {currency: str(total) for currency, total in sorted(currencies.items())}
        for source, currencies in sorted(matured.items())
    }
    buckets = [
        (source, currency, total)
        for source, currencies in matured.items()
        for currency, total in currencies.items()
    ]
    matured_complete = not insufficient
    if matured_complete and len(buckets) == 1:
        source, currency, total = buckets[0]
        net_delta = str(total)
        effect = "GAIN" if total > 0 else "LOSS" if total < 0 else "FLAT"
    else:
        source = currency = net_delta = effect = None
        if not matured_complete:
            source = "INSUFFICIENT"
        elif buckets:
            source = "MIXED"
        else:
            source = "NO_CHANGE"
    return {
        "scope": "PAIRED_CHRONOLOGICAL_SAME_STATE",
        "same_state_not_path_pnl": True,
        "path_pnl": None,
        "simulated_fills": False,
        "activation_allowed": False,
        "revision": first.revision,
        "account_fingerprint": fingerprint({"account_id": first.account_id}),
        "as_of": as_of.isoformat(),
        "steps": steps,
        "changed_winners": changed_winners,
        "lost_slots": lost_slots,
        "gained_slots": gained_slots,
        "missed_slots": missed_slots,
        "added_selections": added_selections,
        "no_ops": no_ops,
        "denials": {
            side: dict(sorted(counts.items())) for side, counts in denial_counts.items()
        },
        "matured_net": matured_out,
        "matured_complete": matured_complete,
        "net_delta": net_delta,
        "currency": currency,
        "evidence": source,
        "effect": effect,
        "insufficient": insufficient,
    }
