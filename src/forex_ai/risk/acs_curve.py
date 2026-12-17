"""ACS diagnostic capital-fraction curves (offline, non-authorizing).
Wing: risk | Topic: acs_curve | Updated: 2026-12-17 15:05

Let x = peak_equity / small_limit and d = growth_fraction - survival_fraction.
Growth premium applies only when early and x < 1. At x = 1 the result is
survival_fraction; above it each zero-slope survival tail declines so money at
risk (peak_equity * fraction) grows sublinearly. All branches meet C1 at x = 1.
No policy defaults, thresholds, or authorization are encoded here.
"""

from __future__ import annotations

from decimal import Decimal

_ZERO = Decimal(0)
_ONE, _TWO, _THREE = Decimal(1), Decimal(2), Decimal(3)
_QUARTER = Decimal("0.25")
_LN2 = _TWO.ln()
_CURVES = ("power", "log", "smoothstep")

__all__ = ["capital_fraction"]


def _finite(name: str, value: object) -> Decimal:
    if not isinstance(value, Decimal) or not value.is_finite():
        raise ValueError(f"INVALID_{name}")
    return value


def capital_fraction(
    *,
    peak_equity: Decimal,
    small_limit: Decimal,
    growth_fraction: Decimal,
    survival_fraction: Decimal,
    early: bool,
    curve: str,
) -> Decimal:
    """Return a diagnostic capital fraction; invalid input raises ValueError."""
    peak = _finite("PEAK_EQUITY", peak_equity)
    limit = _finite("SMALL_LIMIT", small_limit)
    growth = _finite("GROWTH_FRACTION", growth_fraction)
    survival = _finite("SURVIVAL_FRACTION", survival_fraction)
    if peak <= _ZERO or limit <= _ZERO:
        raise ValueError("INVALID_EQUITY")
    if not (_ZERO < survival <= growth <= _ONE):
        raise ValueError("INVALID_FRACTION")
    if type(early) is not bool:
        raise ValueError("INVALID_EARLY")
    if not isinstance(curve, str) or curve not in _CURVES:
        raise ValueError("INVALID_CURVE")

    x = peak / limit
    if not x.is_finite():
        raise ValueError("INVALID_RATIO")
    if x == _ONE:
        return survival
    if x > _ONE:
        if curve == "power":
            delta = x - _ONE
            return survival / (delta * delta + _ONE) ** _QUARTER
        if curve == "log":
            log_x = x.ln()
            return survival / (_ONE + log_x * log_x).sqrt()
        q = _ONE / x.sqrt().sqrt()
        return survival * q * q * (_THREE - _TWO * q)
    if not early:
        return survival

    premium = growth - survival
    headroom = _ONE - x
    if curve == "power":
        return survival + premium * headroom * headroom
    if curve == "log":
        log_headroom = (_ONE + headroom).ln() / _LN2
        return survival + premium * log_headroom * log_headroom
    return survival + premium * headroom * headroom * (_ONE + _TWO * x)
