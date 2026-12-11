"""Regression tests for v0.3.10 fixes (H1 OHLC AI analysis, conn.mt5 Algo Trading)."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

from forex_ai.dashboard import setup_v2
from forex_ai.journal.db import initialize
from forex_ai.market import h1_vision

UTC = timezone.utc


def test_h1_vision_openai_ohlc_from_env_and_analyze(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("FOREX_AI_H1_VISION_ENDPOINT", "https://router.truongcongdinh.org/v1")
    monkeypatch.setenv("FOREX_AI_H1_VISION_MODEL", "ocg/deepseek-v4.1-flash")
    monkeypatch.setenv("FOREX_AI_H1_VISION_API_KEY", "sk-test-token")
    monkeypatch.delenv("FOREX_AI_H1_VISION_ALLOWED_HOSTS", raising=False)
    monkeypatch.delenv("FOREX_AI_H1_VISION_TRANSPORT", raising=False)
    monkeypatch.delenv("FOREX_AI_H1_VISION_MAX_TOKENS", raising=False)

    vision = h1_vision.OllamaVision.from_environment()
    assert vision.transport == "openai_ohlc"
    assert vision.endpoint == "https://router.truongcongdinh.org/v1/chat/completions"

    captured = {}

    class _Resp:
        content = b"{}"

        def raise_for_status(self):
            return None

        def json(self):
            return {
                "choices": [
                    {
                        "message": {
                            "content": '```json\n{"trend":"UPTREND","confidence":0.82,"description":"Higher highs and higher lows in recent H1 OHLC."}\n```'
                        }
                    }
                ]
            }

    class _Client:
        def __init__(self, *a, **kw):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def post(self, url, *, headers=None, json=None):
            captured["url"] = url
            captured["headers"] = headers
            captured["json"] = json
            return _Resp()

    monkeypatch.setattr(h1_vision.httpx, "Client", _Client)
    db = tmp_path / "forex.db"
    initialize(db)
    now = datetime(2026, 12, 6, 9, 0, tzinfo=UTC)
    bars = [
        {
            "time": int((now - timedelta(hours=45 - i)).timestamp()),
            "open": 2600.0 + i,
            "high": 2605.0 + i,
            "low": 2598.0 + i,
            "close": 2603.0 + i,
            "tick_volume": 100,
        }
        for i in range(45)
    ]
    out = h1_vision.analyze_h1(db, symbol="XAUUSDm", raw_h1=bars, vision=vision, d3=None, now_utc=now)
    assert out["status"] == "VISION_REVIEWED_D3_UNAVAILABLE"
    assert out["vision"]["trend"] == "UPTREND"
    assert out["vision"]["confidence"] == 0.82
    assert captured["url"] == "https://router.truongcongdinh.org/v1/chat/completions"
    assert captured["headers"]["Authorization"] == "Bearer sk-test-token"
    assert "max_tokens" not in captured["json"]


def test_h1_vision_openai_ohlc_forwards_max_tokens_and_handles_large_reasoning(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("FOREX_AI_H1_VISION_ENDPOINT", "https://router.truongcongdinh.org/v1")
    monkeypatch.setenv("FOREX_AI_H1_VISION_MODEL", "ocg/deepseek-v4.1-flash")
    monkeypatch.setenv("FOREX_AI_H1_VISION_API_KEY", "sk-test-token")
    monkeypatch.setenv("FOREX_AI_H1_VISION_MAX_TOKENS", "1000000")
    monkeypatch.delenv("FOREX_AI_H1_VISION_ALLOWED_HOSTS", raising=False)
    monkeypatch.delenv("FOREX_AI_H1_VISION_TRANSPORT", raising=False)

    vision = h1_vision.OllamaVision.from_environment()
    assert vision.max_tokens == 1_000_000

    captured = {}
    large_reasoning = "step " * 30_000  # >150KB reasoning_content alongside final JSON

    class _Resp:
        content = b"x" * 200_000

        def raise_for_status(self):
            return None

        def json(self):
            return {
                "choices": [
                    {
                        "message": {
                            "reasoning_content": large_reasoning,
                            "content": '{"trend":"SIDEWAY","confidence":0.65,"description":"Range bound H1 candles."}',
                        }
                    }
                ]
            }

    class _Client:
        def __init__(self, *a, **kw):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def post(self, url, *, headers=None, json=None):
            captured["json"] = json
            return _Resp()

    monkeypatch.setattr(h1_vision.httpx, "Client", _Client)
    db = tmp_path / "forex.db"
    initialize(db)
    now = datetime(2026, 12, 6, 9, 0, tzinfo=UTC)
    bars = [
        {
            "time": int((now - timedelta(hours=45 - i)).timestamp()),
            "open": 2600.0,
            "high": 2605.0,
            "low": 2598.0,
            "close": 2601.0,
            "tick_volume": 100,
        }
        for i in range(45)
    ]
    out = h1_vision.analyze_h1(db, symbol="BTCUSDm", raw_h1=bars, vision=vision, d3=None, now_utc=now)
    assert out["status"] == "VISION_REVIEWED_D3_UNAVAILABLE"
    assert out["vision"]["trend"] == "SIDEWAY"
    assert out["vision"]["confidence"] == 0.65
    assert captured["json"]["max_tokens"] == 1_000_000


def test_read_terminal_trade_allowed_supports_mt5client_mt5_attr():
    fake_client = SimpleNamespace(mt5=SimpleNamespace(terminal_info=lambda: SimpleNamespace(trade_allowed=True)))
    assert setup_v2._read_terminal_trade_allowed(fake_client) is True
    fake_off = SimpleNamespace(mt5=SimpleNamespace(terminal_info=lambda: SimpleNamespace(trade_allowed=False)))
    assert setup_v2._read_terminal_trade_allowed(fake_off) is False
