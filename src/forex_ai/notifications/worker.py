"""Notification Spool Worker — Processes Spooled Telegram Alerts and Dispatches via Telethon.
Wing: ops | Topic: notifications | Updated: 2026-12-16 21:44
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shutil
from datetime import datetime
from pathlib import Path
from time import monotonic
from time import time as wall_time
from typing import Any

from forex_ai.notifications.spooler import DEFAULT_SPOOL_DIR
from forex_ai.notifications.templates import (
    format_level_milestone,
    format_order_close,
    format_order_entry,
    format_strategy_ranking,
    format_weekly_report,
)

logger = logging.getLogger(__name__)

DEFAULT_PRIORITY = 10
MAX_RETRY_DELAY_SECONDS = 60.0
_SPOOL_FILENAME_RE = re.compile(r"^(?P<timestamp_ns>\d+)_(?P<priority>-?\d+)_")


class NotificationWorker:
    """Worker scanning spool directory and sending alerts via Bot API or Telethon.

    Lower numeric ``priority`` values are served first, while FIFO order is
    preserved within each priority tier.  Each selection batch reserves the
    oldest item from every non-empty tier; when there are more non-empty tiers
    than ``limit`` the reservation window rotates across tiers, so every tier
    is served within ``ceil(tier_count / limit)`` batches even under continuous
    higher-priority arrivals.
    """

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
        self._fair_tier_cursor = 0
        self._delivered_total = 0
        self._failed_total = 0
        self._last_delivery_latency_seconds: float | None = None
        self._max_delivery_latency_seconds: float | None = None

        self.spool_dir.mkdir(parents=True, exist_ok=True)
        if self.keep_archive:
            self.archive_dir.mkdir(parents=True, exist_ok=True)
        self.failed_dir.mkdir(parents=True, exist_ok=True)

    def _pending_files(self) -> list[Path]:
        if not self.spool_dir.is_dir():
            return []
        return [
            p for p in self.spool_dir.iterdir()
            if p.is_file() and p.suffix.lower() == ".json" and not p.name.endswith(".tmp")
        ]

    def _spool_item_metadata(self, file_path: Path) -> tuple[int, float]:
        """Return (priority, enqueued epoch seconds) from safe queue metadata only."""
        match = _SPOOL_FILENAME_RE.match(file_path.name)
        if match is not None:
            priority_text = match.group("priority")
            timestamp_text = match.group("timestamp_ns")
            if priority_text is not None and timestamp_text is not None:
                return int(priority_text), int(timestamp_text) / 1_000_000_000

        fallback_timestamp = wall_time()
        try:
            fallback_timestamp = file_path.stat().st_mtime
        except OSError:
            pass

        priority = DEFAULT_PRIORITY
        created_at = fallback_timestamp
        try:
            raw = json.loads(file_path.read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError, RecursionError):
            raw = None
        if isinstance(raw, dict):
            raw_priority = raw.get("priority", DEFAULT_PRIORITY)
            if isinstance(raw_priority, int) and not isinstance(raw_priority, bool):
                priority = raw_priority
            elif isinstance(raw_priority, str):
                try:
                    priority = int(raw_priority)
                except ValueError:
                    pass
            raw_created = raw.get("created_at")
            if isinstance(raw_created, str):
                try:
                    parsed = datetime.fromisoformat(raw_created)
                    if parsed.tzinfo is not None:
                        created_at = parsed.timestamp()
                except ValueError:
                    pass
        return priority, created_at

    def _eligible_candidates(self, now_mono: float) -> list[tuple[int, float, Path]]:
        items: list[tuple[int, float, Path]] = []
        for file_path in self._pending_files():
            if self._next_attempt_at.get(file_path.name, 0.0) > now_mono:
                continue
            priority, enqueued_at = self._spool_item_metadata(file_path)
            items.append((priority, enqueued_at, file_path))
        items.sort(key=lambda item: (item[0], item[1], item[2].name))
        return items

    def _select_with_starvation_guard(
        self, items: list[tuple[int, float, Path]], limit: int
    ) -> list[Path]:
        if limit <= 0 or not items:
            return []
        tiers: dict[int, list[tuple[int, float, Path]]] = {}
        for item in items:
            tiers.setdefault(item[0], []).append(item)
        tier_priorities = sorted(tiers)
        tier_count = len(tier_priorities)

        if tier_count <= limit:
            self._fair_tier_cursor = 0
            reserved = [tiers[priority][0] for priority in tier_priorities]
        else:
            cursor = self._fair_tier_cursor % tier_count
            reserved = [
                tiers[tier_priorities[(cursor + offset) % tier_count]][0]
                for offset in range(limit)
            ]
            self._fair_tier_cursor = (cursor + limit) % tier_count

        reserved_paths = {item[2] for item in reserved}
        selected = list(reserved)
        for item in items:
            if len(selected) >= limit:
                break
            if item[2] not in reserved_paths:
                selected.append(item)
        selected.sort(key=lambda item: (item[0], item[1], item[2].name))
        return [item[2] for item in selected]

    def metrics(self) -> dict[str, Any]:
        """Expose content-free queue age/backlog/delivery latency metrics."""
        now_epoch = wall_time()
        now_mono = monotonic()
        pending = self._pending_files()
        ages: list[float] = []
        by_priority: dict[str, int] = {}
        due = 0
        for file_path in pending:
            priority, enqueued_at = self._spool_item_metadata(file_path)
            ages.append(max(0.0, now_epoch - enqueued_at))
            key = str(priority)
            by_priority[key] = by_priority.get(key, 0) + 1
            if self._next_attempt_at.get(file_path.name, 0.0) <= now_mono:
                due += 1
        ordered_priorities = dict(sorted(by_priority.items(), key=lambda item: int(item[0])))
        return {
            "backlog": len(pending),
            "due": due,
            "deferred": len(pending) - due,
            "backlog_by_priority": ordered_priorities,
            "oldest_age_seconds": max(ages) if ages else 0.0,
            "average_age_seconds": (sum(ages) / len(ages)) if ages else 0.0,
            "delivered_total": self._delivered_total,
            "failed_total": self._failed_total,
            "last_delivery_latency_seconds": self._last_delivery_latency_seconds,
            "max_delivery_latency_seconds": self._max_delivery_latency_seconds,
        }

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
        _, enqueued_at = self._spool_item_metadata(file_path)

        try:
            content = file_path.read_text(encoding="utf-8")
            raw = json.loads(content)
            if not isinstance(raw, dict):
                raise TypeError("expected a JSON object")
        except (ValueError, TypeError, OSError, RecursionError) as exc:
            logger.error("Failed to parse spool JSON file %s: %s", file_path.name, exc)
            self._move_file(file_path, self.failed_dir)
            self._retry_counts.pop(file_key, None)
            self._next_attempt_at.pop(file_key, None)
            self._failed_total += 1
            return False

        event_type = raw.get("event_type", "custom")
        data = raw.get("data", {})
        target_chat = raw.get("target_chat_id")

        try:
            text, parse_mode = self._render_payload(event_type, data)
        except Exception:
            logger.exception("Failed to render template for %s", file_path.name)
            self._move_file(file_path, self.failed_dir)
            self._retry_counts.pop(file_key, None)
            self._next_attempt_at.pop(file_key, None)
            self._failed_total += 1
            return False

        try:
            success = await self.notifier.send_message(
                text=text,
                parse_mode=parse_mode,
                chat_id=target_chat,
            )
        except Exception as exc:  # noqa: BLE001 - third-party notifiers must fail closed
            logger.warning(
                "Dispatch error for %s (%s)",
                file_path.name,
                type(exc).__name__,
            )
            success = False

        if success:
            logger.info("Successfully dispatched alert for %s", file_path.name)
            self._retry_counts.pop(file_key, None)
            self._next_attempt_at.pop(file_key, None)
            latency = max(0.0, wall_time() - enqueued_at)
            self._delivered_total += 1
            self._last_delivery_latency_seconds = latency
            if self._max_delivery_latency_seconds is None or latency > self._max_delivery_latency_seconds:
                self._max_delivery_latency_seconds = latency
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
                self._next_attempt_at.pop(file_key, None)
                self._failed_total += 1
            else:
                delay = min(MAX_RETRY_DELAY_SECONDS, 2.0 ** min(current_attempts, 6))
                self._next_attempt_at[file_key] = monotonic() + delay
            return False

    async def process_spool_once(self, limit: int = 50) -> int:
        """Scan spool directory once and process up to limit pending files."""
        if limit <= 0:
            return 0
        items = self._eligible_candidates(monotonic())
        if not items:
            return 0
        candidates = self._select_with_starvation_guard(items, limit)

        processed_count = 0
        for candidate in candidates:
            handled = await self.process_one(candidate)
            if handled:
                processed_count += 1

        return processed_count

    def _log_metrics_summary(self) -> None:
        metrics = self.metrics()
        summary = {
            "backlog": metrics["backlog"],
            "due": metrics["due"],
            "deferred": metrics["deferred"],
            "priority_tiers": len(metrics["backlog_by_priority"]),
            "oldest_age_seconds": metrics["oldest_age_seconds"],
            "average_age_seconds": metrics["average_age_seconds"],
            "delivered_total": metrics["delivered_total"],
            "failed_total": metrics["failed_total"],
            "last_delivery_latency_seconds": metrics["last_delivery_latency_seconds"],
            "max_delivery_latency_seconds": metrics["max_delivery_latency_seconds"],
        }
        logger.info(
            "NotificationWorker metrics: %s",
            json.dumps(summary, sort_keys=True),
        )

    async def run_daemon(
        self,
        poll_interval: float = 1.0,
        stop_event: asyncio.Event | None = None,
        metrics_interval_seconds: float = 300.0,
    ) -> None:
        """Run continuous daemon polling the spool directory."""
        if metrics_interval_seconds <= 0:
            raise ValueError("metrics_interval_seconds must be positive")
        logger.info(
            "NotificationWorker daemon starting (spool_dir=%s, interval=%.1fs)",
            self.spool_dir,
            poll_interval,
        )
        next_metrics_at = monotonic() + metrics_interval_seconds
        try:
            await self.notifier.connect()
            while stop_event is None or not stop_event.is_set():
                try:
                    await self.process_spool_once(limit=50)
                except Exception:
                    logger.exception("Unexpected error in worker spool poll")

                now = monotonic()
                if now >= next_metrics_at:
                    try:
                        self._log_metrics_summary()
                    except Exception:
                        logger.exception("Failed to collect notification worker metrics")
                    next_metrics_at = now + metrics_interval_seconds

                if stop_event is not None:
                    try:
                        await asyncio.wait_for(stop_event.wait(), timeout=poll_interval)
                        break
                    except TimeoutError:
                        pass
                else:
                    await asyncio.sleep(poll_interval)
        finally:
            logger.info("NotificationWorker daemon stopping. Disconnecting notifier...")
            await self.notifier.disconnect()
