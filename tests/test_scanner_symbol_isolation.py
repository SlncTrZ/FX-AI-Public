"""Scanner sync errors are symbol-local; protected execution path remains untouched."""
from __future__ import annotations

import importlib.util
import json
import sys
import types
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from forex_ai.journal.db import initialize


def _scanner(monkeypatch):
    # The test exercises coordinator orchestration without an external RPyC broker.
    import forex_ai.runtime.strategy_worker
    monkeypatch.setattr(forex_ai.runtime.strategy_worker, "serial_invocation", lambda name: lambda fn: fn)
    monkeypatch.setitem(sys.modules, "rpyc", types.ModuleType("rpyc"))
    target = Path(__file__).resolve().parents[1] / "scripts" / "scan_candidates.py"
    spec = importlib.util.spec_from_file_location("test_scan_symbols", target)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module, "record_strategy_applied", lambda *a, **k: None)
    monkeypatch.setattr(module, "record_financial_policy_applied", lambda *a, **k: None)
    return module


def test_xau_closed_cannot_abort_btc_candidate_scan(tmp_path, monkeypatch, capsys):
    scanner = _scanner(monkeypatch)
    db = tmp_path / "scan.db"
    cfg = SimpleNamespace(db_path=db, symbols=("XAUUSDm", "BTCUSDm"))
    monkeypatch.setattr(scanner, "load_runtime_config", lambda: cfg)
    monkeypatch.setattr(scanner, "assess_runtime_health", lambda _: SimpleNamespace(healthy=True))
    snapshot = SimpleNamespace(loaded_from_last_good=False, schema_version=3, inactive_instances={},
                               source_path=tmp_path / "strategy.yaml")
    monkeypatch.setattr(scanner, "load_strategy_snapshot", lambda **kwargs: snapshot)
    monkeypatch.setattr(scanner, "load_market_context_snapshot", lambda: snapshot)
    monkeypatch.setattr(scanner, "load_risk_profile", lambda: object())
    monkeypatch.setattr(scanner, "production_strategy_bindings", lambda _: ())
    monkeypatch.setattr(scanner, "required_raw_bars", lambda *a, **k: 261)
    monkeypatch.setattr(scanner, "compute_history_requirements", lambda *a, **k: {"M5": 60})
    monkeypatch.setattr(scanner, "DecisionOrchestrator", lambda **kw: object())

    scanned, closed = [], []

    class Client:
        def __init__(self, cfg): pass
        def constants(self): return {"H1": 16385}
    class Coordinator:
        def __init__(self, *, symbols, **kw): self.symbol = symbols[0]
        def sync_once(self, **kw):
            if self.symbol == "XAUUSDm":
                return SimpleNamespace(ready=False, reason="STALE_TICK:XAUUSDm")
            return SimpleNamespace(ready=True, symbol_mapping={"BTCUSDm": "BTCUSDm"})
        def close(self): closed.append(self.symbol)
    monkeypatch.setattr(scanner, "MT5Client", Client)
    monkeypatch.setattr(scanner, "MT5ResyncCoordinator", Coordinator)

    def scan(**kwargs):
        scanned.append(kwargs["base_symbol"])
        return [{"status": "no_signal"}]
    monkeypatch.setattr(scanner, "_scan_symbol", scan)
    assert scanner.main() == 0
    result = json.loads(capsys.readouterr().out)
    assert result["status"] == "partial"
    assert [r["status"] for r in result["results"]] == ["sync_blocked", "scanned"]
    assert scanned == ["BTCUSDm"]
    assert closed == ["XAUUSDm", "BTCUSDm"]


def test_strategy_binding_routes_only_to_eligible_symbols():
    from forex_ai.integration.engine import instance_eligible_for_symbol, strategy_eligible_for_symbol
    from forex_ai.strategy.contracts import StrategyConfig, StrategyVersion
    gold = StrategyConfig(StrategyVersion("supertrend_volume", "3.0.0"),
                          {"decision_timeframe": "M15"}, symbols=("XAUUSD",))
    btc = StrategyConfig(StrategyVersion("btc_squeeze_breakout", "3.0.0"),
                         {"decision_timeframe": "M15"}, symbols=("BTCUSD",))
    assert not strategy_eligible_for_symbol("supertrend_volume", "XAUUSDm")
    assert instance_eligible_for_symbol(gold, "XAUUSDm")
    assert not instance_eligible_for_symbol(gold, "EURUSDm")
    assert not instance_eligible_for_symbol(gold, "BTCUSDm")
    assert instance_eligible_for_symbol(btc, "BTCUSDm")
    assert not instance_eligible_for_symbol(btc, "BTCUSDT")


def test_outcomes_are_paired_only_with_symbol_eligible_bindings(monkeypatch):
    scanner = _scanner(monkeypatch)
    from forex_ai.strategy.contracts import StrategyConfig, StrategyVersion
    def binding(strategy_id, symbol):
        return SimpleNamespace(config=StrategyConfig(StrategyVersion(strategy_id, "1.0.0"),
            {"decision_timeframe": "M15"}, symbols=(symbol,)))
    bindings = (binding("supertrend_volume_m5", "XAUUSD"),
                binding("btc_squeeze_breakout_m15", "BTCUSD"),
                binding("smc_pro_fvg_v2", "XAUUSD"))
    def receipt(binding):
        cfg = binding.config
        return SimpleNamespace(instance_id=cfg.resolved_instance_id,
            strategy_id=cfg.version.strategy_id, config_fingerprint=cfg.fingerprint)
    btc = scanner._paired_eligible_decisions((receipt(bindings[1]),), bindings, "BTCUSDm")
    # Reverse decision order to prove no positional association.
    xau = scanner._paired_eligible_decisions((receipt(bindings[2]), receipt(bindings[0])),
                                             bindings, "XAUUSDm")
    assert [b.config.resolved_instance_id for _, b in btc] == ["btc_squeeze_breakout_m15"]
    assert [b.config.resolved_instance_id for _, b in xau] == ["smc_pro_fvg_v2", "supertrend_volume_m5"]
    wrong = receipt(bindings[0])
    wrong.instance_id = "unknown"
    with pytest.raises(ValueError, match="DECISION_BINDING_IDENTITY_MISMATCH"):
        scanner._paired_eligible_decisions((wrong, receipt(bindings[2])), bindings, "XAUUSDm")
    with pytest.raises(ValueError, match="DECISION_BINDING_IDENTITY_MISMATCH"):
        scanner._paired_eligible_decisions((receipt(bindings[0]), receipt(bindings[0])), bindings, "XAUUSDm")
    stale = receipt(bindings[0])
    stale.config_fingerprint = "old"
    with pytest.raises(ValueError, match="DECISION_BINDING_FINGERPRINT_MISMATCH"):
        scanner._paired_eligible_decisions((stale, receipt(bindings[2])), bindings, "XAUUSDm")


def test_scan_rejects_wrong_contract_or_tick_before_persist():
    from forex_ai.integration.engine import DecisionOrchestrator
    from datetime import datetime, timezone
    engine: Any = object.__new__(DecisionOrchestrator)
    market = SimpleNamespace(symbol="XAUUSDm")
    for contract, tick in [("EURUSDm", "XAUUSDm"), ("XAUUSDm", "BTCUSDm")]:
        with pytest.raises(ValueError, match="MARKET_CONTRACT_TICK_SYMBOL_MISMATCH"):
            engine.scan(market, account=None, contract=SimpleNamespace(symbol=contract),
                        tick=SimpleNamespace(symbol=tick), safety=None, risk_context=None,
                        calc_profit=None, calc_margin=None, now_utc=datetime.now(timezone.utc))


@pytest.mark.parametrize(("trade_mode", "calendar_reason"), [(0,None), (1,None), (2,None), (None,None), (99,None), (0,"ECONOMIC_CALENDAR_STALE")])
def test_entry_block_preserves_evaluation(tmp_path, monkeypatch, trade_mode, calendar_reason):
    scanner = _scanner(monkeypatch)
    db = tmp_path / "scan.db"
    initialize(db)

    def unavailable(*args, **kwargs):
        raise scanner.CashflowReconciliationPending()

    monkeypatch.setattr(scanner, "build_risk_context", unavailable)
    monkeypatch.setattr(scanner, "_safety_with_account_binding", lambda _: object())
    regime = object()
    monkeypatch.setattr(scanner, "resolve_regime", lambda *args, **kwargs: regime)
    monkeypatch.setattr(scanner, "new_entries_allowed", lambda *args: True)
    monkeypatch.setattr("forex_ai.macro.calendar_snapshot.entry_guard", lambda *_: (calendar_reason,None))
    monkeypatch.setattr(scanner.D3DecisionSafetyGate, "from_environment", lambda: None)
    now = scanner.datetime.now(scanner.UTC)
    symbol = "XAUUSDm"
    market = SimpleNamespace(timeframes={"M15": SimpleNamespace(
        closed_bars=[SimpleNamespace(time_utc=now)])})
    tick = SimpleNamespace(symbol=symbol, time_msc=int(now.timestamp() * 1000))
    broker = SimpleNamespace(account=object(), contracts=[SimpleNamespace(symbol=symbol)], ticks=[tick])
    outcome = SimpleNamespace(markets={symbol: market}, symbol_mapping={symbol: symbol},
                              broker_state=broker, raw_account={"trade_mode": trade_mode})

    class Orchestrator:
        strategies = ()

        def scan(self, observed_market, **kwargs):
            assert observed_market is market
            assert kwargs["regime_decision"] is regime
            assert kwargs["deterministic_gate_ok"] is False
            assert kwargs["deterministic_gate_reason"] == (calendar_reason or "CASHFLOW_RECONCILIATION_PENDING")
            return ()

    assert scanner._scan_symbol(client=object(), cfg=SimpleNamespace(db_path=db, mode="DEMO"),
                                outcome=outcome, base_symbol=symbol, orchestrator=Orchestrator(),
                                constants={"ORDER_TYPE_BUY": 0, "ORDER_TYPE_SELL": 1}) == []
