#!/usr/bin/env python3
"""Run Telegram Notifier Daemon — Processes spooled alerts and sends them via Telethon.
Wing: ops | Topic: notifications | Updated: 2026-11-17 14:00
"""
from __future__ import annotations

import argparse
import asyncio
import logging
import signal
import sys
from pathlib import Path
from typing import Any

from forex_ai.notifications.bot_api import BotApiNotifier, read_bot_status
from forex_ai.notifications.telethon_client import TelethonNotifier, load_telegram_config
from forex_ai.notifications.worker import NotificationWorker

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("telegram_notifier")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Forex-AI Telegram Notification Spool Worker Daemon"
    )
    mode_group = parser.add_mutually_exclusive_group()
    mode_group.add_argument(
        "--once",
        action="store_true",
        help="Process current spool queue once and exit",
    )
    mode_group.add_argument(
        "--daemon",
        action="store_true",
        default=True,
        help="Run continuously as background daemon (default)",
    )
    parser.add_argument(
        "--poll-interval",
        type=float,
        default=1.0,
        help="Seconds between spool checks in daemon mode (default: 1.0)",
    )
    parser.add_argument(
        "--config-env",
        type=str,
        default=None,
        help="Path to telegram.env file (default: ~/.config/forex-ai/telegram.env)",
    )
    parser.add_argument(
        "--session-path",
        type=str,
        default=None,
        help="Path to telethon session file (default: ~/.config/forex-ai/telegram_news.session)",
    )
    parser.add_argument(
        "--spool-dir",
        type=str,
        default=None,
        help="Spool directory path (default: ~/.local/share/forex-ai/alerts/telegram)",
    )
    parser.add_argument(
        "--no-archive",
        action="store_true",
        help="Delete spooled files instead of moving to archive/ directory",
    )
    parser.add_argument(
        "--transport",
        choices=("auto", "bot", "telethon"),
        default="auto",
        help="Notification transport (default: auto selects Bot API when configured, else Telethon)",
    )
    return parser.parse_args()


async def main_async(args: argparse.Namespace) -> int:
    config_dir = Path(args.config_env).expanduser().parent if args.config_env else None
    transport = getattr(args, "transport", "auto")
    if transport == "bot" or (transport == "auto" and read_bot_status(config_dir).ready):
        logger.info("Using Telegram Bot API transport for NotificationWorker.")
        notifier: Any = BotApiNotifier(config_dir=config_dir)
    else:
        try:
            config = load_telegram_config(
                env_path=args.config_env,
                session_path=args.session_path,
            )
        except Exception as exc:
            logger.error("Failed to load Telegram configuration: %s", exc)
            return 1
        notifier = TelethonNotifier(config)

    worker = NotificationWorker(
        notifier=notifier,
        spool_dir=args.spool_dir,
        keep_archive=not args.no_archive,
    )

    if args.once:
        logger.info("Executing single spool sweep...")
        await notifier.connect()
        try:
            count = await worker.process_spool_once()
            logger.info("Single sweep complete. Dispatched %d alerts.", count)
            return 0
        finally:
            await notifier.disconnect()

    # Daemon mode
    stop_event = asyncio.Event()

    def _trigger_stop(sig_name: str) -> None:
        logger.info("Received %s signal. Requesting graceful shutdown...", sig_name)
        stop_event.set()

    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, lambda s=sig.name: _trigger_stop(s))
        except NotImplementedError:
            # Signal handlers not implemented on Windows event loop for add_signal_handler
            pass

    try:
        await worker.run_daemon(
            poll_interval=args.poll_interval,
            stop_event=stop_event,
        )
        return 0
    except (KeyboardInterrupt, asyncio.CancelledError):
        logger.info("Shutdown requested via KeyboardInterrupt/CancelledError.")
        return 0
    except Exception as exc:
        logger.error("Fatal daemon error: %s", exc, exc_info=True)
        return 2


def main() -> None:
    args = parse_args()
    code = asyncio.run(main_async(args))
    sys.exit(code)


if __name__ == "__main__":
    main()
