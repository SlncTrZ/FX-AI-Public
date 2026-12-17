"""Unit & regression tests for the v0.3.9 batch items (#2, #3, #4, #5, #7, #8, #9)."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal as D
from pathlib import Path
from types import SimpleNamespace

import pytest

from forex_ai.dashboard import service_control, setup_v2, visual_history
from forex_ai.integration.engine import DecisionOrchestrator, StrategyBinding
from forex_ai.journal.db import initialize, session
from forex_ai.mt5.contracts import AccountSnapshot, SafetySnapshot, SymbolContract, TickSnapshot
from forex_ai.risk.broker_engine import RiskContext
from forex_ai.risk.profile import RiskProfile
from forex_ai.strategy.config import RunMode
from forex_ai.strategy.contracts import (
    Candle,
    DecisionEvidence,
    MarketSnapshot,
    StrategyResult,
    TimeframeSnapshot,
    build_candidate,
)
from tests.execution_fixture import certified_test_config

UTC = timezone.utc


@pytest.mark.parametrize("restore_failed", [[], ["forex-ai-observe.service"]])
def test_default_stop_writer_units_restores_on_stop_failure(monkeypatch, restore_failed):
    calls: list[list[str]] = []

    def fake_check_output(cmd, **kwargs):
        calls.append(cmd)
        return ('[{"unit":"forex-ai-observe.service","active":"active"},'
                '{"unit":"forex-ai-signal-wall.timer","active":"active"},'
                '{"unit":"forex-ai-idle.timer","active":"inactive"}]')

    def fake_run(cmd, **kwargs):
        calls.append(cmd)
        if cmd[:3] == ["systemctl", "--user", "stop"]:
            raise RuntimeError("STOP_FAILED")
        return SimpleNamespace(returncode=0)

    restored: list[tuple[str, ...]] = []
    monkeypatch.setattr(setup_v2, "_is_windows", lambda: False)
    monkeypatch.setattr(setup_v2.shutil, "which", lambda name: "/usr/bin/systemctl")
    monkeypatch.setattr(setup_v2.subprocess, "check_output", fake_check_output)
    monkeypatch.setattr(setup_v2.subprocess, "run", fake_run)
    monkeypatch.setattr(setup_v2, "_default_restore_writer_units", lambda units: restored.append(units) or restore_failed)

    if restore_failed:
        with pytest.raises(setup_v2.SetupDenied, match="SWITCH_STOP_WRITERS_FAILED") as error:
            setup_v2._default_stop_writer_units()
        assert error.value.details == {"restore_failed_units": restore_failed}
    else:
        with pytest.raises(RuntimeError, match="STOP_FAILED"):
            setup_v2._default_stop_writer_units()
    assert restored == [("forex-ai-observe.service", "forex-ai-signal-wall.timer")]


def test_service_control_includes_manual_watchdog_and_active_all(tmp_path: Path):
    assert "forex-ai-manual-watchdog.service" in service_control.MANAGED_BY_UNIT
    db = tmp_path / "forex.db"
    initialize(db)
    cmds: list[list[str]] = []

    def fake_runner(args, timeout):
        cmds.append(args)
        if args[:3] == ["systemctl", "--user", "show"]:
            return SimpleNamespace(returncode=0, stdout="ActiveState=inactive\nSubState=dead\nResult=success\n")
        if args[:3] == ["systemctl", "--user", "list-unit-files"]:
            return SimpleNamespace(returncode=0, stdout="forex-ai-signal-wall.timer enabled\n")
        return SimpleNamespace(returncode=0, stdout="")

    res = service_control.activate_all_managed_services(db_path=db, runner=fake_runner)
    assert res["status"] == "ACTIVE_ALL_TRIGGERED"
    assert any(cmd[:4] == ["systemctl", "--user", "start", "forex-ai-manual-watchdog.service"] for cmd in cmds)
    assert any(cmd[:5] == ["systemctl", "--user", "restart", "--no-block", "forex-ai-dashboard.service"] for cmd in cmds)


def test_ensure_mt5_algo_trading_enables_and_verifies():
    state = {"allowed": False}

    class _Conn:
        def terminal_info(self):
            return {"trade_allowed": state["allowed"], "tradeapi_disabled": False, "connected": True}

    def fake_enable():
        state["allowed"] = True

    assert setup_v2._ensure_mt5_algo_trading(_Conn(), enable_fn=fake_enable) is True


def test_visual_history_accepts_macro_delay_within_900s(tmp_path: Path, monkeypatch):
    import uuid
    db = tmp_path / "forex.db"
    initialize(db)
    monkeypatch.setattr(visual_history, "load_runtime_config", lambda: SimpleNamespace(db_path=db))
    occurred = (datetime.now(UTC) - timedelta(seconds=180)).isoformat()
    monkeypatch.setattr(
        visual_history,
        "read_research_events",
        lambda *_a, **_kw: {"events": [{"id": "123", "symbol": "BTCUSD", "occurred_at": occurred, "label": "BTC", "verdict": "BUY", "kind": "macro"}]},
    )
    receipt = visual_history.record_visual_receipt({
        "view_id": str(uuid.uuid4()),
        "stage": "displayed",
        "event": {"id": "123", "symbol": "BTCUSD", "occurred_at": occurred, "label": "BTC", "verdict": "BUY"},
    }, db_path=db)
    assert receipt["receipt_id"] > 0
    hist = visual_history.read_visual_history(db_path=db)
    assert len(hist["events"]) == 1
    assert hist["events"][0]["id"] == "123"


def test_shadow_simulator_uses_min_lot_when_per_trade_risk_cap_exceeded(tmp_path: Path):
    now = datetime(2026, 12, 6, 1, 0, tzinfo=UTC)
    db = tmp_path / "shadow_min_lot.db"
    initialize(db)
    cfg = certified_test_config(
        db, sid="btc_min_lot_fixture", version="1.0.0", symbol="BTCUSD", decision_timeframe="M5",
        parameters={"decision_timeframe": "M5", "sizing_mode": "risk_budget", "proposed_risk_pct": "2"},
        now=now,
    )
    bar = Candle(now - timedelta(minutes=5), 44000.0, 44200.0, 43900.0, 44160.0, 100.0)
    market = MarketSnapshot(
        "BTCUSDm", now, int(now.timestamp() * 1000), 44159.0, 44165.0,
        {"M5": TimeframeSnapshot("M5", (bar,))},
        metadata={"canonical_symbol": "BTCUSD", "broker_symbol": "BTCUSDm"},
    )

    def eval_fn(snap, c, at):
        ev = DecisionEvidence(("SHADOW_MIN_LOT",), {"score": 1.0})
        cand = build_candidate(
            snapshot=snap, config=c, side="BUY", entry=44165.0, stop_loss=42665.0, take_profit=47165.0,
            generated_at_utc=at, expires_at_utc=at + timedelta(minutes=60), evidence=ev, decision_timeframe="M5",
        )
        return StrategyResult.from_candidate(cand, ev)

    profile = RiskProfile(
        max_risk_per_trade_pct=D("1"), max_total_open_risk_pct=D("100"),
        daily_loss_limit_pct=D("3"), weekly_loss_limit_pct=D("5"),
        max_active_orders=3, min_margin_reserve_pct=D("0"), max_spread_points=5000,
    )
    acct = AccountSnapshot(
        login=414605425, server="Exness-MT5Trial6", currency="USD",
        balance=979.65, equity=979.65, margin=0.0, margin_free=979.65, leverage=100, captured_at_utc=now,
    )
    contract = SymbolContract(
        symbol="BTCUSDm", digits=2, point=0.01, trade_tick_size=0.01,
        trade_contract_size=1, volume_min=0.01, volume_max=100, volume_step=0.01, trade_stops_level=10,
    )
    tick = TickSnapshot(symbol="BTCUSDm", bid=44159.0, ask=44165.0, time_msc=int(now.timestamp() * 1000), captured_at_utc=now)
    safety = SafetySnapshot(account_fingerprint=acct.identity_fingerprint, contracts_fingerprint="b" * 64, reconciled=True, captured_at_utc=now)

    orch = DecisionOrchestrator(
        db_path=db, risk_profile=profile,
        strategies=(StrategyBinding(eval_fn, cfg, RunMode.TRADE),),
    )
    decisions = orch.scan(
        market, account=acct, contract=contract, tick=tick, safety=safety,
        risk_context=RiskContext(daily_reference_equity=D("979.65"), weekly_reference_equity=D("979.65")),
        calc_profit=lambda s, sym, v, e, sl: (sl - e) * v,
        calc_margin=lambda s, sym, v, e: e * v / D("100"),
        now_utc=now,
    )
    # Live TRADE remains blocked by MIN_VOLUME_EXCEEDS_RISK, while shadow opens 0.01 lot.
    assert decisions[0].executable is False
    assert "MIN_VOLUME_EXCEEDS_RISK" in decisions[0].risk_result.reason_codes
    with session(db) as con:
        rows = con.execute("SELECT status, volume FROM shadow_simulated_trades_v1").fetchall()
    assert len(rows) == 1
    assert rows[0]["status"] == "OPEN"
    assert rows[0]["volume"] == pytest.approx(0.01)
