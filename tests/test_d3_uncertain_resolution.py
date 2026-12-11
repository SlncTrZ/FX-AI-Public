"""Regression test for D3 resolving Quant UNCERTAIN regime at 60% confidence floor."""

import pytest
from datetime import datetime, timezone
from dataclasses import asdict

from forex_ai.advisory.regime_router import _decision, RegimeFeatures, REGIMES
from forex_ai.journal.db import initialize


class MockD3Gate:
    fingerprint = "mock-d3-gate-v1"

    def __init__(self, choice="DOWNTREND", confidence=0.65, probability=0.62):
        self.choice = choice
        self.confidence = confidence
        self.probability = probability

    def decide_questions(self, state, questions):
        return {
            "answers": {
                "regime": {
                    "choice": self.choice,
                    "confidence": self.confidence,
                    "probabilities": {
                        self.choice: self.probability,
                        "UPTREND": 0.20,
                        "SIDEWAY": 0.18,
                    },
                }
            }
        }


def test_d3_resolves_quant_uncertain_when_confidence_ge_60():
    features = RegimeFeatures(
        symbol="XAUUSDm",
        closed_h1_utc="2026-11-06T11:00:00+00:00",
        ema_fast=2650.0,
        ema_slow=2650.5,
        ema_slope_atr=0.01,
        ema_gap_atr=0.02,
        adx=15.0, # Quant ADX lơ lửng -> UNCERTAIN
        plus_di=18.0,
        minus_di=19.0,
        bb_width_atr=3.0,
        atr_h1=15.0,
        volume_ratio=1.0,
        quant_regime="UNCERTAIN",
        fingerprint="f" * 64,
    )

    # 1. Khi D3 tự tin 65% (>= 0.60 floor) -> Giải phóng Veto, trả về REGIME_D3_RESOLVED
    gate_ok = MockD3Gate(choice="DOWNTREND", confidence=0.65, probability=0.62)
    dec_ok = _decision(features, "XAUUSDm", gate_ok)

    assert dec_ok.reason_code == "REGIME_D3_RESOLVED"
    assert dec_ok.regime == "UNCERTAIN"
    assert dec_ok.model_regime == "DOWNTREND"
    assert dec_ok.quant_regime == "UNCERTAIN"
    assert dec_ok.confidence == 0.65

    # 2. Khi D3 không tự tin (< 0.60 floor, tổng xác suất chuẩn 1.0) -> Vẫn giữ an toàn fail-closed
    gate_weak = MockD3Gate(choice="DOWNTREND", confidence=0.55, probability=0.52)
    gate_weak.decide_questions = lambda state, questions: {
        "answers": {
            "regime": {
                "choice": "DOWNTREND", "confidence": 0.55,
                "probabilities": {"DOWNTREND": 0.52, "UPTREND": 0.28, "SIDEWAY": 0.20},
            }
        }
    }
    dec_weak = _decision(features, "XAUUSDm", gate_weak)

    assert dec_weak.reason_code == "REGIME_LOW_CONFIDENCE"
    assert dec_weak.regime == "UNCERTAIN"
