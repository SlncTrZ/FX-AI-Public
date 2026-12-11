"""Production cash adapter must honor the V3 snapshot context contract."""
from datetime import datetime, timezone
from pathlib import Path

from forex_ai.integration.engine import production_strategy_bindings
from forex_ai.integration.strategy_runtime import StrategyRuntimeContext, evaluate_with_context
from forex_ai.mt5.contracts import AccountSnapshot, SymbolContract
from forex_ai.strategy.config import load_strategy_snapshot
from forex_ai.strategy.contracts import MarketSnapshot


def test_real_supernova_binding_receives_runtime_context_without_legacy_kwargs(tmp_path):
    snapshot = load_strategy_snapshot(
        Path(__file__).resolve().parents[1] / "config" / "strategy.yaml",
        allow_last_good=False,
    )
    binding = next(b for b in production_strategy_bindings(snapshot)
                   if b.config.version.strategy_id == "xauusd_m15_super_nova")
    now = datetime(2026, 11, 15, tzinfo=timezone.utc)
    # Unsupported symbol exits before any database/calculator access, but only
    # after the real strategy has verified all four context dependencies exist.
    market = MarketSnapshot("EURUSD", now, int(now.timestamp() * 1000),
                            1.0, 1.1, {}, context={"sentinel": "preserved"})

    def no_broker_call(*args):
        raise AssertionError("unsupported symbol must not call broker calculator")

    account = AccountSnapshot(login=1, server="test", currency="USD", balance=1000,
                              equity=1000, leverage=100, captured_at_utc=now)
    contract = SymbolContract(symbol="EURUSD", digits=5, point=0.00001, trade_tick_size=0.00001,
                              trade_contract_size=100000, volume_min=0.01,
                              volume_max=100, volume_step=0.01)
    context = StrategyRuntimeContext(tmp_path / "unused.db", account, contract, no_broker_call)
    evaluation = evaluate_with_context(binding, market, now, context)

    assert evaluation.result.no_setup_reason_codes == ("SYMBOL_SCOPE_MISMATCH",)
    assert dict(market.context) == {"sentinel": "preserved"}
    assert not context.db_path.exists()
