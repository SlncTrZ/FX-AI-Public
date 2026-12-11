"""Single broker-aware price normalization boundary for executable strategy intent.

The strategy's original CandidateInput stays immutable and persisted for
Signal Shadow. This boundary uses broker SymbolContract.trade_tick_size,
not the number of display digits and not the broker's point (unless the
broker genuinely omitted trade_tick_size, which is explicitly flagged).

All rounding is conservative: risk-entry adverse, protective stop outward,
target inward. Risk Engine then recomputes sizing from these executable
prices; no generic portfolio authority is introduced here.
"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR

from forex_ai.mt5.contracts import SymbolContract

D = Decimal


def _grid(value: Decimal, step: Decimal, *, up: bool) -> Decimal:
    if not value.is_finite() or not step.is_finite() or step <= 0:
        raise ValueError("BROKER_PRICE_GRID_UNAVAILABLE")
    units = (value / step).to_integral_value(rounding=ROUND_CEILING if up else ROUND_FLOOR)
    return units * step


def _rr(entry: Decimal, sl: Decimal, tp: Decimal) -> Decimal:
    risk = abs(sl - entry)
    return abs(entry - tp) / risk if risk > 0 else D("0")


@dataclass(frozen=True)
class ExecutablePrices:
    raw_reference_entry: Decimal
    raw_quote_entry: Decimal
    raw_risk_entry: Decimal
    raw_stop_loss: Decimal
    raw_take_profit: Decimal
    quote_entry: Decimal
    risk_entry: Decimal
    stop_loss: Decimal
    take_profit: Decimal
    tick_size: Decimal
    point: Decimal
    step_source: str
    contract_fingerprint: str

    @property
    def changed(self) -> bool:
        return any((
            self.raw_quote_entry != self.quote_entry,
            self.raw_risk_entry != self.risk_entry,
            self.raw_stop_loss != self.stop_loss,
            self.raw_take_profit != self.take_profit,
        ))

    def evidence(self) -> dict[str, str | bool]:
        """Public, credential-free evidence persisted with the Risk Decision."""
        return {
            "changed": self.changed,
            "step_source": self.step_source,
            "tick_size": str(self.tick_size),
            "point": str(self.point),
            "contract_fingerprint": self.contract_fingerprint,
            "raw_reference_entry": str(self.raw_reference_entry),
            "raw_executable_entry": str(self.raw_quote_entry),
            "raw_risk_entry": str(self.raw_risk_entry),
            "raw_stop_loss": str(self.raw_stop_loss),
            "raw_take_profit": str(self.raw_take_profit),
            "normalized_executable_entry": str(self.quote_entry),
            "normalized_risk_entry": str(self.risk_entry),
            "normalized_stop_loss": str(self.stop_loss),
            "normalized_take_profit": str(self.take_profit),
            "risk_reward_before": str(_rr(
                self.raw_risk_entry, self.raw_stop_loss, self.raw_take_profit)),
            "risk_reward_after": str(_rr(
                self.risk_entry, self.stop_loss, self.take_profit)),
            "policy": "ADVERSE_ENTRY_OUTWARD_STOP_INWARD_TARGET",
        }


def normalize_executable_prices(
    *, side: str, quote_entry: Decimal, risk_entry: Decimal,
    stop_loss: Decimal, take_profit: Decimal,
    reference_entry: Decimal, contract: SymbolContract,
) -> ExecutablePrices:
    """No strategy mutation, no guessed digits and no risk-limit bypass."""
    if side not in ("BUY", "SELL"):
        raise ValueError("BROKER_PRICE_SIDE_INVALID")
    if contract.trade_tick_size is not None:
        step = D(str(contract.trade_tick_size))
        source = "BROKER_TRADE_TICK_SIZE"
    else:
        step = D(str(contract.point))
        source = "BROKER_POINT_FALLBACK"
    point = D(str(contract.point))
    if step <= 0 or not step.is_finite() or point <= 0 or not point.is_finite():
        raise ValueError("BROKER_PRICE_GRID_UNAVAILABLE")
    # BUY entries round up, SELL entries down: worse price, not better.
    entry_up = side == "BUY"
    # BUY SL is below entry, SELL SL is above; outward is conservative.
    stop_up = side == "SELL"
    # BUY TP is above entry, SELL TP below; inward is conservative.
    target_up = side == "SELL"
    return ExecutablePrices(
        raw_reference_entry=reference_entry,
        raw_quote_entry=quote_entry,
        raw_risk_entry=risk_entry,
        raw_stop_loss=stop_loss,
        raw_take_profit=take_profit,
        quote_entry=_grid(quote_entry, step, up=entry_up),
        risk_entry=_grid(risk_entry, step, up=entry_up),
        stop_loss=_grid(stop_loss, step, up=stop_up),
        take_profit=_grid(take_profit, step, up=target_up),
        tick_size=step,
        point=point,
        step_source=source,
        contract_fingerprint=contract.contract_fingerprint,
    )
