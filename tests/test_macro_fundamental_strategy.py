"""Unit tests for Macro Fundamental Event Strategy V2.
Wing: code | Topic: test_macro_fundamental_strategy | Updated: 2026-11-11 13:30
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

from forex_ai.journal.db import initialize, log_audit_event
from forex_ai.macro.two_pass import EVENT_MACRO_SIGNAL
from forex_ai.strategy.contracts import (
    Candle,
    MarketSnapshot,
    StrategyConfig,
    StrategyVersion,
    TimeframeSnapshot,
)
from forex_ai.strategy.config import StrategyConfigSnapshot, StrategySpec
from tests.package_fixture import load_parameters_model, load_strategy

MacroFundamentalEventParameters = load_parameters_model("deploy/strategies/XAUUSD/M5_Macro_Fundamental_Event")
macro_fundamental_event_v1 = load_strategy("deploy/strategies/XAUUSD/M5_Macro_Fundamental_Event")

UTC = timezone.utc


def _make_bars(
    n: int = 30,
    base_price: float = 2700.0,
    end_time: datetime | None = None,
    *,
    last_bearish: bool = False,
) -> list[Candle]:
    # Strictly closed M5 bars: end_time is bar close upper bound, so last bar starts at end_time - 5m
    t_end = end_time or datetime(2026, 11, 1, 12, 0, tzinfo=UTC)
    bars = []
    for i in range(n):
        t = t_end - timedelta(minutes=5 * (n - i))
        is_last = i == n - 1
        op = base_price + 2.0 if (is_last and last_bearish) else base_price
        cl = base_price if (is_last and last_bearish) else base_price + 0.5
        bars.append(
            Candle(
                time_utc=t,
                open=op,
                high=max(op, cl) + 2.0,
                low=min(op, cl) - 2.0,
                close=cl,
                volume=100.0,
            )
        )
    return bars


def _snapshot(now: datetime, tf: TimeframeSnapshot, db_path: Path, bid: float = 2700.0, ask: float = 2700.5) -> MarketSnapshot:
    return MarketSnapshot(
        symbol="XAUUSDm",
        captured_at_utc=now,
        market_time_msc=int(now.timestamp() * 1000),
        bid=bid,
        ask=ask,
        timeframes={"M5": tf},
        spread_cost=ask - bid,
        context={"db_path": db_path},
    )


def test_rejects_insufficient_bars(tmp_path):
    db_path = tmp_path / "macro.db"
    initialize(db_path)
    cfg = StrategyConfig(StrategyVersion("xauusd_m5_macro_fundamental_event", "2.0.0"), {"decision_timeframe": "M5"}, symbols=("XAUUSD",))
    now = datetime(2026, 11, 1, 12, 0, tzinfo=UTC)
    bars = _make_bars(n=10, end_time=now)
    tf = TimeframeSnapshot("M5", tuple(bars), None)
    snap = _snapshot(now, tf, db_path)
    res = macro_fundamental_event_v1.evaluate(snap, cfg, now)
    assert res.candidate is None
    assert "INSUFFICIENT_CLOSED_BARS" in res.no_setup_reason_codes


def test_rejects_when_no_active_macro_signal(tmp_path):
    db_path = tmp_path / "macro.db"
    initialize(db_path)
    cfg = StrategyConfig(StrategyVersion("xauusd_m5_macro_fundamental_event", "2.0.0"), {"decision_timeframe": "M5"}, symbols=("XAUUSD",))
    now = datetime(2026, 11, 1, 12, 0, tzinfo=UTC)
    bars = _make_bars(n=25, end_time=now)
    tf = TimeframeSnapshot("M5", tuple(bars), None)
    snap = _snapshot(now, tf, db_path)
    res = macro_fundamental_event_v1.evaluate(snap, cfg, now)
    assert res.candidate is None
    assert "NO_ACTIVE_MACRO_SIGNAL" in res.no_setup_reason_codes


def test_v2_allows_buy_candidate_even_when_last_m5_bar_is_bearish(tmp_path):
    """V2 removes the V1 same-color M5 price-action rule and hands 20 closed M5 bars to Pass 2."""
    db_path = tmp_path / "macro.db"
    initialize(db_path)
    now = datetime(2026, 11, 1, 12, 0, tzinfo=UTC)

    signal_payload = {
        "published_at_utc": (now - timedelta(minutes=15)).isoformat(),
        "ingested_at_utc": (now - timedelta(minutes=14)).isoformat(),
        "chat_title": "Slnc_finance",
        "text": "Central bank delivers surprise dovish liquidity shift",
        "analysis": {
            "pass1": {
                "xau": {
                    "asset": "XAUUSD",
                    "direction": "BUY",
                    "impact_score": 0.85,
                    "direction_confidence": 0.82,
                    "passed": True,
                }
            }
        },
    }
    log_audit_event(
        db_path,
        event_type=EVENT_MACRO_SIGNAL,
        source="telegram_news_daemon",
        symbol="MACRO",
        entity_id="hash-v2-1",
        payload=signal_payload,
    )

    bars = _make_bars(n=25, end_time=now, last_bearish=True)
    tf = TimeframeSnapshot("M5", tuple(bars), None)
    snap = _snapshot(now, tf, db_path, bid=2700.0, ask=2700.4)
    cfg = StrategyConfig(StrategyVersion("xauusd_m5_macro_fundamental_event", "2.0.0"), {"target_r": 2.0, "decision_timeframe": "M5"}, symbols=("XAUUSD",))
    res = macro_fundamental_event_v1.evaluate(snap, cfg, now)
    assert res.candidate is not None
    assert res.candidate.side == "BUY"
    assert res.evidence.values["candles_count"] == 20
    assert len(res.evidence.values["closed_bars_20"]) == 20
    assert "PA_CONFIRMATION_FAILED" not in res.no_setup_reason_codes


def test_generates_valid_buy_candidate(tmp_path):
    db_path = tmp_path / "macro.db"
    initialize(db_path)
    now = datetime(2026, 11, 1, 12, 0, tzinfo=UTC)

    signal_payload = {
        "published_at_utc": (now - timedelta(minutes=15)).isoformat(),
        "ingested_at_utc": (now - timedelta(minutes=14)).isoformat(),
        "chat_title": "Slnc_finance",
        "text": "Surprise safe-haven catalyst announced",
        "analysis": {
            "xau_relevance": 0.85,
            "xau_direction": "BUY",
            "xau_direction_confidence": 0.84,
            "impact_level": "CRITICAL",
        },
    }
    log_audit_event(
        db_path,
        event_type=EVENT_MACRO_SIGNAL,
        source="telegram_news_daemon",
        symbol="MACRO",
        entity_id="hash-v2-2",
        payload=signal_payload,
    )

    bars = _make_bars(n=25, end_time=now)
    tf = TimeframeSnapshot("M5", tuple(bars), None)
    snap = _snapshot(now, tf, db_path, bid=2704.0, ask=2704.4)
    cfg = StrategyConfig(StrategyVersion("xauusd_m5_macro_fundamental_event", "2.0.0"), {"target_r": 2.0, "decision_timeframe": "M5"}, symbols=("XAUUSD",))
    res = macro_fundamental_event_v1.evaluate(snap, cfg, now)

    assert res.candidate is not None
    assert res.candidate.side == "BUY"
    assert "MACRO_FUNDAMENTAL_V2_CANDIDATE_PREPARED" in res.evidence.reason_codes
    assert res.candidate.stop_loss < res.candidate.reference_entry
    assert res.candidate.take_profit > res.candidate.reference_entry
    assert res.evidence.values["macro_relevance"] == 0.85
    assert res.evidence.values["direction_confidence"] == 0.84
    assert res.evidence.values["candles_count"] == 20


def test_v0218_wide_swing_risk_capped_at_max_risk_usd(tmp_path):
    """v0.2.18 (1): absolute R cap max_risk_usd=10.0 — a wide 5-bar M5 swing must
    not produce SL 30 / TP 60 (live 2026-11-20: R 29-36, TP 60-74)."""
    import pytest

    from forex_ai.strategy.config import StrategyConfigSnapshot

    # Model: field exists, default 10.0; a cap below the SL floor is rejected.
    assert MacroFundamentalEventParameters.model_validate({}).max_risk_usd == 10.0
    assert MacroFundamentalEventParameters.model_validate({"max_risk_usd": 6.0}).max_risk_usd == 6.0
    with pytest.raises(ValueError):
        MacroFundamentalEventParameters.model_validate({"max_risk_usd": 3.0})

    db_path = tmp_path / "macro.db"
    initialize(db_path)
    now = datetime(2026, 11, 1, 12, 0, tzinfo=UTC)

    signal_payload = {
        "published_at_utc": (now - timedelta(minutes=15)).isoformat(),
        "ingested_at_utc": (now - timedelta(minutes=14)).isoformat(),
        "chat_title": "Slnc_finance",
        "text": "Central bank delivers surprise dovish liquidity shift",
        "analysis": {
            "pass1": {
                "xau": {
                    "asset": "XAUUSD",
                    "direction": "SELL",
                    "impact_score": 0.85,
                    "direction_confidence": 0.82,
                    "passed": True,
                }
            }
        },
    }
    log_audit_event(
        db_path,
        event_type=EVENT_MACRO_SIGNAL,
        source="telegram_news_daemon",
        symbol="MACRO",
        entity_id="hash-v0218-cap",
        payload=signal_payload,
    )

    # Last 5 closed M5 bars: high 30 above the SELL entry (live 20/11 shape).
    bars = _make_bars(n=25, end_time=now)
    wide = []
    for i, b in enumerate(bars):
        if i >= 20:
            wide.append(Candle(time_utc=b.time_utc, open=2729.0, high=2730.0, low=2728.0, close=2729.0, volume=100.0))
        else:
            wide.append(b)
    tf = TimeframeSnapshot("M5", tuple(wide), None)
    snap = _snapshot(now, tf, db_path, bid=2700.0, ask=2700.4)

    # Default cap (no max_risk_usd in params): R = 10.0, TP = 20.0.
    cfg = StrategyConfig(StrategyVersion("xauusd_m5_macro_fundamental_event", "2.0.0"), {"target_r": 2.0, "decision_timeframe": "M5"}, symbols=("XAUUSD",))
    res = macro_fundamental_event_v1.evaluate(snap, cfg, now)
    assert res.candidate is not None
    assert res.candidate.side == "SELL"
    assert abs((res.candidate.stop_loss - res.candidate.reference_entry) - 10.0) < 1e-6
    assert abs((res.candidate.reference_entry - res.candidate.take_profit) - 20.0) < 1e-6

    # Explicit tighter cap flows through: R = 6.0, TP = 12.0.
    cfg6 = StrategyConfig(StrategyVersion("xauusd_m5_macro_fundamental_event", "2.0.0"), {"target_r": 2.0, "max_risk_usd": 6.0, "decision_timeframe": "M5"}, symbols=("XAUUSD",))
    res6 = macro_fundamental_event_v1.evaluate(snap, cfg6, now)
    assert res6.candidate is not None
    assert abs((res6.candidate.stop_loss - res6.candidate.reference_entry) - 6.0) < 1e-6
    assert abs((res6.candidate.reference_entry - res6.candidate.take_profit) - 12.0) < 1e-6
