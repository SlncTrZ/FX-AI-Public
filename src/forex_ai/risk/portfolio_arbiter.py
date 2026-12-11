"""Deterministic Batch Portfolio Arbitration (P6a).
Wing: risk | Topic: portfolio_arbiter | Updated: 2026-11-10 11:58

Provides permutation-invariant batch admission with:
- Stable SHA-256 opportunity_id over canonical normalized opportunity identity.
- Strict total ordering across any input permutation (no unstable ties).
- Explicit acyclic symbol and strategy alias normalization (never guessing unknown suffixes).
- Duplicate opportunity deduplication independent of input order.
- Same-side and opposite-side conflict resolution across existing + admitted exposures.
- Account, strategy, basket, and correlation-group order/risk quotas.
- Fail-closed and conservative worst-case policies for unknown correlation groups.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal
from enum import StrEnum
from types import MappingProxyType
from typing import Any, Mapping, Sequence

from forex_ai.mt5.symbols import DEFAULT_SYMBOL_ALIASES, normalize_symbol

D = Decimal
UTC = timezone.utc
UNKNOWN_CONSERVATIVE_GROUP = "__UNKNOWN_CONSERVATIVE__"

DEFAULT_SYMBOL_CORRELATION_GROUPS: Mapping[str, str] = MappingProxyType({
    "EURUSD": "USD_MAJOR",
    "GBPUSD": "USD_MAJOR",
    "USDJPY": "USD_JPY",
    "XAUUSD": "METALS_USD",
    "BTCUSD": "CRYPTO_USD",
})


class UnknownCorrelationPolicy(StrEnum):
    """Policy when a symbol/candidate lacks a known correlation group."""

    FAIL_CLOSED = "FAIL_CLOSED"
    CONSERVATIVE = "CONSERVATIVE"


class SameSideConflictPolicy(StrEnum):
    """Policy for multiple same-side exposures on the same canonical symbol."""

    REJECT = "REJECT"
    ALLOW_WITHIN_BASKET = "ALLOW_WITHIN_BASKET"


def _clean_decimal_str(value: Decimal) -> str:
    d = D(str(value))
    if not d.is_finite():
        raise ValueError("decimal value must be finite")
    norm = d.normalize()
    text = format(norm, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return "0" if text in {"", "-0"} else text


def _canonical_json(payload: Any) -> str:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        raise ValueError("timestamp must be timezone-aware")
    return dt.astimezone(UTC)


def normalize_strategy_id(
    strategy_id: str,
    *,
    strategy_aliases: Mapping[str, str] | None = None,
    use_defaults: bool = True,
) -> str:
    """Resolve caller-supplied strategy aliases acyclically.

    ``use_defaults`` is accepted for call-site compatibility but no built-in
    alias table exists: a strategy identity is the configured package id.
    """
    raw = str(strategy_id or "").strip()
    if not raw:
        raise ValueError("STRATEGY_ID_REQUIRED")

    # No built-in alias table: only caller-supplied aliases are resolved, so the
    # canonical identity is always the configured package identity.
    merged: dict[str, str] = {}
    if strategy_aliases:
        for k, v in strategy_aliases.items():
            key = str(k or "").strip()
            val = str(v or "").strip()
            if not key or not val:
                raise ValueError("INVALID_STRATEGY_ALIAS_ENTRY")
            merged[key] = val

    seen: set[str] = set()
    cur = raw
    while cur in merged and merged[cur] != cur:
        if cur in seen:
            raise ValueError(f"STRATEGY_ALIAS_CYCLE:{raw}")
        seen.add(cur)
        cur = merged[cur]
    return cur


def compute_opportunity_id(
    *,
    canonical_strategy_id: str,
    resolved_instance_id: str,
    canonical_symbol: str,
    side: str,
    decision_timeframe: str,
    bar_anchor_utc: datetime,
    sub_opportunity_key: str | None = None,
) -> str:
    """Compute a stable 64-char SHA-256 opportunity_id over canonical normalized identity.

    Updated: 2026-11-10 11:58
    """
    payload: dict[str, Any] = {
        "schema": "opportunity_v1",
        "strategy_id": canonical_strategy_id,
        "instance_id": resolved_instance_id,
        "symbol": canonical_symbol,
        "side": side,
        "decision_timeframe": decision_timeframe.strip().upper(),
        "bar_anchor_utc": _utc(bar_anchor_utc).isoformat(timespec="microseconds"),
    }
    if sub_opportunity_key:
        payload["sub_opportunity_key"] = str(sub_opportunity_key)
    return hashlib.sha256(_canonical_json(payload).encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class ActivePortfolioExposure:
    """Existing open or pending/inflight portfolio exposure considered during arbitration.

    Updated: 2026-11-10 11:58
    """

    exposure_id: str
    symbol: str
    side: str
    risk_amount: Decimal
    strategy_id: str | None = None
    instance_id: str | None = None
    correlation_group: str | None = None
    basket_id: str | None = None

    def __post_init__(self) -> None:
        if not self.exposure_id or not str(self.exposure_id).strip():
            raise ValueError("exposure_id is required")
        if self.side not in {"BUY", "SELL"}:
            raise ValueError("exposure side must be BUY or SELL")
        risk = D(str(self.risk_amount))
        if not risk.is_finite() or risk < 0:
            raise ValueError("exposure risk_amount must be finite and >= 0")


@dataclass(frozen=True)
class PortfolioCandidate:
    """Candidate opportunity submitted for deterministic batch portfolio arbitration.

    Updated: 2026-11-10 11:58
    """

    candidate_id: str
    symbol: str
    side: str
    strategy_id: str
    risk_amount: Decimal
    generated_at_utc: datetime
    expires_at_utc: datetime | None = None
    instance_id: str | None = None
    decision_timeframe: str = "M15"
    decision_bar_time_utc: datetime | None = None
    score: Decimal = D("0")
    correlation_group: str | None = None
    basket_id: str | None = None
    entry_price: Decimal | None = None
    stop_loss: Decimal | None = None
    take_profit: Decimal | None = None
    sub_opportunity_key: str | None = None
    strategy_owned_finance: bool = False  # Legacy input; no financial exemption.

    def __post_init__(self) -> None:
        if not self.candidate_id or not str(self.candidate_id).strip():
            raise ValueError("candidate_id is required")
        if self.generated_at_utc.tzinfo is None:
            raise ValueError("generated_at_utc must be timezone-aware")
        if self.expires_at_utc is not None and self.expires_at_utc.tzinfo is None:
            raise ValueError("expires_at_utc must be timezone-aware")
        if self.decision_bar_time_utc is not None and self.decision_bar_time_utc.tzinfo is None:
            raise ValueError("decision_bar_time_utc must be timezone-aware")


@dataclass(frozen=True)
class PortfolioArbiterPolicy:
    """Deterministic portfolio admission quotas, conflict rules, and correlation policy.

    Updated: 2026-11-10 11:58
    """

    max_active_orders: int
    max_total_open_risk_amount: Decimal
    max_correlated_risk_amount: Decimal
    max_risk_per_trade_amount: Decimal | None = None
    max_orders_per_strategy: int | None = None
    max_risk_per_strategy_amount: Decimal | None = None
    strategy_max_orders: Mapping[str, int] = field(default_factory=dict)
    strategy_max_risk_amount: Mapping[str, Decimal] = field(default_factory=dict)
    max_correlated_orders: int | None = None
    # W6 gate downgrade (2026-11-21): 1 -> 3 (= live max_active_orders).
    # Hedge ban and quotas are unchanged; total risk is still capped by
    # TOTAL_OPEN_RISK_LIMIT + PER_TRADE_RISK_LIMIT + MAX_ACTIVE_ORDERS.
    max_same_side_per_symbol: int = 3
    allow_opposite_side_hedging: bool = False
    same_side_policy: SameSideConflictPolicy = SameSideConflictPolicy.REJECT
    max_orders_per_basket: int | None = None
    max_risk_per_basket_amount: Decimal | None = None
    symbol_aliases: Mapping[str, str] = field(default_factory=dict)
    strategy_aliases: Mapping[str, str] = field(default_factory=dict)
    symbol_correlation_groups: Mapping[str, str] = field(default_factory=dict)
    unknown_correlation_policy: UnknownCorrelationPolicy = UnknownCorrelationPolicy.FAIL_CLOSED
    use_default_symbol_aliases: bool = True
    use_default_strategy_aliases: bool = True
    enforce_total_budget: bool = True
    enforce_correlated_budget: bool = True

    def __post_init__(self) -> None:
        if self.max_active_orders <= 0:
            raise ValueError("max_active_orders must be > 0")
        for label, val in (
            ("max_total_open_risk_amount", self.max_total_open_risk_amount),
            ("max_correlated_risk_amount", self.max_correlated_risk_amount),
        ):
            d = D(str(val))
            if not d.is_finite() or d <= 0:
                raise ValueError(f"{label} must be finite and > 0")
        for label, opt in (
            ("max_risk_per_trade_amount", self.max_risk_per_trade_amount),
            ("max_risk_per_strategy_amount", self.max_risk_per_strategy_amount),
            ("max_risk_per_basket_amount", self.max_risk_per_basket_amount),
        ):
            if opt is not None:
                d = D(str(opt))
                if not d.is_finite() or d <= 0:
                    raise ValueError(f"{label} must be finite and > 0")
        if self.max_orders_per_strategy is not None and self.max_orders_per_strategy <= 0:
            raise ValueError("max_orders_per_strategy must be > 0")
        if self.max_correlated_orders is not None and self.max_correlated_orders <= 0:
            raise ValueError("max_correlated_orders must be > 0")
        if self.max_same_side_per_symbol <= 0:
            raise ValueError("max_same_side_per_symbol must be > 0")
        if self.max_orders_per_basket is not None and self.max_orders_per_basket <= 0:
            raise ValueError("max_orders_per_basket must be > 0")


@dataclass(frozen=True)
class ArbitrationDecision:
    """Outcome for one candidate in deterministic total rank order.

    Updated: 2026-11-10 11:58
    """

    opportunity_id: str
    candidate_id: str
    raw_symbol: str
    canonical_symbol: str
    raw_strategy_id: str
    canonical_strategy_id: str
    resolved_instance_id: str
    side: str
    correlation_group: str | None
    effective_correlation_bucket: str | None
    admitted: bool
    reason_codes: tuple[str, ...]
    rank_index: int
    risk_amount: Decimal


@dataclass(frozen=True)
class PortfolioArbitrationResult:
    """Deterministic batch arbitration summary and canonical fingerprint.

    Updated: 2026-11-10 11:58
    """

    decisions: tuple[ArbitrationDecision, ...]
    admitted: tuple[ArbitrationDecision, ...]
    rejected: tuple[ArbitrationDecision, ...]
    total_admitted_risk: Decimal
    total_portfolio_risk: Decimal
    correlated_risk_by_group: Mapping[str, Decimal]
    strategy_risk_by_id: Mapping[str, Decimal]
    batch_fingerprint: str


@dataclass(frozen=True)
class _PreparedCandidate:
    raw: PortfolioCandidate
    canonical_symbol: str
    canonical_strategy_id: str
    resolved_instance_id: str
    side: str
    score: Decimal
    generated_at_utc: datetime
    opportunity_id: str
    risk_amount: Decimal
    risk_valid: bool
    sort_key: tuple[Any, ...]


class PortfolioArbiter:
    """Deterministic, permutation-invariant batch portfolio admission arbiter.

    Updated: 2026-11-10 11:58
    """

    def __init__(self, policy: PortfolioArbiterPolicy) -> None:
        self.policy = policy
        self._normalized_groups: dict[str, str] = {}
        for raw_sym, raw_grp in policy.symbol_correlation_groups.items():
            canon_sym = normalize_symbol(
                raw_sym,
                symbol_aliases=policy.symbol_aliases,
                use_defaults=policy.use_default_symbol_aliases,
            )
            grp = str(raw_grp or "").strip().upper()
            if not grp or grp == "UNKNOWN":
                raise ValueError(f"INVALID_CORRELATION_GROUP_MAPPING:{raw_sym}")
            prev = self._normalized_groups.get(canon_sym)
            if prev is not None and prev != grp:
                raise ValueError(f"CONFLICTING_CORRELATION_GROUP_ALIAS:{canon_sym}")
            self._normalized_groups[canon_sym] = grp

        self._strategy_order_caps: dict[str, int] = {}
        for raw_sid, cap in policy.strategy_max_orders.items():
            if cap <= 0:
                raise ValueError(f"INVALID_STRATEGY_ORDER_CAP:{raw_sid}")
            sid = normalize_strategy_id(
                raw_sid,
                strategy_aliases=policy.strategy_aliases,
                use_defaults=policy.use_default_strategy_aliases,
            )
            self._strategy_order_caps[sid] = int(cap)

        self._strategy_risk_caps: dict[str, Decimal] = {}
        for raw_sid, cap in policy.strategy_max_risk_amount.items():
            d_cap = D(str(cap))
            if not d_cap.is_finite() or d_cap <= 0:
                raise ValueError(f"INVALID_STRATEGY_RISK_CAP:{raw_sid}")
            sid = normalize_strategy_id(
                raw_sid,
                strategy_aliases=policy.strategy_aliases,
                use_defaults=policy.use_default_strategy_aliases,
            )
            self._strategy_risk_caps[sid] = d_cap

    def _norm_symbol(self, symbol: str) -> str:
        return normalize_symbol(
            symbol,
            symbol_aliases=self.policy.symbol_aliases,
            use_defaults=self.policy.use_default_symbol_aliases,
        )

    def _norm_strategy(self, strategy_id: str) -> str:
        return normalize_strategy_id(
            strategy_id,
            strategy_aliases=self.policy.strategy_aliases,
            use_defaults=self.policy.use_default_strategy_aliases,
        )

    def _resolved_instance(self, raw_strategy_id: str, canonical_strategy_id: str, instance_id: str | None) -> str:
        if instance_id is None or not str(instance_id).strip():
            return canonical_strategy_id
        clean_inst = str(instance_id).strip()
        if clean_inst == raw_strategy_id.strip():
            return canonical_strategy_id
        norm_inst = self._norm_strategy(clean_inst)
        if norm_inst == canonical_strategy_id:
            return canonical_strategy_id
        return clean_inst

    def _resolve_correlation(
        self,
        canonical_symbol: str,
        explicit_group: str | None,
    ) -> tuple[str | None, str | None, str | None]:
        """Return (resolved_group, effective_bucket, mismatch_reason)."""
        mapped = self._normalized_groups.get(canonical_symbol)
        cleaned = str(explicit_group or "").strip().upper() or None
        if cleaned == "UNKNOWN":
            cleaned = None
        if mapped is not None and cleaned is not None and mapped != cleaned:
            return cleaned, None, "CORRELATION_GROUP_MISMATCH"
        resolved = cleaned or mapped
        if resolved is None:
            if self.policy.unknown_correlation_policy is UnknownCorrelationPolicy.CONSERVATIVE:
                return None, UNKNOWN_CONSERVATIVE_GROUP, None
            return None, None, "UNKNOWN_CORRELATION_GROUP"
        return resolved, resolved, None

    def _prepare(self, candidate: PortfolioCandidate) -> _PreparedCandidate:
        canon_sym = self._norm_symbol(candidate.symbol)
        canon_strat = self._norm_strategy(candidate.strategy_id)
        resolved_inst = self._resolved_instance(candidate.strategy_id, canon_strat, candidate.instance_id)
        side = str(candidate.side or "").strip().upper()
        gen_utc = _utc(candidate.generated_at_utc)
        anchor_utc = _utc(candidate.decision_bar_time_utc) if candidate.decision_bar_time_utc is not None else gen_utc

        score = D(str(candidate.score))
        score_sort = -score if score.is_finite() else D("Infinity")

        risk_val = D(str(candidate.risk_amount))
        risk_valid = risk_val.is_finite() and risk_val > 0

        opp_id = compute_opportunity_id(
            canonical_strategy_id=canon_strat,
            resolved_instance_id=resolved_inst,
            canonical_symbol=canon_sym,
            side=side,
            decision_timeframe=candidate.decision_timeframe,
            bar_anchor_utc=anchor_utc,
            sub_opportunity_key=candidate.sub_opportunity_key,
        )

        # Strict total-ordering key across all fields so no permutation can alter order.
        sort_key = (
            score_sort,
            gen_utc,
            canon_sym,
            side,
            canon_strat,
            resolved_inst,
            opp_id,
            str(candidate.candidate_id),
            str(candidate.symbol),
            str(candidate.strategy_id),
            str(candidate.sub_opportunity_key or ""),
        )
        return _PreparedCandidate(
            raw=candidate,
            canonical_symbol=canon_sym,
            canonical_strategy_id=canon_strat,
            resolved_instance_id=resolved_inst,
            side=side,
            score=score,
            generated_at_utc=gen_utc,
            opportunity_id=opp_id,
            risk_amount=risk_val if risk_valid else D("0"),
            risk_valid=risk_valid,
            sort_key=sort_key,
        )

    def arbitrate(
        self,
        candidates: Sequence[PortfolioCandidate],
        *,
        existing_exposures: Sequence[ActivePortfolioExposure] = (),
        now_utc: datetime,
    ) -> PortfolioArbitrationResult:
        """Deterministically arbitrate a batch of candidates against existing portfolio state.

        Updated: 2026-11-10 11:58
        """
        now = _utc(now_utc)
        p = self.policy
        total_budget = D(str(p.max_total_open_risk_amount))
        corr_budget = D(str(p.max_correlated_risk_amount))
        per_trade_budget = D(str(p.max_risk_per_trade_amount)) if p.max_risk_per_trade_amount is not None else None

        active_orders = 0
        total_risk = D("0")
        side_counts_by_symbol: dict[tuple[str, str], int] = {}
        sides_by_symbol: dict[str, set[str]] = {}
        baskets_by_symbol_side: dict[tuple[str, str], set[str]] = {}
        strategy_orders: dict[str, int] = {}
        strategy_risk: dict[str, Decimal] = {}
        corr_risk: dict[str, Decimal] = {}
        corr_orders: dict[str, int] = {}
        unknown_existing_risk = D("0")
        unknown_existing_orders = 0
        basket_orders: dict[str, int] = {}
        basket_risk: dict[str, Decimal] = {}

        for exp in existing_exposures:
            sym = self._norm_symbol(exp.symbol)
            risk = D(str(exp.risk_amount))
            active_orders += 1
            total_risk += risk
            side_counts_by_symbol[(sym, exp.side)] = side_counts_by_symbol.get((sym, exp.side), 0) + 1
            sides_by_symbol.setdefault(sym, set()).add(exp.side)
            if exp.basket_id:
                baskets_by_symbol_side.setdefault((sym, exp.side), set()).add(exp.basket_id)
                basket_orders[exp.basket_id] = basket_orders.get(exp.basket_id, 0) + 1
                basket_risk[exp.basket_id] = basket_risk.get(exp.basket_id, D("0")) + risk
            if exp.strategy_id:
                c_sid = self._norm_strategy(exp.strategy_id)
                inst = self._resolved_instance(exp.strategy_id, c_sid, exp.instance_id)
                strategy_orders[inst] = strategy_orders.get(inst, 0) + 1
                strategy_risk[inst] = strategy_risk.get(inst, D("0")) + risk

            exp_grp, _, mismatch = self._resolve_correlation(sym, exp.correlation_group)
            if exp_grp is None or mismatch is not None:
                unknown_existing_risk += risk
                unknown_existing_orders += 1
            else:
                corr_risk[exp_grp] = corr_risk.get(exp_grp, D("0")) + risk
                corr_orders[exp_grp] = corr_orders.get(exp_grp, 0) + 1

        prepared = sorted((self._prepare(c) for c in candidates), key=lambda item: item.sort_key)

        seen_opportunities: set[str] = set()
        decisions: list[ArbitrationDecision] = []
        admitted_list: list[ArbitrationDecision] = []
        rejected_list: list[ArbitrationDecision] = []
        admitted_risk_sum = D("0")
        unknown_admitted_risk = D("0")
        unknown_admitted_orders = 0

        for idx, item in enumerate(prepared):
            raw = item.raw
            resolved_grp, effective_bucket, corr_err = self._resolve_correlation(
                item.canonical_symbol, raw.correlation_group
            )

            if item.opportunity_id in seen_opportunities:
                dec = ArbitrationDecision(
                    opportunity_id=item.opportunity_id,
                    candidate_id=raw.candidate_id,
                    raw_symbol=raw.symbol,
                    canonical_symbol=item.canonical_symbol,
                    raw_strategy_id=raw.strategy_id,
                    canonical_strategy_id=item.canonical_strategy_id,
                    resolved_instance_id=item.resolved_instance_id,
                    side=item.side,
                    correlation_group=resolved_grp,
                    effective_correlation_bucket=effective_bucket,
                    admitted=False,
                    reason_codes=("DUPLICATE_OPPORTUNITY",),
                    rank_index=idx,
                    risk_amount=item.risk_amount,
                )
                decisions.append(dec)
                rejected_list.append(dec)
                continue

            seen_opportunities.add(item.opportunity_id)
            reasons: list[str] = []

            if item.side not in {"BUY", "SELL"}:
                reasons.append("INVALID_SIDE")
            if not item.score.is_finite():
                reasons.append("INVALID_SCORE")
            if not item.risk_valid:
                reasons.append("INVALID_RISK_AMOUNT")
            if raw.expires_at_utc is not None and _utc(raw.expires_at_utc) <= now:
                reasons.append("CANDIDATE_EXPIRED")

            if corr_err is not None:
                reasons.append(corr_err)

            if item.risk_valid and per_trade_budget is not None and item.risk_amount > per_trade_budget:
                reasons.append("PER_TRADE_RISK_LIMIT")

            # Opposite-side conflict check
            existing_sides = sides_by_symbol.get(item.canonical_symbol, set())
            opposite = "SELL" if item.side == "BUY" else "BUY"
            if not p.allow_opposite_side_hedging and opposite in existing_sides:
                reasons.append("OPPOSITE_SIDE_CONFLICT")

            # Same-side conflict check
            same_count = side_counts_by_symbol.get((item.canonical_symbol, item.side), 0)
            allow_basket_stack = (
                p.same_side_policy is SameSideConflictPolicy.ALLOW_WITHIN_BASKET
                and raw.basket_id is not None
                and raw.basket_id in baskets_by_symbol_side.get((item.canonical_symbol, item.side), set())
            )
            if same_count >= p.max_same_side_per_symbol and not allow_basket_stack:
                reasons.append("SAME_SIDE_CONFLICT")

            # Account-wide order and risk caps
            if active_orders + 1 > p.max_active_orders:
                reasons.append("MAX_ACTIVE_ORDERS")
            if p.enforce_total_budget and item.risk_valid and total_risk + item.risk_amount > total_budget:
                reasons.append("TOTAL_OPEN_RISK_LIMIT")

            # Strategy quotas
            inst_id = item.resolved_instance_id
            strat_order_cap = self._strategy_order_caps.get(
                inst_id,
                self._strategy_order_caps.get(item.canonical_strategy_id, p.max_orders_per_strategy),
            )
            strat_risk_cap = self._strategy_risk_caps.get(
                inst_id,
                self._strategy_risk_caps.get(item.canonical_strategy_id, p.max_risk_per_strategy_amount),
            )
            cur_strat_orders = strategy_orders.get(inst_id, 0)
            cur_strat_risk = strategy_risk.get(inst_id, D("0"))
            if strat_order_cap is not None and cur_strat_orders + 1 > strat_order_cap:
                reasons.append("STRATEGY_ORDER_QUOTA_EXCEEDED")
            if item.risk_valid and strat_risk_cap is not None and cur_strat_risk + item.risk_amount > strat_risk_cap:
                reasons.append("STRATEGY_RISK_QUOTA_EXCEEDED")

            # Basket quotas
            if raw.basket_id:
                cur_b_orders = basket_orders.get(raw.basket_id, 0)
                cur_b_risk = basket_risk.get(raw.basket_id, D("0"))
                if p.max_orders_per_basket is not None and cur_b_orders + 1 > p.max_orders_per_basket:
                    reasons.append("BASKET_ORDER_LIMIT")
                if item.risk_valid and p.max_risk_per_basket_amount is not None and cur_b_risk + item.risk_amount > D(str(p.max_risk_per_basket_amount)):
                    reasons.append("BASKET_RISK_LIMIT")

            # Correlation-group risk and order limits (including worst-case unknown pool)
            unknown_risk_pool = unknown_existing_risk + unknown_admitted_risk
            unknown_order_pool = unknown_existing_orders + unknown_admitted_orders
            if effective_bucket == UNKNOWN_CONSERVATIVE_GROUP:
                max_known_risk = max(corr_risk.values(), default=D("0"))
                max_known_orders = max(corr_orders.values(), default=0)
                if p.enforce_correlated_budget and item.risk_valid and max_known_risk + unknown_risk_pool + item.risk_amount > corr_budget:
                    reasons.append("CORRELATED_RISK_LIMIT")
                if p.max_correlated_orders is not None and max_known_orders + unknown_order_pool + 1 > p.max_correlated_orders:
                    reasons.append("CORRELATED_ORDER_LIMIT")
            elif effective_bucket is not None:
                cur_grp_risk = corr_risk.get(effective_bucket, D("0")) + unknown_risk_pool
                cur_grp_orders = corr_orders.get(effective_bucket, 0) + unknown_order_pool
                if p.enforce_correlated_budget and item.risk_valid and cur_grp_risk + item.risk_amount > corr_budget:
                    reasons.append("CORRELATED_RISK_LIMIT")
                if p.max_correlated_orders is not None and cur_grp_orders + 1 > p.max_correlated_orders:
                    reasons.append("CORRELATED_ORDER_LIMIT")

            unique_reasons = tuple(dict.fromkeys(reasons))
            admitted = not unique_reasons
            dec = ArbitrationDecision(
                opportunity_id=item.opportunity_id,
                candidate_id=raw.candidate_id,
                raw_symbol=raw.symbol,
                canonical_symbol=item.canonical_symbol,
                raw_strategy_id=raw.strategy_id,
                canonical_strategy_id=item.canonical_strategy_id,
                resolved_instance_id=item.resolved_instance_id,
                side=item.side,
                correlation_group=resolved_grp,
                effective_correlation_bucket=effective_bucket,
                admitted=admitted,
                reason_codes=unique_reasons,
                rank_index=idx,
                risk_amount=item.risk_amount,
            )
            decisions.append(dec)
            if admitted:
                admitted_list.append(dec)
                active_orders += 1
                total_risk += item.risk_amount
                admitted_risk_sum += item.risk_amount
                side_counts_by_symbol[(item.canonical_symbol, item.side)] = same_count + 1
                sides_by_symbol.setdefault(item.canonical_symbol, set()).add(item.side)
                if raw.basket_id:
                    baskets_by_symbol_side.setdefault((item.canonical_symbol, item.side), set()).add(raw.basket_id)
                    basket_orders[raw.basket_id] = basket_orders.get(raw.basket_id, 0) + 1
                    basket_risk[raw.basket_id] = basket_risk.get(raw.basket_id, D("0")) + item.risk_amount
                strategy_orders[inst_id] = cur_strat_orders + 1
                strategy_risk[inst_id] = cur_strat_risk + item.risk_amount
                if effective_bucket == UNKNOWN_CONSERVATIVE_GROUP:
                    unknown_admitted_risk += item.risk_amount
                    unknown_admitted_orders += 1
                elif effective_bucket is not None:
                    corr_risk[effective_bucket] = corr_risk.get(effective_bucket, D("0")) + item.risk_amount
                    corr_orders[effective_bucket] = corr_orders.get(effective_bucket, 0) + 1
            else:
                rejected_list.append(dec)

        correlated_out: dict[str, Decimal] = dict(sorted(corr_risk.items()))
        if unknown_existing_risk + unknown_admitted_risk > 0:
            correlated_out[UNKNOWN_CONSERVATIVE_GROUP] = unknown_existing_risk + unknown_admitted_risk
        strategy_out = dict(sorted(strategy_risk.items()))

        fp_payload = {
            "decisions": [
                {
                    "rank_index": d.rank_index,
                    "opportunity_id": d.opportunity_id,
                    "candidate_id": d.candidate_id,
                    "canonical_symbol": d.canonical_symbol,
                    "canonical_strategy_id": d.canonical_strategy_id,
                    "resolved_instance_id": d.resolved_instance_id,
                    "side": d.side,
                    "admitted": d.admitted,
                    "reason_codes": list(d.reason_codes),
                    "risk_amount": _clean_decimal_str(d.risk_amount),
                }
                for d in decisions
            ],
            "total_admitted_risk": _clean_decimal_str(admitted_risk_sum),
            "total_portfolio_risk": _clean_decimal_str(total_risk),
        }
        batch_fp = hashlib.sha256(_canonical_json(fp_payload).encode("utf-8")).hexdigest()

        return PortfolioArbitrationResult(
            decisions=tuple(decisions),
            admitted=tuple(admitted_list),
            rejected=tuple(rejected_list),
            total_admitted_risk=admitted_risk_sum,
            total_portfolio_risk=total_risk,
            correlated_risk_by_group=MappingProxyType(correlated_out),
            strategy_risk_by_id=MappingProxyType(strategy_out),
            batch_fingerprint=batch_fp,
        )
