#!/usr/bin/env python3
"""Send Test Telegram Notification — CLI testing utility for Forex-AI Telegram alerts.
Wing: ops | Topic: notifications | Updated: 2026-11-17 14:00
"""
from __future__ import annotations

import argparse
import asyncio
import logging
import sys
from pathlib import Path

from forex_ai.notifications.spooler import TelegramSpooler
from forex_ai.notifications.telethon_client import TelethonNotifier, load_telegram_config
from forex_ai.notifications.templates import (
    format_level_milestone,
    format_order_close,
    format_order_entry,
    format_strategy_ranking,
    format_weekly_report,
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("send_test_telegram")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Send test notification alerts to Telegram via direct Telethon or Spooler."
    )
    parser.add_argument(
        "--type",
        choices=["entry", "close", "level", "ranking", "weekly", "custom"],
        default="entry",
        help="Alert type to generate (default: entry)",
    )
    parser.add_argument(
        "--mode",
        choices=["direct", "spool"],
        default="direct",
        help="Dispatch mode: direct via Telethon or asynchronous spooler (default: direct)",
    )
    parser.add_argument(
        "--message",
        type=str,
        default="🔔 <b>Test Notification from Forex-AI Subsystem</b>",
        help="Custom text message if --type custom is selected",
    )
    parser.add_argument(
        "--chat-id",
        type=str,
        default=None,
        help="Override recipient Telegram Chat / User ID",
    )
    parser.add_argument(
        "--config-env",
        type=str,
        default=None,
        help="Path to telegram.env file",
    )
    parser.add_argument(
        "--session-path",
        type=str,
        default=None,
        help="Path to Telethon session file",
    )
    parser.add_argument(
        "--spool-dir",
        type=str,
        default=None,
        help="Spool directory path (if --mode spool)",
    )
    return parser.parse_args()


async def send_direct(args: argparse.Namespace, text: str) -> int:
    try:
        config = load_telegram_config(
            env_path=args.config_env,
            session_path=args.session_path,
        )
    except Exception as exc:
        logger.error("Failed to load Telegram configuration: %s", exc)
        return 1

    notifier = TelethonNotifier(config)
    logger.info("Connecting Telethon client...")
    connected = await notifier.connect()
    if not connected:
        logger.error("Failed to connect to Telegram. Check session authorization.")
        return 2

    try:
        target = args.chat_id or config.notify_user_id
        logger.info("Dispatching direct test message to %s...", target)
        success = await notifier.send_message(text=text, parse_mode="html", chat_id=target)
        if success:
            logger.info("✅ Test alert successfully sent to %s!", target)
            return 0
        else:
            logger.error("❌ Failed to send test alert.")
            return 3
    finally:
        await notifier.disconnect()


def send_spool(args: argparse.Namespace) -> int:
    spooler = TelegramSpooler(spool_dir=args.spool_dir)
    target = args.chat_id

    if args.type == "entry":
        file_path = spooler.spool_order_entry(
            strategy_name="Supertrend_Stochastic",
            symbol="XAUUSD",
            side="BUY",
            entry_price=2645.50,
            stop_loss=2635.00,
            take_profit=2665.00,
            lots=0.08,
            risk_usd=84.00,
            risk_pct=1.00,
            level=2,
            target_chat_id=target,
        )
    elif args.type == "close":
        file_path = spooler.spool_order_close(
            strategy_name="Supertrend_Stochastic",
            symbol="XAUUSD",
            side="BUY",
            entry_price=2645.50,
            close_price=2665.00,
            net_pnl_usd=156.00,
            net_pnl_r=1.85,
            close_reason="Take Profit (TP)",
            holding_duration="4h 12m",
            current_equity=8556.00,
            target_chat_id=target,
        )
    elif args.type == "level":
        file_path = spooler.spool_level_milestone(
            old_level=1,
            new_level=2,
            v0_capital=5000.00,
            current_equity=6850.00,
            growth_pct=37.00,
            new_risk_pct=1.25,
            next_threshold_equity=8000.00,
            in_drawdown_mode=False,
            target_chat_id=target,
        )
    elif args.type == "ranking":
        rankings = [
            {"strategy_name": "Supertrend_Stochastic", "pnl_usd": 420.50, "winrate_pct": 75.0, "profit_factor": 2.45, "total_trades": 8},
            {"strategy_name": "SMC_Pro_FVG", "pnl_usd": 280.00, "winrate_pct": 60.0, "profit_factor": 1.85, "total_trades": 5},
        ]
        file_path = spooler.spool_strategy_ranking(
            rankings=rankings,
            period="Tuần",
            target_chat_id=target,
        )
    elif args.type == "weekly":
        file_path = spooler.spool_weekly_report(
            start_equity=8000.00,
            end_equity=8815.70,
            weekly_pnl_usd=815.70,
            weekly_pnl_pct=10.20,
            total_trades=23,
            winrate_pct=69.6,
            profit_factor=2.15,
            max_drawdown_pct=2.40,
            open_orders_count=0,
            week_label="Tuần 46/2026",
            target_chat_id=target,
        )
    else:
        file_path = spooler.spool_custom(
            message=args.message,
            target_chat_id=target,
        )

    logger.info("✅ Spool file successfully generated: %s", file_path)
    logger.info("Start 'python scripts/run_telegram_notifier.py --once' to dispatch it.")
    return 0


def generate_sample_text(alert_type: str, custom_msg: str) -> str:
    if alert_type == "entry":
        return format_order_entry(
            strategy_name="Supertrend_Stochastic",
            symbol="XAUUSD",
            side="BUY",
            entry_price=2645.50,
            stop_loss=2635.00,
            take_profit=2665.00,
            lots=0.08,
            risk_usd=84.00,
            risk_pct=1.00,
            level=2,
            extra_notes="Tín hiệu xác nhận H1 + M15",
        )
    if alert_type == "close":
        return format_order_close(
            strategy_name="Supertrend_Stochastic",
            symbol="XAUUSD",
            side="BUY",
            entry_price=2645.50,
            close_price=2665.00,
            net_pnl_usd=156.00,
            net_pnl_r=1.85,
            close_reason="Take Profit (TP)",
            holding_duration="4h 12m",
            current_equity=8556.00,
        )
    if alert_type == "level":
        return format_level_milestone(
            old_level=1,
            new_level=2,
            v0_capital=5000.00,
            current_equity=6850.00,
            growth_pct=37.00,
            new_risk_pct=1.25,
            next_threshold_equity=8000.00,
            in_drawdown_mode=False,
        )
    if alert_type == "ranking":
        rankings = [
            {"strategy_name": "Supertrend_Stochastic", "pnl_usd": 420.50, "winrate_pct": 75.0, "profit_factor": 2.45, "total_trades": 8},
            {"strategy_name": "SMC_Pro_FVG", "pnl_usd": 280.00, "winrate_pct": 60.0, "profit_factor": 1.85, "total_trades": 5},
        ]
        return format_strategy_ranking(rankings=rankings, period="Tuần")
    if alert_type == "weekly":
        return format_weekly_report(
            start_equity=8000.00,
            end_equity=8815.70,
            weekly_pnl_usd=815.70,
            weekly_pnl_pct=10.20,
            total_trades=23,
            winrate_pct=69.6,
            profit_factor=2.15,
            max_drawdown_pct=2.40,
            open_orders_count=0,
            week_label="Tuần 46/2026",
        )
    return custom_msg


def main() -> None:
    args = parse_args()
    if args.mode == "spool":
        code = send_spool(args)
        sys.exit(code)

    text = generate_sample_text(args.type, args.message)
    code = asyncio.run(send_direct(args, text))
    sys.exit(code)


if __name__ == "__main__":
    main()
