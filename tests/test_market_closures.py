"""Verified market-closure gaps (policy: explicit reviewed catalog only)."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
import yaml

from forex_ai.runtime.market_closures import (
    ClosureCatalogError,
    closure_covering,
    load_closures,
)
from forex_ai.runtime.resilience import SyncError, validate_bar_gaps
from forex_ai.strategy.contracts import Candle, MarketSnapshot, TimeframeSnapshot

UTC = timezone.utc
LEFT = datetime(2026, 11, 26, 19, 0, tzinfo=UTC)
RIGHT = datetime(2026, 11, 26, 23, 0, tzinfo=UTC)


def catalog(tmp_path, **entry) -> "object":
    data = {
        "schema_version": 1,
        "closures": [{
            "id": "us-thanksgiving-metals-2026-11-26",
            "symbols": ["XAUUSD", "XAGUSD"],
            "start_utc": "2026-11-26T20:00:00+00:00",
            "end_utc": "2026-11-26T23:00:00+00:00",
            "reason": "US Thanksgiving early close",
            "source": "Owner-reviewed broker holiday schedule",
            "reviewed_at_utc": "2026-11-27T00:00:00+00:00",
            **entry,
        }],
    }
    path = tmp_path / "market-closures.yaml"
    path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    return path


def test_reviewed_closure_covers_exact_gap_for_canonical_symbol(tmp_path, monkeypatch):
    monkeypatch.setenv("FOREX_AI_MARKET_CLOSURES", str(catalog(tmp_path)))
    windows = load_closures()
    assert len(windows) == 1
    proof = closure_covering("XAUUSDc", LEFT, RIGHT, 3600, closures=windows)
    assert proof is not None and proof.id == "us-thanksgiving-metals-2026-11-26"
    assert closure_covering("EURUSDc", LEFT, RIGHT, 3600, closures=windows) is None
    assert closure_covering("XAUUSDc", LEFT, RIGHT, 3600,
                            closures=windows) is not None
    # The final M30 bar can end mid-bar at the documented close.
    assert closure_covering("XAUUSDc", LEFT, RIGHT, 1800,
                            closures=windows) is not None
    # A 30-minute pre-close bar-aggregation tolerance is bounded.
    assert closure_covering("XAUUSDc", LEFT + timedelta(minutes=15), RIGHT, 900,
                            closures=windows) is not None
    assert closure_covering("XAUUSDc", LEFT - timedelta(minutes=15), RIGHT, 900,
                            closures=windows) is None
    assert closure_covering("XAUUSDc", LEFT - timedelta(hours=1), RIGHT, 1800,
                            closures=windows) is None


def test_malformed_or_overlong_catalog_grants_no_exemption(tmp_path, monkeypatch):
    bad = catalog(tmp_path, start_utc="2026-11-26T20:00:00+00:00",
                  end_utc="2026-11-26T20:00:00+00:00")
    monkeypatch.setenv("FOREX_AI_MARKET_CLOSURES", str(bad))
    with pytest.raises(ClosureCatalogError):
        load_closures()

    too_long = catalog(tmp_path, start_utc="2026-11-26T00:00:00+00:00",
                       end_utc="2026-11-26T19:00:00+00:00")
    monkeypatch.setenv("FOREX_AI_MARKET_CLOSURES", str(too_long))
    with pytest.raises(ClosureCatalogError):
        load_closures()


def _market() -> MarketSnapshot:
    bars = (
        Candle(LEFT, 1, 2, 1, 1.5),
        Candle(RIGHT, 1.5, 2, 1, 1.8),
    )
    return MarketSnapshot("XAUUSDc", RIGHT, 1, 1.5, 1.6,
                          {"H1": TimeframeSnapshot("H1", bars)})


def test_gap_validation_accepts_only_verified_closure(tmp_path, monkeypatch):
    monkeypatch.setenv("FOREX_AI_MARKET_CLOSURES", str(catalog(tmp_path)))
    accepted = validate_bar_gaps(_market(), {"H1": 3600})
    assert [proof.id for proof in accepted] == ["us-thanksgiving-metals-2026-11-26"]

    monkeypatch.setenv("FOREX_AI_MARKET_CLOSURES", str(tmp_path / "missing.yaml"))
    with pytest.raises(SyncError, match="GAPPED_BARS"):
        validate_bar_gaps(_market(), {"H1": 3600})
