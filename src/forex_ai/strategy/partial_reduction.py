"""Pure partial-exit geometry shared by SHADOW and broker execution."""
from decimal import ROUND_FLOOR, Decimal


def volume_on_grid(
    *, fraction: Decimal, initial: Decimal, remaining: Decimal,
    minimum: Decimal, step: Decimal, maximum: Decimal,
) -> Decimal | None:
    if not all(v.is_finite() and v > 0 for v in (fraction, initial, remaining, minimum, step, maximum)):
        return None
    if fraction >= 1 or remaining > initial or maximum < minimum:
        return None
    target = initial * fraction
    if target < minimum:
        return None
    volume = minimum + ((target - minimum) / step).to_integral_value(rounding=ROUND_FLOOR) * step
    remainder = remaining - volume
    if volume > maximum or remainder < minimum or (remainder - minimum) % step:
        return None
    return volume
