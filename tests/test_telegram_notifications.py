"""Tests for Forex-AI Telegram Notification Subsystem.
Wing: ops | Topic: notifications | Updated: 2026-12-16 21:45
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from telethon import errors

from forex_ai.notifications.spooler import TelegramSpooler
from forex_ai.notifications.telethon_client import (
    TelegramConfig,
    TelethonNotifier,
    _parse_entity_id,
    load_telegram_config,
)
from forex_ai.notifications.templates import (
    format_level_milestone,
    format_order_close,
    format_order_entry,
    format_strategy_ranking,
    format_weekly_report,
)
from forex_ai.notifications.worker import NotificationWorker

# ============================================================================
# 1. TEMPLATES TESTS
# ============================================================================

def test_format_order_entry_buy() -> None:
    msg = format_order_entry(
        strategy_name="Supertrend_M15",
        symbol="EURUSD",
        side="BUY",
        entry_price=1.08500,
        stop_loss=1.08200,
        take_profit=1.09100,
        lots=0.15,
        risk_usd=45.00,
        risk_pct=0.90,
        level=1,
        timestamp="2026-11-17 12:00:00 UTC",
        extra_notes="Breakout confirmation",
    )
    assert "LỆNH VÀO MỚI [ORDER ENTRY]" in msg
    assert "Supertrend_M15" in msg
    assert "EURUSD" in msg
    assert "🟢" in msg
    assert "BUY" in msg
    assert "1.08500" in msg
    assert "1.08200" in msg
    assert "1.09100" in msg
    assert "0.15" in msg
    assert "$45.00" in msg
    assert "0.90%" in msg
    assert "Breakout confirmation" in msg


def test_format_order_entry_sell() -> None:
    msg = format_order_entry(
        strategy_name="SMC_Pro_FVG",
        symbol="XAUUSD",
        side="SELL",
        entry_price=2650.00,
        stop_loss=2660.00,
        take_profit=2630.00,
        lots=0.05,
        risk_usd=50.00,
        risk_pct=1.00,
    )
    assert "🔴" in msg
    assert "SELL" in msg
    assert "XAUUSD" in msg


def test_format_order_close_profit() -> None:
    msg = format_order_close(
        strategy_name="Supertrend_Stochastic",
        symbol="XAUUSD",
        side="BUY",
        entry_price=2640.00,
        close_price=2660.00,
        net_pnl_usd=200.00,
        net_pnl_r=2.00,
        close_reason="Take Profit (TP)",
        holding_duration="2h 45m",
        current_equity=10200.00,
        timestamp="2026-11-17 14:00:00 UTC",
    )
    assert "ĐÓNG LỆNH [ORDER CLOSED]" in msg
    assert "🟢" in msg
    assert "+$200.00" in msg
    assert "+2.00R" in msg
    assert "Take Profit (TP)" in msg
    assert "2h 45m" in msg
    assert "$10,200.00" in msg


def test_format_order_close_loss() -> None:
    msg = format_order_close(
        strategy_name="Keylevel_Breakout",
        symbol="EURUSD",
        side="SELL",
        close_price=1.09000,
        net_pnl_usd=-75.50,
        net_pnl_r=-1.00,
        close_reason="Stop Loss (SL)",
        holding_duration="45m",
        current_equity=9924.50,
    )
    assert "🔴" in msg
    assert "-$75.50" in msg
    assert "-1.00R" in msg
    assert "Stop Loss (SL)" in msg


def test_format_order_close_escapes_html_in_payload_fields() -> None:
    msg = format_order_close(
        strategy_name="S1", symbol="EURUSD", side="<tag>", close_price=1.09,
        net_pnl_usd=5.0, net_pnl_r=1.0, close_reason="<b> & rule", holding_duration="<1m",
    )

    assert "&lt;TAG&gt;" in msg
    assert "<code>&lt;b&gt; &amp; rule</code>" in msg
    assert "<code>&lt;1m</code>" in msg


def test_format_level_milestone_upgrade() -> None:
    msg = format_level_milestone(
        old_level=1,
        new_level=2,
        v0_capital=5000.00,
        current_equity=6850.00,
        growth_pct=37.00,
        new_risk_pct=1.25,
        next_threshold_equity=8000.00,
        in_drawdown_mode=False,
    )
    assert "🚀" in msg
    assert "NÂNG CẤP ĐỘ VỐN [LEVEL UP]" in msg
    assert "Level 1" in msg
    assert "Level 2" in msg
    assert "$5,000.00" in msg
    assert "$6,850.00" in msg
    assert "+37.00%" in msg
    assert "1.25% / lệnh" in msg
    assert "$8,000.00" in msg
    assert "Drawdown Protection" not in msg


def test_format_level_milestone_downgrade_drawdown() -> None:
    msg = format_level_milestone(
        old_level=2,
        new_level=1,
        v0_capital=5000.00,
        current_equity=5200.00,
        growth_pct=4.00,
        new_risk_pct=0.75,
        in_drawdown_mode=True,
    )
    assert "⚠️" in msg
    assert "HẠ CẤP ĐỘ VỐN [LEVEL DOWN]" in msg
    assert "Drawdown Protection" in msg


def test_format_strategy_ranking() -> None:
    rankings = [
        {"strategy_name": "Supertrend", "pnl_usd": 300.0, "winrate_pct": 70.0, "profit_factor": 2.1, "total_trades": 10},
        {"strategy_name": "SMC", "pnl_usd": 150.0, "winrate_pct": 60.0, "profit_factor": 1.7, "total_trades": 5},
    ]
    msg = format_strategy_ranking(rankings, period="Tuần")
    assert "BẢNG XẾP HẠNG CHIẾN LƯỢC [TUẦN]" in msg
    assert "🥇" in msg
    assert "Supertrend" in msg
    assert "+$300.00" in msg
    assert "🥈" in msg
    assert "SMC" in msg


def test_format_strategy_ranking_empty() -> None:
    msg = format_strategy_ranking([], period="Tháng")
    assert "BẢNG XẾP HẠNG CHIẾN LƯỢC [THÁNG]" in msg
    assert "Chưa có dữ liệu giao dịch" in msg


def test_format_weekly_report() -> None:
    msg_flat = format_weekly_report(
        start_equity=8000.00,
        end_equity=8800.00,
        weekly_pnl_usd=800.00,
        weekly_pnl_pct=10.00,
        total_trades=20,
        winrate_pct=65.0,
        profit_factor=2.05,
        max_drawdown_pct=2.10,
        open_orders_count=0,
        week_label="Tuần 46",
    )
    assert "BÁO CÁO TỔNG KẾT TUẦN Tuần 46" in msg_flat
    assert "🟢" in msg_flat
    assert "+$800.00" in msg_flat
    assert "+10.00%" in msg_flat
    assert "✅" in msg_flat
    assert "ĐÃ ĐÓNG TẤT CẢ (FLAT)" in msg_flat

    msg_open = format_weekly_report(
        start_equity=8000.00,
        end_equity=7900.00,
        weekly_pnl_usd=-100.00,
        weekly_pnl_pct=-1.25,
        total_trades=10,
        winrate_pct=40.0,
        profit_factor=0.85,
        max_drawdown_pct=3.50,
        open_orders_count=2,
    )
    assert "🔴" in msg_open
    assert "-$100.00" in msg_open
    assert "⚠️" in msg_open
    assert "CÒN 2 LỆNH MỞ" in msg_open


# ============================================================================
# 2. CONFIG LOADER TESTS
# ============================================================================

def test_parse_entity_id() -> None:
    assert _parse_entity_id(123456) == 123456
    assert _parse_entity_id("123456") == 123456
    assert _parse_entity_id("-100123456789") == -100123456789
    assert _parse_entity_id("@trader_bot") == "@trader_bot"
    assert _parse_entity_id(None) is None
    assert _parse_entity_id("") is None


def test_telegram_config_validation() -> None:
    with pytest.raises(ValueError, match="Invalid TELEGRAM_API_ID"):
        TelegramConfig(api_id=0, api_hash="valid_hash", notify_user_id=123)

    with pytest.raises(ValueError, match="TELEGRAM_API_HASH cannot be empty"):
        TelegramConfig(api_id=1234, api_hash="", notify_user_id=123)

    with pytest.raises(ValueError, match="TELEGRAM_NOTIFY_USER_ID cannot be empty"):
        TelegramConfig(api_id=1234, api_hash="hash", notify_user_id="")


def test_load_telegram_config_from_env_file(tmp_path: Path) -> None:
    env_file = tmp_path / "telegram.env"
    env_file.write_text(
        """
        # Telegram Bot configuration
        TELEGRAM_API_ID=987654
        TELEGRAM_API_HASH='mocked_hash_secret'
        TELEGRAM_NOTIFY_USER_ID=11223344
        TELEGRAM_NOTIFY_CHANNEL_ID=-100998877
        TELEGRAM_RATE_LIMIT_SECONDS=0.25
        TELEGRAM_MAX_RETRIES=4
        """,
        encoding="utf-8",
    )

    with patch.dict("os.environ", {}, clear=True):
        cfg = load_telegram_config(env_path=env_file)
        assert cfg.api_id == 987654
        assert cfg.api_hash == "mocked_hash_secret"
        assert cfg.notify_user_id == 11223344
        assert cfg.notify_channel_id == -100998877
        assert cfg.rate_limit_seconds == 0.25
        assert cfg.max_retries == 4


def test_load_telegram_config_missing_raises() -> None:
    with (
        patch.dict("os.environ", {}, clear=True),
        pytest.raises(ValueError, match="Missing required TELEGRAM_API_ID"),
    ):
        load_telegram_config(env_path=Path("non_existent_env_file.env"), auto_create_template=False)


def test_optional_owner_recipients_do_not_require_windows_home(tmp_path: Path) -> None:
    # Windows Path.home() can fail when a deliberately isolated test clears
    # USERPROFILE/HOMEDRIVE/HOMEPATH. The explicit Telegram env remains valid.
    env_file = tmp_path / "telegram.env"
    env_file.write_text(
        "TELEGRAM_API_ID=987654\n"
        "TELEGRAM_API_HASH=synthetic-test-only\n"
        "TELEGRAM_NOTIFY_USER_ID=11223344\n",
        encoding="utf-8",
    )
    with (
        patch.dict("os.environ", {}, clear=True),
        patch("forex_ai.config.Path.home",
              side_effect=RuntimeError("Could not determine home directory.")),
    ):
        cfg = load_telegram_config(env_path=env_file)
        assert cfg.api_id == 987654
        assert cfg.notify_user_id == 11223344

        # Absence of all required credentials must retain its real error.
        with pytest.raises(ValueError, match="Missing required TELEGRAM_API_ID"):
            load_telegram_config(
                env_path=tmp_path / "missing-telegram.env",
                auto_create_template=False,
            )


def test_ensure_telegram_env_template_creates_file_cross_platform(tmp_path: Path) -> None:
    from forex_ai.notifications import ensure_telegram_env_template

    target = tmp_path / "sub" / "telegram.env"
    assert not target.exists()
    created = ensure_telegram_env_template(target)
    assert created == target
    assert target.is_file()
    content = target.read_text(encoding="utf-8")
    assert "TELEGRAM_API_ID=" in content
    assert "TELEGRAM_NOTIFY_USER_ID=" in content
    # Idempotent: second call does not overwrite or fail
    ensure_telegram_env_template(target)
    assert target.read_text(encoding="utf-8") == content


# ============================================================================
# 3. SPOOLER TESTS (ATOMIC WRITES & PAYLOADS)
# ============================================================================

def test_spooler_atomic_write(tmp_path: Path) -> None:
    spooler = TelegramSpooler(spool_dir=tmp_path)
    file_path = spooler.enqueue(
        event_type="test_event",
        data={"key": "value", "num": 42},
        target_chat_id=999,
        priority=3,
    )

    assert file_path.is_file()
    assert file_path.suffix == ".json"
    assert "_03_test_event_" in file_path.name
    # Verify no dangling .tmp file left
    assert not (tmp_path / f"{file_path.name}.tmp").exists()

    content = json.loads(file_path.read_text(encoding="utf-8"))
    assert content["event_type"] == "test_event"
    assert content["data"] == {"key": "value", "num": 42}
    assert content["target_chat_id"] == 999
    assert content["priority"] == 3
    assert "created_at" in content


def test_spooler_convenience_methods(tmp_path: Path) -> None:
    spooler = TelegramSpooler(spool_dir=tmp_path)

    f1 = spooler.spool_order_entry("StratA", "EURUSD", "BUY", 1.08, 1.075, 1.09, 0.1, 50, 1.0)
    assert f1.exists()

    f2 = spooler.spool_order_close("StratA", "EURUSD", "BUY", 1.09, 100.0, 2.0, "TP")
    assert f2.exists()

    f3 = spooler.spool_level_milestone(1, 2, 5000, 6800, 36.0, 1.25)
    assert f3.exists()

    f4 = spooler.spool_strategy_ranking([{"strategy_name": "S1"}])
    assert f4.exists()

    f5 = spooler.spool_weekly_report(5000, 5500, 500, 10.0, 10, 60.0, 2.0, 1.5)
    assert f5.exists()

    f6 = spooler.spool_custom("Custom Alert Message")
    assert f6.exists()

    json_files = list(tmp_path.glob("*.json"))
    assert len(json_files) == 6


# ============================================================================
# 4. TELETHON NOTIFIER TESTS (RESILIENCE, THROTTLING, RETRY)
# ============================================================================

@pytest.mark.anyio
async def test_notifier_send_success() -> None:
    mock_client = MagicMock()
    mock_client.connect = AsyncMock(return_value=True)
    mock_client.is_user_authorized = AsyncMock(return_value=True)
    mock_client.send_message = AsyncMock(return_value=MagicMock())
    mock_client.disconnect = AsyncMock()

    cfg = TelegramConfig(
        api_id=123,
        api_hash="hash",
        notify_user_id=111,
        rate_limit_seconds=0.01,
    )
    notifier = TelethonNotifier(cfg, client=mock_client)

    ok = await notifier.send_message("Hello Telegram")
    assert ok is True
    mock_client.send_message.assert_awaited_once_with(111, "Hello Telegram", parse_mode="html")

    await notifier.disconnect()
    mock_client.disconnect.assert_awaited_once()


@pytest.mark.anyio
async def test_notifier_empty_text_failsafe() -> None:
    mock_client = MagicMock()
    mock_client.send_message = AsyncMock()
    cfg = TelegramConfig(api_id=123, api_hash="hash", notify_user_id=111)
    notifier = TelethonNotifier(cfg, client=mock_client)

    assert await notifier.send_message("") is False
    assert await notifier.send_message("   ") is False
    mock_client.send_message.assert_not_called()


@pytest.mark.anyio
async def test_notifier_retry_on_flood_wait() -> None:
    mock_client = MagicMock()
    mock_client.connect = AsyncMock(return_value=True)
    mock_client.is_user_authorized = AsyncMock(return_value=True)

    flood_err = errors.FloodWaitError(request=None)
    flood_err.seconds = 0  # 0 second sleep for fast test

    # First attempt raises FloodWait, second attempt succeeds
    mock_client.send_message = AsyncMock(side_effect=[flood_err, MagicMock()])

    cfg = TelegramConfig(
        api_id=123,
        api_hash="hash",
        notify_user_id=111,
        rate_limit_seconds=0.0,
    )
    notifier = TelethonNotifier(cfg, client=mock_client)

    ok = await notifier.send_message("Test message")
    assert ok is True
    assert mock_client.send_message.await_count == 2


@pytest.mark.anyio
async def test_notifier_retry_and_eventual_fail() -> None:
    mock_client = MagicMock()
    mock_client.connect = AsyncMock(return_value=True)
    mock_client.is_user_authorized = AsyncMock(return_value=True)
    mock_client.send_message = AsyncMock(side_effect=ConnectionError("Network down"))

    cfg = TelegramConfig(
        api_id=123,
        api_hash="hash",
        notify_user_id=111,
        rate_limit_seconds=0.0,
        max_retries=2,
        retry_backoff=0.01,
    )
    notifier = TelethonNotifier(cfg, client=mock_client)

    # Fail-closed: does not raise unhandled exception, returns False safely
    ok = await notifier.send_message("Test message")
    assert ok is False
    assert mock_client.send_message.await_count == 2


@pytest.mark.anyio
async def test_notifier_send_to_all() -> None:
    mock_client = MagicMock()
    mock_client.connect = AsyncMock(return_value=True)
    mock_client.is_user_authorized = AsyncMock(return_value=True)
    mock_client.send_message = AsyncMock(return_value=MagicMock())

    cfg = TelegramConfig(
        api_id=123,
        api_hash="hash",
        notify_user_id=111,
        notify_channel_id=-100999,
        rate_limit_seconds=0.0,
    )
    notifier = TelethonNotifier(cfg, client=mock_client)

    res = await notifier.send_to_all("Broadcast Message")
    assert res == {"111": True, "-100999": True}
    assert mock_client.send_message.await_count == 2


# ============================================================================
# 5. NOTIFICATION WORKER TESTS (DEQUEUE, DISPATCH, ARCHIVE, FAILOVER)
# ============================================================================

@pytest.mark.anyio
async def test_worker_process_one_success_archive(tmp_path: Path) -> None:
    spool_dir = tmp_path / "spool"
    spooler = TelegramSpooler(spool_dir=spool_dir)
    file_path = spooler.spool_order_entry(
        strategy_name="Strat1",
        symbol="XAUUSD",
        side="BUY",
        entry_price=2600.0,
        stop_loss=2590.0,
        take_profit=2620.0,
        lots=0.1,
        risk_usd=100.0,
        risk_pct=1.0,
    )

    mock_client = MagicMock()
    mock_client.connect = AsyncMock(return_value=True)
    mock_client.is_user_authorized = AsyncMock(return_value=True)
    mock_client.send_message = AsyncMock(return_value=MagicMock())

    cfg = TelegramConfig(api_id=123, api_hash="hash", notify_user_id=777)
    notifier = TelethonNotifier(cfg, client=mock_client)

    worker = NotificationWorker(
        notifier=notifier,
        spool_dir=spool_dir,
        keep_archive=True,
    )

    handled = await worker.process_one(file_path)
    assert handled is True
    # Original file moved from spool to archive
    assert not file_path.exists()
    archive_file = worker.archive_dir / file_path.name
    assert archive_file.is_file()
    mock_client.send_message.assert_awaited_once()


@pytest.mark.anyio
async def test_worker_unsupported_event_sends_safe_notice(tmp_path: Path) -> None:
    spool_file = tmp_path / "unsupported.json"
    spool_file.write_text(
        json.dumps({"event_type": "future<event>", "data": {"error": "private diagnostic"}, "target_chat_id": 99}),
        encoding="utf-8",
    )
    notifier = MagicMock(send_message=AsyncMock(return_value=True))
    worker = NotificationWorker(notifier, spool_dir=tmp_path)

    assert await worker.process_one(spool_file)

    assert (worker.archive_dir / spool_file.name).is_file()
    notifier.send_message.assert_awaited_once_with(
        text="⚠️ Loại thông báo này chưa được hỗ trợ.\nMã lỗi: <code>NOTIFICATION_EVENT_UNSUPPORTED</code>",
        parse_mode="html",
        chat_id=99,
    )


@pytest.mark.anyio
async def test_worker_corrupt_json_moves_to_failed(tmp_path: Path) -> None:
    spool_dir = tmp_path / "spool"
    spool_dir.mkdir(parents=True)
    corrupt_file = spool_dir / "1000_10_corrupt_abc.json"
    corrupt_file.write_text("{corrupt: json content", encoding="utf-8")

    mock_client = MagicMock()
    cfg = TelegramConfig(api_id=123, api_hash="hash", notify_user_id=777)
    notifier = TelethonNotifier(cfg, client=mock_client)

    worker = NotificationWorker(
        notifier=notifier,
        spool_dir=spool_dir,
    )

    handled = await worker.process_one(corrupt_file)
    assert handled is False
    assert not corrupt_file.exists()
    assert (worker.failed_dir / corrupt_file.name).is_file()
    mock_client.send_message.assert_not_called()


@pytest.mark.anyio
async def test_worker_process_spool_once_batch(tmp_path: Path) -> None:
    spool_dir = tmp_path / "spool"
    spooler = TelegramSpooler(spool_dir=spool_dir)

    spooler.spool_custom("**Msg 1**", parse_mode="md")
    spooler.spool_custom("Msg 2")
    spooler.spool_custom("Msg 3")

    mock_client = MagicMock()
    mock_client.connect = AsyncMock(return_value=True)
    mock_client.is_user_authorized = AsyncMock(return_value=True)
    mock_client.send_message = AsyncMock(return_value=MagicMock())

    cfg = TelegramConfig(api_id=123, api_hash="hash", notify_user_id=777)
    notifier = TelethonNotifier(cfg, client=mock_client)

    worker = NotificationWorker(notifier=notifier, spool_dir=spool_dir)

    count = await worker.process_spool_once(limit=10)
    assert count == 3
    assert mock_client.send_message.await_count == 3
    mock_client.send_message.assert_any_await(777, "**Msg 1**", parse_mode="md")
    # All files archived
    assert len(list(spool_dir.glob("*.json"))) == 0


@pytest.mark.anyio
async def test_worker_daemon_shutdown(tmp_path: Path) -> None:
    spool_dir = tmp_path / "spool"
    mock_client = MagicMock()
    mock_client.connect = AsyncMock(return_value=True)
    mock_client.is_user_authorized = AsyncMock(return_value=True)
    mock_client.disconnect = AsyncMock()

    cfg = TelegramConfig(api_id=123, api_hash="hash", notify_user_id=777)
    notifier = TelethonNotifier(cfg, client=mock_client)
    worker = NotificationWorker(notifier=notifier, spool_dir=spool_dir)

    stop_event = asyncio.Event()

    async def _stopper():
        await asyncio.sleep(0.05)
        stop_event.set()

    stopper_task = asyncio.create_task(_stopper())
    await worker.run_daemon(poll_interval=0.01, stop_event=stop_event)
    await stopper_task

    mock_client.connect.assert_awaited_once()
    mock_client.disconnect.assert_awaited_once()


def test_default_spool_dir_is_absolute_and_cwd_independent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from forex_ai.notifications.spooler import DEFAULT_SPOOL_DIR

    monkeypatch.delenv("FOREX_AI_SPOOL_DIR", raising=False)
    monkeypatch.setattr("pathlib.Path.mkdir", lambda self, *a, **kw: None)
    assert DEFAULT_SPOOL_DIR.is_absolute()
    monkeypatch.chdir(tmp_path)
    spooler = TelegramSpooler()
    worker = NotificationWorker(notifier=MagicMock())
    assert spooler.spool_dir == DEFAULT_SPOOL_DIR.expanduser().resolve()
    assert worker.spool_dir == spooler.spool_dir


def _write_custom_spool_file(
    spool_dir: Path,
    *,
    name: str,
    message: str,
    priority: int,
    timestamp_ns: int,
) -> Path:
    path = spool_dir / name
    path.write_text(
        json.dumps(
            {
                "event_type": "custom",
                "data": {"message": message},
                "priority": priority,
                "created_at": "2026-12-16T00:00:00+00:00",
            }
        ),
        encoding="utf-8",
    )
    assert timestamp_ns > 0
    return path


@pytest.mark.anyio
async def test_worker_priority_and_fifo_under_backlog_over_50(tmp_path: Path) -> None:
    spool_dir = tmp_path / "spool"
    spool_dir.mkdir()
    low_base_ns = time.time_ns() - 180_000_000_000
    for index in range(60):
        ts_ns = low_base_ns + index * 1_000_000
        _write_custom_spool_file(
            spool_dir,
            name=f"{ts_ns}_10_custom_low{index:04d}.json",
            message=f"low-{index:03d}",
            priority=10,
            timestamp_ns=ts_ns,
        )
    high_base_ns = low_base_ns + 400_000_000
    for index in range(2):
        ts_ns = high_base_ns + index * 1_000_000
        _write_custom_spool_file(
            spool_dir,
            name=f"{ts_ns}_02_custom_high{index:04d}.json",
            message=f"high-{index}",
            priority=2,
            timestamp_ns=ts_ns,
        )

    notifier = AsyncMock()
    notifier.send_message.return_value = True
    worker = NotificationWorker(notifier, spool_dir=spool_dir)

    count = await worker.process_spool_once()

    assert count == 50
    sent = [call.kwargs["text"] for call in notifier.send_message.await_args_list]
    assert sent[:4] == ["high-0", "high-1", "low-000", "low-001"]
    assert sent[4:] == [f"low-{index:03d}" for index in range(2, 48)]
    remaining = sorted(spool_dir.glob("*.json"))
    assert len(remaining) == 12
    assert all("_10_" in path.name for path in remaining)


@pytest.mark.anyio
async def test_worker_starvation_guard_reserves_oldest_item_per_tier_each_batch(
    tmp_path: Path,
) -> None:
    spool_dir = tmp_path / "spool"
    spool_dir.mkdir()
    base_ns = time.time_ns() - 120_000_000_000

    for index, label in enumerate(("low-old", "low-new")):
        ts_ns = base_ns + index * 1_000_000
        _write_custom_spool_file(
            spool_dir,
            name=f"{ts_ns}_10_custom_{label}.json",
            message=label,
            priority=10,
            timestamp_ns=ts_ns,
        )
    for index in range(55):
        ts_ns = base_ns + 5_000_000 + index * 1_000_000
        _write_custom_spool_file(
            spool_dir,
            name=f"{ts_ns}_02_custom_high{index:04d}.json",
            message=f"high-{index:03d}",
            priority=2,
            timestamp_ns=ts_ns,
        )

    notifier = AsyncMock()
    notifier.send_message.return_value = True
    worker = NotificationWorker(notifier, spool_dir=spool_dir)

    first_count = await worker.process_spool_once(limit=50)
    first_sent = [call.kwargs["text"] for call in notifier.send_message.await_args_list]

    assert first_count == 50
    assert first_sent[:-1] == [f"high-{index:03d}" for index in range(49)]
    assert first_sent[-1] == "low-old"
    assert len(list(spool_dir.glob("*.json"))) == 7

    second_count = await worker.process_spool_once(limit=50)
    second_sent = [
        call.kwargs["text"] for call in notifier.send_message.await_args_list[50:]
    ]

    assert second_count == 7
    assert second_sent == [
        *(f"high-{index:03d}" for index in range(49, 55)),
        "low-new",
    ]
    assert list(spool_dir.glob("*.json")) == []


@pytest.mark.anyio
async def test_worker_overflow_fairness_limit_one_with_continuous_high_arrivals(
    tmp_path: Path,
) -> None:
    spool_dir = tmp_path / "spool"
    spool_dir.mkdir()
    base_ns = time.time_ns() - 60_000_000_000

    def add_alert(cycle: int, tier: str) -> None:
        priority = 2 if tier == "high" else 10
        index = cycle * 2 if tier == "high" else cycle * 2 + 1
        ts_ns = base_ns + index * 1_000_000
        _write_custom_spool_file(
            spool_dir,
            name=f"{ts_ns}_{priority:02d}_custom_{tier}{cycle}.json",
            message=f"{tier}-{cycle}",
            priority=priority,
            timestamp_ns=ts_ns,
        )

    add_alert(0, "high")
    add_alert(0, "low")
    notifier = AsyncMock()
    notifier.send_message.return_value = True
    worker = NotificationWorker(notifier, spool_dir=spool_dir)

    for cycle in range(6):
        assert await worker.process_spool_once(limit=1) == 1
        add_alert(cycle + 1, "high")
        add_alert(cycle + 1, "low")

    sent = [call.kwargs["text"] for call in notifier.send_message.await_args_list]
    assert sent == [
        "high-0",
        "low-0",
        "high-1",
        "low-1",
        "high-2",
        "low-2",
    ]


@pytest.mark.anyio
async def test_worker_overflow_fairness_51_priorities_at_limit_50(
    tmp_path: Path,
) -> None:
    spool_dir = tmp_path / "spool"
    spool_dir.mkdir()
    base_ns = time.time_ns() - 120_000_000_000

    for priority in range(1, 52):
        ts_ns = base_ns + priority * 1_000_000
        _write_custom_spool_file(
            spool_dir,
            name=f"{ts_ns}_{priority:02d}_custom_p{priority:02d}.json",
            message=f"p{priority:02d}-0",
            priority=priority,
            timestamp_ns=ts_ns,
        )

    notifier = AsyncMock()
    notifier.send_message.return_value = True
    worker = NotificationWorker(notifier, spool_dir=spool_dir)

    assert await worker.process_spool_once(limit=50) == 50
    first_sent = [call.kwargs["text"] for call in notifier.send_message.await_args_list]
    assert first_sent == [f"p{priority:02d}-0" for priority in range(1, 51)]

    for priority in range(1, 51):
        ts_ns = base_ns + (100 + priority) * 1_000_000
        _write_custom_spool_file(
            spool_dir,
            name=f"{ts_ns}_{priority:02d}_custom_p{priority:02d}.json",
            message=f"p{priority:02d}-1",
            priority=priority,
            timestamp_ns=ts_ns,
        )

    assert await worker.process_spool_once(limit=50) == 50
    second_sent = [
        call.kwargs["text"] for call in notifier.send_message.await_args_list[50:]
    ]
    assert second_sent == [
        *(f"p{priority:02d}-1" for priority in range(1, 50)),
        "p51-0",
    ]
    assert (spool_dir / f"{base_ns + (100 + 50) * 1_000_000}_50_custom_p50.json").exists()


@pytest.mark.anyio
async def test_worker_daemon_emits_bounded_periodic_sanitized_metrics(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    from forex_ai.notifications import worker as worker_module

    caplog.set_level(logging.INFO, logger="forex_ai.notifications.worker")
    spool_dir = tmp_path / "spool"
    spool_dir.mkdir()
    secret = "SECRET_METRIC_BODY_token=abc123"
    (spool_dir / "metric-secret.json").write_text(
        json.dumps(
            {
                "event_type": "custom",
                "data": {"message": secret},
                "priority": 2,
                "target_chat_id": 987654321,
                "created_at": "2026-12-16T00:00:00+00:00",
            }
        ),
        encoding="utf-8",
    )

    fake_now = [0.0]
    monkeypatch.setattr(worker_module, "monotonic", lambda: fake_now[0])
    notifier = AsyncMock()
    worker = NotificationWorker(notifier, spool_dir=spool_dir)
    stop_event = asyncio.Event()
    poll_count = 0

    async def fake_process_spool_once(limit: int = 50) -> int:
        nonlocal poll_count
        assert limit == 50
        poll_count += 1
        fake_now[0] += 1.0
        if poll_count >= 7:
            stop_event.set()
        return 0

    monkeypatch.setattr(worker, "process_spool_once", fake_process_spool_once)
    metrics_calls = 0
    original_metrics = worker.metrics

    def counted_metrics() -> dict[str, object]:
        nonlocal metrics_calls
        metrics_calls += 1
        return original_metrics()

    monkeypatch.setattr(worker, "metrics", counted_metrics)

    await worker.run_daemon(
        poll_interval=0.001,
        stop_event=stop_event,
        metrics_interval_seconds=3.0,
    )

    assert poll_count == 7
    assert metrics_calls == 2
    summary_records = [
        record.getMessage()
        for record in caplog.records
        if record.name == "forex_ai.notifications.worker"
        and "NotificationWorker metrics:" in record.getMessage()
    ]
    assert len(summary_records) == 2
    summary_line = summary_records[0]
    assert '"backlog": 1' in summary_line
    assert '"due": 1' in summary_line
    assert '"deferred": 0' in summary_line
    assert '"priority_tiers": 1' in summary_line
    assert "oldest_age_seconds" in summary_line
    assert "max_delivery_latency_seconds" in summary_line
    assert secret not in caplog.text
    assert "metric-secret.json" not in caplog.text
    assert "987654321" not in caplog.text


@pytest.mark.anyio
async def test_worker_metrics_are_content_free_and_measure_age_latency(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from forex_ai.notifications import worker as worker_module

    now = 2_000_000_000.0
    monkeypatch.setattr(worker_module, "wall_time", lambda: now)
    monkeypatch.setattr(worker_module, "monotonic", lambda: 50.0)
    spool_dir = tmp_path / "spool"
    spool_dir.mkdir()
    secret = "SECRET_ALERT_BODY_token=abc123"
    old_ns = int((now - 100.0) * 1_000_000_000)
    old_path = _write_custom_spool_file(
        spool_dir,
        name=f"{old_ns}_02_custom_old.json",
        message=secret,
        priority=2,
        timestamp_ns=old_ns,
    )
    new_ns = int((now - 20.0) * 1_000_000_000)
    _write_custom_spool_file(
        spool_dir,
        name=f"{new_ns}_10_custom_new.json",
        message="newer",
        priority=10,
        timestamp_ns=new_ns,
    )

    notifier = AsyncMock()
    notifier.send_message.return_value = True
    worker = NotificationWorker(notifier, spool_dir=spool_dir)

    before = worker.metrics()
    assert before["backlog"] == 2
    assert before["due"] == 2
    assert before["deferred"] == 0
    assert before["backlog_by_priority"] == {"2": 1, "10": 1}
    assert before["oldest_age_seconds"] == pytest.approx(100.0)
    assert before["average_age_seconds"] == pytest.approx(60.0)
    assert before["delivered_total"] == 0
    assert before["failed_total"] == 0
    assert before["last_delivery_latency_seconds"] is None
    assert before["max_delivery_latency_seconds"] is None
    rendered_before = json.dumps(before)
    assert secret not in rendered_before
    assert "custom_old" not in rendered_before

    assert await worker.process_one(old_path) is True

    after = worker.metrics()
    assert after["backlog"] == 1
    assert after["delivered_total"] == 1
    assert after["last_delivery_latency_seconds"] == pytest.approx(100.0)
    assert after["max_delivery_latency_seconds"] == pytest.approx(100.0)
    assert secret not in json.dumps(after)


@pytest.mark.anyio
async def test_worker_dispatch_exception_retries_safely_and_caps(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    from forex_ai.notifications import worker as worker_module

    now = 100.0
    monkeypatch.setattr(worker_module, "monotonic", lambda: now)
    spool_dir = tmp_path / "spool"
    spool_dir.mkdir()
    spool_file = spool_dir / "important.json"
    spool_file.write_text(
        json.dumps(
            {
                "event_type": "custom",
                "data": {"message": "SECRET_PAYLOAD"},
                "priority": 2,
            }
        ),
        encoding="utf-8",
    )
    notifier = AsyncMock()
    notifier.send_message = AsyncMock(side_effect=RuntimeError("SECRET_EXCEPTION_TOKEN"))
    worker = NotificationWorker(notifier, spool_dir=spool_dir, max_file_retries=2)

    assert await worker.process_one(spool_file) is False
    assert spool_file.exists()
    assert notifier.send_message.await_count == 1
    assert worker.metrics()["deferred"] == 1
    assert "SECRET_PAYLOAD" not in caplog.text
    assert "SECRET_EXCEPTION_TOKEN" not in caplog.text

    now += 1.9
    assert await worker.process_one(spool_file) is False
    assert notifier.send_message.await_count == 1

    now += 0.1
    assert await worker.process_one(spool_file) is False
    assert notifier.send_message.await_count == 2
    assert not spool_file.exists()
    assert (worker.failed_dir / spool_file.name).exists()
    metrics = worker.metrics()
    assert metrics["backlog"] == 0
    assert metrics["deferred"] == 0
    assert metrics["failed_total"] == 1


@pytest.mark.anyio
async def test_worker_retry_backoff_does_not_block_other_due_alerts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from forex_ai.notifications import worker as worker_module

    now = 2_000_000_000.0
    monkeypatch.setattr(worker_module, "wall_time", lambda: now)
    monkeypatch.setattr(worker_module, "monotonic", lambda: now)
    spool_dir = tmp_path / "spool"
    spool_dir.mkdir()
    high_ns = int((now - 10.0) * 1_000_000_000)
    low_ns = int((now - 5.0) * 1_000_000_000)
    _write_custom_spool_file(
        spool_dir,
        name=f"{high_ns}_02_custom_high.json",
        message="high-retry",
        priority=2,
        timestamp_ns=high_ns,
    )
    _write_custom_spool_file(
        spool_dir,
        name=f"{low_ns}_10_custom_low.json",
        message="low-due",
        priority=10,
        timestamp_ns=low_ns,
    )

    notifier = AsyncMock()
    notifier.send_message = AsyncMock(
        side_effect=[RuntimeError("SECRET_FAILURE"), True, True]
    )
    worker = NotificationWorker(notifier, spool_dir=spool_dir, max_file_retries=3)

    assert await worker.process_spool_once(limit=1) == 0
    assert worker.metrics()["deferred"] == 1

    assert await worker.process_spool_once(limit=1) == 1
    assert [call.kwargs["text"] for call in notifier.send_message.await_args_list] == [
        "high-retry",
        "low-due",
    ]

    now += 2.0
    assert await worker.process_spool_once(limit=1) == 1
    assert [call.kwargs["text"] for call in notifier.send_message.await_args_list] == [
        "high-retry",
        "low-due",
        "high-retry",
    ]
    metrics = worker.metrics()
    assert metrics["backlog"] == 0
    assert metrics["delivered_total"] == 2
    assert metrics["failed_total"] == 0
