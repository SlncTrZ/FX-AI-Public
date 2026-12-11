"""Forex-AI Telegram Notification Subsystem.
Wing: ops | Topic: notifications | Updated: 2026-11-17 14:00
"""
from __future__ import annotations

from forex_ai.notifications.spooler import SpoolPayload, TelegramSpooler
from forex_ai.notifications.templates import (
    format_level_milestone,
    format_order_close,
    format_order_entry,
    format_strategy_ranking,
    format_weekly_report,
)
# Pure formatting/journal producers must not import the network transport.
# Preserve the public exports lazily for callers that actually use Telethon.
def __getattr__(name: str):
    from importlib import import_module
    if name in ("TelegramConfig", "TelethonNotifier", "ensure_telegram_env_template", "load_telegram_config"):
        return getattr(import_module("forex_ai.notifications.telethon_client"), name)
    if name == "NotificationWorker":
        return getattr(import_module("forex_ai.notifications.worker"), name)
    raise AttributeError(name)

__all__ = [
    "TelegramConfig",
    "ensure_telegram_env_template",
    "load_telegram_config",
    "TelethonNotifier",
    "SpoolPayload",
    "TelegramSpooler",
    "NotificationWorker",
    "format_order_entry",
    "format_order_close",
    "format_level_milestone",
    "format_strategy_ranking",
    "format_weekly_report",
]
