"""Telegram Notification Spooler — Asynchronous Non-blocking Spooling with Atomic File Writes.
Wing: ops | Topic: notifications | Updated: 2026-11-17 14:00
"""
from __future__ import annotations

import json
import logging
import os
import time
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

DEFAULT_SPOOL_DIR = Path.home() / ".local" / "share" / "forex-ai" / "alerts" / "telegram"


@dataclass(frozen=True)
class SpoolPayload:
    event_type: str
    data: dict[str, Any]
    target_chat_id: int | str | None = None
    priority: int = 10
    created_at: str = field(
        default_factory=lambda: datetime.now(timezone.utc).isoformat()
    )


class TelegramSpooler:
    """Non-blocking atomic file spooler for Forex-AI alerts."""

    def __init__(self, spool_dir: Path | str | None = None) -> None:
        if spool_dir is not None:
            self.spool_dir = Path(spool_dir).expanduser().resolve()
        elif os.getenv("FOREX_AI_SPOOL_DIR"):
            self.spool_dir = Path(os.environ["FOREX_AI_SPOOL_DIR"]).expanduser().resolve()
        else:
            self.spool_dir = DEFAULT_SPOOL_DIR.expanduser().resolve()

        self.spool_dir.mkdir(parents=True, exist_ok=True)

    def enqueue(
        self,
        event_type: str,
        data: dict[str, Any],
        target_chat_id: int | str | None = None,
        priority: int = 10,
    ) -> Path:
        """Enqueue an alert payload atomically to the spool directory."""
        payload = SpoolPayload(
            event_type=event_type,
            data=data,
            target_chat_id=target_chat_id,
            priority=priority,
        )

        ts_ns = time.time_ns()
        unique_id = uuid.uuid4().hex[:8]
        safe_type = event_type.replace("/", "_").replace("\\", "_")
        filename = f"{ts_ns}_{priority:02d}_{safe_type}_{unique_id}.json"

        tmp_path = self.spool_dir / f"{filename}.tmp"
        final_path = self.spool_dir / filename

        serialized = json.dumps(asdict(payload), ensure_ascii=False, indent=2)

        try:
            tmp_path.write_text(serialized, encoding="utf-8")
            os.replace(tmp_path, final_path)
            logger.debug("Successfully spooled notification payload to %s", final_path.name)
            return final_path
        except Exception as exc:
            if tmp_path.exists():
                try:
                    tmp_path.unlink()
                except OSError:
                    pass
            logger.error("Failed to write spool payload: %s", exc, exc_info=True)
            raise

    def spool_order_entry(
        self,
        strategy_name: str,
        symbol: str,
        side: str,
        entry_price: float,
        stop_loss: float,
        take_profit: float,
        lots: float,
        risk_usd: float,
        risk_pct: float,
        level: int | str = 1,
        timestamp: str | None = None,
        extra_notes: str | None = None,
        target_chat_id: int | str | None = None,
    ) -> Path:
        """Convenience method to spool an order entry alert."""
        data = {
            "strategy_name": strategy_name,
            "symbol": symbol,
            "side": side,
            "entry_price": entry_price,
            "stop_loss": stop_loss,
            "take_profit": take_profit,
            "lots": lots,
            "risk_usd": risk_usd,
            "risk_pct": risk_pct,
            "level": level,
            "timestamp": timestamp,
            "extra_notes": extra_notes,
        }
        return self.enqueue("order_entry", data, target_chat_id=target_chat_id, priority=5)

    def spool_order_close(
        self,
        strategy_name: str,
        symbol: str,
        side: str,
        close_price: float,
        net_pnl_usd: float,
        net_pnl_r: float,
        close_reason: str,
        holding_duration: str = "0s",
        current_equity: float = 0.0,
        entry_price: float | None = None,
        timestamp: str | None = None,
        target_chat_id: int | str | None = None,
    ) -> Path:
        """Convenience method to spool an order close alert."""
        data = {
            "strategy_name": strategy_name,
            "symbol": symbol,
            "side": side,
            "close_price": close_price,
            "net_pnl_usd": net_pnl_usd,
            "net_pnl_r": net_pnl_r,
            "close_reason": close_reason,
            "holding_duration": holding_duration,
            "current_equity": current_equity,
            "entry_price": entry_price,
            "timestamp": timestamp,
        }
        return self.enqueue("order_close", data, target_chat_id=target_chat_id, priority=5)

    def spool_level_milestone(
        self,
        old_level: int,
        new_level: int,
        v0_capital: float,
        current_equity: float,
        growth_pct: float,
        new_risk_pct: float,
        next_threshold_equity: float | None = None,
        in_drawdown_mode: bool = False,
        timestamp: str | None = None,
        target_chat_id: int | str | None = None,
    ) -> Path:
        """Convenience method to spool a compounding level milestone alert."""
        data = {
            "old_level": old_level,
            "new_level": new_level,
            "v0_capital": v0_capital,
            "current_equity": current_equity,
            "growth_pct": growth_pct,
            "new_risk_pct": new_risk_pct,
            "next_threshold_equity": next_threshold_equity,
            "in_drawdown_mode": in_drawdown_mode,
            "timestamp": timestamp,
        }
        return self.enqueue("level_milestone", data, target_chat_id=target_chat_id, priority=2)

    def spool_strategy_ranking(
        self,
        rankings: list[dict[str, Any]],
        period: str = "Tuần",
        timestamp: str | None = None,
        target_chat_id: int | str | None = None,
    ) -> Path:
        """Convenience method to spool a strategy ranking alert."""
        data = {
            "rankings": rankings,
            "period": period,
            "timestamp": timestamp,
        }
        return self.enqueue("strategy_ranking", data, target_chat_id=target_chat_id, priority=8)

    def spool_weekly_report(
        self,
        start_equity: float,
        end_equity: float,
        weekly_pnl_usd: float,
        weekly_pnl_pct: float,
        total_trades: int,
        winrate_pct: float,
        profit_factor: float,
        max_drawdown_pct: float,
        open_orders_count: int = 0,
        week_label: str = "",
        timestamp: str | None = None,
        target_chat_id: int | str | None = None,
    ) -> Path:
        """Convenience method to spool a weekly summary report."""
        data = {
            "start_equity": start_equity,
            "end_equity": end_equity,
            "weekly_pnl_usd": weekly_pnl_usd,
            "weekly_pnl_pct": weekly_pnl_pct,
            "total_trades": total_trades,
            "winrate_pct": winrate_pct,
            "profit_factor": profit_factor,
            "max_drawdown_pct": max_drawdown_pct,
            "open_orders_count": open_orders_count,
            "week_label": week_label,
            "timestamp": timestamp,
        }
        return self.enqueue("weekly_report", data, target_chat_id=target_chat_id, priority=3)

    def spool_custom(
        self,
        message: str,
        parse_mode: str = "html",
        target_chat_id: int | str | None = None,
        priority: int = 10,
    ) -> Path:
        """Convenience method to spool a custom text message."""
        data = {
            "message": message,
            "parse_mode": parse_mode,
        }
        return self.enqueue("custom", data, target_chat_id=target_chat_id, priority=priority)
