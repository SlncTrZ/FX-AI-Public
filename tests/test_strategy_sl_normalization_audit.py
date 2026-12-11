"""Cross-asset SL normalization, keylevel entry_exec vs signal_reference_price, and 3+9 regime tests."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from forex_ai.advisory.regime_router import (
    DETAILED_REGIMES,
    MACRO_REGIMES,
    _optional_detailed_choice,
    resolve_regime,
    validate_regime_taxonomy,
)
from forex_ai.config import PROJECT_ROOT
from forex_ai.journal.db import initialize
from forex_ai.strategy.contracts import (
    Candle,
    MarketSnapshot,
    StrategyConfig,
    StrategyVersion,
    TimeframeSnapshot,
)
from forex_ai.strategy.common.sl_normalization import resolve_symbol_sl_bounds
from tests.package_fixture import all_package_dirs, load_package

keylevel_module = load_package("deploy/strategies/XAUUSD/M30_Keylevel_Breakout")
keylevel_breakout = keylevel_module.plugin()
ALL_PACKAGES = tuple(
    str(path.relative_to(PROJECT_ROOT)).replace("\\", "/") for path in all_package_dirs()
)

UTC = timezone.utc


def _up_bars(n: int, *, base: float, step: float, spread_bar: float, tf_min: int, end: datetime) -> tuple[Candle, ...]:
    out: list[Candle] = []
    for i in range(n):
        t = end - timedelta(minutes=tf_min * (n - i))
        c = base + i * step
        out.append(Candle(t, c - spread_bar * 0.2, c + spread_bar * 0.6, c - spread_bar * 0.6, c, 100.0 + (i % 5)))
    return tuple(out)


@pytest.mark.parametrize(
    ("symbol", "atr_val", "expected_lo", "expected_hi"),
    [
        ("EURUSDm", 0.0010, 0.00025, 0.0080),
        ("USDJPYm", 0.12, 0.03, 0.96),
        ("BTCUSDm", 320.0, 80.0, 2560.0),
        ("XAUUSDm", 2.0, 0.8, 5.5),
    ],
)
def test_sl_bounds_scale_across_eurusd_usdjpy_btcusd_and_xauusd(symbol, atr_val, expected_lo, expected_hi):
    now = datetime(2026, 11, 2, 10, 0, tzinfo=UTC)
    bid = 1.10 if "EUR" in symbol else 150.0 if "JPY" in symbol else 70000.0 if "BTC" in symbol else 2700.0
    ask = bid + (0.0001 if "EUR" in symbol else 0.01 if "JPY" in symbol else 10.0 if "BTC" in symbol else 0.2)
    snap = MarketSnapshot(symbol, now, int(now.timestamp() * 1000), bid, ask, {})
    # Calling with legacy XAU defaults in YAML must NOT apply XAU dollar thresholds to FX or BTC!
    lo, hi = resolve_symbol_sl_bounds(snap, {"min_sl_distance": 0.8, "max_sl_distance": 5.5}, atr_val=atr_val)
    assert lo == pytest.approx(expected_lo, rel=0.05)
    assert hi == pytest.approx(expected_hi, rel=0.05)


def test_bundled_package_params_do_not_leak_xau_dollar_sl_thresholds_into_fx_or_btc():
    """Every shipped package keeps XAU's dollar SL bounds off FX and BTC instruments."""
    now = datetime(2026, 11, 2, 10, 0, tzinfo=UTC)
    for symbol, bid, ask, atr_val in (
        ("EURUSDm", 1.0800, 1.0801, 0.0012),
        ("BTCUSDm", 68000.0, 68010.0, 250.0),
    ):
        snap = MarketSnapshot(symbol, now, int(now.timestamp() * 1000), bid, ask, {})
        for rel_path in ALL_PACKAGES:
            params = load_package(rel_path).original_parameters()
            lo, hi = resolve_symbol_sl_bounds(
                snap, params, atr_val=atr_val,
                legacy_xau_min_sl=1.0, legacy_xau_max_sl=15.0,
            )
            assert lo < hi, (rel_path, symbol, lo, hi)
            if symbol.startswith("EURUSD"):
                assert lo <= 0.001, (rel_path, symbol, lo)
                assert hi <= 0.05, (rel_path, symbol, hi)
            else:
                assert lo >= 25.0, (rel_path, symbol, lo)
                assert hi >= 100.0, (rel_path, symbol, hi)


def test_keylevel_breakout_separates_signal_reference_price_from_entry_exec(monkeypatch):
    now = datetime(2026, 11, 2, 10, 0, tzinfo=UTC)
    bars = tuple(
        Candle(now - timedelta(minutes=30 * (40 - i)), 2700.0, 2701.0, 2699.0, 2700.0, 100.0)
        for i in range(39)
    ) + (Candle(now - timedelta(minutes=30), 2700.0, 2704.0, 2699.5, 2703.0, 150.0),)
    # Ask has 2.0 spread above closed bar reference price (2703.0 -> ask=2705.0)
    snap = MarketSnapshot(
        "XAUUSDm",
        now,
        int(now.timestamp() * 1000),
        bid=2704.5,
        ask=2705.0,
        timeframes={"M30": TimeframeSnapshot("M30", bars)},
    )
    structure = SimpleNamespace(resistance=2701.5, support=2692.0, resistance_trendline=None, support_trendline=None)
    import sys
    keylevel_mod = sys.modules[keylevel_breakout.__module__]
    monkeypatch.setattr(keylevel_mod, "extract_structure", lambda *a, **k: structure)
    meta = keylevel_breakout.metadata
    cfg = StrategyConfig(StrategyVersion(meta.strategy_id, meta.version), {"decision_timeframe": "M30", "target_r": 2.0}, symbols=meta.symbols)
    res = keylevel_breakout.evaluate(snap, cfg, now)
    assert res.candidate is not None
    assert res.candidate.reference_entry == pytest.approx(2705.0)
    assert res.evidence.values["signal_reference_price"] == pytest.approx(2703.0)
    assert res.evidence.values["entry_exec"] == pytest.approx(2705.0)
    assert res.evidence.values["spread_at_signal"] == pytest.approx(0.5)
    assert (res.candidate.take_profit - 2705.0) / (2705.0 - res.candidate.stop_loss) == pytest.approx(2.0)


def test_regime_router_taxonomy_3_macro_and_9_detailed_regimes(tmp_path):
    assert len(MACRO_REGIMES) == 3
    assert len(DETAILED_REGIMES) == 9
    assert validate_regime_taxonomy("UPTREND", "UPTREND_EXPANSION") is True
    assert validate_regime_taxonomy("UPTREND", "DOWNTREND_EXPANSION") is False
    assert validate_regime_taxonomy("SIDEWAY", "SIDEWAY_WIDE") is True
    assert _optional_detailed_choice(
        {"answers": {"detailed_regime": {"choice": "UPTREND_EXPANSION", "confidence": 0.85}}},
        "UPTREND",
    ) == "UPTREND_EXPANSION"
    assert _optional_detailed_choice(
        {"answers": {"detailed_regime": {"choice": "DOWNTREND_EXPANSION", "confidence": 0.85}}},
        "UPTREND",
    ) is None

    db = tmp_path / "reg.db"
    initialize(db)
    at = datetime(2026, 10, 30, 15, 0, tzinfo=UTC)
    bars = tuple(
        Candle(at - timedelta(hours=(260 - i)), 100.0 + i * 0.4, 100.3 + i * 0.4, 99.6 + i * 0.4, 100.0 + i * 0.4, 100.0)
        for i in range(260)
    )
    snap = MarketSnapshot("XAUUSDm", at, int(at.timestamp() * 1000), 203.5, 203.6, {"H1": TimeframeSnapshot("H1", bars)})

    class _DetailedModel:
        fingerprint = "fp-3-plus-9"

        def decide_questions(self, *, state, questions):
            assert "regime" in questions and "detailed_regime" in questions
            assert len(questions["regime"]["criteria"]) == 3
            assert len(questions["detailed_regime"]["criteria"]) == 9
            return {
                "answers": {
                    "regime": {"choice": "UPTREND", "confidence": 0.91, "probabilities": {"UPTREND": 0.91, "DOWNTREND": 0.04, "SIDEWAY": 0.05}},
                    "detailed_regime": {"choice": "UPTREND_EXPANSION", "confidence": 0.88},
                }
            }

    decision = resolve_regime(snap, db_path=db, provider=_DetailedModel())
    assert decision.regime == "UPTREND"
    assert decision.model_detailed_regime == "UPTREND_EXPANSION"
