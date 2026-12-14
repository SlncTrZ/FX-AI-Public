"""Notification Spool Worker — Processes Spooled Telegram Alerts and Dispatches via Telethon.
Wing: ops | Topic: notifications | Updated: 2026-12-11 10:29
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import shutil
from pathlib import Path
from time import monotonic
from typing import Any

from forex_ai.notifications.spooler import DEFAULT_SPOOL_DIR
from forex_ai.notifications.telethon_client import TelethonNotifier
from forex_ai.notifications.templates import (
    format_level_milestone,
    format_order_close,
    format_order_entry,
    format_strategy_ranking,
    format_weekly_report,
)

logger = logging.getLogger(__name__)


class NotificationWorker:
    """Worker scanning spool directory and sending alerts via Bot API or Telethon."""

    def __init__(
        self,
        notifier: Any,
        spool_dir: Path | str | None = None,
        archive_dir: Path | str | None = None,
        failed_dir: Path | str | None = None,
        keep_archive: bool = True,
        max_file_retries: int = 3,
    ) -> None:
        self.notifier = notifier
        if spool_dir is not None:
            self.spool_dir = Path(spool_dir).expanduser().resolve()
        elif os.getenv("FOREX_AI_SPOOL_DIR"):
            self.spool_dir = Path(os.environ["FOREX_AI_SPOOL_DIR"]).expanduser().resolve()
        else:
            self.spool_dir = DEFAULT_SPOOL_DIR.expanduser().resolve()

        self.archive_dir = (
            Path(archive_dir).resolve()
            if archive_dir is not None
            else self.spool_dir / "archive"
        )
        self.failed_dir = (
            Path(failed_dir).resolve()
            if failed_dir is not None
            else self.spool_dir / "failed"
        )

        self.keep_archive = keep_archive
        self.max_file_retries = max_file_retries
        self._retry_counts: dict[str, int] = {}
        self._next_attempt_at: dict[str, float] = {}

        self.spool_dir.mkdir(parents=True, exist_ok=True)
        if self.keep_archive:
            self.archive_dir.mkdir(parents=True, exist_ok=True)
        self.failed_dir.mkdir(parents=True, exist_ok=True)

    def _render_payload(self, event_type: str, data: dict[str, Any]) -> tuple[str, str]:
        """Render event payload into message text and parse_mode."""
        parse_mode = "html"
        event_lower = event_type.lower().strip()

        if event_lower == "order_entry":
            text = format_order_entry(**data)
        elif event_lower == "order_close":
            text = format_order_close(**data)
        elif event_lower == "level_milestone":
            text = format_level_milestone(**data)
        elif event_lower == "strategy_ranking":
            text = format_strategy_ranking(**data)
        elif event_lower == "weekly_report":
            text = format_weekly_report(**data)
        elif event_lower == "custom":
            text = str(data.get("message", ""))
            parse_mode = str(data.get("parse_mode", "html"))
        else:
            logger.warning("Unrecognized notification event (NOTIFICATION_EVENT_UNSUPPORTED)")
            text = "⚠️ Loại thông báo này chưa được hỗ trợ.\nMã lỗi: <code>NOTIFICATION_EVENT_UNSUPPORTED</code>"

        return text, parse_mode

    def _move_file(self, src: Path, dest_dir: Path) -> Path:
        """Safely move a file into destination directory, avoiding collisions."""
        dest_dir.mkdir(parents=True, exist_ok=True)
        target = dest_dir / src.name
        if target.exists():
            target = dest_dir / f"{src.stem}_{int(asyncio.get_event_loop().time() * 1000)}{src.suffix}"
        shutil.move(str(src), str(target))
        return target

    async def process_one(self, file_path: Path) -> bool:
        """Process a single spool file. Returns True if successfully handled/archived."""
        if not file_path.is_file():
            return False

        file_key = file_path.name
        if monotonic() < self._next_attempt_at.get(file_key, 0.0):
            return False
        self._next_attempt_at.pop(file_key, None)

        try:
            content = file_path.read_text(encoding="utf-8")
            raw = json.loads(content)
            if not isinstance(raw, dict):
                raise TypeError("expected a JSON object")
        except (ValueError, TypeError, OSError, RecursionError) as exc:
            logger.error("Failed to parse spool JSON file %s: %s", file_path.name, exc)
            self._move_file(file_path, self.failed_dir)
            self._retry_counts.pop(file_key, None)
            return False

        event_type = raw.get("event_type", "custom")
        data = raw.get("data", {})
        target_chat = raw.get("target_chat_id")

        try:
            text, parse_mode = self._render_payload(event_type, data)
        except Exception as exc:
            logger.error("Failed to render template for %s: %s", file_path.name, exc, exc_info=True)
            self._move_file(file_path, self.failed_dir)
            self._retry_counts.pop(file_key, None)
            return False

        success = await self.notifier.send_message(
            text=text,
            parse_mode=parse_mode,
            chat_id=target_chat,
        )

        if success:
            logger.info("Successfully dispatched alert for %s", file_path.name)
            self._retry_counts.pop(file_key, None)
            if self.keep_archive:
                self._move_file(file_path, self.archive_dir)
            else:
                sent = file_path.replace(file_path.with_suffix(".sent"))
                try:
                    sent.unlink()
                except OSError as exc:
                    logger.warning("Could not remove dispatched spool file %s: %s", sent.name, exc)
            return True
        else:
            current_attempts = self._retry_counts.get(file_key, 0) + 1
            self._retry_counts[file_key] = current_attempts
            logger.warning(
                "Dispatch failed for %s (attempt %d/%d)",
                file_path.name,
                current_attempts,
                self.max_file_retries,
            )
            if current_attempts >= self.max_file_retries:
                logger.error(
                    "Exceeded max retries (%d) for %s. Moving to failed.",
                    self.max_file_retries,
                    file_path.name,
                )
                self._move_file(file_path, self.failed_dir)
                self._retry_counts.pop(file_key, None)
            else:
                delay = min(60.0, 2.0 ** min(current_attempts, 6))
                self._next_attempt_at[file_key] = monotonic() + delay
            return False

    async def process_spool_once(self, limit: int = 50) -> int:
        """Scan spool directory once and process up to limit pending files."""
        if not self.spool_dir.is_dir():
            return 0

        # Only process .json files, ignore .tmp or subdirectories
        now = monotonic()
        candidates = [
            p for p in self.spool_dir.iterdir()
            if p.is_file() and p.suffix.lower() == ".json" and not p.name.endswith(".tmp")
            and self._next_attempt_at.get(p.name, 0.0) <= now
        ]

        # Sort by filename (timestamp_priority_...)
        candidates.sort(key=lambda p: p.name)

        processed_count = 0
        for candidate in candidates[:limit]:
            handled = await self.process_one(candidate)
            if handled:
                processed_count += 1

        return processed_count

    async def run_daemon(
        self,
        poll_interval: float = 1.0,
        stop_event: asyncio.Event | None = None,
    ) -> None:
        """Run continuous daemon polling the spool directory."""
        logger.info(
            "NotificationWorker daemon starting (spool_dir=%s, interval=%.1fs)",
            self.spool_dir,
            poll_interval,
        )
        try:
            await self.notifier.connect()
            while stop_event is None or not stop_event.is_set():
                try:
                    await self.process_spool_once(limit=50)
                except Exception as exc:
                    logger.error("Unexpected error in worker spool poll: %s", exc, exc_info=True)

                if stop_event is not None:
                    try:
                        await asyncio.wait_for(stop_event.wait(), timeout=poll_interval)
                        break
                    except asyncio.TimeoutError:
                        pass
                else:
                    await asyncio.sleep(poll_interval)
        finally:
            logger.info("NotificationWorker daemon stopping. Disconnecting notifier...")
            await self.notifier.disconnect()
