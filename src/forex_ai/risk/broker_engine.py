"""Broker-aware deterministic risk engine and fixed-volume gatekeeper.
Updated: 2026-11-10 11:55
"""
from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from decimal import Decimal, ROUND_FLOOR
from typing import Any, Callable, Mapping

from forex_ai.mt5.contracts import AccountSnapshot, BrokerPosition, SafetySnapshot, SymbolContract, TickSnapshot
from forex_ai.risk.capital_profile import OWNER_SIZING_BUDGET_FACTOR, blocking_capital_policy_violations
from forex_ai.risk.profile import RiskProfile
from forex_ai.risk.price_normalization import normalize_executable_prices
from forex_ai.risk.sizing_policy import load_sizing_policy
from forex_ai.risk.tiered_compound import TieredCompoundRiskEngine, resolve_level_baseline

D = Decimal

# Provenance of the lifetime high-water mark used by the drawdown gate.
LIFETIME_HWM_STATUSES = frozenset({
    "VERIFIED_SINCE_CHECKPOINT", "RECONCILED_NOT_CHECKPOINTED", "UNAVAILABLE",
})



@dataclass(frozen=True)
class CandidateInput:
    candidate_id: str
    symbol: str
    side: str
    reference_entry: Decimal
    stop_loss: Decimal
    take_profit: Decimal
    expires_at_utc: datetime
    age_seconds: Decimal = D("0")
    strategy_id: str | None = None
    proposed_volume: Decimal | None = None
    sizing_mode: str | None = None
    proposed_risk_pct: Decimal | None = None
    instance_id: str | None = None
    level_policy: str = "off"
    effective_capital_policy: Any | None = None
    config_revision: str | int | None = None
    capital_policy_error: str | None = None

    def __post_init__(self) -> None:
        if self.expires_at_utc.tzinfo is None:
            raise ValueError("expires_at_utc must be timezone-aware")
        if self.proposed_volume is not None and self.proposed_volume <= 0:
            raise ValueError("proposed_volume must be > 0")
        if self.level_policy not in {"off", "factor", "absolute"}:
            raise ValueError("INVALID_STRATEGY_LEVEL_POLICY")
        if self.level_policy != "off" and (self.sizing_mode != "risk_budget" or self.proposed_risk_pct is None):
            raise ValueError("STRATEGY_LEVEL_POLICY_REQUIRES_RISK_BUDGET")


@dataclass(frozen=True)
class ExistingPosition:
    intent_id: str
    position: BrokerPosition
    correlation_group: str | None = None

    def __post_init__(self) -> None:
        if not self.intent_id:
            raise ValueError("intent_id is required")


@dataclass(frozen=True)
class PendingExposure:
    intent_id: str
    symbol: str
    side: str
    volume: Decimal
    entry: Decimal
    stop_loss: Decimal
    take_profit: Decimal
    correlation_group: str | None = None

    def __post_init__(self) -> None:
        if not self.intent_id:
            raise ValueError("intent_id is required")
        if self.side not in {"BUY", "SELL"}:
            raise ValueError("pending exposure side must be BUY or SELL")
        values = (self.volume, self.entry, self.stop_loss, self.take_profit)
        if any(not value.is_finite() for value in values):
            raise ValueError("pending exposure numeric values must be finite")
        if self.volume <= 0:
            raise ValueError("pending exposure volume must be > 0")
        if self.entry <= 0 or self.stop_loss <= 0 or self.take_profit <= 0:
            raise ValueError("pending exposure prices must be > 0")
        if self.side == "BUY" and not (self.stop_loss < self.entry < self.take_profit):
            raise ValueError("BUY pending exposure requires SL < entry < TP")
        if self.side == "SELL" and not (self.take_profit < self.entry < self.stop_loss):
            raise ValueError("SELL pending exposure requires TP < entry < SL")


@dataclass(frozen=True)
class RiskContext:
    active_intent_ids: tuple[str, ...] = ()
    existing_positions: tuple[ExistingPosition, ...] = ()
    pending_exposures: tuple[PendingExposure, ...] = ()
    proposed_correlation_group: str | None = None
    tick_age_seconds: Decimal = D("0")
    expected_slippage_points: Decimal = D("0")
    daily_realized_loss_amount: Decimal = D("0")
    weekly_realized_loss_amount: Decimal = D("0")
    floating_loss_amount: Decimal = D("0")
    drawdown_amount: Decimal = D("0")
    daily_reference_equity: Decimal | None = None
    weekly_reference_equity: Decimal | None = None
    daily_net_cash_flow: Decimal = D("0")
    weekly_net_cash_flow: Decimal = D("0")
    high_water_mark: Decimal | None = None
    level_reference_equity: Decimal | None = None
    cooldown_active: bool = False
    consecutive_losses: int | None = 0
    equity_age_seconds: Decimal = D("0")
    lifetime_hwm_status: str = "UNAVAILABLE"
    instance_loss_streaks: Mapping[str, int | None] = field(default_factory=dict)
    instance_virtual_equities: Mapping[str, Decimal | None] = field(default_factory=dict)
    fund_breached: bool = False
    fund_breach_reason: str | None = None

    def __post_init__(self) -> None:
        values = (
            self.tick_age_seconds, self.expected_slippage_points,
            self.daily_realized_loss_amount, self.weekly_realized_loss_amount,
            self.drawdown_amount, self.daily_net_cash_flow, self.weekly_net_cash_flow,
            self.equity_age_seconds,
        )
        optional = (self.daily_reference_equity, self.weekly_reference_equity, self.high_water_mark, self.level_reference_equity)
        if any(not value.is_finite() for value in values):
            raise ValueError("risk context numeric values must be finite")
        if any(value is not None and not value.is_finite() for value in optional):
            raise ValueError("risk context reference equity must be finite")
        if self.tick_age_seconds < 0 or self.equity_age_seconds < 0:
            raise ValueError("age_seconds must be >= 0")
        if self.consecutive_losses is not None and self.consecutive_losses < 0:
            raise ValueError("consecutive_losses must be >= 0")
        if self.daily_realized_loss_amount < 0 or self.weekly_realized_loss_amount < 0 or self.floating_loss_amount < 0 or self.drawdown_amount < 0:
            raise ValueError("loss and drawdown amounts must be >= 0")
        if self.lifetime_hwm_status not in LIFETIME_HWM_STATUSES:
            raise ValueError("lifetime_hwm_status must be a known provenance value")

    @property
    def active_orders(self) -> int:
        ids = set(self.active_intent_ids)
        ids.update(item.intent_id for item in self.existing_positions)
        ids.update(item.intent_id for item in self.pending_exposures)
        return len(ids)


@dataclass(frozen=True)
class BrokerRiskResult:
    candidate_id: str
    side: str
    approved: bool
    reason_codes: tuple[str, ...]
    normalized_symbol: str
    normalized_volume: Decimal
    executable_entry: Decimal
    stop_loss: Decimal
    take_profit: Decimal
    projected_loss_account_currency: Decimal
    margin_required: Decimal
    risk_profile_fingerprint: str
    safety_snapshot_fingerprint: str
    expires_at_utc: datetime
    equity_before_entry: Decimal | None = None
    risk_budget: Decimal | None = None
    nominal_risk_pct: Decimal | None = None
    level: int | None = None
    sizing_multiplier: Decimal = D("1")
    level_baseline: Decimal | None = None
    level_baseline_source: str | None = None
    # Adverse entry used for reservation; executable_entry stays the request quote.
    risk_entry: Decimal | None = None
    conservative_fee_per_lot: Decimal = D("0")
    # Strategy's prices are kept in the immutable candidate; this evidence
    # records every broker-grid adjustment without hiding any financial delta.
    price_normalization: dict[str, str | bool] = field(default_factory=dict)
    minimum_lot_applied: bool = False
    capital_policy_fingerprint: str | None = None
    risk_decision_fingerprint: str | None = None
    de_risk_applied: bool = False
    de_risk_reason: str | None = None
    requested_risk_pct: Decimal | None = None
    effective_risk_pct: Decimal | None = None
    binding_cap: str | None = None
    applied_config_fingerprint: str | None = None
    approved_volume_repriced: bool = False
    instance_open_risk_budget: Decimal | None = None
    instance_order_limit: int | None = None
    # Provenance of the HWM behind drawdown; a persisted receipt must show which
    # evidence class approved or blocked the candidate.
    lifetime_hwm_status: str = "UNAVAILABLE"
    # Scanner-assigned admission rank; null for approvals from earlier releases.
    composite_score: float | None = None
    timeframe_priority: int = 0
    fresh_risk_evidence: dict[str, Any] | None = None


def _audit_amount(value: Decimal | None, *, positive: bool = False) -> str | None:
    if value is None or not value.is_finite() or value < 0 or (positive and value == 0):
        return None
    return str(value)


ProfitCalculator = Callable[[str, str, Decimal, Decimal, Decimal], Decimal]
MarginCalculator = Callable[[str, str, Decimal, Decimal], Decimal]


def effective_risk_profile(profile: RiskProfile, multiplier: Decimal) -> RiskProfile:
    if not multiplier.is_finite() or not D(0) < multiplier <= D(1):
        raise ValueError("risk multiplier must be in (0, 1]")
    if multiplier == 1:
        return profile
    if profile.max_risk_per_trade_pct is None:
        raise ValueError("reduced risk requires a per-trade risk cap")
    amount = profile.max_risk_per_trade_amount
    return profile.model_copy(update={
        "max_risk_per_trade_pct": profile.max_risk_per_trade_pct * multiplier,
        "max_risk_per_trade_amount": amount * multiplier if amount is not None else None,
    })


def apply_fixed_volume(
    result: BrokerRiskResult,
    *,
    fixed_volume: Decimal | None,
    contract: SymbolContract,
    conservative_fee_per_lot: Decimal,
    calc_profit: ProfitCalculator,
    calc_margin: MarginCalculator,
    per_trade_budget: Decimal | None = None,
    remaining_total_budget: Decimal | None = None,
    remaining_correlated_budget: Decimal | None = None,
    available_margin_above_reserve: Decimal | None = None,
) -> BrokerRiskResult:
    """Validate and apply an explicit fixed lot without ever bypassing hard risk budgets.

    Legacy total and correlated headroom keywords are accepted but ignored.
    """
    if fixed_volume is None:
        return result
    volume = Decimal(str(fixed_volume))
    if not volume.is_finite() or volume <= 0:
        raise ValueError("fixed volume must be finite and > 0")
    fee_per_lot = D(str(conservative_fee_per_lot))
    if not fee_per_lot.is_finite() or fee_per_lot < 0:
        raise ValueError("conservative_fee_per_lot must be finite and >= 0")
    for cap in (
        per_trade_budget,
        available_margin_above_reserve,
    ):
        if cap is not None and not D(str(cap)).is_finite():
            raise ValueError("budget cap overrides must be finite")
    if not result.approved:
        return result
    minimum = D(str(contract.volume_min))
    maximum = D(str(contract.volume_max))
    step = D(str(contract.volume_step))
    reason = None
    if volume < minimum or volume > maximum or (volume - minimum) % step != 0:
        reason = "FIXED_VOLUME_INVALID_BROKER_STEP"
    elif volume > result.normalized_volume:
        reason = "FIXED_VOLUME_EXCEEDS_RISK_APPROVAL"
    if reason:
        return replace(
            result,
            approved=False,
            normalized_volume=D(0),
            projected_loss_account_currency=D(0),
            margin_required=D(0),
            reason_codes=tuple(dict.fromkeys((*result.reason_codes, reason))),
        )
    pnl = BrokerAwareRiskEngine._calculated_decimal(
        lambda: calc_profit(result.side, result.normalized_symbol, volume,
            D(str(result.risk_entry)) if result.risk_entry is not None else result.executable_entry, result.stop_loss)
    )
    if pnl is None or pnl == 0:
        return replace(
            result,
            approved=False,
            normalized_volume=D(0),
            projected_loss_account_currency=D(0),
            margin_required=D(0),
            reason_codes=tuple(dict.fromkeys((*result.reason_codes, "INVALID_PROFIT_CALC"))),
        )
    margin = BrokerAwareRiskEngine._calculated_decimal(
        lambda: calc_margin(result.side, result.normalized_symbol, volume,
            D(str(result.risk_entry)) if result.risk_entry is not None else result.executable_entry)
    )
    if margin is None or margin < 0:
        return replace(
            result,
            approved=False,
            normalized_volume=D(0),
            projected_loss_account_currency=D(0),
            margin_required=D(0),
            reason_codes=tuple(dict.fromkeys((*result.reason_codes, "INVALID_MARGIN_CALC"))),
        )
    projected_loss = abs(pnl) + fee_per_lot * volume
    extra_reasons: list[str] = []
    effective_per_trade_cap = result.risk_budget
    if per_trade_budget is not None:
        cap = D(str(per_trade_budget))
        effective_per_trade_cap = cap if effective_per_trade_cap is None else min(effective_per_trade_cap, cap)
    if effective_per_trade_cap is not None and projected_loss > effective_per_trade_cap:
        if volume == minimum:
            extra_reasons.append("MIN_VOLUME_EXCEEDS_RISK")
        extra_reasons.append("PER_TRADE_RISK_LIMIT")
        extra_reasons.append("FIXED_VOLUME_EXCEEDS_RISK_APPROVAL")
    if available_margin_above_reserve is not None and margin > D(str(available_margin_above_reserve)):
        extra_reasons.append("MARGIN_RESERVE_LIMIT")
    if extra_reasons:
        return replace(
            result,
            approved=False,
            normalized_volume=D(0),
            projected_loss_account_currency=D(0),
            margin_required=D(0),
            reason_codes=tuple(dict.fromkeys((*result.reason_codes, *extra_reasons))),
        )
    return replace(
        result,
        normalized_volume=volume,
        projected_loss_account_currency=projected_loss,
        margin_required=margin,
        conservative_fee_per_lot=fee_per_lot,
        reason_codes=tuple(dict.fromkeys((*result.reason_codes, f"FIXED_VOLUME_{volume}"))),
    )


class BrokerAwareRiskEngine:
    def __init__(self, profile: RiskProfile, *, sizing_policy=None):
        self.profile = profile
        if sizing_policy is not None:
            self.sizing_policy = sizing_policy
        elif profile.enable_tiered_compound:
            from forex_ai.risk.sizing_policy import load_sizing_policy
            self.sizing_policy = load_sizing_policy()
        else:
            self.sizing_policy = None
        if profile.enable_tiered_compound and self.sizing_policy is not None:
            # Fingerprint the policy actually used for sizing, not a later file reload.
            self.profile = profile.model_copy(update={"sizing_policy_fingerprint": self.sizing_policy.fingerprint})

    @staticmethod
    def _pct_amount(reference: Decimal, pct: Decimal) -> Decimal:
        return max(D("0"), reference) * pct / D("100")

    @staticmethod
    def _bounded_budget(percent_budget: Decimal, absolute_budget: Decimal | None) -> Decimal:
        return percent_budget if absolute_budget is None else min(percent_budget, absolute_budget)

    @staticmethod
    def _calculated_decimal(call: Callable[[], Decimal]) -> Decimal | None:
        try:
            value = call()
            if value is None:
                return None
            result = D(str(value))
            return result if result.is_finite() else None
        except Exception:
            return None

    @staticmethod
    def _floor_volume(raw: Decimal, contract: SymbolContract) -> Decimal:
        minimum = D(str(contract.volume_min))
        maximum = D(str(contract.volume_max))
        step = D(str(contract.volume_step))
        if raw < minimum:
            return D("0")
        capped = min(raw, maximum)
        steps = ((capped - minimum) / step).to_integral_value(rounding=ROUND_FLOOR)
        return minimum + steps * step

    def evaluate(
        self,
        candidate: CandidateInput,
        *,
        account: AccountSnapshot,
        contract: SymbolContract,
        tick: TickSnapshot,
        safety: SafetySnapshot,
        context: RiskContext,
        calc_profit: ProfitCalculator,
        calc_margin: MarginCalculator,
        now_utc: datetime,
        run_mode: str = "shadow",
        effective_capital_policy: Any | None = None,
        approved_volume: Decimal | None = None,
        approved_limit_entry: Decimal | None = None,
        initial_sizing_headroom: Decimal = D("1"),
    ) -> BrokerRiskResult:
        if now_utc.tzinfo is None:
            raise ValueError("now_utc must be timezone-aware")
        if not initial_sizing_headroom.is_finite() or initial_sizing_headroom <= D("0") or initial_sizing_headroom > D("1"):
            raise ValueError("initial_sizing_headroom must be in (0, 1]")
        now_utc = now_utc.astimezone(timezone.utc)

        if effective_capital_policy is None:
            effective_capital_policy = candidate.effective_capital_policy

        reasons: list[str] = []
        if candidate.capital_policy_error:
            reasons.append(candidate.capital_policy_error)
        if effective_capital_policy is not None:
            violations = getattr(effective_capital_policy, "violations", None) or ()
            reasons.extend(blocking_capital_policy_violations(map(str, violations)))

        p = self.profile
        # Explicit sizing selects a sizing path; it never grants financial immunity.
        strategy_owned = (
            candidate.sizing_mode == "tiered_compound"
            or (candidate.sizing_mode == "risk_budget" and candidate.proposed_risk_pct is not None)
            or (candidate.sizing_mode == "fixed_lot" and candidate.proposed_volume is not None)
            or (effective_capital_policy is not None)
        )
        equity = D(str(account.equity))
        bid = D(str(tick.bid))
        ask = D(str(tick.ask))
        point = D(str(contract.point))
        price_step = D(str(contract.trade_tick_size or contract.point))
        fresh_audit: dict[str, Any] | None = None
        if approved_volume is not None:
            fresh_audit = {
                "schema": "fxai.fresh-risk.v1",
                "evaluation": "NOT_EVALUATED",
                "evaluated_at_utc": now_utc.isoformat(),
                "tick_captured_at_utc": tick.captured_at_utc.isoformat(),
                "broker_tick_epoch_ms": tick.time_msc,
                "account_equity": _audit_amount(equity),
                "account_currency": account.currency,
                "quote_bid": _audit_amount(bid, positive=True),
                "quote_ask": _audit_amount(ask, positive=True),
                "entry_price_source": "FROZEN_LIMIT" if approved_limit_entry is not None else "FRESH_MARKET",
                "approved_lots": _audit_amount(approved_volume, positive=True),
            }


        if not p.enabled:
            reasons.append("RISK_PROFILE_DISABLED")
        if p.kill_switch:
            reasons.append("KILL_SWITCH_ACTIVE")
        if context.fund_breached:
            reasons.append(context.fund_breach_reason or "FUND_RULE_BREACHED")
        if not safety.reconciled or safety.blocking_reasons:
            reasons.append("SAFETY_STATE_BLOCKED")
            reasons.extend(str(reason) for reason in safety.blocking_reasons)
        max_eq_age = D(str(getattr(p, "max_quote_age_seconds", 30)))
        if context.equity_age_seconds > max_eq_age:
            reasons.append("STALE_ACCOUNT_EQUITY")
        if candidate.symbol != contract.symbol or candidate.symbol != tick.symbol:
            reasons.append("SYMBOL_MISMATCH")
        if candidate.side not in {"BUY", "SELL"}:
            reasons.append("INVALID_SIDE")
        if candidate.expires_at_utc.astimezone(timezone.utc) <= now_utc:
            reasons.append("CANDIDATE_EXPIRED")
        candidate_numbers = (
            candidate.reference_entry, candidate.stop_loss, candidate.take_profit, candidate.age_seconds,
        )
        if any(not value.is_finite() for value in candidate_numbers):
            reasons.append("INVALID_NUMERIC_VALUE")
            unique = tuple(dict.fromkeys(reasons))
            return BrokerRiskResult(
                candidate_id=candidate.candidate_id, side=candidate.side, approved=False, reason_codes=unique,
                normalized_symbol=contract.symbol, normalized_volume=D("0"),
                executable_entry=ask if candidate.side == "BUY" else bid,
                stop_loss=candidate.stop_loss, take_profit=candidate.take_profit,
                projected_loss_account_currency=D("0"), margin_required=D("0"),
                risk_profile_fingerprint=p.fingerprint, safety_snapshot_fingerprint=safety.fingerprint,
                expires_at_utc=candidate.expires_at_utc.astimezone(timezone.utc),
                equity_before_entry=equity,
                risk_budget=None,
                nominal_risk_pct=None,
                level=None,
                fresh_risk_evidence=fresh_audit,
            )

        # STRATEGY_AUTHORITY: a TRADE-bound candidate must arrive with the
        # strategy's own sizing. FX-AI never silently sizes it with the legacy
        # tiered-compound fallback or a global fixed lot. Evaluation-only modes
        # (observe/shadow) keep the historical feasibility behavior.
        if not isinstance(run_mode, str):
            raise TypeError("run_mode must be a string")
        normalized_run_mode = run_mode.lower()
        if normalized_run_mode not in {"trade", "shadow", "observe"}:
            raise ValueError(f"unsupported run_mode={run_mode!r}")
        if approved_volume is not None and normalized_run_mode != "trade":
            raise ValueError("approved volume is only valid for pre-send TRADE revalidation")
        if approved_limit_entry is not None and (
            approved_volume is None or not approved_limit_entry.is_finite() or approved_limit_entry <= 0
        ):
            raise ValueError("approved limit entry requires a locked lot and a valid price")
        # A live broker order must have the real trade-tick contract. 'point'
        # is display precision and need not be the executable price step.
        if normalized_run_mode == "trade" and contract.trade_tick_size is None:
            reasons.append("BROKER_TRADE_TICK_SIZE_UNAVAILABLE")
        if normalized_run_mode == "trade" and not strategy_owned:
            reasons.append("STRATEGY_SIZING_REQUIRED")
            unique = tuple(dict.fromkeys(reasons))
            return BrokerRiskResult(
                candidate_id=candidate.candidate_id, side=candidate.side, approved=False, reason_codes=unique,
                normalized_symbol=contract.symbol, normalized_volume=D("0"),
                executable_entry=ask if candidate.side == "BUY" else bid,
                stop_loss=candidate.stop_loss, take_profit=candidate.take_profit,
                projected_loss_account_currency=D("0"), margin_required=D("0"),
                risk_profile_fingerprint=p.fingerprint, safety_snapshot_fingerprint=safety.fingerprint,
                expires_at_utc=candidate.expires_at_utc.astimezone(timezone.utc),
                equity_before_entry=equity,
                risk_budget=None,
                nominal_risk_pct=None,
                level=None,
                fresh_risk_evidence=fresh_audit,
            )

        if context.expected_slippage_points < 0:
            reasons.append("INVALID_SLIPPAGE")
        if context.expected_slippage_points > D(p.max_slippage_points):
            reasons.append("SLIPPAGE_LIMIT")
        adverse_slippage = max(D("0"), context.expected_slippage_points) * point
        if approved_limit_entry is None:
            raw_quote = ask if candidate.side == "BUY" else bid
            raw_risk_entry = raw_quote + adverse_slippage if candidate.side == "BUY" else raw_quote - adverse_slippage
        else:
            raw_quote = raw_risk_entry = approved_limit_entry
        # Single normalization boundary: original Candidate JSON is immutable.
        # Conservative rounding never pretends an invalid broker price was sent.
        prices = normalize_executable_prices(
            side=candidate.side, quote_entry=raw_quote, risk_entry=raw_risk_entry,
            stop_loss=candidate.stop_loss, take_profit=candidate.take_profit,
            reference_entry=candidate.reference_entry, contract=contract,
        )
        quote_entry = prices.quote_entry
        executable = prices.risk_entry
        stop_loss = prices.stop_loss
        take_profit = prices.take_profit
        alignment_evidence = prices.evidence()
        if any(
            (value / price_step) != (value / price_step).to_integral_value()
            for value in (quote_entry, executable, stop_loss, take_profit)
        ):
            reasons.append("PRICE_TICK_ALIGNMENT")
        if candidate.side == "BUY":
            if not (stop_loss < executable < take_profit):
                reasons.append("INVALID_PRICE_ORDER")
        elif candidate.side == "SELL":
            if not (take_profit < executable < stop_loss):
                reasons.append("INVALID_PRICE_ORDER")

        risk_distance = abs(executable - stop_loss)
        reward_distance = abs(take_profit - executable)
        rr = reward_distance / risk_distance if risk_distance > 0 else D("0")
        if risk_distance <= 0:
            reasons.append("ZERO_STOP_DISTANCE")
        elif not strategy_owned and rr < p.min_risk_reward:
            reasons.append("RR_TOO_LOW")

        if candidate.age_seconds > D(p.max_signal_age_seconds):
            reasons.append("STALE_SIGNAL")
        if context.tick_age_seconds > D(p.max_tick_age_seconds):
            reasons.append("STALE_TICK")
        if not contract.trade_allowed:
            reasons.append("TRADING_NOT_ALLOWED")
        if not contract.market_orders_allowed:
            reasons.append("ORDER_TYPE_NOT_ALLOWED")
        if not contract.session_open:
            reasons.append("SESSION_CLOSED")
        if candidate.reference_entry > 0:
            drift_pct = abs(executable - candidate.reference_entry) / candidate.reference_entry * D("100")
            if drift_pct > p.max_price_drift_pct:
                reasons.append("PRICE_DRIFT_LIMIT")

        spread_points = (ask - bid) / point
        if spread_points > D(p.max_spread_points):
            reasons.append("SPREAD_LIMIT")
        stop_points = risk_distance / point if contract.point else D("0")
        target_points = reward_distance / point if contract.point else D("0")
        if stop_points < D(contract.trade_stops_level):
            reasons.append("STOP_LEVEL_VIOLATION")
        if target_points < D(contract.trade_stops_level):
            reasons.append("TARGET_LEVEL_VIOLATION")
        if D(contract.trade_freeze_level) > 0 and min(stop_points, target_points) < D(contract.trade_freeze_level):
            reasons.append("PROTECTION_FREEZE_LEVEL_VIOLATION")

        quantified_intent_ids = {item.intent_id for item in context.existing_positions}
        quantified_intent_ids.update(item.intent_id for item in context.pending_exposures)
        if set(context.active_intent_ids) - quantified_intent_ids:
            reasons.append("UNQUANTIFIED_ACTIVE_EXPOSURE")
        # Basket admission is additional to, never a replacement for, account caps.
        if context.active_orders >= p.max_active_orders:
            reasons.append("MAX_ACTIVE_ORDERS")
        if not strategy_owned and context.cooldown_active:
            reasons.append("COOLDOWN_ACTIVE")

        if context.daily_reference_equity is None:
            if normalized_run_mode == "trade" or not strategy_owned:
                reasons.append("MISSING_DAILY_REFERENCE_EQUITY")
            daily_reference = equity
        else:
            daily_reference = context.daily_reference_equity + context.daily_net_cash_flow
        if context.weekly_reference_equity is None:
            if normalized_run_mode == "trade" or not strategy_owned:
                reasons.append("MISSING_WEEKLY_REFERENCE_EQUITY")
            weekly_reference = equity
        else:
            weekly_reference = context.weekly_reference_equity + context.weekly_net_cash_flow
        if daily_reference <= 0:
            reasons.append("INVALID_DAILY_REFERENCE_EQUITY")
        if weekly_reference <= 0:
            reasons.append("INVALID_WEEKLY_REFERENCE_EQUITY")

        v0 = None
        baseline_source = None
        level = 0
        eff_sizing_mode = None
        if effective_capital_policy is not None:
            sm = getattr(effective_capital_policy, "sizing_mode", None)
            eff_sizing_mode = sm.value if hasattr(sm, "value") else str(sm or "")

        strategy_risk_pct = candidate.proposed_risk_pct if candidate.sizing_mode == "risk_budget" else None
        if eff_sizing_mode == "risk_budget":
            eff_risk = getattr(effective_capital_policy, "risk_per_trade_pct", None)
            if eff_risk is not None:
                strategy_risk_pct = D(str(eff_risk))
                nominal_risk_pct = effective_risk_pct = strategy_risk_pct
                lp = getattr(effective_capital_policy, "level_policy", None)
                lp_val = lp.value if hasattr(lp, "value") else str(lp or candidate.level_policy)
                if lp_val != "off":
                    v0, baseline_source = resolve_level_baseline(context.level_reference_equity, None)
                    if v0 is None:
                        reasons.append("MISSING_LEVEL_BASELINE")
                        level = None
                        effective_risk_pct = D("0")
                    else:
                        policy = self.sizing_policy or load_sizing_policy()
                        level_engine = TieredCompoundRiskEngine(v0, policy=policy)
                        tiered_eval = level_engine.evaluate_budget(equity)
                        level = tiered_eval.level
                        if lp_val == "absolute":
                            effective_risk_pct = tiered_eval.risk_pct * D("100")
                        else:
                            base_fraction = level_engine.get_risk_pct(0)
                            effective_risk_pct = strategy_risk_pct * tiered_eval.risk_pct / base_fraction
            else:
                nominal_risk_pct = effective_risk_pct = D("0")
        elif eff_sizing_mode == "tiered_compound":
            v0, baseline_source = resolve_level_baseline(context.level_reference_equity, None)
            if v0 is None:
                reasons.append("MISSING_LEVEL_BASELINE")
                level = None
                nominal_risk_pct = None
                effective_risk_pct = D("0")
            else:
                policy = self.sizing_policy or load_sizing_policy()
                tiered_eval = TieredCompoundRiskEngine(v0, policy=policy).evaluate_budget(equity)
                level = tiered_eval.level
                nominal_risk_pct = tiered_eval.risk_pct * D("100")
                effective_risk_pct = nominal_risk_pct
        elif eff_sizing_mode == "fixed_lot":
            nominal_risk_pct = None
            effective_risk_pct = D("0")
            strategy_risk_pct = None
        elif strategy_risk_pct is not None:
            if isinstance(strategy_risk_pct, bool):
                raise ValueError("invalid proposed_risk_pct")
            strategy_risk_pct = D(str(strategy_risk_pct))
            if not strategy_risk_pct.is_finite() or strategy_risk_pct <= 0:
                raise ValueError("invalid proposed_risk_pct")
            nominal_risk_pct = effective_risk_pct = strategy_risk_pct
            if candidate.level_policy != "off":
                v0, baseline_source = resolve_level_baseline(context.level_reference_equity, None)
                if v0 is None:
                    reasons.append("MISSING_LEVEL_BASELINE")
                    level = None
                    effective_risk_pct = D("0")
                else:
                    policy = self.sizing_policy or load_sizing_policy()
                    level_engine = TieredCompoundRiskEngine(v0, policy=policy)
                    tiered_eval = level_engine.evaluate_budget(equity)
                    level = tiered_eval.level
                    if candidate.level_policy == "absolute":
                        effective_risk_pct = tiered_eval.risk_pct * D("100")
                    else:  # factor: preserve strategy-relative risk at Level 0
                        base_fraction = level_engine.get_risk_pct(0)
                        effective_risk_pct = strategy_risk_pct * tiered_eval.risk_pct / base_fraction
        elif candidate.sizing_mode == "tiered_compound" or (not strategy_owned and p.enable_tiered_compound):
            v0, baseline_source = resolve_level_baseline(context.level_reference_equity, None)
            if v0 is None:
                reasons.append("MISSING_LEVEL_BASELINE")
                level = None
                nominal_risk_pct = None
                effective_risk_pct = D("0")
            else:
                policy = self.sizing_policy or load_sizing_policy()
                tiered_eval = TieredCompoundRiskEngine(v0, policy=policy).evaluate_budget(equity)
                level = tiered_eval.level
                nominal_risk_pct = tiered_eval.risk_pct * D("100")
                # Explicit tiered_compound is strategy-selected; shared risk.yaml
                # is not a second financial cap over that policy.
                effective_risk_pct = nominal_risk_pct
        elif strategy_owned:
            # Fixed-lot policy has no dependency on a shared compound baseline.
            nominal_risk_pct = None
            effective_risk_pct = D("0")
        else:
            if p.max_risk_per_trade_pct is None:
                raise ValueError("max_risk_per_trade_pct required when tiered compound is disabled")
            nominal_risk_pct = effective_risk_pct = p.max_risk_per_trade_pct

        basis_equity = equity
        cb_val = "equity"
        de_risk_applied = False
        de_risk_reason: str | None = None
        if effective_capital_policy is not None:
            resolved_inst = candidate.instance_id or getattr(getattr(effective_capital_policy, "scope", None), "instance_id", None) or candidate.strategy_id
            effective_losses = context.consecutive_losses
            if effective_losses is None and resolved_inst and resolved_inst in context.instance_loss_streaks:
                effective_losses = context.instance_loss_streaks[resolved_inst]
            derisk_cfg = getattr(effective_capital_policy, "derisk", None)
            if (derisk_cfg is not None
                    and getattr(getattr(derisk_cfg, "mode", None), "value", None) == "allow_derisk"
                    and effective_losses is None):
                reasons.append("DERISK_LOSS_STREAK_UNAVAILABLE")
            if (
                derisk_cfg is not None
                and getattr(getattr(derisk_cfg, "mode", None), "value", None) == "allow_derisk"
                and effective_risk_pct is not None
                and effective_risk_pct > 0
                and derisk_cfg.de_risk_after_losses is not None
                and effective_losses is not None
                and effective_losses >= derisk_cfg.de_risk_after_losses
            ):
                reduced = effective_risk_pct * derisk_cfg.de_risk_factor
                if derisk_cfg.min_effective_risk_pct is not None:
                    reduced = max(derisk_cfg.min_effective_risk_pct, reduced)
                if reduced < effective_risk_pct:
                    effective_risk_pct = reduced
                    de_risk_applied = True
                    de_risk_reason = "CONSECUTIVE_LOSS_DERISK"
            cb = getattr(effective_capital_policy, "capital_basis", None)
            cb_val = cb.value if hasattr(cb, "value") else str(cb or "equity")
            if cb_val == "balance":
                basis_equity = D(str(account.balance))
            elif cb_val == "allocated":
                if resolved_inst and resolved_inst in context.instance_virtual_equities:
                    virt = context.instance_virtual_equities[resolved_inst]
                    if virt is None:
                        reasons.append("VIRTUAL_CAPITAL_UNAVAILABLE")
                        basis_equity = D("0")
                    elif virt <= 0:
                        reasons.append("VIRTUAL_CAPITAL_DEPLETED")
                        basis_equity = D("0")
                    else:
                        basis_equity = virt
                else:
                    basis_equity = D(str(getattr(effective_capital_policy, "allocated_capital_amount", None) or equity))

        per_trade_budget = self._bounded_budget(
            self._pct_amount(basis_equity, effective_risk_pct),
            None if strategy_risk_pct is not None else p.max_risk_per_trade_amount,
        )
        # The nominal sizing target is distinct from the configured hard per-trade ceiling.
        hard_trade_caps: dict[str, Decimal] = {}
        if p.max_risk_per_trade_pct is not None:
            hard_trade_caps["ACCOUNT_EQUITY_PERCENT"] = self._pct_amount(equity, p.max_risk_per_trade_pct)
        if p.max_risk_per_trade_amount is not None:
            hard_trade_caps["ACCOUNT_ABSOLUTE"] = p.max_risk_per_trade_amount
        if effective_capital_policy is not None:
            instance_cap = getattr(getattr(effective_capital_policy, "caps", None), "max_risk_per_trade_pct", None)
            if instance_cap is not None:
                hard_trade_caps["EFFECTIVE_INSTANCE_PERCENT"] = self._pct_amount(basis_equity, instance_cap)
        hard_trade_budget = min(hard_trade_caps.values()) if hard_trade_caps else None
        raw_hard_trade_budget = hard_trade_budget
        raw_nominal_sizing_budget = per_trade_budget
        owner_sizing_budget = bool(getattr(effective_capital_policy, "owner_sizing_budget", False))
        if owner_sizing_budget and hard_trade_budget is not None:
            # Leave headroom for model error without rounding money to a currency-specific grid.
            hard_trade_budget *= OWNER_SIZING_BUDGET_FACTOR
            per_trade_budget = min(per_trade_budget, hard_trade_budget)
        sizing_budget = per_trade_budget
        is_fixed_lot = (eff_sizing_mode == "fixed_lot" if effective_capital_policy is not None
                        else strategy_owned and candidate.sizing_mode == "fixed_lot")
        if (hard_trade_budget is not None and not is_fixed_lot
                and sizing_budget is not None and sizing_budget > hard_trade_budget):
            # SSOT-02: a nominal target (or tiered compound level) is a sizing
            # target, so size down to the configured hard per-trade ceiling
            # instead of denying a valid setup. Fixed-lot and minimum-lot still
            # cannot exceed it.
            sizing_budget = hard_trade_budget
        if (approved_volume is None and not is_fixed_lot
                and sizing_budget is not None and initial_sizing_headroom < D("1")):
            # Reserve price-drift headroom on initial scan sizing only; fresh
            # pre-send revalidation still enforces the full risk_budget cap.
            sizing_budget = sizing_budget * initial_sizing_headroom
        instance_open_risk_budget = None
        instance_order_limit = None
        if effective_capital_policy is not None:
            caps = effective_capital_policy.declared_caps
            if caps.max_total_open_risk_pct is not None:
                instance_open_risk_budget = self._pct_amount(basis_equity, caps.max_total_open_risk_pct)
            instance_order_limit = caps.max_active_orders
        daily_budget = self._bounded_budget(
            self._pct_amount(daily_reference, p.daily_loss_limit_pct), p.daily_loss_limit_amount
        )
        weekly_budget = self._bounded_budget(
            self._pct_amount(weekly_reference, p.weekly_loss_limit_pct), p.weekly_loss_limit_amount
        )
        dd_budget = self._bounded_budget(self._pct_amount(equity, p.max_drawdown_pct), p.max_drawdown_amount)

        # Existing exposure must remain priceable even without an account risk ceiling.
        for existing in context.existing_positions:
            position = existing.position
            if position.sl <= 0:
                reasons.append("UNPROTECTED_EXISTING_POSITION")
                continue
            remaining_pnl = self._calculated_decimal(lambda: calc_profit(
                position.side,
                position.symbol,
                D(str(position.volume)),
                D(str(position.price_current)),
                D(str(position.sl)),
            ))
            if remaining_pnl is None:
                reasons.append("INVALID_EXISTING_RISK_CALC")
        for pending in context.pending_exposures:
            pending_pnl = self._calculated_decimal(lambda pending=pending: calc_profit(
                pending.side, pending.symbol, pending.volume, pending.entry, pending.stop_loss,
            ))
            if pending_pnl is None:
                reasons.append("INVALID_PENDING_RISK_CALC")
        has_daily_cap = (p.daily_loss_limit_pct < D("100")) or (p.daily_loss_limit_amount is not None)
        has_weekly_cap = (p.weekly_loss_limit_pct < D("100")) or (p.weekly_loss_limit_amount is not None)
        has_dd_cap = (p.max_drawdown_pct < D("100")) or (p.max_drawdown_amount is not None)
        effective_daily_loss = context.daily_realized_loss_amount + context.floating_loss_amount
        effective_weekly_loss = context.weekly_realized_loss_amount + context.floating_loss_amount
        if has_daily_cap and effective_daily_loss >= daily_budget:
            reasons.append("DAILY_LOSS_LIMIT")
        if has_weekly_cap and effective_weekly_loss >= weekly_budget:
            reasons.append("WEEKLY_LOSS_LIMIT")
        if has_dd_cap and context.drawdown_amount >= dd_budget:
            reasons.append("DRAWDOWN_LIMIT")

        minimum_lot_applied = False
        fresh_loss: Decimal | None = None
        fresh_fee: Decimal | None = None
        eff_vol = None
        if effective_capital_policy is not None and eff_sizing_mode == "fixed_lot":
            eff_vol = getattr(effective_capital_policy, "fixed_volume", None)
        if effective_capital_policy is not None:
            active_prop_volume = D(str(eff_vol)) if eff_sizing_mode == "fixed_lot" and eff_vol is not None else None
        else:
            active_prop_volume = candidate.proposed_volume
        repricing = approved_volume is not None
        if repricing and active_prop_volume is not None and approved_volume != active_prop_volume:
            reasons.append("APPROVED_VOLUME_POLICY_MISMATCH")
        if repricing and active_prop_volume is None:
            active_prop_volume = approved_volume
        if active_prop_volume is not None:
            prop_vol = active_prop_volume
            minimum = D(str(contract.volume_min))
            maximum = D(str(contract.volume_max))
            step = D(str(contract.volume_step))
            valid_volume = (prop_vol.is_finite() and minimum <= prop_vol <= maximum
                            and (prop_vol - minimum) % step == 0)
            if not valid_volume:
                reasons.append("FIXED_VOLUME_INVALID_BROKER_STEP")

            pnl = self._calculated_decimal(
                lambda: calc_profit(candidate.side, candidate.symbol, prop_vol, executable, stop_loss)
            ) if valid_volume else None
            if pnl is None or pnl == 0 or (repricing and pnl > 0):
                if valid_volume:
                    reasons.append("INVALID_PROFIT_CALC")
                volume = D("0")
                projected_loss = D("0")
                margin = D("0")
                effective_loss_for_caps = D("0")
            else:
                volume = prop_vol
                projected_loss = abs(pnl) + p.conservative_fee_per_lot * prop_vol
                effective_loss_for_caps = projected_loss
                if repricing:
                    fresh_loss = projected_loss
                    fresh_fee = p.conservative_fee_per_lot * prop_vol
                if prices.changed and (not repricing or eff_sizing_mode == "fixed_lot"
                                       or candidate.sizing_mode == "fixed_lot"):
                    # Fixed-lot strategy owns its volume: allow tiny
                    # broker-grid variation *only* up to a configured fraction
                    # of its originally intended monetary stop loss.
                    # This is NOT extra percentage points of account equity.
                    # Risk-budget strategies are always resized to remain
                    # at/below their exact original percentage budget.
                    original_pnl = self._calculated_decimal(lambda: calc_profit(
                        candidate.side, candidate.symbol, prop_vol,
                        prices.raw_risk_entry, prices.raw_stop_loss,
                    ))
                    if original_pnl is None or original_pnl == 0:
                        reasons.append("ORIGINAL_RISK_CALC_UNAVAILABLE")
                    else:
                        original_loss = abs(original_pnl) + p.conservative_fee_per_lot * prop_vol
                        tolerance_pct = p.max_price_rounding_risk_increase_pct
                        allowed = original_loss * (D("1") + tolerance_pct / D("100"))
                        alignment_evidence["original_fixed_lot_loss"] = str(original_loss)
                        alignment_evidence["normalized_fixed_lot_loss"] = str(projected_loss)
                        alignment_evidence["max_fixed_lot_risk_increase_pct"] = str(tolerance_pct)
                        alignment_evidence["actual_fixed_lot_risk_increase_pct"] = str(
                            (projected_loss - original_loss) / original_loss * D("100")
                        )
                        if projected_loss > allowed:
                            reasons.append("NORMALIZED_FIXED_VOLUME_RISK_INCREASE")
                calculated_margin = self._calculated_decimal(
                    lambda: calc_margin(candidate.side, candidate.symbol, volume, executable)
                )
                if calculated_margin is None or calculated_margin < 0:
                    reasons.append("INVALID_MARGIN_CALC")
                    margin = D("0")
                else:
                    margin = calculated_margin
        else:
            min_vol = D(str(contract.volume_min))
            min_pnl = self._calculated_decimal(
                lambda: calc_profit(candidate.side, candidate.symbol, min_vol, executable, stop_loss)
            )
            if min_pnl is None or min_pnl == 0:
                min_profit_valid = False
                reasons.append("INVALID_PROFIT_CALC")
                min_loss = D("0")
                min_all_in_loss = D("0")
                raw_volume = D("0")
            else:
                min_profit_valid = True
                min_loss = abs(min_pnl)
                min_all_in_loss = min_loss + p.conservative_fee_per_lot * min_vol
                risk_per_lot = min_all_in_loss / min_vol
                raw_volume = sizing_budget / risk_per_lot if risk_per_lot > 0 else D("0")

            upper_volume = self._floor_volume(raw_volume, contract)
            eff_floor = getattr(effective_capital_policy, "min_lot_floor", None) if effective_capital_policy is not None else None
            eff_floor_val = eff_floor.value if hasattr(eff_floor, "value") else str(eff_floor or "broker")
            allow_broker_min_floor = (eff_floor_val == "broker")
            # SSOT-02: the broker minimum is a floor for an otherwise eligible
            # positive sizing target, never an exemption from hard limits.
            if (min_profit_valid and upper_volume <= 0 and sizing_budget > 0
                    and allow_broker_min_floor):
                upper_volume = min_vol
                minimum_lot_applied = True
            volume = D("0")
            projected_loss = D("0")
            margin = D("0")
            effective_loss_for_caps = D("0")
            if upper_volume <= 0:
                # No valid positive sizing target or broker-floor permission.
                reasons.append("MIN_VOLUME_EXCEEDS_RISK")
                if min_profit_valid:
                    effective_loss_for_caps = min_all_in_loss
                    if min_all_in_loss > sizing_budget:
                        reasons.append("PER_TRADE_RISK_LIMIT")
            else:
                minimum = D(str(contract.volume_min))
                step = D(str(contract.volume_step))
                max_index = int(((upper_volume - minimum) / step).to_integral_value(rounding=ROUND_FLOOR))
                low = 0
                high = max_index
                calc_failed = False
                min_trial_loss: Decimal | None = None
                while low <= high:
                    mid = (low + high) // 2
                    trial_volume = minimum + step * D(mid)
                    trial_pnl = self._calculated_decimal(
                        lambda trial_volume=trial_volume: calc_profit(
                            candidate.side, candidate.symbol, trial_volume, executable, stop_loss
                        )
                    )
                    if trial_pnl is None:
                        reasons.append("INVALID_PROFIT_CALC")
                        calc_failed = True
                        break
                    trial_loss = abs(trial_pnl) + p.conservative_fee_per_lot * trial_volume
                    if mid == 0:
                        min_trial_loss = trial_loss
                    if trial_loss <= sizing_budget or (minimum_lot_applied and trial_volume == min_vol and trial_loss > 0):
                        volume = trial_volume
                        projected_loss = trial_loss
                        low = mid + 1
                    else:
                        high = mid - 1
                if not calc_failed and volume <= 0:
                    # Nonlinear broker profit at min_vol exceeded per_trade_budget; never force min-lot.
                    reasons.append("MIN_VOLUME_EXCEEDS_RISK")
                    reasons.append("PER_TRADE_RISK_LIMIT")
                    if min_trial_loss is not None:
                        effective_loss_for_caps = min_trial_loss
                    elif min_profit_valid:
                        effective_loss_for_caps = min_all_in_loss
                if volume > 0:
                    calculated_margin = self._calculated_decimal(
                        lambda: calc_margin(candidate.side, candidate.symbol, volume, executable)
                    )
                    if calculated_margin is None or calculated_margin < 0:
                        reasons.append("INVALID_MARGIN_CALC")
                    else:
                        margin = calculated_margin
                    effective_loss_for_caps = projected_loss
        is_fixed_lot = (eff_sizing_mode == "fixed_lot" if effective_capital_policy is not None
                        else strategy_owned and candidate.sizing_mode == "fixed_lot")
        # At pre-send the nominal target cannot resize an approved order. A
        # newly active de-risk rule can still veto it; all hard caps bind below.
        zero_sizing_veto = repricing and not is_fixed_lot and sizing_budget <= 0
        if zero_sizing_veto:
            reasons.append("PER_TRADE_RISK_LIMIT")
        sizing_veto = (effective_loss_for_caps > sizing_budget and not is_fixed_lot
                       and not minimum_lot_applied and (not repricing or de_risk_applied))
        if sizing_veto:
            reasons.append("PER_TRADE_RISK_LIMIT")
        hard_cap_veto = hard_trade_budget is not None and effective_loss_for_caps > hard_trade_budget
        if hard_cap_veto:
            if minimum_lot_applied:
                reasons.append("MIN_VOLUME_EXCEEDS_RISK")
            reasons.append("PER_TRADE_RISK_LIMIT")
        if approved_limit_entry is not None and quote_entry != approved_limit_entry:
            reasons.append("APPROVED_LIMIT_ENTRY_CHANGED")
        reserve = equity * p.min_margin_reserve_pct / D("100")
        if D(str(account.margin_free)) - margin < reserve:
            reasons.append("MARGIN_RESERVE_LIMIT")

        cap_policy_fp = None
        risk_dec_fp = None
        if effective_capital_policy is not None:
            cap_policy_fp = getattr(effective_capital_policy, "fingerprint", None)
            from forex_ai.risk.capital_profile import risk_decision_fingerprint
            try:
                acct_fp = getattr(effective_capital_policy, "account_fingerprint", None)
                risk_dec_fp = risk_decision_fingerprint(
                    effective_capital_policy,
                    candidate_id=candidate.candidate_id,
                    config_revision=candidate.config_revision or effective_capital_policy.fingerprint,
                    account_fingerprint=acct_fp,
                )
            except Exception:
                risk_dec_fp = None
        if candidate.config_revision is not None and risk_dec_fp is None:
            reasons.append("RISK_DECISION_IDENTITY_UNAVAILABLE")

        if fresh_audit is not None:
            audit_components = {
                key: _audit_amount(value) for key, value in hard_trade_caps.items()
            }
            triggers: list[str] = []
            if zero_sizing_veto:
                triggers.append("NONPOSITIVE_FRESH_SIZING_BUDGET")
            if sizing_veto and de_risk_applied:
                triggers.append("ACTIVE_DERISK_SIZING_BUDGET")
            if hard_cap_veto:
                triggers.append("HARD_PER_TRADE_CEILING")
            priced_loss = _audit_amount(fresh_loss)
            fresh_audit.update({
                "evaluation": "PRICED" if priced_loss is not None else "UNPRICEABLE",
                "capital_basis_amount": _audit_amount(basis_equity),
                "capital_basis": cb_val if cb_val in {"equity", "balance", "allocated"} else "unknown",
                "fixed_lot": is_fixed_lot,
                "risk_entry": _audit_amount(executable, positive=True),
                "stop_loss": _audit_amount(stop_loss, positive=True),
                "fresh_projected_loss": priced_loss,
                "fresh_fee": _audit_amount(fresh_fee),
                "nominal_sizing_budget": _audit_amount(raw_nominal_sizing_budget) if not is_fixed_lot else None,
                "effective_sizing_budget": _audit_amount(sizing_budget) if not is_fixed_lot else None,
                "hard_cap_before_buffer": _audit_amount(raw_hard_trade_budget),
                "hard_cap_after_buffer": _audit_amount(hard_trade_budget),
                "hard_cap_components": audit_components,
                "tightest_hard_cap_components": [
                    key for key, amount in audit_components.items()
                    if amount is not None and hard_trade_caps[key] == raw_hard_trade_budget
                ],
                "headroom_factor": str(OWNER_SIZING_BUDGET_FACTOR) if owner_sizing_budget
                and hard_trade_budget is not None else None,
                "active_derisk": de_risk_applied,
                "risk_veto_triggers": triggers,
                "hard_cap_excess": _audit_amount(fresh_loss - hard_trade_budget)
                if priced_loss is not None and fresh_loss is not None and hard_trade_budget is not None
                and hard_cap_veto else None,
                "active_derisk_sizing_excess": _audit_amount(fresh_loss - sizing_budget)
                if priced_loss is not None and fresh_loss is not None and sizing_veto and de_risk_applied else None,
            })

        unique = tuple(dict.fromkeys(reasons))
        approved = not unique
        if not approved:
            # A denied plan reserved nothing, so it cannot claim the broker floor.
            minimum_lot_applied = False
        return BrokerRiskResult(
            candidate_id=candidate.candidate_id,
            side=candidate.side,
            approved=approved,
            reason_codes=unique,
            normalized_symbol=contract.symbol,
            normalized_volume=volume if approved else D("0"),
            executable_entry=quote_entry,
            risk_entry=executable,
            stop_loss=stop_loss,
            take_profit=take_profit,
            projected_loss_account_currency=projected_loss if approved else D("0"),
            margin_required=margin if approved else D("0"),
            risk_profile_fingerprint=p.fingerprint,
            safety_snapshot_fingerprint=safety.fingerprint,
            expires_at_utc=candidate.expires_at_utc.astimezone(timezone.utc),
            equity_before_entry=equity,
            risk_budget=projected_loss if is_fixed_lot else per_trade_budget,
            nominal_risk_pct=nominal_risk_pct,
            level=level,
            level_baseline=v0,
            level_baseline_source=baseline_source,
            conservative_fee_per_lot=p.conservative_fee_per_lot,
            price_normalization=alignment_evidence,
            minimum_lot_applied=minimum_lot_applied,
            approved_volume_repriced=repricing,
            fresh_risk_evidence=fresh_audit,
            instance_open_risk_budget=instance_open_risk_budget,
            instance_order_limit=instance_order_limit,
            lifetime_hwm_status=context.lifetime_hwm_status,
            capital_policy_fingerprint=cap_policy_fp,
            risk_decision_fingerprint=risk_dec_fp,
            de_risk_applied=de_risk_applied,
            de_risk_reason=de_risk_reason,
            requested_risk_pct=nominal_risk_pct,
            effective_risk_pct=effective_risk_pct if effective_risk_pct and effective_risk_pct > 0 else nominal_risk_pct,
            binding_cap=unique[0] if unique else None,
            applied_config_fingerprint=candidate.config_revision if isinstance(candidate.config_revision, str) else None,
        )
