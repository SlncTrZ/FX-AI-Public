"""Isolated regression tests for BUG-002, BUG-003, and BUG-004."""
from __future__ import annotations

import hashlib
import json
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

from forex_ai.advisory.candidate_advisory import CandidateAdvisoryQueue
from forex_ai.advisory.decision_provider import GateUnavailable
from forex_ai.dashboard.strategy_ranking import read_strategy_ranking
from forex_ai.journal.db import initialize, session
from forex_ai.journal.missed_tracker import (
    MissedSetupStatus,
    MissedSetupTracker,
    count_unattributed_active_missed,
    load_missed_setup,
    update_missed_setup,
)
from forex_ai.mt5.account_symbols import save_account_symbol_mapping
from forex_ai.mt5.contracts import canonical_fingerprint
from forex_ai.risk.account_guard import account_fingerprint, bind_account
from forex_ai.risk.reservations import derive_account_fingerprint
from forex_ai.runtime.quote_replay import replay_symbol
from forex_ai.strategy.contracts import (
    Candle,
    DecisionEvidence,
    MarketSnapshot,
    StrategyConfig,
    StrategyVersion,
    TimeframeSnapshot,
    build_candidate,
)
from scripts import run_missed_quote_worker as worker

UTC = timezone.utc


def _cand(cid: str, symbol: str, now: datetime, *, strategy_id: str = "xauusd_m5_macro_fundamental_event",
          entry: float = 2650.0, sl: float = 2640.0, tp: float = 2670.0):
    bar = Candle(now - timedelta(minutes=15), entry - 1.0, entry + 1.0, entry - 2.0, entry, 100.0)
    snap = MarketSnapshot(
        symbol=symbol,
        captured_at_utc=now,
        market_time_msc=int(now.timestamp() * 1000),
        bid=entry - 0.5,
        ask=entry,
        timeframes={"M5": TimeframeSnapshot("M5", (bar,))},
    )
    cfg = StrategyConfig(
        StrategyVersion(strategy_id, "2.0.0"),
        {"decision_timeframe": "M5"},
        instance_id=strategy_id,
        symbols=("XAUUSD",),
    )
    return replace(
        build_candidate(
            snapshot=snap,
            config=cfg,
            side="BUY",
            entry=entry,
            stop_loss=sl,
            take_profit=tp,
            generated_at_utc=now,
            expires_at_utc=now + timedelta(hours=4),
            evidence=DecisionEvidence(("TEST_SIGNAL",), {}),
            decision_timeframe="M5",
            opportunity_key=cid,
        ),
        candidate_id=cid,
    )


def test_bug002_missed_replay_and_cursors_isolated_by_account_fingerprint(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("FOREX_AI_CONFIG_DIR", str(tmp_path))
    monkeypatch.delenv("FOREX_AI_SYMBOL_MAP", raising=False)

    db = tmp_path / "forex.db"
    initialize(db)
    acct_a = {"login": 101, "server": "SrvA", "currency": "USD", "balance": 1000.0, "equity": 1000.0}
    acct_b = {"login": 202, "server": "SrvB", "currency": "USD", "balance": 2000.0, "equity": 2000.0}
    fp_a = derive_account_fingerprint(int(acct_a["login"]), str(acct_a["server"]), str(acct_a["currency"]))
    fp_b = derive_account_fingerprint(int(acct_b["login"]), str(acct_b["server"]), str(acct_b["currency"]))
    assert fp_a != account_fingerprint(acct_a)

    t0 = datetime(2026, 12, 5, 2, 0, tzinfo=UTC)
    t0_ms = int(t0.timestamp() * 1000)

    tracker = MissedSetupTracker(db)
    tracker.register_missed_candidate(_cand("cand-a", "XAUUSDm", t0), "WEEKLY_LOSS_LIMIT",
                                      metadata={"account_identity_fingerprint": fp_a})
    tracker.register_missed_candidate(_cand("cand-b", "XAUUSDm", t0), "WEEKLY_LOSS_LIMIT",
                                      metadata={"account_identity_fingerprint": fp_b})
    tracker.register_missed_candidate(_cand("cand-unattributed", "XAUUSDm", t0), "WEEKLY_LOSS_LIMIT")

    assert count_unattributed_active_missed(db, policy_hash=tracker.policy_hash) == 1

    # Tick + gap for account A must touch ONLY cand-a; cand-b & cand-unattributed remain untouched.
    tracker.on_tick("XAUUSDm", bid=2649.5, ask=2650.0, time_utc=t0 + timedelta(seconds=10), account_fingerprint=fp_a)
    tracker.on_gap("XAUUSDm", start_time_utc=t0 + timedelta(seconds=11), end_time_utc=t0 + timedelta(seconds=20),
                   reason="GAP_A", account_fingerprint=fp_a)

    s_a = load_missed_setup(db, "cand-a", tracker.policy_hash)
    s_b = load_missed_setup(db, "cand-b", tracker.policy_hash)
    s_u = load_missed_setup(db, "cand-unattributed", tracker.policy_hash)
    assert s_a is not None and s_a.status == MissedSetupStatus.AMBIGUOUS
    assert s_b is not None and s_b.status == MissedSetupStatus.WAITING_ENTRY and not s_b.quote_watermark
    assert s_u is not None and s_u.status == MissedSetupStatus.WAITING_ENTRY and not s_u.quote_watermark
    assert "account_identity_fingerprint" not in s_u.payload

    # Cursors are keyed per account_fingerprint:symbol; switching to account B never reuses account A cursor.
    monkeypatch.setattr(
        "forex_ai.runtime.quote_replay.read_tick_history",
        lambda _c, sym, s, e, **_kw: {"total": 1, "ticks": [[t0_ms + 5000, 2649.5, 2650.0, 0]]},
    )
    replay_symbol(None, tracker, "XAUUSDm", t0_ms + 30_000, account_fingerprint=fp_b)
    s_b_after = load_missed_setup(db, "cand-b", tracker.policy_hash)
    assert s_b_after is not None and s_b_after.status == MissedSetupStatus.OPEN_SIMULATED

    with session(db) as con:
        cursor_keys = {r[0] for r in con.execute("SELECT symbol FROM missed_broker_cursors_v1").fetchall()}
    assert f"{fp_b}:XAUUSDm" in cursor_keys
    assert f"{fp_a}:XAUUSDm" not in cursor_keys


def test_bug003_simulated_trades_feed_shadow_win_rate_without_double_counting(tmp_path: Path, monkeypatch):
    db = tmp_path / "forex.db"
    initialize(db)
    t0 = datetime(2026, 12, 5, 3, 0, tzinfo=UTC)
    strategy_id = "xauusd_m5_macro_fundamental_event"
    # Exercise aggregation with a fixed catalog rather than the installed release roster.
    monkeypatch.setattr("forex_ai.dashboard.strategy_ranking._strategy_universe", lambda: (strategy_id,))
    acct = {"login": 1, "server": "Demo", "currency": "USD"}
    acc_fp = canonical_fingerprint(acct)
    tracker = MissedSetupTracker(db)

    c1 = _cand("c1", "XAUUSD", t0, strategy_id=strategy_id)
    c2 = _cand("c2", "XAUUSD", t0 + timedelta(minutes=10), strategy_id=strategy_id)
    for cand in (c1, c2):
        tracker.register_missed_candidate(
            cand,
            "SHADOW",
            metadata={
                "ranking_eligible": True,
                "account_currency": "USD",
                "account_identity_fingerprint": acc_fp,
                "instance_id": cand.instance_id,
                "strategy_config_fingerprint": cand.strategy_config_fingerprint,
                "decision_timeframe": "M5",
                "sizing": {"feasible": True},
            },
        )

    scope_id = hashlib.sha256(json.dumps([acc_fp, c1.instance_id, c1.strategy_config_fingerprint, c1.decision_timeframe]).encode()).hexdigest()

    with session(db) as con:
        con.execute("INSERT INTO accounts(timestamp,login,server,currency,balance,equity,margin,free_margin,raw_json) VALUES(?,?,?,?,?,?,?,?,?)",
                    (t0.isoformat(), 1, "Demo", "USD", 1000.0, 1000.0, 0.0, 1000.0, "{}"))
        con.execute(
            "CREATE TABLE IF NOT EXISTS shadow_simulated_trades_v1("
            "candidate_id TEXT NOT NULL,instance_id TEXT NOT NULL,strategy_id TEXT NOT NULL,"
            "symbol TEXT NOT NULL,side TEXT NOT NULL,entry_price REAL NOT NULL,sl_price REAL NOT NULL,"
            "tp_price REAL NOT NULL,volume REAL NOT NULL,status TEXT NOT NULL,opened_at_utc TEXT NOT NULL,"
            "expires_at_utc TEXT,closed_at_utc TEXT,close_price REAL,pnl_gross REAL,pnl_net REAL,"
            "config_fingerprint TEXT NOT NULL,scope_id TEXT NOT NULL,PRIMARY KEY(candidate_id,scope_id))"
        )
        for cand, status, pnl in ((c1, "CLOSED_TP", 12.5), (c2, "CLOSED_SL", -5.0)):
            gen = cand.generated_at_utc.isoformat()
            closed = (cand.generated_at_utc + timedelta(minutes=5)).isoformat()
            con.execute(
                "INSERT INTO shadow_simulated_trades_v1 VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (cand.candidate_id, cand.instance_id, strategy_id, "XAUUSD", "BUY",
                 2650.0, 2640.0, 2670.0, 0.01, status, gen, None, closed,
                 2670.0 if pnl > 0 else 2640.0, pnl, pnl, cand.strategy_config_fingerprint, scope_id),
            )

    # First check with c1 + c2 -> 1 win, 1 loss -> shadow_closed=2, shadow_wr=50.0 on BOTH strategy and instance
    ranking = read_strategy_ranking(db, now=t0 + timedelta(hours=1), account={"login": 1, "server": "Demo", "currency": "USD"})
    row = next(s for s in ranking["strategies"] if s["strategy_id"] == strategy_id)
    inst = next(i for i in ranking["instances"] if i["instance_id"] == c1.instance_id)
    assert row["shadow_closed"] == 2 and row["shadow_wins"] == 1 and row["shadow_wr"] == 50.0
    assert inst["shadow_closed"] == 2 and inst["shadow_wins"] == 1 and inst["shadow_wr"] == 50.0

    # Delete c2 -> 1 CLOSED_TP win -> shadow_wr == 100.0
    with session(db) as con:
        con.execute("DELETE FROM shadow_simulated_trades_v1 WHERE candidate_id='c2'")
        con.execute("DELETE FROM missed_setups_v1 WHERE candidate_id='c2'")
    ranking_1 = read_strategy_ranking(db, now=t0 + timedelta(hours=2), account={"login": 1, "server": "Demo", "currency": "USD"})
    row_1 = next(s for s in ranking_1["strategies"] if s["strategy_id"] == strategy_id)
    inst_1 = next(i for i in ranking_1["instances"] if i["instance_id"] == c1.instance_id)
    assert row_1["shadow_closed"] == 1 and row_1["shadow_wr"] == 100.0
    assert inst_1["shadow_closed"] == 1 and inst_1["shadow_wr"] == 100.0


def test_bug004_candidate_advisory_records_actual_fallback_provider_metadata(tmp_path: Path):
    db = tmp_path / "forex.db"
    initialize(db)
    svc = CandidateAdvisoryQueue(db)
    now = datetime(2026, 12, 5, 4, 0, tzinfo=UTC)
    c1 = _cand("cand-fb-1", "XAUUSDm", now)
    svc.enqueue(c1, evidence=DecisionEvidence(("TEST_SIGNAL",), {}), now_utc=now)

    class _FallbackRouterProvider:
        model_name = "primary-A"
        protocol_name = "decision_v1"
        fingerprint = "fp-primary-A"

        def decide_questions_with_meta(self, *, state: str, questions: dict):
            return (
                {"results": {"action": {"choice": "support", "confidence": 0.84}}},
                {
                    "model": "fallback-B",
                    "protocol": "decision_v1",
                    "model_fingerprint": "fp-fallback-B",
                    "fallback_used": True,
                    "fallback_reason": "D3_PROVIDER_TIMEOUT",
                },
            )

    cid = svc.run_once(provider=_FallbackRouterProvider(), now_utc=now + timedelta(seconds=1))
    assert cid == "cand-fb-1"
    saved = svc.get("cand-fb-1")
    assert saved is not None
    assert saved["status"] == "COMPLETED"
    assert saved["model_name"] == "fallback-B"
    assert saved["protocol"] == "decision_v1"
    assert saved["model_fingerprint"] == "fp-fallback-B"
    assert saved["fallback_used"] is True
    assert saved["fallback_reason"] == "D3_PROVIDER_TIMEOUT"

    # Non-decision_v1 fallback response must fail closed with CONFIDENCE_PROVENANCE_UNAVAILABLE
    c2 = _cand("cand-fb-nonprovenance", "XAUUSDm", now)
    svc.enqueue(c2, evidence=DecisionEvidence(("TEST_SIGNAL",), {}), now_utc=now + timedelta(seconds=1))

    class _BadProtocolFallback:
        model_name = "primary-A"
        protocol_name = "decision_v1"
        fingerprint = "fp-primary-A"

        def decide_questions_with_meta(self, *, state: str, questions: dict):
            return (
                {"results": {"action": {"choice": "support", "confidence": 0.99}}},
                {
                    "model": "fallback-synthetic",
                    "protocol": "chat_completions",
                    "model_fingerprint": "fp-fb-bad",
                    "fallback_used": True,
                    "fallback_reason": "D3_PROVIDER_TIMEOUT",
                },
            )

    svc.run_once(provider=_BadProtocolFallback(), now_utc=now + timedelta(seconds=2))
    saved_bad = svc.get("cand-fb-nonprovenance")
    assert saved_bad is not None
    assert saved_bad["status"] == "UNAVAILABLE"
    assert saved_bad["reason"] == "CONFIDENCE_PROVENANCE_UNAVAILABLE"
    assert saved_bad["confidence"] is None
