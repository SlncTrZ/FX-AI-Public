"""A successful polling cycle cannot conceal unresolved account fences."""
import json
from types import SimpleNamespace

from tests.test_crash_recovery_audit import _load_reconciler
from tests.test_gate3_execution import NOW, armed_service, approved_risk_result
from forex_ai.journal.integration_repository import persist_fill_risk_reconciliation
from forex_ai.mt5.contracts import AccountSnapshot


def test_terminal_fill_risk_fence_reports_degraded(tmp_path, monkeypatch, capsys):
    worker = _load_reconciler()
    service, db = armed_service(tmp_path)
    item = service.create_intent(approved_risk_result(), now_utc=NOW)
    # Reproduce an unresolved dispatched intent with an unreconciled
    # fill-risk row. G1 (2026-11-21): only a dispatched intent (or an
    # orphan row) can fence the account -- a never-dispatched REJECTED
    # intent no longer vetoes, so the degraded path needs SEND_STARTED.
    from forex_ai.journal.db import session
    with session(db) as con:
        con.execute("UPDATE order_intents_v1 SET state='SEND_STARTED' WHERE intent_id=?", (item.intent_id,))
    account = AccountSnapshot(login=2002, server="fixture", currency="USD", balance=1000,
        equity=1000, margin=0, margin_free=1000, leverage=100, captured_at_utc=NOW)
    persist_fill_risk_reconciliation(db, account_fingerprint=account.identity_fingerprint,
        intent_id=item.intent_id, approved_loss=None, actual_loss=None,
        timestamp_utc=NOW, evidence={"source": "historical fixture"})
    monkeypatch.setattr(worker, "load_runtime_config", lambda: SimpleNamespace(db_path=db, symbols=("XAUUSD",)))
    monkeypatch.setattr(worker, "load_execution_enabled", lambda: False)
    monkeypatch.setattr(worker, "_trace_position_truth", lambda _: ((), account.identity_fingerprint))
    class Client:
        def __init__(self, _): pass
        def execution_constants(self): return {}
    class Coordinator:
        def __init__(self, **_): pass
        def sync_once(self, **_):
            return SimpleNamespace(broker_state=SimpleNamespace(account=account,
                contracts=(), recent_orders=(), recent_deals=(), positions=(), ticks=()), reason=None)
        def close(self): pass
    monkeypatch.setattr(worker, "MT5Client", Client)
    monkeypatch.setattr(worker, "MT5ResyncCoordinator", Coordinator)
    import forex_ai.runtime.grid_monitor as grid
    monkeypatch.setattr(grid, "assess_baskets", lambda *a, **k: {})
    monkeypatch.setattr(grid, "close_requested_baskets", lambda *a, **k: None)
    assert worker.main() != 0
    output = json.loads(capsys.readouterr().out)
    assert output["status"] == "degraded"
    assert output["reason"] == "ACTUAL_FILL_RISK_RECONCILIATION_REQUIRED"
    assert output["fill_risk_blockers"] == [{"intent_id": item.intent_id, "reason": "ACTUAL_FILL_RISK_UNAVAILABLE"}]
