"""Queued entry mode switches cannot send; readback remains independently available."""
from dataclasses import replace
import pytest
from forex_ai.integration.execution import ExecutionDisarmed
from forex_ai.strategy.config import RunMode, StrategySpec
from forex_ai.execution.mt5 import MT5RetcodeClassifier, order_check_passed
from tests.test_guarded_entry_durable_receipts import prepared
from tests.test_gate3_execution import NOW, constants


@pytest.mark.parametrize("mode", [RunMode.SHADOW, RunMode.OBSERVE])
def test_queued_entry_cannot_send_after_its_strategy_leaves_trade(tmp_path, mode):
    service, db, intent, risk, request = prepared(tmp_path)
    snapshot = service.strategy_snapshot
    from forex_ai.journal.db import session
    with session(db) as con:
        sid = con.execute("SELECT strategy_id FROM candidate_decisions WHERE candidate_id=?",
            (intent.candidate_id,)).fetchone()[0]
    specs = dict(snapshot.strategies)
    specs[sid] = StrategySpec(run_mode=mode, config=specs[sid].config)
    service.strategy_snapshot = replace(snapshot, strategies=specs)
    calls = []
    try:
        service.send_once(intent.intent_id, now_utc=NOW, request=request,
            send=lambda req: calls.append(req) or {"retcode":10009,"order":701},
            classify=MT5RetcodeClassifier(constants()).classify,
            fresh_revalidate=lambda _: risk, final_check=lambda _: {"retcode":0},
            is_final_check_passed=order_check_passed)
    except ExecutionDisarmed:
        pass
    assert calls == []
    assert service.repository.get(intent.intent_id).state.value not in {"SEND_STARTED", "ACCEPTED"}
