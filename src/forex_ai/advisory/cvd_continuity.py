"""CVD Continuity, Gap Cursor, and SHA-256 Checkpoint Verification (P4b).
Updated: 2026-11-10 14:55.
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping, Sequence

UTC = timezone.utc
EVENT_CVD_CHECKPOINT = "CVD_CHECKPOINT_V2"


@dataclass(frozen=True)
class TradeTick:
    trade_id: int
    timestamp_ms: int
    price: float
    qty: float
    is_buyer_maker: bool

    @property
    def signed_delta(self) -> float:
        return -float(self.qty) if self.is_buyer_maker else float(self.qty)

    @classmethod
    def from_obj(cls, raw: "TradeTick | Mapping[str, Any]") -> "TradeTick":
        if isinstance(raw, TradeTick):
            return raw
        return cls(
            trade_id=int(raw.get("trade_id") or raw.get("a") or raw.get("id") or 0),
            timestamp_ms=int(raw.get("timestamp_ms") or raw.get("T") or raw.get("time_msc") or 0),
            price=float(raw.get("price") or raw.get("p") or 0.0),
            qty=float(raw.get("qty") or raw.get("q") or raw.get("volume") or 0.0),
            is_buyer_maker=bool(raw.get("is_buyer_maker") if "is_buyer_maker" in raw else raw.get("m", False)),
        )


def _checkpoint_digest(
    *,
    symbol: str,
    source: str,
    last_trade_id: int,
    last_timestamp_ms: int,
    cumulative_delta: float,
    total_volume: float,
    trade_count: int,
    continuity_status: str,
    gap_count: int,
    gaps: tuple[dict[str, int], ...],
) -> str:
    payload = {
        "symbol": symbol,
        "source": source,
        "last_trade_id": last_trade_id,
        "last_timestamp_ms": last_timestamp_ms,
        "cumulative_delta": round(float(cumulative_delta), 10),
        "total_volume": round(float(total_volume), 10),
        "trade_count": trade_count,
        "continuity_status": continuity_status,
        "gap_count": gap_count,
        "gaps": [dict(g) for g in gaps],
    }
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


@dataclass(frozen=True)
class CvdCheckpoint:
    symbol: str
    source: str
    last_trade_id: int
    last_timestamp_ms: int
    cumulative_delta: float
    total_volume: float
    trade_count: int
    continuity_status: str
    gap_count: int
    gaps: tuple[dict[str, int], ...]
    checkpoint_sha256: str

    def verify(self) -> bool:
        expected = _checkpoint_digest(
            symbol=self.symbol,
            source=self.source,
            last_trade_id=self.last_trade_id,
            last_timestamp_ms=self.last_timestamp_ms,
            cumulative_delta=self.cumulative_delta,
            total_volume=self.total_volume,
            trade_count=self.trade_count,
            continuity_status=self.continuity_status,
            gap_count=self.gap_count,
            gaps=self.gaps,
        )
        return expected == self.checkpoint_sha256

    def to_dict(self) -> dict[str, Any]:
        return {
            "symbol": self.symbol,
            "source": self.source,
            "last_trade_id": self.last_trade_id,
            "last_timestamp_ms": self.last_timestamp_ms,
            "cumulative_delta": self.cumulative_delta,
            "total_volume": self.total_volume,
            "trade_count": self.trade_count,
            "continuity_status": self.continuity_status,
            "gap_count": self.gap_count,
            "gaps": [dict(g) for g in self.gaps],
            "checkpoint_sha256": self.checkpoint_sha256,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "CvdCheckpoint":
        gaps_raw = data.get("gaps") or ()
        gaps = tuple(
            {
                "expected_next_id": int(g["expected_next_id"]),
                "actual_id": int(g["actual_id"]),
                "missing_count": int(g["missing_count"]),
            }
            for g in gaps_raw
        )
        return cls(
            symbol=str(data["symbol"]),
            source=str(data["source"]),
            last_trade_id=int(data["last_trade_id"]),
            last_timestamp_ms=int(data["last_timestamp_ms"]),
            cumulative_delta=float(data["cumulative_delta"]),
            total_volume=float(data["total_volume"]),
            trade_count=int(data["trade_count"]),
            continuity_status=str(data["continuity_status"]),
            gap_count=int(data["gap_count"]),
            gaps=gaps,
            checkpoint_sha256=str(data["checkpoint_sha256"]),
        )


def compute_cvd_checkpoint(
    symbol: str,
    trades: Sequence[TradeTick | Mapping[str, Any]],
    *,
    prior_checkpoint: CvdCheckpoint | None = None,
    source: str = "local_agg_trades",
) -> CvdCheckpoint:
    if prior_checkpoint is not None:
        if not prior_checkpoint.verify():
            raise ValueError("CVD_CHECKPOINT_HASH_MISMATCH")
        if prior_checkpoint.symbol != symbol:
            raise ValueError("CVD_CHECKPOINT_SYMBOL_MISMATCH")

    normalized = [TradeTick.from_obj(t) for t in trades]
    if prior_checkpoint is not None:
        normalized = [t for t in normalized if t.trade_id > prior_checkpoint.last_trade_id]

    # Deduplicate same trade_id deterministically and order chronologically by trade_id
    by_id: dict[int, TradeTick] = {}
    for t in normalized:
        by_id[t.trade_id] = t
    ordered = [by_id[k] for k in sorted(by_id)]

    if not ordered and prior_checkpoint is None:
        sha = _checkpoint_digest(
            symbol=symbol,
            source=source,
            last_trade_id=-1,
            last_timestamp_ms=0,
            cumulative_delta=0.0,
            total_volume=0.0,
            trade_count=0,
            continuity_status="UNKNOWN",
            gap_count=0,
            gaps=(),
        )
        return CvdCheckpoint(
            symbol=symbol,
            source=source,
            last_trade_id=-1,
            last_timestamp_ms=0,
            cumulative_delta=0.0,
            total_volume=0.0,
            trade_count=0,
            continuity_status="UNKNOWN",
            gap_count=0,
            gaps=(),
            checkpoint_sha256=sha,
        )

    if not ordered and prior_checkpoint is not None:
        return prior_checkpoint

    cum_delta = prior_checkpoint.cumulative_delta if prior_checkpoint is not None else 0.0
    tot_vol = prior_checkpoint.total_volume if prior_checkpoint is not None else 0.0
    count = prior_checkpoint.trade_count if prior_checkpoint is not None else 0
    gaps_list: list[dict[str, int]] = list(prior_checkpoint.gaps) if prior_checkpoint is not None else []
    prev_id = prior_checkpoint.last_trade_id if prior_checkpoint is not None else None
    last_ts = prior_checkpoint.last_timestamp_ms if prior_checkpoint is not None else 0

    for tick in ordered:
        if prev_id is not None and tick.trade_id > prev_id + 1:
            gaps_list.append({
                "expected_next_id": prev_id + 1,
                "actual_id": tick.trade_id,
                "missing_count": tick.trade_id - (prev_id + 1),
            })
        cum_delta += tick.signed_delta
        tot_vol += float(tick.qty)
        count += 1
        prev_id = tick.trade_id
        last_ts = max(last_ts, tick.timestamp_ms)

    gaps_tuple = tuple(gaps_list)
    gap_count = len(gaps_tuple)
    status = "GAP_DETECTED" if gap_count > 0 else "CONTINUOUS"
    last_id = prev_id if prev_id is not None else -1
    sha = _checkpoint_digest(
        symbol=symbol,
        source=source,
        last_trade_id=last_id,
        last_timestamp_ms=last_ts,
        cumulative_delta=cum_delta,
        total_volume=tot_vol,
        trade_count=count,
        continuity_status=status,
        gap_count=gap_count,
        gaps=gaps_tuple,
    )
    return CvdCheckpoint(
        symbol=symbol,
        source=source,
        last_trade_id=last_id,
        last_timestamp_ms=last_ts,
        cumulative_delta=cum_delta,
        total_volume=tot_vol,
        trade_count=count,
        continuity_status=status,
        gap_count=gap_count,
        gaps=gaps_tuple,
        checkpoint_sha256=sha,
    )


class CvdCheckpointStore:
    """Append-only SQLite checkpoint persistence backed by audit_events."""

    def save(self, db_path: Path | str, checkpoint: CvdCheckpoint, *, now_utc: datetime) -> str:
        if not checkpoint.verify():
            raise ValueError("CVD_CHECKPOINT_HASH_MISMATCH")
        ts = now_utc.astimezone(UTC).isoformat(timespec="microseconds")
        epoch_ms = int(now_utc.astimezone(UTC).timestamp() * 1000)
        payload = checkpoint.to_dict()
        with closing(sqlite3.connect(Path(db_path))) as con:
            con.execute(
                """INSERT INTO audit_events(
                    timestamp_utc,epoch_ms,correlation_id,event_type,source,symbol,entity_id,market_time_msc,payload_json
                ) VALUES(?,?,?,?,?,?,?,?,?)""",
                (
                    ts,
                    epoch_ms,
                    None,
                    EVENT_CVD_CHECKPOINT,
                    checkpoint.source,
                    checkpoint.symbol,
                    checkpoint.checkpoint_sha256,
                    checkpoint.last_timestamp_ms,
                    json.dumps(payload, sort_keys=True, ensure_ascii=False),
                ),
            )
            con.commit()
        return checkpoint.checkpoint_sha256

    def load_latest(
        self, db_path: Path | str, symbol: str, *, source: str = "local_agg_trades"
    ) -> CvdCheckpoint | None:
        with closing(sqlite3.connect(Path(db_path))) as con:
            row = con.execute(
                "SELECT payload_json FROM audit_events "
                "WHERE event_type=? AND symbol=? AND source=? "
                "ORDER BY id DESC LIMIT 1",
                (EVENT_CVD_CHECKPOINT, symbol, source),
            ).fetchone()
        if not row:
            return None
        cp = CvdCheckpoint.from_dict(json.loads(row[0]))
        if not cp.verify():
            raise ValueError("CVD_CHECKPOINT_HASH_MISMATCH")
        return cp
