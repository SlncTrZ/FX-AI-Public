"""Isolated test for MACRO-BTC (BTCUSD/M5_Macro_Fundamental_Event).

Proves: for the same news_id where BTCUSD passes Pass 1 and XAUUSD fails Pass 1,
evaluating both Macro M5 packages generates ONLY a BTC candidate carrying the
account's broker symbol (e.g. BTCUSDm) and NO XAU candidate.
No live broker or network access.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from hashlib import sha256
from pathlib import Path

from forex_ai.journal.db import initialize
from forex_ai.macro.two_pass import MacroFlowStore
from forex_ai.strategy.contracts import (
    Candle,
    MarketSnapshot,
    StrategyConfig,
    StrategyVersion,
    TimeframeSnapshot,
)
from forex_ai.strategy.package_manifest import verify_package
from forex_ai.strategy.v3.package_loader import discard_package_modules, load_verified_package

REPO = Path(__file__).resolve().parents[1]
PACKAGES_ROOT = REPO / "deploy" / "strategies"
UTC = timezone.utc


def _closed_m5_bars(now_utc: datetime, base_price: float, step: float = 20.0) -> tuple[Candle, ...]:
    end_bar = now_utc.replace(minute=(now_utc.minute // 5) * 5, second=0, microsecond=0) - timedelta(minutes=5)
    bars: list[Candle] = []
    for i in range(20):
        t = end_bar - timedelta(minutes=5 * (19 - i))
        o = base_price + i * (step * 0.1)
        h = o + step
        low = o - step * 0.6
        c = o + step * 0.4
        bars.append(Candle(time_utc=t, open=o, high=h, low=low, close=c, volume=100.0))
    return tuple(bars)


def test_same_news_id_btc_pass_xau_fail_emits_only_btc_broker_symbol(tmp_path: Path) -> None:
    db_path = tmp_path / "macro_btc.sqlite"
    initialize(db_path)

    now = datetime(2026, 12, 5, 12, 12, 0, tzinfo=UTC)
    pub = now - timedelta(minutes=3)
    news_id = "news-btc-only-20261205"

    store = MacroFlowStore(db_path)
    store.record_pass1_asset(
        news_id=news_id,
        asset="BTCUSD",
        published_at_utc=pub,
        ingested_at_utc=pub + timedelta(seconds=2),
        headline="Major BTC ETF inflow shock",
        source_title="MacroWire",
        direction="BUY",
        impact_score=0.85,
        direction_confidence=0.82,
        status="REVIEWED",
        passed=True,
        reason="PASS1_APPROVED",
        model_fingerprint="test-fp",
        latency_ms=120,
    )
    store.record_pass1_asset(
        news_id=news_id,
        asset="XAUUSD",
        published_at_utc=pub,
        ingested_at_utc=pub + timedelta(seconds=2),
        headline="Major BTC ETF inflow shock",
        source_title="MacroWire",
        direction="NEUTRAL",
        impact_score=0.25,
        direction_confidence=0.30,
        status="REVIEWED",
        passed=False,
        reason="LOW_IMPACT",
        model_fingerprint="test-fp",
        latency_ms=120,
    )

    btc_dir = PACKAGES_ROOT / "BTCUSD" / "M5_Macro_Fundamental_Event"
    xau_dir = PACKAGES_ROOT / "XAUUSD" / "M5_Macro_Fundamental_Event"

    btc_pin = sha256((btc_dir / "manifest.yaml").read_bytes()).hexdigest()
    xau_pin = sha256((xau_dir / "manifest.yaml").read_bytes()).hexdigest()

    btc_verified = verify_package(PACKAGES_ROOT, btc_dir, approved_fingerprints=(btc_pin,), dependency_root=REPO)
    xau_verified = verify_package(PACKAGES_ROOT, xau_dir, approved_fingerprints=(xau_pin,), dependency_root=REPO)

    btc_pkg = load_verified_package(btc_verified)
    xau_pkg = load_verified_package(xau_verified)
    try:
        btc_cfg = StrategyConfig(
            StrategyVersion(btc_pkg.descriptor.strategy_id, btc_pkg.descriptor.version),
            btc_pkg.original_parameters(),
            instance_id="btcusd_m5_macro_fundamental_event",
            symbols=("BTCUSD",),
            package_fingerprint=btc_pin,
            preset_fingerprint=btc_pkg.descriptor.preset_fingerprint,
        )
        xau_cfg = StrategyConfig(
            StrategyVersion(xau_pkg.descriptor.strategy_id, xau_pkg.descriptor.version),
            xau_pkg.original_parameters(),
            instance_id="xauusd_m5_macro_fundamental_event",
            symbols=("XAUUSD",),
            package_fingerprint=xau_pin,
            preset_fingerprint=xau_pkg.descriptor.preset_fingerprint,
        )

        btc_snap = MarketSnapshot(
            symbol="BTCUSDm",
            captured_at_utc=now,
            market_time_msc=int(now.timestamp() * 1000),
            bid=96500.0,
            ask=96520.0,
            timeframes={"M5": TimeframeSnapshot("M5", _closed_m5_bars(now, 96400.0, step=80.0))},
            context={"db_path": str(db_path)},
        )
        xau_snap = MarketSnapshot(
            symbol="XAUUSDm",
            captured_at_utc=now,
            market_time_msc=int(now.timestamp() * 1000),
            bid=2650.0,
            ask=2650.4,
            timeframes={"M5": TimeframeSnapshot("M5", _closed_m5_bars(now, 2645.0, step=4.0))},
            context={"db_path": str(db_path)},
        )

        btc_res = btc_pkg.plugin().evaluate(btc_snap, btc_cfg, now)
        xau_res = xau_pkg.plugin().evaluate(xau_snap, xau_cfg, now)

        assert btc_res.candidate is not None
        assert btc_res.candidate.symbol == "BTCUSDm"
        assert btc_res.candidate.side == "BUY"
        assert btc_res.evidence.values.get("news_id") == news_id

        assert xau_res.candidate is None
        assert "NO_ACTIVE_MACRO_SIGNAL" in xau_res.no_setup_reason_codes
    finally:
        discard_package_modules(btc_pkg.module_names)
        discard_package_modules(xau_pkg.module_names)
