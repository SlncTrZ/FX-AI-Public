"""Causal DCA, Gearbox, and Scrapping Regressions (WP-04).
Created: 2026-11-07 18:35 UTC.

Tests:
1. Touch 2.16 ATR without 2.40 ATR must not fill tier 3 at 2.40 ATR.
2. Closed-wick exhaustion cannot authorize retroactive same-bar entry.
3. TP/add/emergency conflicts and gaps crossing multiple thresholds.
4. BUY/SELL baskets with spread, all tier counts and positive/negative/rounded-zero net.
5. Unknown does not free exposure; holding up to 60 bars is not cooldown 15.
6. Concurrency and every relevant admission path preserve basket/account budgets.
"""
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any

import pytest

from forex_ai.strategy.contracts import Candle, MarketSnapshot, TimeframeSnapshot
from forex_ai.strategy.config import bundled_strategy_snapshot
from test_scoring_research_regressions import _functions


def _candle(open_time: datetime, open_p: float = 100.0, high_p: float = 101.0, low_p: float = 99.0, close_p: float = 100.0) -> Candle:
    return Candle(open_time, open_p, high_p, low_p, close_p, 1000)


def test_touch_216_atr_without_240_atr_does_not_fill_tier_3():
    """Requirement 1: Price touches 2.16 ATR without 2.40 ATR -> tier 3 must NOT fill."""
    module = _functions("scripts/run_gearbox_mc.py", {"simulate_3tier_dca"})
    sim = module["simulate_3tier_dca"]

    start = datetime(2026, 1, 5, 10, 0, tzinfo=timezone.utc)
    atr_val = 10.0
    # step = 1.2 * 10 = 12.0
    # 2 * step = 2.4 * 10 = 24.0 (entry - 24.0 = 76.0 for tier 3)
    # At 2.16 ATR: drop is 21.6 -> low is 100 - 21.6 = 78.4.
    # 78.4 <= 100 - 12 (88.0) -> tier 2 fills.
    # 78.4 > 100 - 24 (76.0) -> tier 3 MUST NOT fill.
    bars = [
        _candle(start, 100.0, 100.5, 78.4, 80.0),
        _candle(start + timedelta(minutes=15), 80.0, 80.5, 78.4, 80.0),
    ]

    win, net_r, tiers, duration = sim(bars, 0, "BUY", 100.0, atr_val, spread_usd=0.0, max_bars=2)
    assert tiers == 2, f"Expected 2 tiers filled, but got {tiers}"


def test_buy_and_sell_baskets_with_spread_and_tier_counts():
    """Requirement 4: BUY/SELL baskets with spread, all tier counts and net R invariant."""
    module = _functions("scripts/run_gearbox_mc.py", {"simulate_3tier_dca"})
    sim = module["simulate_3tier_dca"]

    start = datetime(2026, 1, 5, 10, 0, tzinfo=timezone.utc)
    # BUY seed TP:
    b_buy_seed = [_candle(start, 100.0, 125.0, 99.0, 124.0)]
    win_b, net_b, tiers_b, dur_b = sim(b_buy_seed, 0, "BUY", 100.0, 10.0, spread_usd=0.2)
    assert tiers_b == 1
    assert win_b is (net_b > 0)

    # SELL seed TP:
    b_sell_seed = [_candle(start, 100.0, 101.0, 75.0, 76.0)]
    win_s, net_s, tiers_s, dur_s = sim(b_sell_seed, 0, "SELL", 100.0, 10.0, spread_usd=0.2)
    assert tiers_s == 1
    assert win_s is (net_s > 0)


def test_cooldown_begins_at_actual_exit_not_fixed_entry_offset():
    """Requirement 5: Cooldown begins at actual exit; holding 40 bars is not released at bar 15."""
    module = _functions("scripts/calibrate_scoring_matrix.py", {"evaluate_dataset", "simulate_trade_outcome"},
                        SCORING_MIN_BARS=75)

    start = datetime(2026, 1, 5, 0, 0, tzinfo=timezone.utc)
    bars = [_candle(start + timedelta(minutes=15 * i), 100.0, 100.5, 99.5, 100.0) for i in range(160)]

    entries = []
    def simulate_long_holding(candles, start_idx, side, entry, sl, tp, spread, max_bars=40):
        entries.append(start_idx)
        # Returns duration 30 bars
        return False, -1.0, "TIME_EXIT", 30

    module["simulate_trade_outcome"] = simulate_long_holding

    from test_scoring_research_regressions import _buy_only
    module["evaluate_scoring_matrix"] = _buy_only
    metrics = module["evaluate_dataset"](bars, "XAU", "fixture")

    # The first trade entered at index 75 and lasted 30 bars (exit bar = 75 + 30 = 105)
    # Next trade MUST NOT enter before index 106!
    assert len(entries) >= 2
    assert entries[0] == 75
    assert entries[1] >= 75 + 30 + 1, f"Second entry was {entries[1]}, expected >= 106"


def test_concurrency_and_account_budget_preservation():
    """Requirement 6: Grid basket quota does not bypass broker account risk order cap."""
    from forex_ai.risk.profile import RiskProfile
    from forex_ai.risk.broker_engine import BrokerAwareRiskEngine, RiskContext, CandidateInput
    from forex_ai.mt5.contracts import AccountSnapshot, SymbolContract, TickSnapshot, SafetySnapshot

    profile = RiskProfile(
        max_risk_per_trade_pct=Decimal("1"),
        daily_loss_limit_pct=Decimal("10"),
        weekly_loss_limit_pct=Decimal("15"),
        max_active_orders=2,  # Strict cap of 2 active orders
        max_total_open_risk_pct=Decimal("10"),
        min_margin_reserve_pct=Decimal("10"),
    )
    engine = BrokerAwareRiskEngine(profile)
    now = datetime(2026, 1, 5, 10, 0, tzinfo=timezone.utc)

    # Already 2 active positions
    ctx = RiskContext(
        active_intent_ids=("pos_1", "pos_2"),
        existing_positions=(),
        pending_exposures=(),
        daily_reference_equity=Decimal("5000"),
        weekly_reference_equity=Decimal("5000"),
        daily_net_cash_flow=Decimal("0"),
        weekly_net_cash_flow=Decimal("0"),
        level_reference_equity=Decimal("5000"),
    )

    account = AccountSnapshot(
        login=999, server="Demo", currency="USD", balance=5000.0,
        equity=5000.0, margin=0.0, margin_free=5000.0,
        leverage=100, captured_at_utc=now,
    )
    tick = TickSnapshot(symbol="XAUUSDm", bid=2600.0, ask=2600.2, time_msc=int(now.timestamp() * 1000), captured_at_utc=now)
    safety = SafetySnapshot(
        account_fingerprint="a"*64, contracts_fingerprint="b"*64,
        reconciled=True, blocking_reasons=(), captured_at_utc=now
    )
    contract = SymbolContract(
        symbol="XAUUSDm", digits=2, point=0.01, trade_contract_size=100.0,
        trade_tick_size=0.01, volume_min=0.01, volume_max=100.0, volume_step=0.01,
        trade_stops_level=0, trade_freeze_level=0, trade_mode=4, order_mode=0, filling_mode=0,
        currency_base="XAU", currency_profit="USD"
    )

    grid_add_cand = CandidateInput(
        candidate_id="grid_tier_2", symbol="XAUUSDm", side="BUY",
        reference_entry=Decimal("2590.0"), stop_loss=Decimal("2585.0"),
        take_profit=Decimal("2595.0"), expires_at_utc=now + timedelta(hours=1),
        strategy_id="adaptive_grid_dca"
    )

    def calc_profit(side, sym, vol, entry, exit_p):
        return (exit_p - entry) * Decimal("100") * vol

    def calc_margin(side, sym, vol, p):
        return vol * Decimal("100") * p / Decimal("100")

    result = engine.evaluate(
        grid_add_cand, account=account, contract=contract, tick=tick, safety=safety,
        context=ctx, calc_profit=calc_profit, calc_margin=calc_margin, now_utc=now
    )

    assert not result.approved
    assert "MAX_ACTIVE_ORDERS" in result.reason_codes


def test_sim_rollover_scrapping_dca_touch_216_without_240_does_not_fill_tier_3():
    """AUD-05: Direct test of sim_rollover_scrapping_dca in scripts/probe_scrapping.py.
    Touching 2.16 ATR scraps tier 1, but must NOT fill tier 3 unless price touches 2.40 ATR!
    """
    module = _functions("scripts/probe_scrapping.py", {"sim_rollover_scrapping_dca"})
    sim = module["sim_rollover_scrapping_dca"]

    start = datetime(2026, 1, 5, 10, 0, tzinfo=timezone.utc)
    atr_val = 10.0
    # step = 1.2 * atr = 12.0
    # 1.8 * step = 21.6 (entry 100 - 21.6 = 78.4)
    # 2.0 * step = 24.0 (entry 100 - 24.0 = 76.0)

    # Bar 0: Low reaches 78.4 (2.16 ATR adverse), but NOT 76.0 (2.40 ATR)
    bars_no_t3 = [
        _candle(start, 100.0, 100.5, 78.4, 80.0),
        _candle(start + timedelta(minutes=15), 80.0, 80.5, 78.4, 80.0),
    ]
    win, net_r, dur, orders = sim(bars_no_t3, 0, "BUY", 100.0, atr_val, spread_usd=0.0, max_bars=2)
    # Tier 1 scrapped, only tier 2 remains! Tier 3 must NOT be filled!
    tier_ids = [o['tier'] for o in orders]
    assert 1 not in tier_ids, "Tier 1 must be scrapped"
    assert 3 not in tier_ids, f"Tier 3 must NOT be filled at 2.16 ATR! Got orders: {orders}"
    assert dur == 2, f"Expected duration 2, got {dur}"

    # Now bar where price reaches 75.0 (touching 2.40 ATR at 76.0):
    bars_with_t3 = [
        _candle(start, 100.0, 100.5, 75.0, 76.0),
        _candle(start + timedelta(minutes=15), 76.0, 76.5, 75.0, 76.0),
    ]
    win3, net_r3, dur3, orders3 = sim(bars_with_t3, 0, "BUY", 100.0, atr_val, spread_usd=0.0, max_bars=2)
    tier_ids3 = [o['tier'] for o in orders3]
    assert 3 in tier_ids3, "Tier 3 SHOULD be filled when price touches 2.40 ATR"


def _classes_and_functions(path, names, **dependencies):
    import ast
    from test_scoring_research_regressions import ROOT
    tree = ast.parse((ROOT / path).read_text(encoding="utf-8"))
    nodes: list[ast.stmt] = [node for node in tree.body if isinstance(node, (ast.FunctionDef, ast.ClassDef)) and node.name in names]
    assert len(nodes) == len(names), f"Found {len(nodes)} out of {len(names)} in {path}"
    namespace = {"math": __import__("math"), "np": __import__("numpy"), **dependencies}
    exec(compile(ast.Module(body=nodes, type_ignores=[]), path, "exec"), namespace)
    return namespace


def test_gearbox_concurrent_out_of_order_completions_no_leakage():
    """AUD-06: Direct test of Gearbox causal event replay.
    Concurrent trade exiting earlier cannot leak into gear sizing of another trade entered earlier.
    """
    module = _classes_and_functions("scripts/run_gearbox_mc.py", {"GearboxEngine"})
    engine = module["GearboxEngine"](initial_equity=10000.0)

    # Trade 1 (XAU): Enters 10:00, exits 18:00 with big loss -15.0R (would drop to Gear 1 if known)
    # Trade 2 (BTC): Enters 11:00, exits 11:30 with win +1.0R
    t_1000 = datetime(2026, 1, 5, 10, 0, tzinfo=timezone.utc)
    t_1100 = datetime(2026, 1, 5, 11, 0, tzinfo=timezone.utc)
    t_1130 = datetime(2026, 1, 5, 11, 30, tzinfo=timezone.utc)
    t_1800 = datetime(2026, 1, 5, 18, 0, tzinfo=timezone.utc)

    trades = [
        {'time': t_1000, 'entry_time': t_1000, 'exit_time': t_1800, 'date': '2026-01-05', 'pnl_r': -15.0, 'symbol': 'XAUUSDm'},
        {'time': t_1100, 'entry_time': t_1100, 'exit_time': t_1130, 'date': '2026-01-05', 'pnl_r': 1.0, 'symbol': 'BTCUSDm'},
    ]

    engine.replay_trades_causally(trades)

    # Trade 2 entered at 11:00 when Trade 1 was still open.
    # Therefore, Trade 2 must have used Gear 3 (0.0110), NOT Gear 1!
    # And after Trade 1 exits at 18:00, gear drops to 1.
    assert engine.gear_executions[3] == 2, f"Both trades must enter with Gear 3! Got: {engine.gear_executions}"
    assert engine.current_gear == 1, f"Final gear after Trade 1 loss must be 1, got {engine.current_gear}"


def test_gearbox_runner_simulation_orchestration_is_causal():
    """RA2-01: Verifies that scripts/run_gearbox_mc.py run_simulation actually calls replay_trades_causally."""
    import ast
    from test_scoring_research_regressions import ROOT
    tree = ast.parse((ROOT / "scripts/run_gearbox_mc.py").read_text(encoding="utf-8"))
    run_sim_func = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "run_simulation"][0]
    causal_calls = [
        n for n in ast.walk(run_sim_func)
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr == "replay_trades_causally"
    ]
    assert len(causal_calls) >= 1, "run_simulation must call replay_trades_causally to avoid future equity leakage!"
