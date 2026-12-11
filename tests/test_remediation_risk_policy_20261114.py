"""Offline production-context adverse-slippage regressions; no broker/provider calls."""
from datetime import datetime, timedelta, timezone
from decimal import Decimal as D
import socket

import pytest

from forex_ai.journal.db import initialize
from forex_ai.mt5.contracts import AccountSnapshot, BrokerState, SafetySnapshot, SymbolContract, TickSnapshot
from forex_ai.risk.broker_engine import BrokerAwareRiskEngine, CandidateInput, apply_fixed_volume
from forex_ai.risk.profile import RiskProfile
from forex_ai.runtime.risk_context import build_risk_context

NOW = datetime(2026, 11, 14, 6, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def deny_network(monkeypatch):
    def denied(*args, **kwargs):
        raise AssertionError("network access forbidden")
    monkeypatch.setattr(socket.socket, "connect", denied)
    monkeypatch.setattr(socket, "create_connection", denied)


@pytest.fixture
def broker():
    return BrokerState(
        account=AccountSnapshot(login=123, server="Fake-Demo", currency="USD", balance=1000,
            equity=1000, margin=0, margin_free=1000, leverage=100, captured_at_utc=NOW),
        contracts=(SymbolContract(symbol="EURUSD", digits=5, point=0.00001, trade_tick_size=0.00001,
            trade_contract_size=100000, volume_min=0.01, volume_max=100,
            volume_step=0.01, trade_stops_level=10),),
        ticks=(TickSnapshot(symbol="EURUSD", bid=1.1000, ask=1.1000,
            time_msc=int(NOW.timestamp()*1000), captured_at_utc=NOW),),
        positions=(), pending_orders=(), reconciled_at_utc=NOW,
    )


@pytest.mark.parametrize("configured,expected", [("35", D(35)), ("0", D(0)), (None, D(20))])
def test_production_context_reserves_request_deviation(tmp_path, monkeypatch, broker, configured, expected):
    monkeypatch.delenv("FOREX_AI_DEVIATION_POINTS", raising=False)
    if configured is not None:
        monkeypatch.setenv("FOREX_AI_DEVIATION_POINTS", configured)
    db = tmp_path / "journal.db"
    initialize(db)
    import sqlite3
    with sqlite3.connect(db) as con:
        con.execute("INSERT INTO accounts(timestamp, login, server, currency, balance, equity, raw_json) VALUES(?,?,?,?,?,?,?)",
            (NOW.isoformat(), 123, "Fake-Demo", "USD", 1000, 1000, "{}"))
    context = build_risk_context(db, broker, now_utc=NOW)
    assert context.expected_slippage_points == expected
    # Exercise the real engine and fixed-volume reservation from the producer.
    from dataclasses import replace
    context = replace(context, daily_reference_equity=D(1000), weekly_reference_equity=D(1000))
    profile = RiskProfile(enable_tiered_compound=False, max_risk_per_trade_pct=D(1),
        max_total_open_risk_pct=D(3), daily_loss_limit_pct=D(3), weekly_loss_limit_pct=D(5),
        max_active_orders=3, min_margin_reserve_pct=D(0), min_risk_reward=D(1))
    def profit(side, symbol, volume, entry, stop):
        return (stop-entry) * D(100000) * volume * (1 if side == "BUY" else -1)
    def margin(side, symbol, volume, entry):
        return entry * D(1000) * volume
    safety = SafetySnapshot(account_fingerprint="a"*64, contracts_fingerprint="b"*64,
        reconciled=True, captured_at_utc=NOW)
    for side in ("BUY", "SELL"):
        candidate = CandidateInput(candidate_id=side, symbol="EURUSD", side=side,
            reference_entry=D("1.1000"), stop_loss=D("1.0990") if side == "BUY" else D("1.1010"),
            take_profit=D("1.1040") if side == "BUY" else D("1.0960"),
            expires_at_utc=NOW+timedelta(minutes=5))
        result = BrokerAwareRiskEngine(profile).evaluate(candidate, account=broker.account,
            contract=broker.contracts[0], tick=broker.ticks[0], safety=safety,
            context=context, calc_profit=profit, calc_margin=margin, now_utc=NOW)
        assert result.approved, result.reason_codes
        adverse_entry = D("1.1000") + expected * D("0.00001") * (1 if side == "BUY" else -1)
        assert result.executable_entry == D("1.1000")
        assert result.risk_entry == adverse_entry
        assert result.projected_loss_account_currency == abs(profit(side, "EURUSD", result.normalized_volume, adverse_entry, candidate.stop_loss)) + profile.conservative_fee_per_lot * result.normalized_volume
        assert result.projected_loss_account_currency <= D(10)
        # Journal JSON readers may leave optional decimal fields serialized.
        result = replace(result, risk_entry=str(result.risk_entry))
        fixed = apply_fixed_volume(result, fixed_volume=D("0.01"), contract=broker.contracts[0],
            conservative_fee_per_lot=profile.conservative_fee_per_lot, calc_profit=profit, calc_margin=margin)
        assert fixed.approved
        assert fixed.projected_loss_account_currency == abs(profit(side, "EURUSD", D("0.01"), adverse_entry, candidate.stop_loss)) + profile.conservative_fee_per_lot * D("0.01")


@pytest.mark.parametrize("configured", ["-1", "NaN", "1.5", "bad"])
def test_invalid_request_deviation_rejected_before_journal(tmp_path, monkeypatch, broker, configured):
    monkeypatch.setenv("FOREX_AI_DEVIATION_POINTS", configured)
    with pytest.raises(ValueError):
        build_risk_context(tmp_path / "unused.db", broker, now_utc=NOW)
    assert not (tmp_path / "unused.db").exists()
