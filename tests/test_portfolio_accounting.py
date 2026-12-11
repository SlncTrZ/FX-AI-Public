"""Unit and regression tests for Unified Portfolio Accounting & MTM Engine (WP-05).
Created: 2026-11-07 18:50 UTC.
"""
from datetime import datetime, timedelta, timezone
import pytest

from forex_ai.research.portfolio_accounting import (
    UnifiedPortfolioEngine,
    PortfolioEvent,
    Position,
)


def _event(ts: datetime, sym: str, bid: float, ask: float, o: float, h: float, l: float, c: float) -> PortfolioEvent:
    return PortfolioEvent(
        timestamp_utc=ts, symbol=sym, bid=bid, ask=ask, open=o, high=h, low=l, close=c
    )


def test_unified_multi_asset_clock_and_out_of_order_closes():
    """Verify XAU and BTC trade concurrently on one event clock and close out-of-order."""
    engine = UnifiedPortfolioEngine(initial_balance=10000.0, commission_per_lot=2.0)
    t0 = datetime(2026, 1, 5, 10, 0, tzinfo=timezone.utc)

    # Event 1: 10:00 UTC - XAU event, open XAU BUY position
    e1 = _event(t0, "XAUUSDm", 2600.0, 2600.2, 2600.0, 2601.0, 2599.0, 2600.0)
    engine.process_event(e1)

    pos_xau = engine.open_position(
        position_id="xau_1", symbol="XAUUSDm", side="BUY", volume=0.1,
        entry_price=2600.2, stop_loss=2590.0, take_profit=2620.0,
        timestamp_utc=t0, contract_size=100.0
    )
    assert pos_xau is not None
    assert len(engine.open_positions) == 1
    # Cash was debited for open commission (0.1 lot * 2.0 = 0.2)
    assert engine.cash_balance == 10000.0 - 0.2

    # Event 2: 10:15 UTC - BTC event, open BTC BUY position
    t1 = t0 + timedelta(minutes=15)
    e2 = _event(t1, "BTCUSDm", 90000.0, 90005.0, 90000.0, 90100.0, 89900.0, 90000.0)
    engine.process_event(e2)

    pos_btc = engine.open_position(
        position_id="btc_1", symbol="BTCUSDm", side="BUY", volume=0.01,
        entry_price=90005.0, stop_loss=89500.0, take_profit=91000.0,
        timestamp_utc=t1, contract_size=1.0
    )
    assert pos_btc is not None
    assert len(engine.open_positions) == 2

    # Event 3: 10:30 UTC - BTC hits Take Profit (high = 91050 >= 91000)
    # BTC closes FIRST, while XAU is still open!
    t2 = t0 + timedelta(minutes=30)
    e3 = _event(t2, "BTCUSDm", 91050.0, 91055.0, 90500.0, 91100.0, 90400.0, 91050.0)
    engine.process_event(e3)

    assert "btc_1" not in engine.open_positions
    assert "xau_1" in engine.open_positions
    assert len(engine.trade_ledger) == 1
    assert engine.trade_ledger[0].position_id == "btc_1"
    assert engine.trade_ledger[0].exit_reason == "TP_HIT"
    assert engine.trade_ledger[0].pnl_r is not None and engine.trade_ledger[0].pnl_r > 0

    # Event 4: 10:45 UTC - XAU hits Stop Loss (low = 2588 <= 2590)
    t3 = t0 + timedelta(minutes=45)
    e4 = _event(t3, "XAUUSDm", 2588.0, 2588.2, 2595.0, 2596.0, 2588.0, 2589.0)
    engine.process_event(e4)

    assert "xau_1" not in engine.open_positions
    assert len(engine.open_positions) == 0
    assert len(engine.trade_ledger) == 2
    assert engine.trade_ledger[1].position_id == "xau_1"
    assert engine.trade_ledger[1].exit_reason == "SL_HIT"
    assert engine.trade_ledger[1].pnl_r is not None and engine.trade_ledger[1].pnl_r < 0


def test_mark_to_market_floating_drawdown_captures_intrabar_dip():
    """Verify floating MTM equity captures adverse excursion even if position later recovers."""
    engine = UnifiedPortfolioEngine(initial_balance=10000.0)
    t0 = datetime(2026, 1, 5, 10, 0, tzinfo=timezone.utc)

    e1 = _event(t0, "XAUUSDm", 2600.0, 2600.2, 2600.0, 2601.0, 2599.0, 2600.0)
    engine.process_event(e1)

    pos = engine.open_position(
        position_id="xau_dip", symbol="XAUUSDm", side="BUY", volume=1.0,
        entry_price=2600.0, stop_loss=2550.0, take_profit=2650.0,
        timestamp_utc=t0, contract_size=100.0
    )
    assert pos is not None

    # Next bar: price plunges to 2560 before bouncing back up.
    # At bid 2560, unrealized loss = (2560 - 2600) * 100 * 1 = -$4000.
    t1 = t0 + timedelta(minutes=15)
    e2 = _event(t1, "XAUUSDm", 2560.0, 2560.2, 2590.0, 2590.0, 2560.0, 2565.0)
    engine.process_event(e2)

    assert engine.max_floating_drawdown_amount >= 3980.0
    assert engine.max_floating_drawdown_pct >= 39.0

    # Next bar: price recovers to 2650 and hits TP!
    t2 = t0 + timedelta(minutes=30)
    e3 = _event(t2, "XAUUSDm", 2650.0, 2650.2, 2600.0, 2655.0, 2600.0, 2652.0)
    engine.process_event(e3)

    assert len(engine.trade_ledger) == 1
    # Even though closed trade was a WIN (+5000 profit), max floating drawdown was recorded truthfully!
    assert engine.trade_ledger[0].net_pnl is not None and engine.trade_ledger[0].net_pnl > 0
    assert engine.max_floating_drawdown_pct >= 39.0, "Floating DD must retain the peak adverse dip!"


def test_equity_identity_reconciles_at_every_snapshot():
    """Verify Cash Balance + Unrealized PnL == Equity at every recorded snapshot."""
    engine = UnifiedPortfolioEngine(initial_balance=10000.0, commission_per_lot=1.5)
    t0 = datetime(2026, 1, 5, 10, 0, tzinfo=timezone.utc)

    e1 = _event(t0, "XAUUSDm", 2600.0, 2600.2, 2600.0, 2601.0, 2599.0, 2600.0)
    engine.process_event(e1)
    engine.open_position("x1", "XAUUSDm", "BUY", 0.5, 2600.2, 2580.0, 2650.0, t0)

    for snap in engine.snapshots:
        assert round(snap.cash_balance + snap.unrealized_pnl, 2) == snap.equity


def test_probe_1_fee_reconciliation():
    """Probe 1: balance 10000, commission/lot 2, BUY 1 at 100, SL 90, TP 120, contract 100.
    Close at 100 after 5 min -> cash delta -4, ledger total_fees 4, ledger net_pnl -4, pnl_r -0.004.
    """
    engine = UnifiedPortfolioEngine(initial_balance=10000.0, commission_per_lot=2.0)
    t0 = datetime(2026, 1, 5, 10, 0, tzinfo=timezone.utc)
    e1 = _event(t0, "TEST", 100.0, 100.0, 100.0, 100.0, 100.0, 100.0)
    engine.process_event(e1)

    pos = engine.open_position("p1", "TEST", "BUY", 1.0, 100.0, 90.0, 120.0, t0, contract_size=100.0)
    assert pos is not None
    assert engine.cash_balance == 10000.0 - 2.0  # Open fee deducted

    t1 = t0 + timedelta(minutes=5)
    record = engine.close_position("p1", 100.0, t1, "MANUAL_CLOSE")
    assert record is not None
    assert engine.cash_balance == 10000.0 - 4.0  # Total cash delta is -4.0
    assert record.gross_pnl == 0.0
    assert record.total_fees == 4.0
    assert record.net_pnl == -4.0  # AUD-01 fix: net_pnl is -4.0, not -2.0!
    # risk_distance = 10.0, contract = 100, volume = 1.0 -> unit_risk = 1000.0. pnl_r = -4.0 / 1000.0 = -0.004
    assert record.pnl_r == -0.004


def test_probe_2_gap_fill_exits_at_executable_open():
    """Probe 2: balance 10000, BUY 1 at 100, SL 90, TP 120.
    Next bar Open 80, Ask 81, High 85, Low 75, Close 80 -> exit price MUST be 80.0, NOT 90.0!
    """
    engine = UnifiedPortfolioEngine(initial_balance=10000.0)
    t0 = datetime(2026, 1, 5, 10, 0, tzinfo=timezone.utc)
    e1 = _event(t0, "TEST", 100.0, 100.0, 100.0, 100.0, 100.0, 100.0)
    engine.process_event(e1)
    engine.open_position("p1", "TEST", "BUY", 1.0, 100.0, 90.0, 120.0, t0, contract_size=100.0)

    t1 = t0 + timedelta(minutes=5)
    e2 = _event(t1, "TEST", 80.0, 81.0, 80.0, 85.0, 75.0, 80.0)
    engine.process_event(e2)

    assert len(engine.trade_ledger) == 1
    record = engine.trade_ledger[0]
    assert record.exit_reason == "SL_GAP"
    assert record.exit_price == 80.0  # AUD-02 fix: exit at executable open 80.0, not nominal 90.0!
    assert record.net_pnl == (80.0 - 100.0) * 100.0 * 1.0 == -2000.0


def test_probe_3_intrabar_dip_scope_recorded_in_mtm_dd():
    """Probe 3: balance 10000, BUY 1 at 100, SL 50, TP 150.
    Event Open 100, High 110, Low 60, Close 100, Bid 100, Ask 101.
    Max floating DD amount must be at least (100 - 60) * 100 * 1 = 4000.0, NOT 0.0!
    """
    engine = UnifiedPortfolioEngine(initial_balance=10000.0)
    t0 = datetime(2026, 1, 5, 10, 0, tzinfo=timezone.utc)
    e1 = _event(t0, "TEST", 100.0, 101.0, 100.0, 100.0, 100.0, 100.0)
    engine.process_event(e1)
    engine.open_position("p1", "TEST", "BUY", 1.0, 100.0, 50.0, 150.0, t0, contract_size=100.0)

    t1 = t0 + timedelta(minutes=5)
    e2 = _event(t1, "TEST", 100.0, 101.0, 100.0, 110.0, 60.0, 100.0)
    engine.process_event(e2)

    assert engine.max_floating_drawdown_amount >= 4000.0  # AUD-04 fix: captures MAFE intrabar dip!
    assert engine.max_floating_drawdown_pct >= 40.0


def test_probe_4_reversed_clock_rejected():
    """Probe 4: Submitting an event with timestamp <= last_event_time must raise ValueError."""
    engine = UnifiedPortfolioEngine(initial_balance=10000.0)
    t_1005 = datetime(2026, 1, 5, 10, 5, tzinfo=timezone.utc)
    engine.process_event(_event(t_1005, "TEST", 100.0, 101.0, 100.0, 101.0, 99.0, 100.0))

    t_0955 = datetime(2026, 1, 5, 9, 55, tzinfo=timezone.utc)
    with pytest.raises(ValueError, match="Non-monotonic event clock"):
        engine.process_event(_event(t_0955, "TEST", 100.0, 101.0, 100.0, 101.0, 99.0, 100.0))


def test_aud_03_double_touch_is_ambiguous_and_retains_exposure():
    """AUD-03: Bar touching both SL and TP is AMBIGUOUS; exposure is NOT falsely released."""
    engine = UnifiedPortfolioEngine(initial_balance=10000.0, max_active_positions=1)
    t0 = datetime(2026, 1, 5, 10, 0, tzinfo=timezone.utc)
    engine.process_event(_event(t0, "TEST", 100.0, 100.0, 100.0, 100.0, 100.0, 100.0))
    engine.open_position("p1", "TEST", "BUY", 1.0, 100.0, 90.0, 120.0, t0, contract_size=100.0)

    t1 = t0 + timedelta(minutes=5)
    # Both low <= 90 and high >= 120 touched on same bar:
    e2 = _event(t1, "TEST", 100.0, 100.0, 100.0, 125.0, 85.0, 100.0)
    engine.process_event(e2)

    assert len(engine.trade_ledger) == 1
    record = engine.trade_ledger[0]
    assert record.exit_reason == "AMBIGUOUS_SL_TP"
    assert record.status == "AMBIGUOUS"
    assert record.pnl_r_bounds == [-1.0, 2.0]
    assert record.exit_price is None  # RA2-02 fix: exit price is unresolved
    assert record.net_pnl is None
    assert record.pnl_r is None

    # Ambiguous position retains exposure, preventing new position from opening!
    assert "p1" in engine.ambiguous_positions
    assert not engine.can_open_position()  # max_active_positions was 1, so cap prevents opening
    assert engine.open_position("p2", "TEST", "BUY", 1.0, 100.0, 90.0, 120.0, t1) is None

    # RA2-02 fix: Equity bounds reflect uncertain range
    # 1.0 lot * 100 contract * (10 risk dist) = 1000 unit risk.
    # Bounds: [-1000, +2000]. Cash balance is 10000.
    min_eq, max_eq = engine.equity_bounds()
    assert min_eq == 9000.0
    assert max_eq == 12000.0


def test_ra2_03_drawdown_does_not_exceed_stopped_out_price():
    """RA2-03: When a position is stopped out at 90, MTM DD must NOT measure post-exit excursion to 50!"""
    engine = UnifiedPortfolioEngine(initial_balance=10000.0)
    t0 = datetime(2026, 1, 5, 10, 0, tzinfo=timezone.utc)
    engine.process_event(_event(t0, "TEST", 100.0, 100.0, 100.0, 100.0, 100.0, 100.0))
    engine.open_position("p1", "TEST", "BUY", 1.0, 100.0, 90.0, 120.0, t0, contract_size=100.0)

    t1 = t0 + timedelta(minutes=5)
    # Next bar: Open 100, High 105, Low 50, Close 100.
    # The trade stops at SL 90 (loss 1000). Low 50 occurs after SL was hit!
    engine.process_event(_event(t1, "TEST", 100.0, 100.0, 100.0, 105.0, 50.0, 100.0))

    assert len(engine.trade_ledger) == 1
    assert engine.trade_ledger[0].exit_reason == "SL_HIT"
    assert engine.trade_ledger[0].exit_price == 90.0
    # RA2-03 Fix: Max floating DD amount must be 1000.0, NOT 5000.0!
    assert engine.max_floating_drawdown_amount == 1000.0
    assert engine.max_floating_drawdown_pct == 10.0


def test_ra2_04_simultaneous_multi_asset_events_accepted():
    """RA2-04: Multi-asset events at the exact same timestamp are accepted if symbols differ."""
    engine = UnifiedPortfolioEngine(initial_balance=10000.0)
    t0 = datetime(2026, 1, 5, 10, 0, tzinfo=timezone.utc)

    # Event 1: XAU at 10:00
    engine.process_event(_event(t0, "XAUUSDm", 2600.0, 2600.2, 2600.0, 2601.0, 2599.0, 2600.0))
    # Event 2: BTC at 10:00 (exact same timestamp, different symbol) -> MUST BE ACCEPTED!
    engine.process_event(_event(t0, "BTCUSDm", 90000.0, 90005.0, 90000.0, 90050.0, 89950.0, 90000.0))

    assert "XAUUSDm" in engine.latest_quotes
    assert "BTCUSDm" in engine.latest_quotes

    # Duplicate same-symbol event at same timestamp is rejected:
    with pytest.raises(ValueError, match="Duplicate same-symbol event"):
        engine.process_event(_event(t0, "XAUUSDm", 2600.0, 2600.2, 2600.0, 2601.0, 2599.0, 2600.0))

    # True time reversal (< 10:00) is rejected:
    t_past = t0 - timedelta(minutes=5)
    with pytest.raises(ValueError, match="Non-monotonic event clock"):
        engine.process_event(_event(t_past, "XAUUSDm", 2600.0, 2600.2, 2600.0, 2601.0, 2599.0, 2600.0))
def test_r3_04_spare_slot_ambiguity_cannot_size_or_report_known_equity():
    engine = UnifiedPortfolioEngine(initial_balance=10000.0, max_active_positions=3, commission_per_lot=2.0)
    t0 = datetime(2026, 1, 5, 10, 0, tzinfo=timezone.utc)
    engine.process_event(_event(t0, "XAU", 100, 100, 100, 100, 100, 100))
    opened = engine.open_position("a", "XAU", "BUY", 1, 100, 90, 120, t0, contract_size=100)
    assert opened is not None

    t1 = t0 + timedelta(minutes=5)
    engine.process_event(_event(t1, "XAU", 100, 100, 100, 125, 85, 100))
    assert "a" in engine.ambiguous_positions
    assert engine.current_equity() is None
    lower, upper = engine.equity_bounds()
    assert (lower, upper) == (8998.0, 11998.0)  # Nominal, NOT gap/fee-inclusive worst case
    snapshot = engine.snapshots[-1]
    assert snapshot.equity is None
    assert snapshot.unrealized_pnl is None
    assert snapshot.peak_equity is None
    assert snapshot.floating_drawdown_pct is None
    assert snapshot.equity_status == "AMBIGUOUS_NOMINAL_BOUNDS_ONLY"
    assert (snapshot.equity_min_bound, snapshot.equity_max_bound) == (lower, upper)
    assert not engine.can_open_position()  # Two spare slots do not grant known-equity admission
    assert engine.open_position("b", "BTC", "BUY", 1, 100, 90, 120, t1) is None

    # A later quote for another symbol cannot silently resolve the uncertainty.
    engine.process_event(_event(t1, "BTC", 100, 100, 100, 101, 99, 100))
    assert engine.current_equity() is None
    assert engine.snapshots[-1].equity is None
    assert len(engine.trade_ledger) == 1
    assert engine.trade_ledger[0].net_pnl is None
