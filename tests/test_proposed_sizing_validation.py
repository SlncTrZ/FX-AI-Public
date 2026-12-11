"""Reject malformed sizing rather than silently replacing strategy intent."""
from decimal import Decimal

import pytest

from forex_ai.strategy.common.sizing import extract_proposed_sizing


@pytest.mark.parametrize("key", ["proposed_volume", "proposed_risk_pct"])
@pytest.mark.parametrize("value", ["NaN", "Infinity", "-Infinity", "bad", 0, -1, True])
def test_invalid_sizing_is_explicit(key, value):
    with pytest.raises(ValueError, match=key):
        extract_proposed_sizing({key: value})


def test_unknown_sizing_mode_is_explicit():
    with pytest.raises(ValueError, match="sizing_mode"):
        extract_proposed_sizing({"sizing_mode": "silent_resize"})


def test_valid_sizing_preserves_decimal_precision():
    value = Decimal("0.1234567890123456789")
    assert extract_proposed_sizing({"proposed_volume": value}) == {"proposed_volume": value}


def test_absent_sizing_retains_existing_defaults():
    assert extract_proposed_sizing({}) == {}
