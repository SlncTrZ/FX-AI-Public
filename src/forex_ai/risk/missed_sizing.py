"""Missed Setup Sizing Adapter.
Wing: risk | Topic: missed_sizing | Updated: 2026-12-03 14:12

Pure, deterministic sizing calculation for missed setup simulation and journaling.
Does NOT execute broker orders or mutate database state.
Reuses TieredCompoundRiskEngine and financial conversion formulas.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass
from decimal import Decimal, ROUND_FLOOR
from typing import Any, Callable

from forex_ai.risk.sizing_policy import SizingPolicy, load_sizing_policy
from forex_ai.risk.tiered_compound import TieredCompoundRiskEngine
from forex_ai.risk.capital_profile import OWNER_SIZING_BUDGET_FACTOR

D = Decimal

ProfitCalculator = Callable[[str, str, Decimal, Decimal, Decimal], Decimal]


def compute_contract_fingerprint(
    symbol: str,
    contract_size: Decimal,
    volume_min: Decimal,
    volume_max: Decimal,
    volume_step: Decimal,
    point: Decimal,
    digits: int,
) -> str:
    """Generate SHA256 fingerprint for symbol contract specifications."""
    raw = f"{symbol}|{contract_size}|{volume_min}|{volume_max}|{volume_step}|{point}|{digits}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class MissedSizingInput:
    """Immutable input parameters for pure missed setup sizing."""
    symbol: str
    side: str
    entry_price: Decimal
    stop_loss: Decimal
    equity: Decimal
    initial_deposit: Decimal
    contract_size: Decimal
    volume_min: Decimal = D("0.01")
    volume_max: Decimal = D("100.0")
    volume_step: Decimal = D("0.01")
    point: Decimal = D("0.0001")
    digits: int = 5
    previous_level: int | None = None
    conservative_fee_per_lot: Decimal = D("0")
    commission_per_lot_roundtrip: Decimal = D("0")
    slippage_points: Decimal = D("0")
    quote_to_account_rate: Decimal = D("1.0")
    fixed_lot: Decimal | None = None
    allow_forced_min_lot: bool = False
    max_risk_per_trade_pct: Decimal | None = None  # None = pure LEVEL_COMPOUND (no cap)
    policy: SizingPolicy | None = None
    sizing_mode: str | None = None
    proposed_risk_pct: Decimal | None = None
    level_policy: str | None = None
    owner_sizing_budget: bool = False
    owner_account_ceiling: Decimal | None = None


@dataclass(frozen=True)
class MissedSizingResult:
    """Typed result of pure missed sizing calculation."""
    feasible: bool
    reason: str
    equity: Decimal
    initial_deposit: Decimal
    current_level: int
    previous_level: int | None
    nominal_risk_pct: Decimal
    effective_risk_pct: Decimal
    risk_budget: Decimal
    sl_distance: Decimal
    raw_volume: Decimal
    final_volume: Decimal
    initial_risk: Decimal        # total stop + fee exposure at final volume
    stop_exposure: Decimal       # loss due to price movement
    fee_exposure: Decimal        # fees, commissions and slippage
    loss_per_lot: Decimal        # all-in loss per 1.0 lot
    contract_size: Decimal
    is_drawdown_mode: bool
    cost_assumptions: dict[str, Any]
    policy_fingerprint: str
    contract_fingerprint: str
    is_legacy_fallback: bool = False

    def to_evidence_dict(self) -> dict[str, Any]:
        """Serialize sizing evidence for journal payloads and audit records."""
        return {
            "feasible": self.feasible,
            "reason": self.reason,
            "equity": str(self.equity),
            "initial_deposit": str(self.initial_deposit),
            "current_level": self.current_level,
            "previous_level": self.previous_level,
            "nominal_risk_pct": str(self.nominal_risk_pct),
            "effective_risk_pct": str(self.effective_risk_pct),
            "risk_budget": str(self.risk_budget),
            "sl_distance": str(self.sl_distance),
            "raw_volume": str(self.raw_volume),
            "final_volume": str(self.final_volume),
            "initial_risk": str(self.initial_risk),
            "stop_exposure": str(self.stop_exposure),
            "fee_exposure": str(self.fee_exposure),
            "loss_per_lot": str(self.loss_per_lot),
            "contract_size": str(self.contract_size),
            "is_drawdown_mode": self.is_drawdown_mode,
            "cost_assumptions": self.cost_assumptions,
            "policy_fingerprint": self.policy_fingerprint,
            "contract_fingerprint": self.contract_fingerprint,
            "is_legacy_fallback": self.is_legacy_fallback,
        }


def calculate_missed_sizing(
    input_data: MissedSizingInput,
    *,
    calc_profit: ProfitCalculator | None = None,
) -> MissedSizingResult:
    """Pure, deterministic sizing calculation for missed setups.

    Reuses TieredCompoundRiskEngine for level and nominal risk fraction.
    Applies cap precedence (LEVEL_COMPOUND unconstrained vs explicit cap).
    Computes all-in loss per lot (stop loss distance + fees + slippage + currency conversion).
    Never sends orders or writes to database.
    """
    contract_fp = compute_contract_fingerprint(
        symbol=input_data.symbol,
        contract_size=input_data.contract_size,
        volume_min=input_data.volume_min,
        volume_max=input_data.volume_max,
        volume_step=input_data.volume_step,
        point=input_data.point,
        digits=input_data.digits,
    )
    policy = input_data.policy or load_sizing_policy()
    policy_fp = policy.fingerprint

    # Input validation: check for finite numbers
    checked_numerics = (
        input_data.entry_price, input_data.stop_loss, input_data.equity,
        input_data.initial_deposit, input_data.contract_size,
        input_data.volume_min, input_data.volume_max, input_data.volume_step,
        input_data.point, input_data.conservative_fee_per_lot,
        input_data.commission_per_lot_roundtrip, input_data.slippage_points,
        input_data.quote_to_account_rate,
    )
    if any(not val.is_finite() for val in checked_numerics):
        return _make_infeasible_result(input_data, "INVALID_NUMERIC_VALUE", policy_fp, contract_fp)

    if input_data.fixed_lot is not None and not input_data.fixed_lot.is_finite():
        return _make_infeasible_result(input_data, "INVALID_NUMERIC_VALUE", policy_fp, contract_fp)

    if input_data.max_risk_per_trade_pct is not None and not input_data.max_risk_per_trade_pct.is_finite():
        return _make_infeasible_result(input_data, "INVALID_NUMERIC_VALUE", policy_fp, contract_fp)

    if input_data.equity <= 0:
        return _make_infeasible_result(input_data, "INVALID_EQUITY", policy_fp, contract_fp)
    if input_data.sizing_mode == "risk_budget" and (
        not isinstance(input_data.proposed_risk_pct, Decimal)
        or not input_data.proposed_risk_pct.is_finite()
        or not D("0") < input_data.proposed_risk_pct <= D("100")
    ):
        return _make_infeasible_result(input_data, "INVALID_STRATEGY_RISK_PERCENT", policy_fp, contract_fp)

    if input_data.level_policy is not None and input_data.level_policy not in {"off", "factor", "absolute"}:
        return _make_infeasible_result(input_data, "INVALID_LEVEL_POLICY", policy_fp, contract_fp)

    if input_data.initial_deposit <= 0:
        return _make_infeasible_result(input_data, "INVALID_INITIAL_DEPOSIT", policy_fp, contract_fp)

    if input_data.contract_size <= 0:
        return _make_infeasible_result(input_data, "INVALID_CONTRACT_SIZE", policy_fp, contract_fp)

    if (
        input_data.volume_min <= 0
        or input_data.volume_step <= 0
        or input_data.volume_max < input_data.volume_min
    ):
        return _make_infeasible_result(input_data, "INVALID_VOLUME_SPEC", policy_fp, contract_fp)

    if input_data.side not in {"BUY", "SELL"}:
        return _make_infeasible_result(input_data, "INVALID_SIDE", policy_fp, contract_fp)

    if input_data.entry_price <= 0 or input_data.stop_loss <= 0:
        return _make_infeasible_result(input_data, "INVALID_PRICE", policy_fp, contract_fp)

    if input_data.side == "BUY" and input_data.stop_loss >= input_data.entry_price:
        return _make_infeasible_result(input_data, "INVALID_PRICE_ORDER_BUY", policy_fp, contract_fp)

    if input_data.side == "SELL" and input_data.stop_loss <= input_data.entry_price:
        return _make_infeasible_result(input_data, "INVALID_PRICE_ORDER_SELL", policy_fp, contract_fp)

    sl_distance = abs(input_data.entry_price - input_data.stop_loss)
    if sl_distance <= 0:
        return _make_infeasible_result(input_data, "ZERO_STOP_DISTANCE", policy_fp, contract_fp)

    # Calculate Level and Risk Budget via TieredCompoundRiskEngine
    tiered_engine = TieredCompoundRiskEngine(input_data.initial_deposit, policy=policy)
    eval_res = tiered_engine.evaluate_budget(input_data.equity, input_data.previous_level)
    level = eval_res.level
    nominal_risk_pct = eval_res.risk_pct * D("100")

    # Select a nominal target by mode, apply level_policy, then apply the Owner hard cap.
    effective_risk_pct = nominal_risk_pct
    if input_data.sizing_mode == "risk_budget":
        assert input_data.proposed_risk_pct is not None
        lp = input_data.level_policy or "off"
        if lp == "absolute":
            effective_risk_pct = eval_res.risk_pct * D("100")
        elif lp == "factor":
            base_fraction = tiered_engine.get_risk_pct(0)
            effective_risk_pct = input_data.proposed_risk_pct * eval_res.risk_pct / base_fraction
        else:
            effective_risk_pct = input_data.proposed_risk_pct
    cap = input_data.max_risk_per_trade_pct
    hard_budget = None
    if cap is not None and cap > 0:
        effective_risk_pct = min(effective_risk_pct, cap)
        hard_budget = input_data.equity * (cap / D("100"))
    risk_budget = input_data.equity * (effective_risk_pct / D("100"))
    if input_data.owner_sizing_budget and hard_budget is not None:
        account_ceiling = input_data.owner_account_ceiling
        if account_ceiling is not None:
            if not account_ceiling.is_finite() or account_ceiling <= 0:
                return _make_infeasible_result(input_data, "INVALID_NUMERIC_VALUE", policy_fp, contract_fp)
            hard_budget = min(hard_budget, account_ceiling)
        hard_budget *= OWNER_SIZING_BUDGET_FACTOR
        risk_budget = min(risk_budget, hard_budget)

    # Compute loss per lot
    if calc_profit is not None:
        pnl_min = calc_profit(
            input_data.side,
            input_data.symbol,
            input_data.volume_min,
            input_data.entry_price,
            input_data.stop_loss,
        )
        base_loss_per_lot = abs(D(str(pnl_min))) / input_data.volume_min
    elif "JPY" in input_data.symbol.upper():
        base_loss_per_lot = (sl_distance * input_data.contract_size) / input_data.entry_price
    else:
        base_loss_per_lot = (sl_distance * input_data.contract_size) * input_data.quote_to_account_rate

    # Fee and slippage calculation
    conservative_fee = max(D("0"), input_data.conservative_fee_per_lot)
    commission = max(D("0"), input_data.commission_per_lot_roundtrip)
    slippage_rate = (
        (D("1.0") / input_data.entry_price)
        if "JPY" in input_data.symbol.upper()
        else input_data.quote_to_account_rate
    )
    slippage_cost = (
        max(D("0"), input_data.slippage_points) * input_data.point * input_data.contract_size * slippage_rate
    )
    all_in_fee_per_lot = conservative_fee + commission + slippage_cost
    loss_per_lot = base_loss_per_lot + all_in_fee_per_lot

    has_fees = (conservative_fee > 0 or commission > 0 or slippage_cost > 0)
    cost_assumptions: dict[str, Any] = {
        "conservative_fee_per_lot": str(conservative_fee),
        "commission_per_lot_roundtrip": str(commission),
        "slippage_points": str(input_data.slippage_points),
        "slippage_cost_per_lot": str(slippage_cost),
        "all_in_fee_per_lot": str(all_in_fee_per_lot),
        "quote_to_account_rate": str(input_data.quote_to_account_rate),
        "all_in_fees_included": has_fees,
    }

    if loss_per_lot <= 0:
        return _make_infeasible_result(
            input_data, "ZERO_LOSS_PER_LOT", policy_fp, contract_fp,
            level=level, nominal_risk_pct=nominal_risk_pct,
            effective_risk_pct=effective_risk_pct, risk_budget=risk_budget,
            sl_distance=sl_distance, is_drawdown=eval_res.is_drawdown_mode,
            cost_assumptions=cost_assumptions,
        )

    # Volume sizing
    if input_data.fixed_lot is not None:
        fixed_vol = input_data.fixed_lot
        if fixed_vol <= 0:
            return _make_infeasible_result(
                input_data, "INVALID_FIXED_LOT", policy_fp, contract_fp,
                level=level, nominal_risk_pct=nominal_risk_pct,
                effective_risk_pct=effective_risk_pct, risk_budget=risk_budget,
                sl_distance=sl_distance, is_drawdown=eval_res.is_drawdown_mode,
                cost_assumptions=cost_assumptions,
            )
        projected_risk = fixed_vol * loss_per_lot
        if projected_risk > risk_budget:
            return MissedSizingResult(
                feasible=False,
                reason="FIXED_LOT_EXCEEDS_RISK_BUDGET",
                equity=input_data.equity,
                initial_deposit=input_data.initial_deposit,
                current_level=level,
                previous_level=input_data.previous_level,
                nominal_risk_pct=nominal_risk_pct,
                effective_risk_pct=effective_risk_pct,
                risk_budget=risk_budget,
                sl_distance=sl_distance,
                raw_volume=fixed_vol,
                final_volume=D("0"),
                initial_risk=D("0"),
                stop_exposure=D("0"),
                fee_exposure=D("0"),
                loss_per_lot=loss_per_lot,
                contract_size=input_data.contract_size,
                is_drawdown_mode=eval_res.is_drawdown_mode,
                cost_assumptions=cost_assumptions,
                policy_fingerprint=policy_fp,
                contract_fingerprint=contract_fp,
                is_legacy_fallback=False,
            )
        final_volume = min(input_data.volume_max, fixed_vol)
        raw_volume = fixed_vol
        feasible = True
        reason = f"FIXED_LOT_{final_volume}"
    else:
        raw_volume = risk_budget / loss_per_lot
        stepped_vol = (raw_volume // input_data.volume_step) * input_data.volume_step

        if stepped_vol < input_data.volume_min:
            if not input_data.allow_forced_min_lot:
                final_volume, feasible, reason = D("0"), False, "REJECT_MIN_LOT_RISK_BUDGET"
            elif hard_budget is not None and input_data.volume_min * loss_per_lot > hard_budget:
                final_volume, feasible, reason = D("0"), False, "MIN_LOT_EXCEEDS_RISK_CAP"
            else:
                final_volume, feasible, reason = input_data.volume_min, True, "BROKER_MINIMUM_APPLIED"
        else:
            final_volume = min(input_data.volume_max, stepped_vol)
            feasible = True
            reason = "SIZING_OK"

    stop_exposure = base_loss_per_lot * final_volume
    fee_exposure = all_in_fee_per_lot * final_volume
    initial_risk = stop_exposure + fee_exposure
    if reason == "BROKER_MINIMUM_APPLIED":
        effective_risk_pct = initial_risk / input_data.equity * D("100")

    return MissedSizingResult(
        feasible=feasible,
        reason=reason,
        equity=input_data.equity,
        initial_deposit=input_data.initial_deposit,
        current_level=level,
        previous_level=input_data.previous_level,
        nominal_risk_pct=nominal_risk_pct,
        effective_risk_pct=effective_risk_pct,
        risk_budget=risk_budget,
        sl_distance=sl_distance,
        raw_volume=raw_volume,
        final_volume=final_volume,
        initial_risk=initial_risk,
        stop_exposure=stop_exposure,
        fee_exposure=fee_exposure,
        loss_per_lot=loss_per_lot,
        contract_size=input_data.contract_size,
        is_drawdown_mode=eval_res.is_drawdown_mode,
        cost_assumptions=cost_assumptions,
        policy_fingerprint=policy_fp,
        contract_fingerprint=contract_fp,
        is_legacy_fallback=False,
    )


def _make_infeasible_result(
    input_data: MissedSizingInput,
    reason: str,
    policy_fp: str,
    contract_fp: str,
    *,
    level: int = -999,
    nominal_risk_pct: Decimal = D("0"),
    effective_risk_pct: Decimal = D("0"),
    risk_budget: Decimal = D("0"),
    sl_distance: Decimal = D("0"),
    is_drawdown: bool = True,
    cost_assumptions: dict[str, Any] | None = None,
) -> MissedSizingResult:
    return MissedSizingResult(
        feasible=False,
        reason=reason,
        equity=input_data.equity,
        initial_deposit=input_data.initial_deposit,
        current_level=level,
        previous_level=input_data.previous_level,
        nominal_risk_pct=nominal_risk_pct,
        effective_risk_pct=effective_risk_pct,
        risk_budget=risk_budget,
        sl_distance=sl_distance,
        raw_volume=D("0"),
        final_volume=D("0"),
        initial_risk=D("0"),
        stop_exposure=D("0"),
        fee_exposure=D("0"),
        loss_per_lot=D("0"),
        contract_size=input_data.contract_size,
        is_drawdown_mode=is_drawdown,
        cost_assumptions=cost_assumptions or {"all_in_fees_included": False},
        policy_fingerprint=policy_fp,
        contract_fingerprint=contract_fp,
        is_legacy_fallback=False,
    )


def label_legacy_missed_sizing(
    *,
    symbol: str,
    lot: Decimal = D("0.01"),
    contract_size: Decimal = D("100000"),
    equity: Decimal = D("10000"),
    initial_deposit: Decimal = D("10000"),
    reason: str = "LEGACY_MISSED_MISSING_EVIDENCE",
) -> MissedSizingResult:
    """Label legacy missed trade lacking dynamic compound evidence.

    Ensures legacy records are tagged explicitly without retroactively
    faking compound calculation results.
    """
    contract_fp = compute_contract_fingerprint(
        symbol=symbol,
        contract_size=contract_size,
        volume_min=lot,
        volume_max=lot,
        volume_step=lot,
        point=D("0.0001"),
        digits=5,
    )
    return MissedSizingResult(
        feasible=True,
        reason=reason,
        equity=equity,
        initial_deposit=initial_deposit,
        current_level=0,
        previous_level=None,
        nominal_risk_pct=D("0"),
        effective_risk_pct=D("0"),
        risk_budget=D("0"),
        sl_distance=D("0"),
        raw_volume=lot,
        final_volume=lot,
        initial_risk=D("0"),
        stop_exposure=D("0"),
        fee_exposure=D("0"),
        loss_per_lot=D("0"),
        contract_size=contract_size,
        is_drawdown_mode=False,
        cost_assumptions={"all_in_fees_included": False, "legacy": True},
        policy_fingerprint="legacy_untracked_policy_hash",
        contract_fingerprint=contract_fp,
        is_legacy_fallback=True,
    )


def create_missed_sizing_stub(
    *,
    symbol: str = "EURUSD",
    side: str = "BUY",
    feasible: bool = True,
    reason: str = "SIZING_OK",
    equity: Decimal = D("10000"),
    initial_deposit: Decimal = D("10000"),
    current_level: int = 0,
    previous_level: int | None = None,
    nominal_risk_pct: Decimal = D("3.0"),
    effective_risk_pct: Decimal = D("3.0"),
    risk_budget: Decimal = D("300.0"),
    sl_distance: Decimal = D("0.0050"),
    raw_volume: Decimal = D("0.60"),
    final_volume: Decimal = D("0.60"),
    initial_risk: Decimal = D("300.0"),
    stop_exposure: Decimal = D("300.0"),
    fee_exposure: Decimal = D("0.0"),
    loss_per_lot: Decimal = D("500.0"),
    contract_size: Decimal = D("100000"),
    is_drawdown_mode: bool = False,
    cost_assumptions: dict[str, Any] | None = None,
    policy_fingerprint: str = "stub_policy_hash_00000000000000000000000000000000",
    contract_fingerprint: str = "stub_contract_hash_00000000000000000000000000000000",
    is_legacy_fallback: bool = False,
) -> MissedSizingResult:
    """Fixture stub factory for Agent 3 / MeiLin unit and integration tests."""
    return MissedSizingResult(
        feasible=feasible,
        reason=reason,
        equity=equity,
        initial_deposit=initial_deposit,
        current_level=current_level,
        previous_level=previous_level,
        nominal_risk_pct=nominal_risk_pct,
        effective_risk_pct=effective_risk_pct,
        risk_budget=risk_budget,
        sl_distance=sl_distance,
        raw_volume=raw_volume,
        final_volume=final_volume,
        initial_risk=initial_risk,
        stop_exposure=stop_exposure,
        fee_exposure=fee_exposure,
        loss_per_lot=loss_per_lot,
        contract_size=contract_size,
        is_drawdown_mode=is_drawdown_mode,
        cost_assumptions=cost_assumptions or {"all_in_fees_included": False, "stub": True},
        policy_fingerprint=policy_fingerprint,
        contract_fingerprint=contract_fingerprint,
        is_legacy_fallback=is_legacy_fallback,
    )
