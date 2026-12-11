"""Read-only, bounded Parquet adapter for Exness-labeled historical Bid/Ask data.

Archives do not contain MT5 tick flags and do not have broker-exact parity.
Strict mode blocks official backtests. Structural-only mode is explicitly
limited to engineering QA with no performance acceptance.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone, timedelta
from hashlib import sha256
import json
from pathlib import Path
from typing import Iterator

from forex_ai.research.tick_replay import HistoricalTick, TickReplayBlocked, _ms

UTC = timezone.utc


@dataclass(frozen=True)
class TickArchiveMonth:
    symbol: str
    year: int
    month: int
    parquet_file: Path
    expected_sha256: str
    csv_rows: int
    source_has_flags: bool


def _months(start_msc: int, end_msc: int) -> Iterator[tuple[int, int]]:
    if type(start_msc) is not int or type(end_msc) is not int or start_msc >= end_msc:
        raise TickReplayBlocked("INVALID_REQUESTED_TIME_RANGE")
    begin = datetime.fromtimestamp(start_msc / 1000, tz=UTC)
    finish = datetime.fromtimestamp((end_msc - 1) / 1000, tz=UTC)
    year, month = begin.year, begin.month
    while (year, month) <= (finish.year, finish.month):
        yield year, month
        if month == 12:
            year, month = year + 1, 1
        else:
            month += 1


def preflight_exness_archive(
    root: Path, symbol: str, start_msc: int, end_msc: int,
    *, engineering_only: bool = False,
) -> tuple[TickArchiveMonth, ...]:
    """Fail before reading prices when month, QA or broker parity is unverified.

    Never upgrades public source labeling into verified broker tick identity.
    """
    if symbol not in {"XAUUSDm", "BTCUSDm"}:
        raise TickReplayBlocked("BROKER_SYMBOL_NOT_IN_RESEARCH_UNIVERSE")
    base = Path(root)
    if not base.is_dir():
        raise TickReplayBlocked("TICK_ARCHIVE_DIRECTORY_UNAVAILABLE")
    qa_index = base / "manifests" / "all_qa_v1.json"
    if not qa_index.is_file():
        raise TickReplayBlocked("TICK_QA_INDEX_MISSING")
    source = json.loads(qa_index.read_text(encoding="utf-8"))
    if source.get("acceptance_status") != "STRUCTURAL_QA_ONLY_NOT_TICK_BACKTEST_READY":
        raise TickReplayBlocked("UNRECOGNIZED_SOURCE_QA_CONTRACT")
    if not engineering_only:
        # This archive is public Exness-labeled, NOT verified tick-identical to
        # the configured MT5 broker. No override for official execution.
        raise TickReplayBlocked("BLOCKED_DATA_BROKER_PARITY_UNVERIFIED")
    # A newer QA overlay can veto a month previously accepted by v1.
    # Historical broker gaps must be reviewed per symbol, NOT inferred
    # harmless using generic weekend/rollover assumptions.
    overlay_path = base / "manifests" / "all_qa_v4.json"
    blocked_full_day_months: set[str] = set()
    if overlay_path.is_file():
        overlay = json.loads(overlay_path.read_text(encoding="utf-8"))
        if (overlay.get("schema") !=
                "fx-ai-tick-acceptance-overlay-v4-symbol-specific-gap-classification" or
                overlay.get("historical_broker_execution_acceptance") != "BLOCKED_DATA"):
            raise TickReplayBlocked("UNKNOWN_NEWER_TICK_QA_OVERLAY")
        blocked = overlay.get("blocked_full_day_ranges")
        if not isinstance(blocked, dict):
            raise TickReplayBlocked("INVALID_TICK_QA_V4_BLOCKED_DAY_SCHEMA")
        blocked_full_day_months = set(blocked)
    files: list[TickArchiveMonth] = []
    for year, month in _months(start_msc, end_msc):
        month_key = f"{symbol}:{year}-{month:02}"
        if month_key in blocked_full_day_months:
            raise TickReplayBlocked(f"BLOCKED_DATA_QA_V4_FULL_DAY_GAP:{month_key}")
        qa_path = base / "qa" / "monthly-v1" / symbol / str(year) / f"{month:02}.json"
        parquet = base / "parquet-v1" / symbol / str(year) / f"{month:02}.parquet"
        if not qa_path.is_file() or not parquet.is_file():
            raise TickReplayBlocked(f"BLOCKED_DATA_MONTHLY_QA_OR_PARQUET_MISSING:{symbol}:{year}-{month:02}")
        d = json.loads(qa_path.read_text(encoding="utf-8"))
        if (d.get("status") != "STRUCTURAL_QA_PASS_AND_PARQUET" or
                d.get("requires_gap_review") or
                d.get("symbol") != symbol or d.get("year") != year or
                d.get("month") != month or
                not d.get("parquet_sha256") or
                not d.get("csv_rows") or
                d.get("parquet_rows") != d.get("csv_rows") or
                d.get("stored_parquet_relpath") != parquet.relative_to(base).as_posix()):
            raise TickReplayBlocked(f"BLOCKED_DATA_MONTHLY_SOURCE_QA:{symbol}:{year}-{month:02}")
        files.append(TickArchiveMonth(
            symbol, year, month, parquet, d["parquet_sha256"], d["csv_rows"],
            bool(d.get("source_has_mt5_tick_flags")),
        ))
    return tuple(files)


def _hash_file(path: Path) -> str:
    h = sha256()
    with path.open("rb") as f:
        while block := f.read(1024 * 1024):
            h.update(block)
    return h.hexdigest()


def iter_exness_archive_ticks(
    months: tuple[TickArchiveMonth, ...],
    start_msc: int,
    end_msc: int,
    *,
    verify_sha256: bool = True,
    batch_size: int = 32768,
) -> Iterator[HistoricalTick]:
    """Stream native archive row order; never sort ticks or drop equal timestamps.

    Engineering-only: this deliberately does not attach guessed MT5 flags.
    """
    if not months or batch_size < 1:
        raise TickReplayBlocked("EMPTY_OR_INVALID_TICK_INPUT")
    try:
        import pyarrow.parquet as pq
    except ImportError as exc:
        raise TickReplayBlocked("PYARROW_MISSING_ON_ENGINEERING_HOST") from exc
    previous_time: int | None = None
    previous_sequence: int | None = None
    yielded = 0
    for month in months:
        if verify_sha256 and _hash_file(month.parquet_file) != month.expected_sha256:
            raise TickReplayBlocked("PARQUET_SHA256_MISMATCH")
        parquet = pq.ParquetFile(month.parquet_file)
        expected = ["time_msc", "bid_u6", "ask_u6", "source_sequence"]
        if not all(key in parquet.schema.names for key in expected):
            raise TickReplayBlocked("PARQUET_REQUIRED_COLUMNS_MISSING")
        if parquet.metadata.num_rows != month.csv_rows:
            raise TickReplayBlocked("PARQUET_ROW_COUNT_MISMATCH")
        for batch in parquet.iter_batches(batch_size=batch_size, columns=expected):
            values = batch.to_pydict()
            for time_msc, bid, ask, seq in zip(*(values[k] for k in expected)):
                time_msc = int(time_msc)
                if time_msc < start_msc or time_msc >= end_msc:
                    continue
                if previous_time is not None and (
                    time_msc < previous_time or
                    (time_msc == previous_time and int(seq) <= previous_sequence)
                ):
                    raise TickReplayBlocked("PARQUET_TICK_ORDER_AMBIGUOUS")
                tick = HistoricalTick(month.symbol, time_msc, int(bid), int(ask), int(seq))
                previous_time, previous_sequence = time_msc, int(seq)
                yielded += 1
                yield tick
    if yielded == 0:
        raise TickReplayBlocked("REQUESTED_RANGE_HAS_NO_VERIFIED_TICKS")
