"""P0 actual dependency-light scope and contract regression."""
from dataclasses import replace
from datetime import datetime, timezone
import unittest
from forex_ai.strategy.contracts import (
    CandidateEnvelope, Candle, MarketSnapshot, StrategyConfig, StrategyVersion, TimeframeSnapshot,
)
from forex_ai.strategy.scope import (
    configured_scope_reason, symbol_scope_reason, market_scope_reason,
    candidate_scope_reason, entry_scope_reason,
)

NOW = datetime(2026, 11, 24, 12, tzinfo=timezone.utc)
BAR = Candle(NOW, 1.1, 1.2, 1.0, 1.1, 1.0)


def cfg(symbols=("XAUUSD",), tf="M15"):
    return StrategyConfig(StrategyVersion("supertrend_stochastic", "3.0.0"),
                          {"decision_timeframe": tf}, instance_id="gold_m15", symbols=symbols)


def market(symbol="XAUUSDm", canonical="XAUUSD", tf="M15"):
    return MarketSnapshot(symbol, NOW, int(NOW.timestamp()*1000), 1.1, 1.2,
        {tf: TimeframeSnapshot(tf, (BAR,))},
        metadata={"canonical_symbol": canonical, "broker_symbol": symbol})


def cand(c, m, **kw):
    base = CandidateEnvelope("c","corr",c.version.strategy_id,c.version.version,
        m.symbol,"BUY",1.2,1.0,1.4,NOW,int(NOW.timestamp()*1000),NOW,
        "e",m.decision_fingerprint,strategy_config_fingerprint=c.fingerprint,
        decision_timeframe=c.parameters["decision_timeframe"],instance_id=c.instance_id,
        canonical_symbol=m.metadata["canonical_symbol"])
    return replace(base, **kw)


class ScopeIsolation(unittest.TestCase):
    def test_no_scope_or_multiple_symbols(self):
        for s,reason in [((), "SYMBOL_SCOPE_UNASSIGNED"),
                         (("XAUUSD","EURUSD"),"SYMBOL_SCOPE_MULTIPLE")]:
            self.assertEqual(configured_scope_reason(cfg(s)),reason)
            self.assertEqual(symbol_scope_reason(cfg(s),"EURUSDm"),reason)

    def test_exact_gold_not_eur_or_btc(self):
        c=cfg()
        for s in ("XAUUSD","XAUUSDm","XAUUSDc","GOLD"):
            self.assertIsNone(symbol_scope_reason(c,s))
        for s in ("EURUSDm","BTCUSDm","USDJPY","BTCUSDT","UNKNOWN"):
            self.assertEqual(symbol_scope_reason(c,s),"SYMBOL_SCOPE_MISMATCH")

    def test_custom_mapping_must_be_explicit(self):
        self.assertIsNotNone(symbol_scope_reason(cfg(),"XAUUSDz"))
        self.assertIsNone(symbol_scope_reason(cfg(),"XAUUSDz",canonical_symbol="XAUUSD"))
        self.assertEqual(symbol_scope_reason(cfg(),"EURUSDm",canonical_symbol="XAUUSD"),
                         "SYMBOL_MAPPING_IDENTITY_MISMATCH")
        self.assertEqual(symbol_scope_reason(cfg(("BTCUSD",)),"BTCUSDT",canonical_symbol="BTCUSD"),
                         "SYMBOL_MAPPING_IDENTITY_MISMATCH")

    def test_new_instrument_no_type_allowlist(self):
        self.assertIsNone(symbol_scope_reason(cfg(("NZDJPY",)),"NZDJPY"))
        self.assertIsNotNone(symbol_scope_reason(cfg(("NZDJPY",)),"EURUSD"))

    def test_missing_decision_timeframe(self):
        self.assertEqual(configured_scope_reason(cfg(tf="")),"DECISION_TIMEFRAME_UNASSIGNED")
        self.assertEqual(market_scope_reason(cfg(),market(tf="M5")),"DECISION_TIMEFRAME_UNAVAILABLE")
        m=replace(market(),timeframes={"M15":TimeframeSnapshot("M5",(BAR,))})
        self.assertEqual(market_scope_reason(cfg(),m),"DECISION_TIMEFRAME_MISMATCH")

    def test_auxiliary_tf_allowed(self):
        m=market()
        m=replace(m,timeframes={**m.timeframes,"H1":TimeframeSnapshot("H1",(BAR,))})
        self.assertIsNone(market_scope_reason(cfg(),m))

    def test_mislabeled_auxiliary_timeframe_is_rejected(self):
        m=market()
        m=replace(m,timeframes={**m.timeframes,"H1":TimeframeSnapshot("M5",(BAR,))})
        self.assertEqual(market_scope_reason(cfg(),m),"MARKET_TIMEFRAME_KEY_MISMATCH")

    def test_market_broker_metadata_mismatch(self):
        m=replace(market(),metadata={"canonical_symbol":"XAUUSD","broker_symbol":"EURUSDm"})
        self.assertEqual(market_scope_reason(cfg(),m),"SYMBOL_MAPPING_IDENTITY_MISMATCH")

    def test_runtime_scope_rejects_before_evaluator(self):
        from types import SimpleNamespace
        from typing import cast
        from forex_ai.integration.strategy_runtime import StrategyRuntimeContext, evaluate_with_context

        calls=[]
        binding=SimpleNamespace(config=cfg(),run_mode=SimpleNamespace(value="shadow"))
        binding.evaluate=lambda *args: calls.append(args)
        result=evaluate_with_context(binding,market(symbol="EURUSDm",canonical="EURUSD"),NOW,
                                     cast(StrategyRuntimeContext,None))
        self.assertIsNone(result.result.candidate)
        self.assertIn("SYMBOL_SCOPE_MISMATCH",result.result.no_setup_reason_codes)
        self.assertEqual(calls,[])

    def test_candidate_gate(self):
        c=cfg();m=market()
        self.assertIsNone(candidate_scope_reason(c,cand(c,m),m))
        self.assertEqual(candidate_scope_reason(c,cand(c,m,symbol="EURUSDm"),m),
                         "CANDIDATE_SYMBOL_MISMATCH")
        self.assertEqual(candidate_scope_reason(c,cand(c,m,decision_timeframe="M5"),m),
                         "DECISION_TIMEFRAME_MISMATCH")
        for kw in ({"instance_id":"other"},{"strategy_id":"wrong"},{"strategy_version":"2"},
                   {"strategy_config_fingerprint":"stale"},{"market_snapshot_fingerprint":"other"}):
            self.assertEqual(candidate_scope_reason(c,cand(c,m,**kw),m),
                             "CANDIDATE_SCOPE_IDENTITY_MISMATCH")

    def test_fresh_mapping_and_legacy_receipt(self):
        c=cfg()
        self.assertIsNone(entry_scope_reason(c,symbol="XAUUSDm",expected_symbol="XAUUSDm",
            decision_timeframe="M15",verified_canonical="XAUUSD"))
        self.assertIsNotNone(entry_scope_reason(c,symbol="XAUUSDz",expected_symbol="XAUUSDz",
            decision_timeframe="M15",verified_canonical="XAUUSD"))
        self.assertIsNone(entry_scope_reason(c,symbol="XAUUSDz",expected_symbol="XAUUSDz",
            decision_timeframe="M15",candidate_canonical="XAUUSD",verified_canonical="XAUUSD"))
        self.assertEqual(entry_scope_reason(c,symbol="XAUUSDz",expected_symbol="XAUUSDz",
            decision_timeframe="M15",candidate_canonical="XAUUSD",verified_canonical="EURUSD"),
            "SYMBOL_MAPPING_IDENTITY_MISMATCH")
        self.assertEqual(entry_scope_reason(c,symbol="XAUUSDm",expected_symbol="EURUSDm",
            decision_timeframe="M15",candidate_canonical="XAUUSD"),
            "CANDIDATE_SYMBOL_MISMATCH")
