"""Tests for Strategy V3 SHADOW Virtual Execution Simulator."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
import pytest

from forex_ai.journal.db import initialize, session
from forex_ai.strategy.contracts import CandidateEnvelope, Candle
from forex_ai.strategy.v3.simulator import ShadowSimulator

UTC = timezone.utc


@pytest.fixture
def account_profit():
    """Synthetic USD account: XAUUSD has 100 units/lot; costs are unknown."""
    def calculate(side, symbol, volume, entry, exit_price):
        assert symbol == "XAUUSD"
        assert side in ("BUY", "SELL")
        assert volume == Decimal("0.01")
        return (exit_price - entry) * volume * Decimal("100") * (1 if side == "BUY" else -1)
    return calculate


@pytest.fixture
def test_db(tmp_path: Path) -> Path:
    db = tmp_path / "shadow_test.db"
    initialize(db)
    return db


def make_candidate(cid: str, side: str, entry: float, sl: float, tp: float) -> CandidateEnvelope:
    now = datetime(2026, 11, 14, 12, 0, tzinfo=UTC)
    return CandidateEnvelope(
        candidate_id=cid,
        correlation_id=f"candidate-{cid}",
        strategy_id="supertrend_stochastic",
        strategy_version="3.0.0",
        symbol="XAUUSD",
        side=side,
        reference_entry=entry,
        stop_loss=sl,
        take_profit=tp,
        generated_at_utc=now,
        market_time_msc=int(now.timestamp() * 1000),
        expires_at_utc=now + timedelta(hours=2),
        evidence_hash="mock_evidence_hash",
        market_snapshot_fingerprint="mock_snap_hash",
        opportunity_key="mock_opp_key",
        strategy_config_fingerprint="mock_cfg_fingerprint",
        decision_timeframe="M15",
        instance_id="stoch_gold_01",
    )


def test_shadow_simulator_open_trade_idempotency(test_db: Path):
    sim = ShadowSimulator(test_db)
    cand = make_candidate("cand_01", "BUY", 2650.0, 2640.0, 2665.0)

    # First open: True
    assert sim.open_virtual_trade(cand, volume=0.01) is True

    # Duplicate open: False (idempotent ON CONFLICT DO NOTHING)
    assert sim.open_virtual_trade(cand, volume=0.01) is False

    with session(test_db) as con:
        count = con.execute("SELECT COUNT(*) FROM shadow_trades_v3").fetchone()[0]
        assert count == 1


def test_shadow_simulator_resolves_tp_and_sl(test_db: Path, account_profit):
    sim = ShadowSimulator(test_db, calc_profit=account_profit)
    c_buy = make_candidate("buy_01", "BUY", 2650.0, 2640.0, 2665.0)
    c_sell = make_candidate("sell_01", "SELL", 2650.0, 2675.0, 2635.0)
    sim.open_virtual_trade(c_buy, volume=0.01)
    sim.open_virtual_trade(c_sell, volume=0.01)

    now = datetime(2026, 11, 14, 12, 15, tzinfo=UTC)

    # Candle 1: hits BUY TP (high=2668, low=2648) but stays below SELL SL (2675)
    bar1 = Candle(now, open=2652, high=2668, low=2648, close=2666)
    resolved = sim.update_virtual_positions("XAUUSD", bar1, now)

    assert len(resolved) == 1
    assert resolved[0].candidate_id == "buy_01"
    assert resolved[0].status == "CLOSED_TP"
    assert resolved[0].pnl_gross is not None and resolved[0].pnl_gross > 0
    assert resolved[0].pnl_gross == pytest.approx(15.0)
    assert resolved[0].pnl_net is None  # No explicit commission/swap/cost evidence.

    # Candle 2: hits SELL SL (high=2678 >= 2675)
    now2 = now + timedelta(minutes=15)
    bar2 = Candle(now2, open=2665, high=2678, low=2660, close=2672)
    resolved2 = sim.update_virtual_positions("XAUUSD", bar2, now2)

    assert len(resolved2) == 1
    assert resolved2[0].candidate_id == "sell_01"
    assert resolved2[0].status == "CLOSED_SL"
    assert resolved2[0].pnl_gross is not None and resolved2[0].pnl_gross < 0
    assert resolved2[0].pnl_gross == pytest.approx(-25.0)
    assert resolved2[0].pnl_net is None

    # Summary stats
    stats = sim.get_shadow_performance("stoch_gold_01")
    assert stats["classification"] == "HYPOTHETICAL"
    assert stats["closed_trades"] == 2
    assert stats["wins"] == 1
    assert stats["losses"] == 1
    assert stats["win_rate"] == 50.0
    assert stats["financial_state"] == "UNAVAILABLE"
    assert stats["total_net_pnl"] is None


def test_shadow_simulator_conservative_same_bar_touch(test_db: Path):
    sim = ShadowSimulator(test_db)
    cand = make_candidate("cand_both", "BUY", 2650.0, 2640.0, 2665.0)
    sim.open_virtual_trade(cand, volume=0.01)

    now = datetime(2026, 11, 14, 12, 15, tzinfo=UTC)
    # Candle touches BOTH SL (2638 <= 2640) and TP (2670 >= 2665)
    wild_bar = Candle(now, open=2650, high=2670, low=2638, close=2655)
    resolved = sim.update_virtual_positions("XAUUSD", wild_bar, now)

    assert len(resolved) == 1
    assert resolved[0].status == "CLOSED_SL"  # Conservative policy protects against inflated win-rates
    assert resolved[0].pnl_gross is None  # Outcome is known, account conversion is not.
    assert resolved[0].pnl_net is None


def test_shadow_simulator_resolves_expired_position(test_db: Path, account_profit):
    sim = ShadowSimulator(test_db, calc_profit=account_profit)
    cand = make_candidate("cand_exp", "BUY", 2650.0, 2630.0, 2670.0)
    sim.open_virtual_trade(cand, volume=0.01)

    # Bar inside SL/TP range but time is past expiration (generated_at + 2 hours)
    now_past_exp = datetime(2026, 11, 14, 15, 0, tzinfo=UTC)
    normal_bar = Candle(now_past_exp, open=2651, high=2654, low=2648, close=2652)
    resolved = sim.update_virtual_positions("XAUUSD", normal_bar, now_past_exp)

    assert len(resolved) == 1
    assert resolved[0].status == "EXPIRED"
    assert resolved[0].close_price == 2652.0
    assert resolved[0].pnl_gross is not None
    assert resolved[0].pnl_gross == pytest.approx(2.0)
    assert resolved[0].pnl_net is None


def test_shadow_simulator_zero_order_send(monkeypatch, test_db: Path):
    """Assert MT5 order_send is never called in SHADOW simulator."""
    sim = ShadowSimulator(test_db)
    cand = make_candidate("cand_safe", "BUY", 2650.0, 2640.0, 2665.0)

    # In simulator.py, verify mt5 is not imported
    import forex_ai.strategy.v3.simulator as sim_module
    assert not hasattr(sim_module, "MT5Client")
    assert not hasattr(sim_module, "order_send")

    # Run open and update
    sim.open_virtual_trade(cand, volume=0.01)
    now = datetime(2026, 11, 14, 12, 15, tzinfo=UTC)
    bar = Candle(now, open=2650, high=2670, low=2648, close=2665)
    sim.update_virtual_positions("XAUUSD", bar, now)

    # mt5_deals remains empty
    with session(test_db) as con:
        assert con.execute("SELECT COUNT(*) FROM mt5_deals").fetchone()[0] == 0
