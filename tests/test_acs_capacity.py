from datetime import UTC, datetime, timedelta
from decimal import Decimal as D

from forex_ai.risk.acs_capacity import FillSample, proven_volume


def test_capacity_does_not_extrapolate_or_pool_other_symbols_and_sessions():
    now = datetime(2026, 1, 2, tzinfo=UTC)
    key = "a:XAUUSD:ASIA"
    samples = [
        FillSample(key, str(i), now, D(size), D(cost))
        for i, (size, cost) in enumerate(
            [(1, 1), (1, 2), (2, 4), (2, 1), (3, 1), (3, 1)]
        )
    ]
    samples.append(FillSample("a:XAUUSD:US", "extra", now, D(9), D(1)))

    def cap(items):
        return proven_volume(
            items,
            scope=key,
            as_of=now,
            window=timedelta(hours=1),
            max_shortfall_bps=D(3),
            min_fills=2,
        )

    assert cap(samples) == D(1)  # Larger lots cannot jump over a failed size bucket.
    assert cap([samples[0], samples[0]]) == 0
    assert (
        cap(
            [
                FillSample(key, str(i), now + timedelta(seconds=1), D(5), D(1))
                for i in range(3)
            ]
        )
        == 0
    )
    assert (
        cap(
            [
                FillSample(key, str(i), now - timedelta(days=1), D(5), D(1))
                for i in range(3)
            ]
        )
        == 0
    )
