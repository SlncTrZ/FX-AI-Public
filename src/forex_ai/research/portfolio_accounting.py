"""Unified Portfolio Event Clock, Mark-to-Market Accounting, and Causal Sizing Ledger.
Created: 2026-11-07 18:45 UTC.
Implements:
- Multi-asset (XAU/BTC) unified chronological event clock.
- Real-time Mark-to-Market (MTM) floating equity & drawdown tracking (peak-to-trough).
- Causal risk sizing based strictly on known equity at event timestamp (zero look-ahead).
- Explicit trade ledger with fee, cash, position, and equity reconciliation identities.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
import math
from typing import Sequence, Any, Mapping


@dataclass
class Position:
    position_id: str
    symbol: str
    side: str  # "BUY" or "SELL"
    volume: float  # lots
    entry_price: float
    stop_loss: float
    take_profit: float
    entry_time_utc: datetime
    point_value: float = 0.1  # 0.1 for XAU, 1.0 for BTC
    contract_size: float = 100.0
    open_fee: float = 0.0
    basket_id: str | None = None
    tier: int = 1
    equity_at_entry: float = 0.0
    status: str = "OPEN"
    pnl_r_bounds: list[float] | None = None

    def unrealized_pnl(self, current_bid: float, current_ask: float) -> float:
        """Calculate mark-to-market floating PnL in account currency."""
        close_price = current_bid if self.side == "BUY" else current_ask
        price_diff = (close_price - self.entry_price) if self.side == "BUY" else (self.entry_price - close_price)
        # PnL = price_diff * contract_size * volume
        return float(price_diff * self.contract_size * self.volume)

    def adverse_pnl(self, low_price: float, high_price_ask: float) -> float:
        """Calculate peak adverse floating PnL (MAFE) in account currency during a bar."""
        close_price = low_price if self.side == "BUY" else high_price_ask
        price_diff = (close_price - self.entry_price) if self.side == "BUY" else (self.entry_price - close_price)
        return float(price_diff * self.contract_size * self.volume)


@dataclass(frozen=True)
class PortfolioEvent:
    timestamp_utc: datetime
    symbol: str
    bid: float
    ask: float
    open: float
    high: float
    low: float
    close: float
    volume: float = 0.0

    def __post_init__(self) -> None:
        if self.timestamp_utc.tzinfo is None:
            raise ValueError("Event timestamp must be timezone-aware")
        if self.bid <= 0 or self.ask <= 0 or self.ask < self.bid:
            raise ValueError("Invalid bid/ask prices")


@dataclass
class TradeLedgerRecord:
    position_id: str
    symbol: str
    side: str
    volume: float
    entry_time_utc: datetime
    exit_time_utc: datetime | None = None
    entry_price: float = 0.0
    exit_price: float | None = None
    stop_loss: float = 0.0
    take_profit: float = 0.0
    gross_pnl: float | None = None
    total_fees: float = 0.0
    net_pnl: float | None = None
    pnl_r: float | None = None
    exit_reason: str = "CLOSED"
    basket_id: str | None = None
    tier: int = 1
    equity_at_entry: float = 0.0
    equity_at_exit: float | None = None
    pnl_r_bounds: list[float] | None = None
    status: str = "CLOSED"


@dataclass
class PortfolioSnapshot:
    timestamp_utc: datetime
    cash_balance: float
    unrealized_pnl: float | None
    equity: float | None
    peak_equity: float | None
    floating_drawdown_amount: float | None
    floating_drawdown_pct: float | None
    open_position_count: int
    equity_min_bound: float | None = None
    equity_max_bound: float | None = None
    equity_status: str = "KNOWN"
    ambiguous_position_count: int = 0


class UnifiedPortfolioEngine:
    """Simulates a multi-asset trading portfolio over a unified event clock."""

    def __init__(
        self,
        initial_balance: float = 10000.0,
        max_active_positions: int = 3,
        commission_per_lot: float = 0.0,
    ) -> None:
        if initial_balance <= 0:
            raise ValueError("initial_balance must be positive")
        self.cash_balance = float(initial_balance)
        self.initial_balance = float(initial_balance)
        self.peak_equity = float(initial_balance)
        self.max_floating_drawdown_pct = 0.0
        self.max_floating_drawdown_amount = 0.0
        self.max_active_positions = max_active_positions
        self.commission_per_lot = commission_per_lot

        self.last_event_time: datetime | None = None
        self.last_event_symbols: set[str] = set()
        self.open_positions: dict[str, Position] = {}
        self.ambiguous_positions: dict[str, Position] = {}
        self.latest_quotes: dict[str, tuple[float, float]] = {}  # symbol -> (bid, ask)
        self.trade_ledger: list[TradeLedgerRecord] = []
        self.snapshots: list[PortfolioSnapshot] = []

    def current_equity(self) -> float | None:
        """Known portfolio equity, or None while any outcome is ambiguous."""
        if self.ambiguous_positions:
            return None
        return self.cash_balance + self.current_unrealized_pnl()

    def equity_bounds(self) -> tuple[float, float]:
        """Nominal SL/TP scenario bounds, NOT gap- or fee-inclusive worst-case risk."""
        base_eq = self.cash_balance + self.current_unrealized_pnl()
        min_adj = 0.0
        max_adj = 0.0
        for pos in self.ambiguous_positions.values():
            unit_risk = abs(pos.entry_price - pos.stop_loss) * pos.contract_size * pos.volume
            bounds = pos.pnl_r_bounds or [-1.0, 1.0]
            min_adj += bounds[0] * unit_risk
            max_adj += bounds[1] * unit_risk
        return round(base_eq + min_adj, 2), round(base_eq + max_adj, 2)

    def current_unrealized_pnl(self) -> float:
        tot = 0.0
        for pos in self.open_positions.values():
            quotes = self.latest_quotes.get(pos.symbol)
            if quotes is not None:
                bid, ask = quotes
                tot += pos.unrealized_pnl(bid, ask)
        return tot

    def record_mark_to_market(
        self,
        timestamp_utc: datetime,
        adverse_equity: float | None = None,
    ) -> PortfolioSnapshot:
        # Partial numeric MTM is not a known portfolio equity. Keep cash and
        # nominal bounds observable, but suppress exact equity and DD claims.
        if self.ambiguous_positions:
            lower, upper = self.equity_bounds()
            snap = PortfolioSnapshot(
                timestamp_utc=timestamp_utc, cash_balance=round(self.cash_balance, 2),
                unrealized_pnl=None, equity=None, peak_equity=None,
                floating_drawdown_amount=None, floating_drawdown_pct=None,
                open_position_count=len(self.open_positions) + len(self.ambiguous_positions),
                equity_min_bound=lower, equity_max_bound=upper,
                equity_status="AMBIGUOUS_NOMINAL_BOUNDS_ONLY",
                ambiguous_position_count=len(self.ambiguous_positions),
            )
            self.snapshots.append(snap)
            return snap
        unrealized = self.current_unrealized_pnl()
        equity = self.cash_balance + unrealized
        if equity > self.peak_equity:
            self.peak_equity = equity

        dd_amount = max(0.0, self.peak_equity - equity)
        dd_pct = (dd_amount / self.peak_equity * 100.0) if self.peak_equity > 0 else 0.0

        if adverse_equity is not None:
            adv_dd_amount = max(0.0, self.peak_equity - adverse_equity)
            adv_dd_pct = (adv_dd_amount / self.peak_equity * 100.0) if self.peak_equity > 0 else 0.0
            if adv_dd_amount > self.max_floating_drawdown_amount:
                self.max_floating_drawdown_amount = adv_dd_amount
            if adv_dd_pct > self.max_floating_drawdown_pct:
                self.max_floating_drawdown_pct = adv_dd_pct

        if dd_pct > self.max_floating_drawdown_pct:
            self.max_floating_drawdown_pct = dd_pct
        if dd_amount > self.max_floating_drawdown_amount:
            self.max_floating_drawdown_amount = dd_amount

        snap = PortfolioSnapshot(
            timestamp_utc=timestamp_utc,
            cash_balance=round(self.cash_balance, 2),
            unrealized_pnl=round(unrealized, 2),
            equity=round(equity, 2),
            peak_equity=round(self.peak_equity, 2),
            floating_drawdown_amount=round(self.max_floating_drawdown_amount, 2),
            floating_drawdown_pct=round(self.max_floating_drawdown_pct, 2),
            open_position_count=len(self.open_positions) + len(self.ambiguous_positions),
        )
        self.snapshots.append(snap)
        return snap

    def can_open_position(self) -> bool:
        # Never size/admit using a guessed zero PnL for unresolved trades,
        # even if another position slot is available.
        if self.ambiguous_positions:
            return False
        total_active = len(self.open_positions)
        return total_active < self.max_active_positions

    def open_position(
        self,
        position_id: str,
        symbol: str,
        side: str,
        volume: float,
        entry_price: float,
        stop_loss: float,
        take_profit: float,
        timestamp_utc: datetime,
        point_value: float = 0.1,
        contract_size: float = 100.0,
        basket_id: str | None = None,
        tier: int = 1,
    ) -> Position | None:
        if not self.can_open_position():
            return None

        fee = self.commission_per_lot * volume
        self.cash_balance -= fee
        known_equity = self.current_equity()
        if known_equity is None:
            raise AssertionError('Unresolved equity cannot fund a new position')

        pos = Position(
            position_id=position_id,
            symbol=symbol,
            side=side,
            volume=volume,
            entry_price=entry_price,
            stop_loss=stop_loss,
            take_profit=take_profit,
            entry_time_utc=timestamp_utc,
            point_value=point_value,
            contract_size=contract_size,
            open_fee=fee,
            basket_id=basket_id,
            tier=tier,
            equity_at_entry=round(known_equity, 2),
        )
        self.open_positions[position_id] = pos
        return pos

    def close_position(
        self,
        position_id: str,
        exit_price: float,
        timestamp_utc: datetime,
        exit_reason: str,
    ) -> TradeLedgerRecord | None:
        pos = self.open_positions.pop(position_id, None)
        if pos is None:
            return None

        price_diff = (exit_price - pos.entry_price) if pos.side == "BUY" else (pos.entry_price - exit_price)
        gross_pnl = price_diff * pos.contract_size * pos.volume
        exit_fee = self.commission_per_lot * pos.volume
        total_fees = pos.open_fee + exit_fee

        # AUD-01 Fix: Net trade PnL = gross PnL - ALL trade fees
        net_pnl = gross_pnl - total_fees

        # Cash update at exit: open_fee was already deducted at entry, so cash delta is gross_pnl - exit_fee
        self.cash_balance += (gross_pnl - exit_fee)

        risk_distance = abs(pos.entry_price - pos.stop_loss)
        unit_risk_amount = risk_distance * pos.contract_size * pos.volume
        pnl_r = round(net_pnl / unit_risk_amount, 4) if unit_risk_amount > 0 else 0.0

        record = TradeLedgerRecord(
            position_id=pos.position_id,
            symbol=pos.symbol,
            side=pos.side,
            volume=pos.volume,
            entry_time_utc=pos.entry_time_utc,
            exit_time_utc=timestamp_utc,
            entry_price=pos.entry_price,
            exit_price=exit_price,
            stop_loss=pos.stop_loss,
            take_profit=pos.take_profit,
            gross_pnl=round(gross_pnl, 2),
            total_fees=round(total_fees, 2),
            net_pnl=round(net_pnl, 2),
            pnl_r=pnl_r,
            exit_reason=exit_reason,
            basket_id=pos.basket_id,
            tier=pos.tier,
            equity_at_entry=pos.equity_at_entry,
            equity_at_exit=(round(known_equity, 2) if (known_equity := self.current_equity()) is not None else None),
            status="CLOSED",
        )
        self.trade_ledger.append(record)
        return record

    def process_event(self, event: PortfolioEvent) -> None:
        """Process one tick/bar event on the unified event clock."""
        # RA2-04 Fix: Reject backward time, allow simultaneous multi-asset events
        if self.last_event_time is not None:
            if event.timestamp_utc < self.last_event_time:
                raise ValueError(
                    f"Non-monotonic event clock: received {event.timestamp_utc} < last {self.last_event_time}"
                )
            elif event.timestamp_utc == self.last_event_time:
                if event.symbol in self.last_event_symbols:
                    raise ValueError(f"Duplicate same-symbol event on clock: {event.symbol} at {event.timestamp_utc}")
                self.last_event_symbols.add(event.symbol)
            else:
                self.last_event_time = event.timestamp_utc
                self.last_event_symbols = {event.symbol}
        else:
            self.last_event_time = event.timestamp_utc
            self.last_event_symbols = {event.symbol}

        self.latest_quotes[event.symbol] = (event.bid, event.ask)
        spread = event.ask - event.bid
        cash_before_bar = self.cash_balance

        # Track adverse intrabar excursion for all positions open at start of bar
        adverse_unrealized = 0.0

        # Other symbols' open positions adverse excursion
        for pos in self.open_positions.values():
            if pos.symbol != event.symbol:
                q = self.latest_quotes.get(pos.symbol)
                if q:
                    adverse_unrealized += pos.unrealized_pnl(q[0], q[1])

        # Current symbol's positions
        for pos_id, pos in list(self.open_positions.items()):
            if pos.symbol != event.symbol:
                continue

            if pos.side == "BUY":
                executable_open = event.open
                stop_gap = executable_open <= pos.stop_loss
                target_gap = executable_open >= pos.take_profit
                stop_touch = event.low <= pos.stop_loss
                target_touch = event.high >= pos.take_profit

                if stop_gap:
                    # RA2-03 Fix: Adverse price is bounded at executable open (where trade stopped)
                    adverse_p = executable_open
                    adv = (adverse_p - pos.entry_price) * pos.contract_size * pos.volume
                    adverse_unrealized += adv
                    self.close_position(pos_id, executable_open, event.timestamp_utc, "SL_GAP")
                elif target_gap:
                    adverse_p = min(executable_open, event.low)
                    adv = (adverse_p - pos.entry_price) * pos.contract_size * pos.volume
                    adverse_unrealized += adv
                    self.close_position(pos_id, pos.take_profit, event.timestamp_utc, "TP_GAP_LIMIT")
                elif stop_touch and target_touch:
                    # RA2-02 & RA2-03 Fix: Double-touch is AMBIGUOUS
                    target_r = round(abs(pos.take_profit - pos.entry_price) / abs(pos.entry_price - pos.stop_loss), 2)
                    pos_amb = self.open_positions.pop(pos_id)
                    pos_amb.status = "AMBIGUOUS"
                    pos_amb.pnl_r_bounds = [-1.0, target_r]
                    self.ambiguous_positions[pos_id] = pos_amb
                    adv = (pos.stop_loss - pos.entry_price) * pos.contract_size * pos.volume
                    adverse_unrealized += adv
                    record = TradeLedgerRecord(
                        position_id=pos_amb.position_id,
                        symbol=pos_amb.symbol,
                        side=pos_amb.side,
                        volume=pos_amb.volume,
                        entry_time_utc=pos_amb.entry_time_utc,
                        exit_time_utc=event.timestamp_utc,
                        entry_price=pos_amb.entry_price,
                        exit_price=None,  # RA2-02 Fix: unresolved
                        stop_loss=pos_amb.stop_loss,
                        take_profit=pos_amb.take_profit,
                        gross_pnl=None,  # RA2-02 Fix: unresolved
                        total_fees=pos_amb.open_fee,
                        net_pnl=None,  # RA2-02 Fix: unresolved
                        pnl_r=None,  # RA2-02 Fix: unresolved
                        exit_reason="AMBIGUOUS_SL_TP",
                        basket_id=pos_amb.basket_id,
                        tier=pos_amb.tier,
                        equity_at_entry=pos_amb.equity_at_entry,
                        equity_at_exit=None,  # RA2-02 Fix: unresolved
                        pnl_r_bounds=[-1.0, target_r],
                        status="AMBIGUOUS",
                    )
                    self.trade_ledger.append(record)
                elif stop_touch:
                    # RA2-03 Fix: When stopped out at SL, adverse price ends at SL!
                    adverse_p = pos.stop_loss
                    adv = (adverse_p - pos.entry_price) * pos.contract_size * pos.volume
                    adverse_unrealized += adv
                    self.close_position(pos_id, pos.stop_loss, event.timestamp_utc, "SL_HIT")
                elif target_touch:
                    adv = (event.low - pos.entry_price) * pos.contract_size * pos.volume
                    adverse_unrealized += adv
                    self.close_position(pos_id, pos.take_profit, event.timestamp_utc, "TP_HIT")
                else:
                    adv = (event.low - pos.entry_price) * pos.contract_size * pos.volume
                    adverse_unrealized += adv
            else:  # SELL
                executable_open = event.open + spread
                stop_gap = executable_open >= pos.stop_loss
                target_gap = executable_open <= pos.take_profit
                stop_touch = (event.high + spread) >= pos.stop_loss
                target_touch = (event.low + spread) <= pos.take_profit

                if stop_gap:
                    adverse_p = executable_open
                    adv = (pos.entry_price - adverse_p) * pos.contract_size * pos.volume
                    adverse_unrealized += adv
                    self.close_position(pos_id, executable_open, event.timestamp_utc, "SL_GAP")
                elif target_gap:
                    adverse_p = max(executable_open, event.high + spread)
                    adv = (pos.entry_price - adverse_p) * pos.contract_size * pos.volume
                    adverse_unrealized += adv
                    self.close_position(pos_id, pos.take_profit, event.timestamp_utc, "TP_GAP_LIMIT")
                elif stop_touch and target_touch:
                    target_r = round(abs(pos.entry_price - pos.take_profit) / abs(pos.stop_loss - pos.entry_price), 2)
                    pos_amb = self.open_positions.pop(pos_id)
                    pos_amb.status = "AMBIGUOUS"
                    pos_amb.pnl_r_bounds = [-1.0, target_r]
                    self.ambiguous_positions[pos_id] = pos_amb
                    adv = (pos.entry_price - pos.stop_loss) * pos.contract_size * pos.volume
                    adverse_unrealized += adv
                    record = TradeLedgerRecord(
                        position_id=pos_amb.position_id,
                        symbol=pos_amb.symbol,
                        side=pos_amb.side,
                        volume=pos_amb.volume,
                        entry_time_utc=pos_amb.entry_time_utc,
                        exit_time_utc=event.timestamp_utc,
                        entry_price=pos_amb.entry_price,
                        exit_price=None,  # RA2-02 Fix: unresolved
                        stop_loss=pos_amb.stop_loss,
                        take_profit=pos_amb.take_profit,
                        gross_pnl=None,  # RA2-02 Fix: unresolved
                        total_fees=pos_amb.open_fee,
                        net_pnl=None,  # RA2-02 Fix: unresolved
                        pnl_r=None,  # RA2-02 Fix: unresolved
                        exit_reason="AMBIGUOUS_SL_TP",
                        basket_id=pos_amb.basket_id,
                        tier=pos_amb.tier,
                        equity_at_entry=pos_amb.equity_at_entry,
                        equity_at_exit=None,  # RA2-02 Fix: unresolved
                        pnl_r_bounds=[-1.0, target_r],
                        status="AMBIGUOUS",
                    )
                    self.trade_ledger.append(record)
                elif stop_touch:
                    adverse_p = pos.stop_loss
                    adv = (pos.entry_price - adverse_p) * pos.contract_size * pos.volume
                    adverse_unrealized += adv
                    self.close_position(pos_id, pos.stop_loss, event.timestamp_utc, "SL_HIT")
                elif target_touch:
                    adv = (pos.entry_price - (event.high + spread)) * pos.contract_size * pos.volume
                    adverse_unrealized += adv
                    self.close_position(pos_id, pos.take_profit, event.timestamp_utc, "TP_HIT")
                else:
                    adv = (pos.entry_price - (event.high + spread)) * pos.contract_size * pos.volume
                    adverse_unrealized += adv

        adverse_equity = cash_before_bar + adverse_unrealized
        # After processing fills, update MTM floating equity including adverse excursion
        self.record_mark_to_market(event.timestamp_utc, adverse_equity=adverse_equity)
