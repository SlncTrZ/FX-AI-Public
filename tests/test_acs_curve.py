"""Offline tests for the ACS diagnostic capital-fraction curves.
Wing: risk | Topic: acs_curve | Updated: 2026-12-17 15:05
"""

from __future__ import annotations

import inspect
from decimal import Decimal as D

import pytest

from forex_ai.risk.acs_curve import capital_fraction

CURVES = ("power", "log", "smoothstep")
LIMIT, GROWTH, SURVIVAL = D("1000"), D("0.03"), D("0.01")


def _f(peak=D("100"), curve="power", **overrides):
    values = dict(
        peak_equity=peak, small_limit=LIMIT, growth_fraction=GROWTH,
        survival_fraction=SURVIVAL, early=True, curve=curve,
    )
    values.update(overrides)
    return capital_fraction(**values)


def test_keyword_only_without_defaults():
    sig = inspect.signature(capital_fraction)
    expected = ["peak_equity", "small_limit", "growth_fraction",
                "survival_fraction", "early", "curve"]
    assert list(sig.parameters) == expected
    assert all(p.kind is inspect.Parameter.KEYWORD_ONLY for p in sig.parameters.values())
    assert all(p.default is inspect.Parameter.empty for p in sig.parameters.values())
    with pytest.raises(TypeError):
        capital_fraction(D("1"))


@pytest.mark.parametrize("curve", CURVES)
def test_geometric_grid_monotone_and_continuous(curve):
    peaks = [LIMIT * D(10) ** e for e in range(-6, 7)]
    values = [_f(p, curve) for p in peaks]
    assert all(isinstance(v, D) and v.is_finite() and D(0) < v <= GROWTH for v in values)
    assert all(a > b for a, b in zip(values, values[1:]))
    assert all(v >= SURVIVAL for p, v in zip(peaks, values) if p <= LIMIT)
    assert all(v < SURVIVAL for p, v in zip(peaks, values) if p > LIMIT)
    below = _f(LIMIT * D("0.999999"), curve)
    at = _f(LIMIT, curve)
    above = _f(LIMIT * D("1.000001"), curve)
    assert below > at == SURVIVAL > above
    assert below - at < D("1e-4") and at - above < D("1e-4")


@pytest.mark.parametrize("curve", CURVES)
def test_growth_only_early_and_below_limit(curve):
    assert _f(LIMIT * D("0.5"), curve, early=False) == SURVIVAL
    assert _f(LIMIT, curve, early=False) == SURVIVAL
    assert _f(LIMIT * D("2"), curve, early=True) == _f(LIMIT * D("2"), curve, early=False) < SURVIVAL
    assert _f(D("500"), curve, growth_fraction=SURVIVAL) == SURVIVAL
    assert _f(D("2000"), curve, growth_fraction=SURVIVAL) < SURVIVAL
    assert _f(D("500"), curve, growth_fraction=D("1"), survival_fraction=D("1")) == D("1")


@pytest.mark.parametrize("curve", CURVES)
def test_after_threshold_sublinear_money_growth(curve):
    previous = D("0")
    for peak in (LIMIT * 2, LIMIT * 4, LIMIT * 8, LIMIT * 16, LIMIT * 32):
        money = peak * _f(peak, curve)
        assert _f(peak * 2, curve) < _f(peak, curve)
        assert money > previous
        assert peak * 2 * _f(peak * 2, curve) < 2 * money
        previous = money


def test_regression_formulas():
    ln2, ln4 = D(2).ln(), D(4).ln()
    assert _f(D("500"), "power") == D("0.015")
    assert _f(D("500"), "smoothstep") == D("0.02")
    assert _f(D("500"), "log") == SURVIVAL + (GROWTH - SURVIVAL) * (D("1.5").ln() / ln2) ** 2
    assert _f(D("4000"), "power") == SURVIVAL / (D(10) ** D("0.25"))
    assert _f(D("4000"), "log") == SURVIVAL / (1 + ln4 * ln4).sqrt()
    q = 1 / D(2).sqrt()
    assert _f(D("4000"), "smoothstep") == SURVIVAL * q * q * (3 - 2 * q)


@pytest.mark.parametrize("overrides", [
    {"peak_equity": D(0)}, {"peak_equity": D("-1")}, {"peak_equity": D("NaN")},
    {"peak_equity": D("sNaN")}, {"peak_equity": D("Infinity")}, {"peak_equity": "100"},
    {"peak_equity": 100}, {"peak_equity": 1.0}, {"small_limit": None},
    {"small_limit": D(0)}, {"small_limit": D("-1")}, {"small_limit": D("Infinity")}, {"small_limit": "1000"}, {"small_limit": 1000}, {"small_limit": None},
    {"growth_fraction": D(0)}, {"growth_fraction": D("-0.01")}, {"growth_fraction": D("1.01")},
    {"growth_fraction": D("NaN")}, {"growth_fraction": "0.03"}, {"growth_fraction": 0.03},
    {"survival_fraction": D(0)}, {"survival_fraction": D("-0.01")}, {"survival_fraction": D("1.01")},
    {"survival_fraction": D("Infinity")}, {"survival_fraction": "0.01"},
    {"growth_fraction": D("0.01"), "survival_fraction": D("0.02")}, {"early": 1}, {"early": 0}, {"early": "true"}, {"early": None},
    {"curve": "linear"}, {"curve": "POWER"}, {"curve": ""}, {"curve": None}, {"curve": 1}, {"curve": []},
])
def test_invalid_inputs_fail_loud(overrides):
    with pytest.raises(ValueError):
        _f(**overrides)
