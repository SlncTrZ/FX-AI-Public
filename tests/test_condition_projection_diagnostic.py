"""Projection diagnostics for BUG-005: format-only control vs compact context.

The format-only helper must keep every frame, bar and summary while changing
only the representation, so a decision flip under it can never be explained by
missing context. The default review path must stay byte-identical in shape.
"""
import copy
import hashlib
import json
from datetime import UTC, datetime, timedelta

import pytest

from forex_ai.advisory.decision_provider import UniversalDecisionProvider
from forex_ai.journal.db import initialize
from forex_ai.market.decision_market_evidence import SCHEMA_VERSION
from forex_ai.market.strategy_conditions import (
    compact_condition_market,
    format_only_condition_market,
    review_conditions,
)
from scripts.check_advisory_prompt_budget import encode
from scripts.diagnose_condition_projection import run as run_projection_diagnostic

NOW = datetime(2026, 12, 3, 12, 0, tzinfo=UTC)
COLUMNS = ("closed_utc", "open", "high", "low", "close", "ema20", "ema50", "ema200")
SUMMARY = {
    "atr14": 2.31,
    "adx14": 27.4,
    "range_width_price": 4.4,
    "range_width_atr": 1.9,
    "ema50_slope_atr": 0.31,
    "chop_index": 55.25,
    "linreg_r2": 0.42,
    "linreg_slope": 0.015,
    "linreg_slope_atr": 0.24,
    "linreg_angle_atr_deg": 13.5,
    "kama": 101.2,
    "kama_direction": "UP",
    "micro_regime": {"label": "TREND_UP", "confidence": 0.6},
    "volume_source": "broker_ohlcv_tick_volume_proxy",
    "macro_event_status": "UNVERIFIED_IN_BAR_BUNDLE",
    "range_class": "DIRECTIONAL_OR_TRANSITION",
    "range_policy": "research-provisional-v2",
}


class Model(UniversalDecisionProvider):
    """Offline provider double: records the exact packet and instructions."""

    def __init__(self, choice: str = "BULLISH"):
        super().__init__(endpoint='https://fixture.invalid', api_key='fixture', model='d3:fixture')
        self.choice = choice
        self.packets: list[dict] = []
        self.prompts: list[dict] = []

    def decide_questions_with_meta(self, state: str = "", questions: dict | None = None, **kwargs):
        self.packets.append(json.loads(state))
        assert questions is not None
        self.prompts.append(questions)
        return ({"answers": {"signal": {"choice": self.choice, "confidence": .95}}},
                {"model": self.model, "input_tokens": len(state), "output_tokens": 4})


def _bars(minutes: int, drift: int = 0) -> list[dict]:
    return [{"closed_utc": (NOW - timedelta(minutes=minutes * (19 - i))).isoformat(),
             "open": 100 + i + drift, "high": 101 + i + drift, "low": 99 + i + drift,
             "close": 100.5 + i + drift, "ema20": 100.25 + i, "ema50": 99.5 + i,
             "ema200": 98.5 + i} for i in range(20)]


def _market(drift: int = 0) -> dict:
    frames = {name: {"status": "FRESH", "closed_utc": NOW.isoformat(),
                     "bars": _bars(minutes, drift), **SUMMARY}
              for name, minutes in (("M5", 5), ("M15", 15), ("H1", 60))}
    packet = {"schema_version": SCHEMA_VERSION, "symbol": "XAUUSDm",
              "timeframes": frames, "diagnostic_only": True}
    packet["fingerprint"] = hashlib.sha256(encode(packet)).hexdigest()
    return packet


def _evidence(market: dict) -> dict:
    return {"symbol": market["symbol"], "strategy_id": "fixture_m15", "side": "BUY",
            "timeframe": "M15", "match_ratio": .6,
            "checks": [{"id": str(index)} for index in range(5)],
            "evidence_fingerprint": "f" * 64, "eligible_for_d3": True}


def _corpus(count: int = 2) -> dict:
    return {"schema": "condition-budget-corpus-v1", "cases": [
        {"as_of": NOW.isoformat(), "evidence": _evidence(market := _market(drift=index)),
         "market": market} for index in range(count)]}


def test_format_only_keeps_every_field_and_candle_order():
    market = _market()
    packed = format_only_condition_market(market, "M15")
    assert packed["bar_columns"] == COLUMNS
    # Nothing outside "timeframes" is dropped either.
    assert packed["schema_version"] == market["schema_version"]
    assert packed["symbol"] == market["symbol"]
    assert packed["fingerprint"] == market["fingerprint"]
    assert packed["decision_timeframe"] == "M15"
    assert set(packed["timeframes"]) == set(market["timeframes"])
    for name, frame in market["timeframes"].items():
        projected = packed["timeframes"][name]
        assert set(projected) == set(frame)
        restored = [dict(zip(COLUMNS, row, strict=True)) for row in projected["bars"]]
        assert restored == frame["bars"]
        assert [row[0] for row in projected["bars"]] == [bar["closed_utc"] for bar in frame["bars"]]
        for key in set(frame) - {"bars"}:
            assert projected[key] == frame[key]


def test_format_only_does_not_drop_frames_or_bars():
    market = _market()
    packed = format_only_condition_market(market, "M15")
    assert {name: len(frame["bars"]) for name, frame in packed["timeframes"].items()} == {
        "M5": 20, "M15": 20, "H1": 20}
    for name, frame in market["timeframes"].items():
        restored = [dict(zip(COLUMNS, row, strict=True)) for row in packed["timeframes"][name]["bars"]]
        assert restored == frame["bars"]
    # Contrast: the compact projection is the one that ships fewer contextual bars.
    compact = compact_condition_market(market, "M15")
    assert len(compact["timeframes"]["H1"]["recent_bars"]) == 5
    assert len(packed["timeframes"]["H1"]["bars"]) == 20


def test_default_review_keeps_full_projection_and_packet_shape(tmp_path):
    db = tmp_path / "audit.db"
    initialize(db)
    market = _market()
    model = Model()
    result = review_conditions(db, evidence=_evidence(market), provider=model,
                               now_utc=NOW, context={"market_evidence": market})
    assert result["evaluation_policy"] == "continuous-d3-v3"
    assert result["status"] == "REVIEWED"
    packet = model.packets[0]
    assert packet["market_evidence"] == market
    assert set(packet) == {"symbol", "strategy_id", "side", "timeframe", "match_ratio",
                           "checks", "scope", "confirmation_floor",
                           "condition_fingerprint", "market_context", "market_evidence"}
    assert "bar_columns" not in json.dumps(packet)
    assert "bar_columns" not in model.prompts[0]["signal"]["instructions"]


def test_format_only_review_keeps_all_bars_and_its_own_policy(tmp_path):
    db = tmp_path / "audit.db"
    initialize(db)
    market = _market()
    model = Model()
    result = review_conditions(db, evidence=_evidence(market), provider=model,
                               now_utc=NOW, context={"market_evidence": market},
                               projection="format_only")
    assert result["evaluation_policy"] == "continuous-d3-v4-format-only"
    projected = model.packets[0]["market_evidence"]
    assert projected["bar_columns"] == list(COLUMNS)
    assert all(len(frame["bars"]) == 20 for frame in projected["timeframes"].values())
    assert "recent_bars" not in json.dumps(projected)


def test_legacy_compact_switch_still_selects_context5(tmp_path):
    db = tmp_path / "audit.db"
    initialize(db)
    market = _market()
    model = Model()
    result = review_conditions(db, evidence=_evidence(market), provider=model,
                               now_utc=NOW, context={"market_evidence": market},
                               compact_bars=True, projection="format_only")
    assert result["evaluation_policy"] == "continuous-d3-v4-compact-context5"
    projected = model.packets[0]["market_evidence"]
    assert len(projected["timeframes"]["H1"]["recent_bars"]) == 5
    assert "bars" not in projected["timeframes"]["H1"]
    assert "not a full sequence" in model.prompts[0]["signal"]["instructions"]


def test_unsupported_bar_schema_still_raises(tmp_path):
    market = _market()
    unsupported = copy.deepcopy(market)
    unsupported["timeframes"]["M15"]["bars"][0]["volume"] = 1
    with pytest.raises(ValueError, match="CONDITION_BAR_SCHEMA_UNSUPPORTED"):
        format_only_condition_market(unsupported, "M15")
    with pytest.raises(ValueError, match="CONDITION_BAR_SCHEMA_UNSUPPORTED"):
        compact_condition_market(unsupported, "M15")
    db = tmp_path / "audit.db"
    initialize(db)
    with pytest.raises(ValueError, match="CONDITION_BAR_SCHEMA_UNSUPPORTED"):
        review_conditions(db, evidence=_evidence(market), provider=Model(), now_utc=NOW,
                          context={"market_evidence": unsupported}, projection="format_only")
    with pytest.raises(ValueError, match="CONDITION_PROJECTION_UNSUPPORTED"):
        review_conditions(db, evidence=_evidence(market), provider=Model(), now_utc=NOW,
                          context={"market_evidence": market}, projection="minified")


def test_failed_projections_not_counted_as_agreement_and_cli_exits_nonzero(tmp_path, monkeypatch):
    import sys

    from scripts import diagnose_condition_projection as diagnostic

    model = Model(choice='INVALID')
    corpus = tmp_path / 'cases.json'
    receipt = tmp_path / 'receipt.json'
    corpus.write_bytes(encode(_corpus(1)))
    monkeypatch.setattr(diagnostic.UniversalDecisionProvider, 'from_environment', lambda: model)
    monkeypatch.setattr(sys, 'argv', ['diagnose', '--limit', '1', '--corpus', str(corpus), '--json-out', str(receipt)])
    assert diagnostic.main() == 2
    result = json.loads(receipt.read_bytes())
    assert not result['reviewed_all']
    assert list(result['agreement'].values()) == [0, 0]
    assert list(result['same_failure'].values()) == [1, 1]


def test_projection_diagnostic_reports_tokens_and_agreement():
    corpus = _corpus(2)
    model = Model()
    result = run_projection_diagnostic(corpus, model, limit=2)
    assert result["sample_count"] == 2
    assert result["reviewed_all"] is True
    assert result["agreement"] == {"full_vs_format_only": 2, "full_vs_compact_context5": 2}
    assert {item[projection]["evaluation_policy"] for item in result["results"]
            for projection in result["projections"]} == {
        "continuous-d3-v3", "continuous-d3-v4-format-only", "continuous-d3-v4-compact-context5"}
    row = result["rows"][0]
    assert row["choice_full"] == row["choice_format_only"] == row["choice_compact_context5"] == "BULLISH"
    assert row["input_tokens_full"] > 0
    # Format-only carries every bar, so it must cost more than the compact variant.
    assert row["input_tokens_format_only"] > row["input_tokens_compact_context5"]
