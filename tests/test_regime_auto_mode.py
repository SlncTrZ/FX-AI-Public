"""Phase A1/A3 tests: no UNCERTAIN dead-zone, D3 resolution and auto-mode locks."""
from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta, timezone
import math

from forex_ai.advisory.regime_auto_mode import (
    AutoModeDecision,
    RegimeHysteresisState,
    advance_regime_hysteresis,
    evaluate_auto_run_mode,
)
from forex_ai.advisory.regime_router import (
    REGIMES,
    RegimeDecision,
    RegimeFeatures,
    _decision,
    _deterministic_quant_regime,
    quant_features,
    route_candidate,
)
from forex_ai.strategy.contracts import Candle, MarketSnapshot, TimeframeSnapshot

UTC = timezone.utc
AT = datetime(2026, 10, 30, 15, 0, tzinfo=UTC)


def _snapshot_from_closes(closes: list[float]) -> MarketSnapshot:
    bars = []
    n = len(closes)
    for i, close in enumerate(closes):
        t = AT - timedelta(hours=(n - i))
        bars.append(Candle(t, close - 0.1, close + 0.3, close - 0.35, close, 100.0 + (i % 7)))
    return MarketSnapshot(
        "XAUUSDm", AT, int(AT.timestamp() * 1000), closes[-1], closes[-1] + 0.01,
        {"H1": TimeframeSnapshot("H1", tuple(bars))},
    )


def test_adx_dead_zone_20_to_22_is_never_uncertain():
    snapshot = _snapshot_from_closes(
        [100.0 + 0.1 * i + math.sin(2 * math.pi * i / 8) for i in range(260)]
    )
    features = quant_features(snapshot)
    assert features is not None
    assert 20.0 <= features.adx < 22.0
    assert features.quant_regime != "UNCERTAIN"
    assert features.detailed_regime == "TRANSITION"
    assert features.quant_regime == "TRANSITION"


def test_normal_trend_is_uptrend_and_not_uncertain():
    features = quant_features(_snapshot_from_closes([100.0 + 0.4 * i for i in range(260)]))
    assert features is not None
    assert features.quant_regime == "UPTREND"


def test_trend_pullback_maps_deterministically_by_direction():
    assert _deterministic_quant_regime("TREND_PULLBACK", "UP", -2.0) == "UPTREND"
    assert _deterministic_quant_regime("TREND_PULLBACK", "UP", 0.0) == "UPTREND"
    assert _deterministic_quant_regime("TREND_PULLBACK", "FLAT", 0.5) == "UPTREND"
    assert _deterministic_quant_regime("TREND_PULLBACK", "DOWN", -1.0) == "DOWNTREND"
    assert _deterministic_quant_regime("TREND_PULLBACK", "FLAT", -0.01) == "DOWNTREND"
    assert _deterministic_quant_regime("TREND_PULLBACK", None, -1.0) == "DOWNTREND"


def test_detailed_regime_mapping_table_is_total_for_known_labels():
    expected = {
        "UPTREND_EXPANSION": "UPTREND",
        "DOWNTREND_EXPANSION": "DOWNTREND",
        "SIDEWAY_WIDE": "SIDEWAY",
        "SIDEWAY_TIGHT": "SIDEWAY",
        "ACCUMULATION": "SIDEWAY",
        "DISTRIBUTION": "SIDEWAY",
        "PRE_EVENT_COMPRESSION": "SIDEWAY",
        "TRANSITION": "TRANSITION",
    }
    for detail, quant in expected.items():
        assert _deterministic_quant_regime(detail, "FLAT", 0.0) == quant
        assert _deterministic_quant_regime(detail, "FLAT", 0.0) != "UNCERTAIN"
    assert _deterministic_quant_regime(None, "FLAT", 0.0) is None
    assert _deterministic_quant_regime("SOMETHING_UNKNOWN", "FLAT", 0.0) is None


class _ResolvingProvider:
    fingerprint = "fixture-d3"

    def __init__(self, choice="DOWNTREND", confidence=0.65, probability=0.62):
        self.choice = choice
        self.confidence = confidence
        self.probability = probability

    def decide_questions(self, *, state, questions):
        rem = round((1.0 - self.probability) / 2.0, 6)
        other = round(1.0 - self.probability - rem, 6)
        return {
            "answers": {
                "regime": {
                    "choice": self.choice,
                    "confidence": self.confidence,
                    "probabilities": {
                        self.choice: self.probability,
                        "UPTREND": rem,
                        "SIDEWAY": other,
                    },
                }
            }
        }


def _features(quant_regime: str) -> RegimeFeatures:
    return RegimeFeatures(
        symbol="XAUUSDm",
        closed_h1_utc="2026-11-06T11:00:00+00:00",
        ema_fast=2650.0,
        ema_slow=2650.5,
        ema_slope_atr=0.01,
        ema_gap_atr=0.02,
        adx=15.0,
        plus_di=18.0,
        minus_di=19.0,
        bb_width_atr=3.0,
        atr_h1=15.0,
        volume_ratio=1.0,
        quant_regime=quant_regime,
        fingerprint="f" * 64,
    )


def test_regime_d3_resolved_updates_regime_to_model_regime():
    provider = _ResolvingProvider(choice="DOWNTREND", confidence=0.65, probability=0.62)
    decision = _decision(_features("UNCERTAIN"), "XAUUSDm", provider)
    assert decision.reason_code == "REGIME_D3_RESOLVED"
    assert decision.regime == "DOWNTREND"
    assert decision.model_regime == "DOWNTREND"
    assert decision.quant_regime == "UNCERTAIN"
    assert decision.regime in REGIMES

    transition = _decision(_features("TRANSITION"), "XAUUSDm", provider)
    assert transition.reason_code == "REGIME_D3_RESOLVED"
    assert transition.regime == "DOWNTREND"

    weak = _decision(
        _features("UNCERTAIN"), "XAUUSDm",
        _ResolvingProvider(choice="DOWNTREND", confidence=0.55, probability=0.52),
    )
    assert weak.reason_code == "REGIME_LOW_CONFIDENCE"
    assert weak.regime == "UNCERTAIN"


def test_hysteresis_prevents_one_bar_whipsaw_and_confirms_on_second_bar():
    state = RegimeHysteresisState("UPTREND", None, 0)
    one = advance_regime_hysteresis(state, "DOWNTREND")
    assert one.active_regime == "UPTREND"
    assert one.pending_regime == "DOWNTREND"
    assert one.pending_bars == 1
    assert one.min_confirm_bars == 2

    reset = advance_regime_hysteresis(one, "UPTREND")
    assert reset.active_regime == "UPTREND"
    assert reset.pending_regime is None and reset.pending_bars == 0
    assert advance_regime_hysteresis(reset, "DOWNTREND").active_regime == "UPTREND"

    second = advance_regime_hysteresis(one, "DOWNTREND")
    assert second.active_regime == "DOWNTREND"
    assert second.pending_regime is None and second.pending_bars == 0

    third = advance_regime_hysteresis(second, "DOWNTREND")
    assert third == second


def test_hysteresis_ignores_uncertain_and_data_unavailable():
    state = RegimeHysteresisState("SIDEWAY", "UPTREND", 1)
    held = advance_regime_hysteresis(state, "UNCERTAIN")
    assert held.active_regime == "SIDEWAY"
    assert held.pending_regime is None and held.pending_bars == 0
    held2 = advance_regime_hysteresis(state, "DATA_UNAVAILABLE")
    assert held2 == held


def _route(**overrides):
    args = dict(
        strategy_id="xauusd_m15_smc_pro_fvg",
        current_mode="shadow",
        active_regime="UPTREND",
        detailed_regime="UPTREND_EXPANSION",
        allowed_regimes=frozenset({"UPTREND", "UPTREND_EXPANSION"}),
        auto_trade_eligible=True,
        macro_veto=False,
    )
    args.update(overrides)
    return evaluate_auto_run_mode(**args)


def test_auto_mode_never_promotes_shadow_without_eligibility():
    decision = _route(current_mode="shadow", auto_trade_eligible=False)
    assert isinstance(decision, AutoModeDecision)
    assert decision.target_mode == "shadow"
    assert decision.reason_code == "AUTO_TRADE_NOT_ELIGIBLE"
    assert decision.previous_mode == "shadow"
    assert not decision.changed
    assert decision.close_open_positions is False

    ineligible_trade = _route(current_mode="trade", auto_trade_eligible=False)
    assert ineligible_trade.target_mode == "shadow"
    assert ineligible_trade.reason_code == "AUTO_TRADE_NOT_ELIGIBLE"


def test_auto_mode_demotion_never_closes_open_positions():
    for override in (
        dict(active_regime="SIDEWAY", detailed_regime="SIDEWAY_WIDE"),
        dict(active_regime="UNCERTAIN"),
        dict(active_regime="DATA_UNAVAILABLE"),
        dict(macro_veto=True),
        dict(auto_trade_eligible=False),
    ):
        decision = _route(current_mode="trade", **override)
        assert decision.target_mode == "shadow"
        assert decision.changed is True
        assert decision.close_open_positions is False


def test_auto_mode_compatibility_uses_active_or_detailed_regime():
    promoted = _route(current_mode="shadow")
    assert promoted.target_mode == "trade"
    assert promoted.reason_code == "REGIME_COMPATIBLE_TRADE"
    assert promoted.changed is True
    assert promoted.close_open_positions is False

    by_detail = _route(
        active_regime="SIDEWAY",
        detailed_regime="SIDEWAY_WIDE",
        allowed_regimes=frozenset({"SIDEWAY_WIDE"}),
    )
    assert by_detail.target_mode == "trade"

    by_active = _route(
        active_regime="DOWNTREND",
        detailed_regime=None,
        allowed_regimes=frozenset({"DOWNTREND"}),
    )
    assert by_active.target_mode == "trade"


def test_auto_mode_incompatible_regime_and_macro_veto_force_shadow():
    incompatible = _route(current_mode="trade", active_regime="DOWNTREND", detailed_regime="DOWNTREND_EXPANSION")
    assert incompatible.target_mode == "shadow"
    assert incompatible.reason_code == "REGIME_INCOMPATIBLE_SHADOW"
    assert incompatible.close_open_positions is False

    veto = _route(current_mode="trade", macro_veto=True)
    assert veto.target_mode == "shadow"
    assert veto.reason_code == "MACRO_VETO_SHADOW"
    assert veto.close_open_positions is False

    hold = _route(current_mode="trade", active_regime="UNCERTAIN", detailed_regime=None)
    assert hold.target_mode == "shadow" and hold.reason_code == "REGIME_DATA_UNAVAILABLE"
    missing = _route(current_mode="trade", active_regime="DATA_UNAVAILABLE", detailed_regime=None)
    assert missing.target_mode == "shadow" and missing.reason_code == "REGIME_DATA_UNAVAILABLE"


def test_route_candidate_handles_transition_defensively():
    turn = RegimeDecision(
        "XAUUSDm", "TRANSITION", "TRANSITION", None, None,
        "REGIME_D3_UNAVAILABLE", "2026-11-10T12:00:00+00:00",
        "fixture", "fixture-model", 0, detailed_regime="TRANSITION",
    )
    assert route_candidate(turn, strategy_id="xauusd_m15_smc_pro_fvg", side="BUY") == "REGIME_TRANSITION_VETO"
    assert route_candidate(turn, strategy_id="anything", side="SELL", evidence_codes=("X_CONFIRMED",)) == "REGIME_TRANSITION_VETO"

    resolved = replace(turn, regime="UPTREND")
    assert route_candidate(resolved, strategy_id="xauusd_m15_smc_pro_fvg", side="BUY") is None
