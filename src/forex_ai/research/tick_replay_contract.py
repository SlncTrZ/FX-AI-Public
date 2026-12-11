"""Explicit, fail-closed historical broker-contract and cost evidence gate.

The existing MT5 SymbolInfoV1 fields can populate this schema in a future
read-only capture. A snapshot collected today is NOT evidence that historic
fees, leverage, swaps or contract parameters were unchanged.

No account numbers, credentials, terminal connection, broker order calls or
silent conversion-rate assumptions are used here.
"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
import re

from forex_ai.research.tick_replay import (
    BrokerAssumptions, TickReplayBlocked,
)

_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_SOURCE_KINDS = {"SYNTHETIC_TEST", "RESEARCH_SCENARIO", "BROKER_NATIVE_HISTORICAL"}


@dataclass(frozen=True)
class HistoricalBrokerContractEvidence:
    symbol: str
    account_currency: str
    profit_currency: str
    valid_from_msc: int
    valid_until_msc: int
    contract_units_per_lot: Decimal
    min_lot: Decimal
    max_lot: Decimal
    lot_step: Decimal
    margin_account_per_lot: Decimal
    commission_account_per_lot_per_side: Decimal
    swap_account_per_lot_per_day: Decimal
    tick_size_u6: int
    stop_level_u6: int
    freeze_level_u6: int
    source_kind: str
    contract_source_sha256: str
    margin_source_sha256: str
    fee_source_sha256: str
    provenance: str

    def __post_init__(self) -> None:
        if (not self.symbol or not self.account_currency or
                not self.profit_currency or not self.provenance or
                type(self.valid_from_msc) is not int or
                type(self.valid_until_msc) is not int or
                self.valid_until_msc <= self.valid_from_msc or
                self.source_kind not in _SOURCE_KINDS):
            raise TickReplayBlocked("INVALID_HISTORICAL_CONTRACT_PROVENANCE")
        for sha in (self.contract_source_sha256, self.margin_source_sha256,
                    self.fee_source_sha256):
            if not isinstance(sha, str) or _SHA256.fullmatch(sha) is None:
                raise TickReplayBlocked("UNFROZEN_HISTORICAL_BROKER_SOURCE_SHA256")
        for value in (
            self.contract_units_per_lot, self.min_lot, self.max_lot, self.lot_step,
            self.margin_account_per_lot, self.commission_account_per_lot_per_side,
            self.swap_account_per_lot_per_day,
        ):
            try:
                decimal = Decimal(str(value))
            except Exception as exc:
                raise TickReplayBlocked("INVALID_HISTORICAL_CONTRACT_NUMERIC") from exc
            if not decimal.is_finite():
                raise TickReplayBlocked("INVALID_HISTORICAL_CONTRACT_NUMERIC")
        if (type(self.tick_size_u6) is not int or self.tick_size_u6 < 1 or
                type(self.stop_level_u6) is not int or self.stop_level_u6 < 0 or
                type(self.freeze_level_u6) is not int or self.freeze_level_u6 < 0):
            raise TickReplayBlocked("INVALID_HISTORICAL_BROKER_PRICE_STEPS")


def broker_assumptions_for_research_window(
    evidence: HistoricalBrokerContractEvidence,
    *,
    start_msc: int,
    end_msc: int,
    official: bool = False,
) -> BrokerAssumptions:
    """Create an explicitly labeled single-epoch research accounting scenario.

    There is no official=True path yet: the current kernel prorates swap by
    holding time. Real broker overnight/holiday multiplier and margin changes
    require historical calendar and contract snapshots before acceptance.
    """
    if (type(start_msc) is not int or type(end_msc) is not int or
            start_msc >= end_msc or
            start_msc < evidence.valid_from_msc or
            end_msc > evidence.valid_until_msc):
        raise TickReplayBlocked("BROKER_CONTRACT_WINDOW_NOT_COVERED")
    if official:
        if evidence.source_kind != "BROKER_NATIVE_HISTORICAL":
            raise TickReplayBlocked("BROKER_HISTORICAL_EVIDENCE_UNVERIFIED")
        raise TickReplayBlocked("BLOCKED_HISTORICAL_ROLLOVER_AND_MARGIN_MODEL")
    if evidence.account_currency != evidence.profit_currency:
        # A present-day conversion quote must not be applied to 2024 trades.
        raise TickReplayBlocked("BLOCKED_HISTORICAL_CURRENCY_CONVERSION")
    return BrokerAssumptions(
        symbol=evidence.symbol,
        account_currency=evidence.account_currency,
        profit_currency=evidence.profit_currency,
        contract_units_per_lot=evidence.contract_units_per_lot,
        profit_to_account_rate=Decimal("1"),
        min_lot=evidence.min_lot,
        max_lot=evidence.max_lot,
        lot_step=evidence.lot_step,
        margin_account_per_lot=evidence.margin_account_per_lot,
        commission_account_per_lot_per_side=evidence.commission_account_per_lot_per_side,
        swap_account_per_lot_per_day=evidence.swap_account_per_lot_per_day,
        provenance=(
            "RESEARCH_ONLY_NOT_HISTORICAL_EXECUTION_VERIFIED:"
            + evidence.source_kind + ":" + evidence.contract_source_sha256
        ),
        tick_size_u6=evidence.tick_size_u6,
        stop_level_u6=evidence.stop_level_u6,
        freeze_level_u6=evidence.freeze_level_u6,
    )
