"""Regression coverage for account evidence and advisory/research provenance."""

import json
from datetime import UTC, datetime, timedelta

import pytest

from forex_ai.advisory.decision_provider import GateUnavailable
from forex_ai.advisory.registry import _enrich_uncalibrated_answers
from forex_ai.dashboard import server
from forex_ai.dashboard.package_lifecycle import (
    _verified_broker_inventory,
    evaluate_drain_status,
)
from forex_ai.journal.db import initialize, session
from forex_ai.journal.repository import persist_scoped_sync_history, upsert_mt5_orders
from forex_ai.mt5.contracts import AccountSnapshot, BrokerState, canonical_fingerprint
from forex_ai.research.shadow_comparison import read_shadow_comparison_from_journal
from forex_ai.risk import account_guard
from forex_ai.risk.closed_position_pnl import _order_remainder_terminated
from forex_ai.runtime.risk_context import build_risk_context
from scripts.run_observation_worker import _CONFIDENCE_LEVELS, _parse_confidence_score
from tests.test_runtime_resilience import NOW, FakeMT5, coordinator


def test_explicit_missing_fund_rulebook_blocks_admission(tmp_path, monkeypatch):
    db = tmp_path / "fund.db"
    initialize(db)
    now = datetime(2026, 11, 26, 12, tzinfo=UTC)
    account = AccountSnapshot(login=123, server="Test", currency="USD", balance=1000,
                              equity=1000, leverage=100, captured_at_utc=now)
    with session(db) as con:
        con.execute("INSERT INTO accounts(timestamp,login,server,currency,balance,equity,raw_json) "
                    "VALUES(?,123,'Test','USD',1000,1000,'{}')", (now.isoformat(),))
    broker = BrokerState(account=account, positions=(), contracts=(), ticks=(), reconciled_at_utc=now)
    monkeypatch.delenv("FOREX_AI_FUND_RULEBOOK", raising=False)
    assert not build_risk_context(db, broker, now_utc=now).fund_breached
    monkeypatch.setenv("FOREX_AI_FUND_RULEBOOK", str(tmp_path / "missing.json"))
    ctx = build_risk_context(db, broker, now_utc=now)
    assert ctx.fund_breached and ctx.fund_breach_reason == "FUND_RULEBOOK_UNAVAILABLE"
    assert server._read_portfolio_compliance(db, now=now)["fund_compliance"]["reason"] == ctx.fund_breach_reason
    invalid = tmp_path / "broken.json"
    invalid.write_text("{", encoding="utf-8")
    monkeypatch.setenv("FOREX_AI_FUND_RULEBOOK", str(invalid))
    assert build_risk_context(db, broker, now_utc=now).fund_breach_reason == "FUND_RULEBOOK_INVALID"


def test_portfolio_without_complete_broker_capture_is_unavailable(tmp_path):
    db = tmp_path / "portfolio.db"
    initialize(db)
    now = datetime.now(UTC)
    ident = {"login": 123, "server": "Test", "currency": "USD"}
    account_guard.bind_account(ident, path=account_guard.DEFAULT_FINGERPRINT_PATH)
    with session(db) as con:
        con.execute("INSERT INTO accounts(timestamp,login,server,currency,balance,equity,raw_json) "
                    "VALUES(?,123,'Test','USD',1000,1000,'{}')", (now.isoformat(),))
        con.execute("INSERT INTO position_snapshots(timestamp,ticket,symbol,raw_json) "
                    "VALUES(?,42,'XAUUSDm','{}')", (now.isoformat(),))
        con.execute("INSERT INTO runtime_heartbeats(timestamp_utc,health_state,reason,payload_json) "
                    "VALUES(?,'HEALTHY','SYNC_COMPLETE',?)", (now.isoformat(), json.dumps({
                        "symbols": {"XAUUSD": "XAUUSDm"}, "account_currency": "USD",
                        "account_identity_fingerprint": canonical_fingerprint(ident),
                        "account_captured_at_utc": now.isoformat(),
                    })))
    assert server._read_portfolio_compliance(db, now=now)["portfolio"]["label"] == "UNAVAILABLE"
    assert _verified_broker_inventory(db) is None  # legacy position rows are not an exposure capture
    with session(db) as con:
        con.execute("UPDATE runtime_heartbeats SET payload_json=json_set(payload_json, "
                    "'$.broker_exposure_inventory', json(?))", (json.dumps({"positions": 0, "pending_orders": 0}),))
    assert _verified_broker_inventory(db) == {"positions": 0, "pending_orders": 0, "captured_at": now}
    assert evaluate_drain_status({}, broker_open_positions=0, broker_pending_orders=0) == ("DRAINED", ())
    assert evaluate_drain_status({}, broker_open_positions=0, broker_pending_orders=1)[0] == "ACTIVE_EXPOSURE"


def test_last_good_snapshot_clamps_trade_bindings_to_shadow():
    from types import SimpleNamespace
    from forex_ai.integration.engine import StrategyBinding, clamp_bindings_for_last_good
    from forex_ai.strategy.config import RunMode

    trade = StrategyBinding(lambda *a: None, SimpleNamespace(), RunMode.TRADE)
    shadow = StrategyBinding(lambda *a: None, SimpleNamespace(), RunMode.SHADOW)
    keep = clamp_bindings_for_last_good((trade, shadow), loaded_from_last_good=False)
    assert [b.run_mode for b in keep] == [RunMode.TRADE, RunMode.SHADOW]
    clamped = clamp_bindings_for_last_good((trade, shadow), loaded_from_last_good=True)
    assert [b.run_mode for b in clamped] == [RunMode.SHADOW, RunMode.SHADOW]


def test_portfolio_uses_last_priced_capture_when_another_worker_writes_counts(tmp_path):
    """Scanner/executor heartbeats carry counts only; they must not blank Portfolio.

    A newer count-only readback is not evidence that pricing failed, so the last
    priced observer capture (within freshness) remains authoritative. If that
    newer readback sees a different exposure count, the priced set is stale and
    Portfolio must stay UNAVAILABLE.
    """
    db = tmp_path / "priced.db"
    initialize(db)
    now = datetime.now(UTC)
    ident = {"login": 124, "server": "Test", "currency": "USD"}
    account_guard.bind_account(ident, path=account_guard.DEFAULT_FINGERPRINT_PATH)
    captured = now - timedelta(seconds=5)
    account = AccountSnapshot(login=124, server="Test", currency="USD", balance=1000,
                              equity=1000, leverage=100, captured_at_utc=captured)
    base = {"symbols": {"XAUUSD": "XAUUSDm"}, "account_currency": "USD",
            "account_identity_fingerprint": canonical_fingerprint(ident)}
    priced = {**base, "account_captured_at_utc": captured.isoformat(),
              "broker_exposure_inventory": {
                  "positions": 0, "pending_orders": 0, "pricing_attempted": True,
                  "account": account.model_dump(mode="json"),
                  "profile_fingerprint": server.load_risk_profile().fingerprint,
                  "exposures": []}}
    with session(db) as con:
        con.execute("INSERT INTO accounts(timestamp,login,server,currency,balance,equity,raw_json) "
                    "VALUES(?,124,'Test','USD',1000,1000,'{}')", (captured.isoformat(),))
        con.execute("INSERT INTO runtime_heartbeats(timestamp_utc,health_state,reason,payload_json) "
                    "VALUES(?,'HEALTHY','SYNC_COMPLETE',?)", (captured.isoformat(), json.dumps(priced)))
        con.execute("INSERT INTO runtime_heartbeats(timestamp_utc,health_state,reason,payload_json) "
                    "VALUES(?,'HEALTHY','SYNC_COMPLETE',?)", (now.isoformat(), json.dumps({
                        **base, "account_captured_at_utc": now.isoformat(),
                        "broker_exposure_inventory": {"positions": 0, "pending_orders": 0}})))

    assert server._read_portfolio_compliance(db, now=now)["portfolio"]["label"] == "LIVE"
    assert server._read_portfolio_compliance(db, now=now)["hwm"] == {
        "status": "UNAVAILABLE", "reason": "NO_PERSISTENT_HWM_CHECKPOINT"}

    # A legacy row missing checkpoint evidence must not read as verified: the
    # risk engine requires the same migration.
    from forex_ai.risk.account_hwm import _ensure_hwm_schema
    with session(db) as con:
        _ensure_hwm_schema(con)
        con.execute(
            "INSERT INTO account_hwm_state_v1(account_fingerprint,program_id,currency,"
            "hwm_equity,reference_floor,total_net_cashflow,updated_at_utc,source_revision,"
            "checkpoint_balance,checkpoint_equity,checkpoint_started_at_utc) "
            "VALUES(?,'lifetime','USD','1200','0','0',?,'legacy',NULL,NULL,NULL)",
            (canonical_fingerprint(ident), captured.isoformat()))
    assert server._read_portfolio_compliance(db, now=now)["hwm"] == {
        "status": "UNAVAILABLE", "reason": "HWM_CHECKPOINT_MIGRATION_REQUIRED"}

    with session(db) as con:
        con.execute("INSERT INTO runtime_heartbeats(timestamp_utc,health_state,reason,payload_json) "
                    "VALUES(?,'HEALTHY','SYNC_COMPLETE',?)", (now.isoformat(), json.dumps({
                        **base, "account_captured_at_utc": now.isoformat(),
                        "broker_exposure_inventory": {"positions": 1, "pending_orders": 0}})))
    assert server._read_portfolio_compliance(db, now=now)["portfolio"]["label"] == "UNAVAILABLE"


def test_broker_capture_receipt_prices_external_buy_and_keeps_empty_readback(tmp_path):
    class PricedMT5(FakeMT5):
        open_position = True

        def positions(self):
            return [{"ticket": 77, "symbol": "EURUSD.a", "type": 0, "volume": 0.01,
                     "price_open": 1.1, "price_current": 1.1, "sl": 1.09, "tp": 1.12}] if self.open_position else []

        def constants(self):
            return {**super().constants(), "ORDER_TYPE_BUY": 0}

        def order_calc_profit(self, side, symbol, volume, entry, stop):
            assert side == 0 and symbol == "EURUSD.a"
            return -10

    fake = PricedMT5()
    coord, db = coordinator(tmp_path, fake)
    coord.capture_portfolio = True
    for idx in (0, 1):
        assert coord.sync_once(now_utc=NOW + timedelta(seconds=idx)).ready
        fake.open_position = False
    with session(db) as con:
        rows = con.execute("SELECT payload_json FROM runtime_heartbeats WHERE reason='SYNC_COMPLETE' ORDER BY id").fetchall()
    first, second = [json.loads(row[0])["broker_exposure_inventory"] for row in rows]
    assert first["positions"] == 1 and first["exposures"][0]["ticket"] == 77
    assert float(first["exposures"][0]["risk"]) >= 10
    assert second["positions"] == second["pending_orders"] == 0 and second["exposures"] == []


def test_fractional_capture_extends_actual_mt5_history_request(tmp_path):
    class RecordingMT5(FakeMT5):
        def history_deals(self, start_ts, end_ts):
            self.requested_end = end_ts
            return [{**row, "time": int(NOW.timestamp()), "type": 2}
                    for row in super().history_deals(start_ts, end_ts)]

    fake = RecordingMT5()
    coord, db = coordinator(tmp_path, fake)
    captured = NOW + timedelta(milliseconds=250)
    coord.exact_history = True
    coord.clock = lambda: NOW + timedelta(seconds=1)
    out = coord.sync_once(now_utc=captured)
    assert out.ready and out.history_window is not None
    assert out.history_window[1] == fake.requested_end == int(NOW.timestamp()) + 1
    persist_scoped_sync_history(db, out)
    with session(db) as con:
        assert con.execute("SELECT end_epoch FROM mt5_account_deal_intervals_v1 WHERE login=123").fetchone()[0] == fake.requested_end


def test_partial_fill_does_not_accept_legacy_unscoped_order(tmp_path):
    db = tmp_path / "orders.db"
    initialize(db)
    now = datetime(2026, 11, 26, 12, tzinfo=UTC)
    account = AccountSnapshot(login=202, server="Test", currency="USD", balance=1000,
                              equity=1000, leverage=100, captured_at_utc=now)
    broker = BrokerState(account=account, contracts=(), ticks=(), reconciled_at_utc=now)
    with session(db) as con:
        con.execute("INSERT INTO mt5_orders_history(ticket,symbol,state,raw_json) VALUES(42,'EURUSD',2,'{}')")
        assert not _order_remainder_terminated(con, broker, order_ticket=42, symbol="EURUSD")
    terminal = {"ticket": 42, "symbol": "EURUSD", "state": 2, "time_done": int(now.timestamp()) - 1}
    upsert_mt5_orders(db, [terminal], account_identity=(201, "Test", "USD"))
    with session(db) as con:
        assert not _order_remainder_terminated(con, broker, order_ticket=42, symbol="EURUSD")
    upsert_mt5_orders(db, [terminal], account_identity=(202, "Test", "USD"))
    with session(db) as con:
        assert _order_remainder_terminated(con, broker, order_ticket=42, symbol="EURUSD")


def test_d3_five_level_scalar_and_distribution_agree():
    assert _parse_confidence_score({"type": "score", "score": 1}) == 0.25
    assert _parse_confidence_score({"probabilities": {"1": 1}}) == 0.25
    answer = _enrich_uncalibrated_answers({"confidence": {"score": 4}},
                                         {"confidence": {"type": "score", "criteria": _CONFIDENCE_LEVELS}})
    assert _parse_confidence_score(answer["confidence"]) == 1.0
    for malformed in (float("nan"), float("inf"), True, None, -1, 5, {"probabilities": {"0": 0.3}}):
        with pytest.raises(GateUnavailable, match="D3_INVALID_CONFIDENCE_SCORE"):
            _parse_confidence_score(malformed)


def test_shadow_comparison_requires_scope_and_does_not_invent_net(tmp_path):
    db = tmp_path / "shadow.db"
    initialize(db)
    with session(db) as con:
        con.execute("CREATE TABLE shadow_simulated_trades_v1(candidate_id,instance_id,strategy_id,status,pnl_net,pnl_gross,scope_id)")
        con.executemany("INSERT INTO shadow_simulated_trades_v1 VALUES(?,'i','s',?,?,?,?)", [
            ("same", "CLOSED_TP", None, 10, "a"), ("same", "CLOSED_TP", 20, 25, "b"),
            ("unknown", "CLOSED_SL", None, None, "a"), ("priced", "CLOSED_TP", 2, 3, "a"),
        ])
    comp = read_shadow_comparison_from_journal(db, scope_id="a")
    assert comp["admission_unverified"]["candidate_count"] == 3
    assert comp["capital_rejected"]["candidate_count"] == 0
    stats = comp["baseline_all"]
    assert stats["candidate_count"] == 3 and stats["net_pnl_count"] == 1
    assert stats["net_simulated_pnl"] == 2 and stats["win_rate_pct"] == 100
