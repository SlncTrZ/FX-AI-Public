"""Tiered Compound Risk Engine — Phân bổ vốn lãi kép và giảm cấp rủi ro theo Level.
Wing: risk | Topic: tiered_compound | Updated: 2026-11-17 14:20

Mô hình định lượng theo config/sizing-policy.json (chuẩn hoá theo bảng tính Google Sheets V0=$1900):
- Vốn khởi tạo V0 luôn là Level 0.
- Tăng trưởng: L(E) = floor(ln(E/V0)/ln(1.1) + 1e-9) khi E >= V0.
- Sụt giảm: L(E) = -ceil(ln(E/V0)/ln(0.9) - 1e-9) khi E < V0.
- Bậc rủi ro:
    * 0 <= L <= 28: 3.0%
    * 29 <= L <= 34: 2.0%
    * 35 <= L <= 54: 1.0%
    * 55 <= L <= 65: 0.7%
    * 66 <= L <= 89: 0.5%
    * L >= 90: 0.2%
- Drawdown bands: L in [-2, -1]: 2.0%; L in [-5, -3]: 1.0%; L <= -6: 0.5%.
- Drawdown bands và minimum-lot policy cấu hình riêng; không bảo đảm lot tối thiểu nằm trong budget.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from decimal import Decimal
from typing import Optional
from forex_ai.risk.sizing_policy import load_sizing_policy

D = Decimal


def resolve_level_baseline(
    audited: Decimal | None, configured: Decimal | None = None,
) -> tuple[Decimal | None, str]:
    if audited is not None and audited.is_finite() and audited > 0:
        return audited, "AUDITED_BASELINE"
    return None, "UNAVAILABLE"


@dataclass(frozen=True)
class TieredRiskEvaluation:
    level: int
    risk_pct: Decimal
    risk_budget: Decimal
    is_drawdown_mode: bool
    status: str
    reason: str


@dataclass(frozen=True)
class TieredSizingEvidence:
    """Bằng chứng tính toán sizing cho audit và đối soát kế toán."""
    equity_before_entry: Decimal
    initial_deposit: Decimal
    previous_level: int | None
    current_level: int
    nominal_risk_pct: Decimal
    risk_budget: Decimal
    sl_distance: Decimal
    raw_volume: Decimal
    final_volume: Decimal
    contract_size: Decimal
    is_drawdown_mode: bool
    status: str
    rejection_reason: str | None = None
    effective_risk_pct: Decimal | None = None
    stop_exposure: Decimal | None = None
    fee_exposure: Decimal | None = None
    policy_fingerprint: str | None = None
    risk_pct_unit: str = "percent"


class TieredCompoundRiskEngine:
    def __init__(self, v0: Decimal, hysteresis_pct: Decimal | None = None, *, policy=None) -> None:
        if not v0.is_finite() or v0 <= 0:
            raise ValueError("Initial deposit V0 must be finite and > 0")
        self.v0 = v0
        self.policy = policy or load_sizing_policy()
        if hysteresis_pct is not None:
            if not hysteresis_pct.is_finite() or hysteresis_pct < 0 or hysteresis_pct >= 1:
                raise ValueError("hysteresis_pct must be finite and in [0, 1)")
            self.hysteresis_pct = hysteresis_pct
        else:
            self.hysteresis_pct = self.policy.hysteresis_pct

    def get_threshold(self, level: int) -> Decimal:
        """Tính ngưỡng vốn lý thuyết cho từng level."""
        if level >= 0:
            return self.v0 * (self.policy.growth_factor ** level)
        else:
            return self.v0 * (self.policy.decline_factor ** abs(level))

    def calculate_level(self, equity: Decimal, previous_level: Optional[int] = None) -> int:
        """Xác định Level dựa trên Equity thực tế, có bộ lọc trễ Hysteresis chống rung lắc."""
        if not equity.is_finite() or equity <= 0:
            return -999
        eq_float = float(equity)
        v0_float = float(self.v0)

        if equity >= self.v0:
            raw_lvl = int(math.floor((math.log(eq_float / v0_float) / math.log(float(self.policy.growth_factor))) + 1e-9))
        elif equity >= self.v0 * self.policy.decline_factor:
            raw_lvl = 0
        else:
            k = math.log(eq_float / v0_float) / math.log(float(self.policy.decline_factor))
            raw_lvl = -int(math.floor(k + 1e-9))

        if previous_level is None:
            return raw_lvl

        # Hysteresis dampening: yêu cầu vượt qua ngưỡng an toàn trước khi đổi level
        if raw_lvl > previous_level:
            target_thresh = self.get_threshold(previous_level + 1)
            if equity < target_thresh:
                return previous_level
            return raw_lvl
        elif raw_lvl < previous_level:
            curr_thresh = self.get_threshold(previous_level)
            lower_bound_with_hysteresis = curr_thresh * (D("1") - self.hysteresis_pct)
            if equity >= lower_bound_with_hysteresis:
                return previous_level
            return raw_lvl
        return raw_lvl

    def get_risk_pct(self, level: int) -> Decimal:
        """Trả về tỷ lệ rủi ro danh nghĩa (nominal risk pct) ứng với Level.
        
        Có cơ chế de-escalation thật sự:
        - Tăng trưởng (L >= 0): bậc rủi ro giảm dần theo quy mô vốn (3% -> 2% -> 1% -> 0.5%).
        - Sụt giảm (L < 0): giảm quy mô rủi ro để bảo toàn vốn sống sót:
            * -2 <= L < 0: 2.0%
            * -5 <= L < -2: 1.0%
            * L < -5: 0.5% (chế độ bảo toàn phòng thủ, không giữ 3% liều lĩnh)
        """
        for band in self.policy.bands:
            if band.max_level is None or level <= band.max_level:
                return band.risk_fraction
        raise ValueError("uncovered level")

    def evaluate_budget(
        self,
        equity: Decimal,
        previous_level: Optional[int] = None,
    ) -> TieredRiskEvaluation:
        """Đánh giá ngân sách rủi ro dựa trên Equity hiện tại."""
        if not equity.is_finite() or equity <= 0:
            return TieredRiskEvaluation(
                level=-999,
                risk_pct=D("0"),
                risk_budget=D("0"),
                is_drawdown_mode=True,
                status="INVALID_OR_ZERO_EQUITY",
                reason="EQUITY_NOT_POSITIVE_OR_NON_FINITE",
            )

        level = self.calculate_level(equity, previous_level)
        risk_pct = self.get_risk_pct(level)
        risk_budget = equity * risk_pct
        is_drawdown = level < 0

        status = "TIERED_OK"
        reason = f"LEVEL_{level}_RISK_{risk_pct * D('100')}%"
        if level < -5:
            status = "DEEP_DRAWDOWN_TRADING"
            reason = f"DEEP_DRAWDOWN_LEVEL_{level}_CONTINUE_MIN_LOT"

        return TieredRiskEvaluation(
            level=level,
            risk_pct=risk_pct,
            risk_budget=risk_budget,
            is_drawdown_mode=is_drawdown,
            status=status,
            reason=reason,
        )

    def calculate_sizing(
        self,
        *,
        equity: Decimal,
        stop_loss_distance: Decimal,
        contract_size: Decimal,
        symbol: str,
        price_ref: Decimal,
        volume_min: Decimal = D("0.01"),
        volume_max: Decimal = D("100.0"),
        volume_step: Decimal = D("0.01"),
        previous_level: Optional[int] = None,
        allow_forced_min_lot: bool = False,
        fee_per_lot: Decimal = D("0"),
        quote_to_account_rate: Decimal = D("1.0"),
        max_risk_per_trade_pct: Decimal | None = None,
    ) -> TieredSizingEvidence:
        """Tính toán khối lượng lệnh theo cấp độ vốn và ghi nhận bằng chứng đối soát."""
        eval_res = self.evaluate_budget(equity, previous_level)
        level = eval_res.level
        nominal_risk_pct = eval_res.risk_pct * D("100")
        if max_risk_per_trade_pct is not None and max_risk_per_trade_pct > 0:
            effective_risk_pct = min(nominal_risk_pct, max_risk_per_trade_pct)
        else:
            effective_risk_pct = nominal_risk_pct

        budget = equity * (effective_risk_pct / D("100")) if equity > 0 and equity.is_finite() else D("0")
        policy_fp = getattr(self.policy, "fingerprint", None)

        checked_numerics = (
            equity, stop_loss_distance, contract_size, price_ref,
            volume_min, volume_max, volume_step, fee_per_lot, quote_to_account_rate,
        )
        if any(not val.is_finite() for val in checked_numerics) or stop_loss_distance <= 0 or price_ref <= 0 or contract_size <= 0 or volume_min <= 0 or volume_step <= 0 or volume_max < volume_min or equity <= 0:
            return TieredSizingEvidence(
                equity_before_entry=equity,
                initial_deposit=self.v0,
                previous_level=previous_level,
                current_level=level,
                nominal_risk_pct=nominal_risk_pct,
                risk_budget=budget,
                sl_distance=stop_loss_distance,
                raw_volume=D("0"),
                final_volume=D("0"),
                contract_size=contract_size,
                is_drawdown_mode=eval_res.is_drawdown_mode,
                status=eval_res.status,
                rejection_reason="INVALID_INPUT_PARAMETERS",
                effective_risk_pct=effective_risk_pct,
                stop_exposure=D("0"),
                fee_exposure=D("0"),
                policy_fingerprint=policy_fp,
            )

        if "JPY" in symbol.upper():
            base_loss_per_lot = (stop_loss_distance * contract_size) / price_ref
        else:
            base_loss_per_lot = (stop_loss_distance * contract_size) * quote_to_account_rate

        loss_per_lot = base_loss_per_lot + fee_per_lot

        if loss_per_lot <= 0:
            return TieredSizingEvidence(
                equity_before_entry=equity,
                initial_deposit=self.v0,
                previous_level=previous_level,
                current_level=level,
                nominal_risk_pct=nominal_risk_pct,
                risk_budget=budget,
                sl_distance=stop_loss_distance,
                raw_volume=D("0"),
                final_volume=D("0"),
                contract_size=contract_size,
                is_drawdown_mode=eval_res.is_drawdown_mode,
                status=eval_res.status,
                rejection_reason="ZERO_LOSS_PER_LOT",
                effective_risk_pct=effective_risk_pct,
                stop_exposure=D("0"),
                fee_exposure=D("0"),
                policy_fingerprint=policy_fp,
            )

        raw_vol = budget / loss_per_lot
        stepped_vol = (raw_vol // volume_step) * volume_step
        rej_reason = None
        if stepped_vol < volume_min:
            # Kept as an input compatibility flag, never an authority to exceed risk.
            final_vol = D("0")
            rej_reason = "REJECT_MIN_LOT_RISK_BUDGET"
        else:
            final_vol = min(volume_max, stepped_vol)

        stop_exposure = base_loss_per_lot * final_vol
        fee_exposure = fee_per_lot * final_vol

        return TieredSizingEvidence(
            equity_before_entry=equity,
            initial_deposit=self.v0,
            previous_level=previous_level,
            current_level=level,
            nominal_risk_pct=nominal_risk_pct,
            risk_budget=budget,
            sl_distance=stop_loss_distance,
            raw_volume=raw_vol,
            final_volume=final_vol,
            contract_size=contract_size,
            is_drawdown_mode=eval_res.is_drawdown_mode,
            status=eval_res.status,
            rejection_reason=rej_reason,
            effective_risk_pct=effective_risk_pct,
            stop_exposure=stop_exposure,
            fee_exposure=fee_exposure,
            policy_fingerprint=policy_fp,
        )
