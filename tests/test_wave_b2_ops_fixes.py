"""Regression tests for Wave B2 P1 ops/gateway fixes."""
from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import MagicMock

import pytest

import scripts.lan_gateway as lan_gateway
from forex_ai.dashboard.strategy_ranking import read_strategy_ranking
from forex_ai.journal.db import initialize
from forex_ai.macro.economic_calendar import evaluate_event, ingest_daily_calendar
from forex_ai.notifications.bot_api import SECRET_MASK, send_bot_message

UTC = timezone.utc
REPO_ROOT = Path(__file__).resolve().parent.parent


def test_send_bot_message_secret_mask_falls_back_to_saved_token(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    monkeypatch.delenv("TELEGRAM_BOT_CHAT_ID", raising=False)
    monkeypatch.delenv("TELEGRAM_NOTIFY_USER_ID", raising=False)

    saved_token = "123456:AASavedBotToken"
    (tmp_path / "telegram.env").write_text(
        f"TELEGRAM_BOT_TOKEN={saved_token}\nTELEGRAM_BOT_CHAT_ID=987654\n",
        encoding="utf-8",
    )

    seen_urls: list[str] = []

    def fake_post(url: str, body: bytes, timeout: float) -> tuple[int, bytes]:
        seen_urls.append(url)
        return 200, b'{"ok": true, "result": {"message_id": 7}}'

    for override in (SECRET_MASK, "***", "", None):
        res = send_bot_message(
            "hello",
            config_dir=tmp_path,
            post_fn=fake_post,
            bot_token_override=override,
        )
        assert res.delivered is True
        assert res.status == "DELIVERED"

    assert len(seen_urls) == 4
    for url in seen_urls:
        assert f"/bot{saved_token}/sendMessage" in url
        assert SECRET_MASK not in url
        assert "/bot***/" not in url


def test_lan_gateway_allows_observation_health() -> None:
    assert "/api/observation-health" in lan_gateway.READ_API
    assert lan_gateway.allowed_route("GET", "/api/observation-health") is True


def test_systemd_units_wave_b2_settings() -> None:
    notifier_unit = (REPO_ROOT / "deploy" / "forex-ai-telegram-notifier.service").read_text(encoding="utf-8")
    rw_lines = [line for line in notifier_unit.splitlines() if line.startswith("ReadWritePaths=")]
    assert len(rw_lines) == 1
    assert "%h/.local/share/forex-ai" in rw_lines[0]
    assert "%h/.config/forex-ai" in rw_lines[0]

    calendar_unit = (REPO_ROOT / "deploy" / "forex-ai-economic-calendar.service").read_text(encoding="utf-8")
    assert "TimeoutSec=180" in calendar_unit


def test_economic_calendar_skips_d3_on_low_or_irrelevant_currency(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    provider = MagicMock()
    provider.fingerprint = "mock_d3_fp"
    provider.decide_questions.return_value = {
        "answers": {
            "is_critical": {"type": "choice", "choice": "YES"},
            "affected_assets": {"type": "choice", "choice": "GOLD_AND_BTC"},
        }
    }

    dt = datetime(2026, 12, 8, 13, 30, tzinfo=UTC)

    # Direct evaluate_event: LOW USD and HIGH NZD must skip D3
    res_low = evaluate_event("Minor Fed Remarks", "USD", dt, provider, reported_impact="Low")
    assert res_low["is_critical"] is False
    assert provider.decide_questions.call_count == 0

    res_nzd = evaluate_event("RBNZ Rate Decision", "NZD", dt, provider, reported_impact="High")
    assert res_nzd["status"] == "FALLBACK_HEURISTIC"
    assert provider.decide_questions.call_count == 0

    # Direct evaluate_event: HIGH USD must call D3
    res_usd = evaluate_event("US CPI YoY", "USD", dt, provider, reported_impact="High")
    assert res_usd["is_critical"] is True
    assert res_usd["status"] == "REVIEWED"
    assert provider.decide_questions.call_count == 1

    # ingest_daily_calendar: only HIGH/MEDIUM + relevant currency invoke D3
    provider.decide_questions.reset_mock()
    db_path = tmp_path / "calendar.db"
    initialize(db_path)
    events = [
        {
            "name": "USD Minor Auction",
            "currency": "USD",
            "starts_at_utc": "2026-12-08T11:00:00+00:00",
            "reported_impact": "Low",
        },
        {
            "name": "NZD GDP QoQ",
            "currency": "NZD",
            "starts_at_utc": "2026-12-08T12:00:00+00:00",
            "reported_impact": "High",
        },
        {
            "name": "US Non-Farm Payrolls",
            "currency": "USD",
            "starts_at_utc": "2026-12-08T13:30:00+00:00",
            "reported_impact": "High",
        },
        {
            "name": "EUR ZEW Economic Sentiment",
            "currency": "EUR",
            "starts_at_utc": "2026-12-08T14:00:00+00:00",
            "reported_impact": "Medium",
        },
    ]
    monkeypatch.setattr("forex_ai.macro.economic_calendar.fetch_daily_calendar", lambda _: events)
    payload = ingest_daily_calendar(db_path, dt, provider=provider)
    assert payload["total_events"] == 4
    assert provider.decide_questions.call_count == 2


def test_strategy_ranking_cache_hit_uses_read_only_without_write_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = tmp_path / "ranking.db"
    initialize(db)
    now = datetime(2026, 12, 8, 12, 0, tzinfo=UTC)
    account = {"login": 101, "server": "Broker-A", "currency": "USD"}

    # Warm cache (miss -> writes snapshot)
    first = read_strategy_ranking(db, now=now, account=account)

    # Track sqlite3.connect calls and hold a concurrent write lock on another connection
    connect_calls: list[tuple[str, bool]] = []
    real_connect = sqlite3.connect

    def tracked_connect(database, *args, **kwargs):
        connect_calls.append((str(database), bool(kwargs.get("uri", False))))
        return real_connect(database, *args, **kwargs)

    monkeypatch.setattr("forex_ai.dashboard.strategy_ranking.sqlite3.connect", tracked_connect)

    writer = real_connect(db, timeout=0.1, isolation_level=None)
    try:
        writer.execute("BEGIN IMMEDIATE")
        second = read_strategy_ranking(db, now=now, account=account)
        writer.rollback()
    finally:
        writer.close()

    assert second == first
    assert len(connect_calls) == 1
    assert connect_calls[0][1] is True
    assert "mode=ro" in connect_calls[0][0]
