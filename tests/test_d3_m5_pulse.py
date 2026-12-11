"""Tests for D3 5-Minute Pulse Inquiry & M5 Entry Optimization.
Verifies the 0.60 confidence threshold, M15 ATR SL/TP protection,
and the >= 15-20 bar context depth invariant.
"""
from __future__ import annotations

import unittest
from datetime import datetime, timezone, timedelta
from unittest.mock import MagicMock

from forex_ai.strategy.contracts import Candle
from forex_ai.market.d3_m5_pulse import (
    inquire_d3_m5_pulse,
    D3M5PulseVerdict,
    D3_M5_CONFIDENCE_THRESHOLD,
    MIN_REQUIRED_BARS,
)
from forex_ai.market.scoring_matrix import ScoringMatrixResult


def _make_candles(count: int, base_price: float = 2650.0, step: float = 0.2, tf_minutes: int = 5) -> list[Candle]:
    now = datetime(2026, 11, 7, 12, 0, tzinfo=timezone.utc)
    candles = []
    for i in range(count):
        t = now - timedelta(minutes=tf_minutes * (count - i))
        p = base_price + (i * step)
        candles.append(
            Candle(
                time_utc=t,
                open=p,
                high=p + 0.8,
                low=p - 0.8,
                close=p + 0.3,
                volume=150.0,
            )
        )
    return candles


class TestD3M5Pulse(unittest.TestCase):

    def setUp(self):
        self.m5_bars = _make_candles(25, base_price=2650.0, tf_minutes=5)
        self.m15_bars = _make_candles(25, base_price=2645.0, step=0.5, tf_minutes=15)
        self.matrix_res = ScoringMatrixResult(
            total_score=0.68,
            action="CONFIRMED_BUY",
            component_scores={"volume_profile": 0.8, "divergence": 0.6},
            veto=False,
            veto_reason=None,
            regime="SIDEWAY_WIDE",
            target_r=1.3,
        )

    def inquire(self, **kwargs):
        # A real caller must supply a trusted clock and all three closed frames.
        kwargs.setdefault("current_time", datetime(2026, 11, 7, 12, 0, tzinfo=timezone.utc))
        kwargs.setdefault("h1_bars", _make_candles(60, base_price=2600.0, tf_minutes=60))
        return inquire_d3_m5_pulse(**kwargs)

    def test_missing_decision_clock_rejects_without_model_call(self):
        provider = MagicMock()
        provider.fingerprint = "offline-test"
        verdict = inquire_d3_m5_pulse(
            symbol="XAUUSDm", side="BUY", current_price=2650.0,
            m5_bars=self.m5_bars, m15_bars=self.m15_bars,
            h1_bars=_make_candles(60, tf_minutes=60), provider=provider,
        )
        self.assertEqual(verdict.reason_code, "TRUSTED_DECISION_TIME_REQUIRED")
        self.assertFalse(verdict.allowed)
        provider.decide_questions.assert_not_called()

    def test_naive_decision_clock_rejects_without_model_call(self):
        provider = MagicMock()
        provider.fingerprint = "offline-test"
        verdict = self.inquire(
            symbol="XAUUSDm", side="BUY", current_price=2650.0,
            m5_bars=self.m5_bars, m15_bars=self.m15_bars, provider=provider,
            current_time=datetime(2026, 11, 7, 12, 0),
        )
        self.assertEqual(verdict.reason_code, "TRUSTED_DECISION_TIME_REQUIRED")
        provider.decide_questions.assert_not_called()

    def test_missing_h1_rejects_without_model_call(self):
        provider = MagicMock()
        provider.fingerprint = "offline-test"
        verdict = self.inquire(
            symbol="XAUUSDm", side="BUY", current_price=2650.0,
            m5_bars=self.m5_bars, m15_bars=self.m15_bars,
            h1_bars=[], provider=provider,
        )
        self.assertEqual(verdict.reason_code, "INSUFFICIENT_BAR_CONTEXT")
        provider.decide_questions.assert_not_called()

    def test_stale_m5_rejects_without_model_call(self):
        provider = MagicMock()
        provider.fingerprint = "offline-test"
        verdict = self.inquire(
            symbol="XAUUSDm", side="BUY", current_price=2650.0,
            m5_bars=self.m5_bars, m15_bars=self.m15_bars, provider=provider,
            current_time=datetime(2026, 11, 7, 12, 10, tzinfo=timezone.utc),
        )
        self.assertEqual(verdict.reason_code, "STALE_BAR_CONTEXT")
        self.assertEqual(verdict.details["timeframe"], "M5")
        provider.decide_questions.assert_not_called()

    def test_packet_contains_trusted_clock_provenance(self):
        import json
        provider = MagicMock()
        provider.fingerprint = "offline-test"
        provider.decide_questions.return_value = {
            "answers": {"m5_entry_safety": {"choice": "execute", "confidence": 0.7}}
        }
        verdict = self.inquire(
            symbol="XAUUSDm", side="BUY", current_price=2650.0,
            m5_bars=self.m5_bars, m15_bars=self.m15_bars, provider=provider,
        )
        self.assertTrue(verdict.allowed)
        packet = json.loads(provider.decide_questions.call_args.kwargs["state"])
        self.assertEqual(packet["time_provenance"], "trusted_caller")
        self.assertEqual(packet["decision_as_of_utc"], "2026-11-07T12:00:00+00:00")

    def test_confidence_threshold_pass(self):
        """Verifies that confidence >= 0.60 allows entry."""
        provider = MagicMock()
        provider.fingerprint = "mock-fp-123"
        provider.decide_questions.return_value = {
            "answers": {
                "m5_entry_safety": {
                    "choice": "execute",
                    "confidence": 0.75,
                    "probabilities": {"execute": 0.75, "reject": 0.25},
                }
            }
        }

        verdict = self.inquire(
            symbol="XAUUSDm",
            side="BUY",
            current_price=2655.0,
            m5_bars=self.m5_bars,
            m15_bars=self.m15_bars,
            scoring_matrix_result=self.matrix_res,
            provider=provider,
            target_r_m15=1.3,
            sl_atr_mult_m15=1.4,
            confidence_threshold=0.60,
        )

        self.assertTrue(verdict.allowed)
        self.assertEqual(verdict.action, "EXECUTE")
        self.assertEqual(verdict.reason_code, "D3_M5_ENTRY_APPROVED")
        self.assertAlmostEqual(float(verdict.confidence or 0.0), 0.75)
        self.assertEqual(verdict.entry_price, 2655.0)

    def test_confidence_threshold_blocked_when_below_060(self):
        """Verifies that confidence < 0.60 blocks entry as UNCERTAIN."""
        provider = MagicMock()
        provider.fingerprint = "mock-fp-123"
        provider.decide_questions.return_value = {
            "answers": {
                "m5_entry_safety": {
                    "choice": "execute",
                    "confidence": 0.55,  # Below 0.60!
                    "probabilities": {"execute": 0.55, "reject": 0.45},
                }
            }
        }

        verdict = self.inquire(
            symbol="XAUUSDm",
            side="BUY",
            current_price=2655.0,
            m5_bars=self.m5_bars,
            m15_bars=self.m15_bars,
            scoring_matrix_result=self.matrix_res,
            provider=provider,
            confidence_threshold=0.60,
        )

        self.assertFalse(verdict.allowed)
        self.assertEqual(verdict.action, "UNCERTAIN")
        self.assertIn("D3_CONFIDENCE_BELOW_THRESHOLD_0.6", verdict.reason_code)

    def test_d3_reject_blocks_entry(self):
        """Verifies that choice='reject' rejects the entry regardless of confidence."""
        provider = MagicMock()
        provider.fingerprint = "mock-fp-123"
        provider.decide_questions.return_value = {
            "answers": {
                "m5_entry_safety": {
                    "choice": "reject",
                    "confidence": 0.85,
                    "probabilities": {"execute": 0.15, "reject": 0.85},
                }
            }
        }

        verdict = self.inquire(
            symbol="XAUUSDm",
            side="SELL",
            current_price=2655.0,
            m5_bars=self.m5_bars,
            m15_bars=self.m15_bars,
            scoring_matrix_result=self.matrix_res,
            provider=provider,
        )

        self.assertFalse(verdict.allowed)
        self.assertEqual(verdict.action, "REJECT")
        self.assertEqual(verdict.reason_code, "D3_M5_ENTRY_REJECTED")

    def test_sl_tp_calculated_from_m15_not_m5(self):
        """Verifies that SL and TP distances are derived from M15 ATR protecting M5 entry."""
        provider = MagicMock()
        provider.fingerprint = "mock-fp-123"
        provider.decide_questions.return_value = {
            "answers": {
                "m5_entry_safety": {
                    "choice": "execute",
                    "confidence": 0.70,
                }
            }
        }

        # BUY case
        verdict_buy = self.inquire(
            symbol="XAUUSDm",
            side="BUY",
            current_price=2650.0,
            m5_bars=self.m5_bars,
            m15_bars=self.m15_bars,
            provider=provider,
            target_r_m15=1.30,
            sl_atr_mult_m15=1.50,
        )
        self.assertLess(verdict_buy.sl_price, 2650.0)
        self.assertGreater(verdict_buy.tp_price, 2650.0)
        expected_sl_dist = verdict_buy.sl_distance
        self.assertAlmostEqual(verdict_buy.entry_price - verdict_buy.sl_price, expected_sl_dist, places=3)
        self.assertAlmostEqual(verdict_buy.tp_price - verdict_buy.entry_price, 1.30 * expected_sl_dist, places=3)

        # SELL case
        verdict_sell = self.inquire(
            symbol="XAUUSDm",
            side="SELL",
            current_price=2650.0,
            m5_bars=self.m5_bars,
            m15_bars=self.m15_bars,
            provider=provider,
            target_r_m15=1.40,
            sl_atr_mult_m15=1.50,
        )
        self.assertGreater(verdict_sell.sl_price, 2650.0)
        self.assertLess(verdict_sell.tp_price, 2650.0)
        self.assertAlmostEqual(verdict_sell.sl_price - verdict_sell.entry_price, verdict_sell.sl_distance, places=3)
        self.assertAlmostEqual(verdict_sell.entry_price - verdict_sell.tp_price, 1.40 * verdict_sell.sl_distance, places=3)

    def test_context_depth_invariant_rejection(self):
        """Verifies strict invariant: fewer than 15 bars is immediately rejected."""
        short_bars = _make_candles(10)  # Only 10 bars!
        verdict = self.inquire(
            symbol="XAUUSDm",
            side="BUY",
            current_price=2650.0,
            m5_bars=short_bars,
            m15_bars=self.m15_bars,
            provider=None,
        )
        self.assertFalse(verdict.allowed)
        self.assertEqual(verdict.reason_code, "INSUFFICIENT_BAR_CONTEXT")

    def test_serialized_bars_contain_volume_and_technical_context(self):
        """AUD-09: Verifies serialized bars include volume, ema50, ema200, bollinger_bands, and atr14."""
        from forex_ai.market.d3_m5_pulse import _serialize_bars
        serialized = _serialize_bars(self.m5_bars, count=20)
        self.assertEqual(len(serialized), 20)
        for bar in serialized:
            self.assertIn("volume", bar)
            self.assertIn("ema20", bar)
            self.assertIn("ema50", bar)
            self.assertIn("ema200", bar)
            self.assertIn("bollinger_bands", bar)
            self.assertIn("upper", bar["bollinger_bands"])
            self.assertIn("lower", bar["bollinger_bands"])
            self.assertIn("width", bar["bollinger_bands"])
            self.assertIn("atr14", bar)

    def test_h1_macro_context_when_supplied(self):
        """AUD-09 / RA2-06: Verifies that supplying H1 bars attaches h1_macro_context."""
        h1_bars = _make_candles(60, base_price=2600.0, step=1.0, tf_minutes=60)
        provider = MagicMock()
        provider.fingerprint = "mock-h1-fp"
        provider.decide_questions.return_value = {
            "answers": {
                "m5_entry_safety": {
                    "choice": "execute",
                    "confidence": 0.80,
                }
            }
        }
        verdict = self.inquire(
            symbol="XAUUSDm",
            side="BUY",
            current_price=2650.0,
            m5_bars=self.m5_bars,
            m15_bars=self.m15_bars,
            h1_bars=h1_bars,
            provider=provider,
        )
        self.assertTrue(verdict.allowed)
        # Check call packet
        call_kwargs = provider.decide_questions.call_args[1]
        import json
        state = json.loads(call_kwargs["state"])
        self.assertIn("h1_macro_context", state)
        self.assertEqual(state["h1_macro_context"]["h1_bars_count"], 60)
        self.assertIsNotNone(state["h1_macro_context"]["h1_ema50"])
        self.assertEqual(state["h1_macro_context"]["h1_ema50_status"], "READY")

    def test_h1_insufficient_warmup_returns_null_ema(self):
        """RA2-06: For H1 history < 50, h1_ema50 is None (not an arithmetic average fake!)."""
        h1_bars = _make_candles(25, base_price=2600.0, step=1.0, tf_minutes=60)
        provider = MagicMock()
        provider.fingerprint = "mock-h1-fp"
        provider.decide_questions.return_value = {
            "answers": {
                "m5_entry_safety": {
                    "choice": "execute",
                    "confidence": 0.80,
                }
            }
        }
        verdict = self.inquire(
            symbol="XAUUSDm",
            side="BUY",
            current_price=2650.0,
            m5_bars=self.m5_bars,
            m15_bars=self.m15_bars,
            h1_bars=h1_bars,
            provider=provider,
        )
        self.assertTrue(verdict.allowed)
        call_kwargs = provider.decide_questions.call_args[1]
        import json
        state = json.loads(call_kwargs["state"])
        self.assertIsNone(state["h1_macro_context"]["h1_ema50"])
        self.assertEqual(state["h1_macro_context"]["h1_ema50_status"], "INSUFFICIENT_WARMUP")

    def test_future_bar_in_middle_of_sequence_is_rejected(self):
        """RA2-05: An unsorted / future bar in the middle of sequence fails closed."""
        now = datetime(2026, 11, 7, 12, 0, tzinfo=timezone.utc)
        m5_bars = list(self.m5_bars)
        # Insert a future bar in the middle (index 10)
        future_bar = Candle(now + timedelta(hours=2), 2650, 2651, 2649, 2650, 100)
        m5_bars[10] = future_bar

        verdict = self.inquire(
            symbol="XAUUSDm",
            side="BUY",
            current_price=2650.0,
            m5_bars=m5_bars,
            m15_bars=self.m15_bars,
            current_time=now,
        )
        self.assertFalse(verdict.allowed)
        self.assertEqual(verdict.reason_code, "INSUFFICIENT_BAR_CONTEXT")
        self.assertEqual(verdict.details.get("error"), "M5_FORMING_FUTURE_OR_UNSORTED_BAR_DETECTED")

    def test_unclosed_bars_fail_closed_against_current_time(self):
        """AUD-09 / data_clock: Verifies unclosed bar fails closed with INSUFFICIENT_BAR_CONTEXT."""
        now = datetime(2026, 11, 7, 12, 0, tzinfo=timezone.utc)
        # Bar opens at 12:00 UTC; at 12:02 UTC it is NOT closed!
        forming_m5 = Candle(now, 2650, 2651, 2649, 2650, 100)
        m5_with_forming = list(self.m5_bars) + [forming_m5]

        at_1202 = now + timedelta(minutes=2)
        verdict = self.inquire(
            symbol="XAUUSDm",
            side="BUY",
            current_price=2650.0,
            m5_bars=m5_with_forming,
            m15_bars=self.m15_bars,
            current_time=at_1202,
        )
        self.assertFalse(verdict.allowed)
        self.assertEqual(verdict.reason_code, "INSUFFICIENT_BAR_CONTEXT")
        self.assertIn("FORMING_FUTURE_OR_UNSORTED", verdict.details.get("error", ""))



if __name__ == "__main__":
    unittest.main()
