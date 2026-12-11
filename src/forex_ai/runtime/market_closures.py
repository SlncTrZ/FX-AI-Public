"""Reviewed market-closure catalog for gap validation.

A missing bar interval is never accepted because it "looks like" a holiday.
It is accepted only when one explicit, Owner-reviewed closure entry covers the
whole missing interval for the exact canonical instrument. The catalog is
static (no network retrieval); malformed or absent catalogs grant no exemption.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterable

import yaml

from forex_ai.config import resolve_config_path
from forex_ai.mt5.symbols import canonical_instrument

UTC = timezone.utc
MAX_CLOSURE = timedelta(hours=18)  # reviewed maintenance windows may exceed one session day
MAX_CLOSURES = 200
_FIELDS = {"id", "symbols", "start_utc", "end_utc", "reason", "source", "reviewed_at_utc"}


class ClosureCatalogError(ValueError):
    """The reviewed closure catalog is missing fields or has invalid bounds."""


@dataclass(frozen=True)
class ClosureWindow:
    id: str
    symbols: tuple[str, ...]
    start_utc: datetime
    end_utc: datetime
    reason: str
    source: str
    reviewed_at_utc: datetime

    def covers(self, canonical_symbol: str, left: datetime, right: datetime,
               timeframe_seconds: int) -> bool:
        if canonical_symbol not in self.symbols:
            return False
        missing_start = left + timedelta(seconds=timeframe_seconds)
        missing_end = right
        # The last sampled bar may straddle the documented close; allow one
        # timeframe of boundary tolerance on the start only.
        tolerance = max(timedelta(minutes=30), timedelta(seconds=timeframe_seconds))
        return (self.start_utc - tolerance <= missing_start <= self.end_utc
                and missing_end <= self.end_utc)


def _instant(value: object, field: str) -> datetime:
    if not isinstance(value, str):
        raise ClosureCatalogError(f"CLOSURE_{field.upper()}_INVALID")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ClosureCatalogError(f"CLOSURE_{field.upper()}_INVALID") from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ClosureCatalogError(f"CLOSURE_{field.upper()}_INVALID")
    return parsed.astimezone(UTC)


def load_closures(path: Path | None = None) -> tuple[ClosureWindow, ...]:
    """Load and strictly validate the reviewed closure catalog.

    A missing file means "no exemptions", not "no market". An existing but
    invalid file raises so the caller can fail closed and surface the error.
    """
    selected = Path(path) if path is not None else resolve_config_path(
        "market-closures.yaml", env_var="FOREX_AI_MARKET_CLOSURES")
    if not selected.is_file() or selected.is_symlink():
        return ()
    try:
        raw = yaml.safe_load(selected.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, yaml.YAMLError) as exc:
        raise ClosureCatalogError("CLOSURE_CATALOG_UNREADABLE") from exc
    if (not isinstance(raw, dict) or set(raw) != {"schema_version", "closures"}
            or type(raw["schema_version"]) is not int or raw["schema_version"] != 1
            or not isinstance(raw["closures"], list)
            or len(raw["closures"]) > MAX_CLOSURES):
        raise ClosureCatalogError("CLOSURE_CATALOG_SCHEMA_INVALID")
    result: list[ClosureWindow] = []
    ids: set[str] = set()
    for entry in raw["closures"]:
        if not isinstance(entry, dict) or set(entry) != _FIELDS:
            raise ClosureCatalogError("CLOSURE_ENTRY_SCHEMA_INVALID")
        cid = entry["id"]
        if not isinstance(cid, str) or not cid or len(cid) > 80 or cid in ids:
            raise ClosureCatalogError("CLOSURE_ID_INVALID")
        symbols_raw = entry["symbols"]
        if (not isinstance(symbols_raw, list) or not symbols_raw
                or len(symbols_raw) > 20):
            raise ClosureCatalogError("CLOSURE_SYMBOLS_INVALID")
        symbols: list[str] = []
        for symbol in symbols_raw:
            if not isinstance(symbol, str):
                raise ClosureCatalogError("CLOSURE_SYMBOLS_INVALID")
            canonical = canonical_instrument(symbol) or symbol.upper()
            if canonical not in symbols:
                symbols.append(canonical)
        start = _instant(entry["start_utc"], "start_utc")
        end = _instant(entry["end_utc"], "end_utc")
        if end <= start or end - start > MAX_CLOSURE:
            raise ClosureCatalogError("CLOSURE_INTERVAL_INVALID")
        reason = entry["reason"]
        source = entry["source"]
        if (not isinstance(reason, str) or not reason.strip() or len(reason) > 160
                or not isinstance(source, str) or not source.strip() or len(source) > 320):
            raise ClosureCatalogError("CLOSURE_PROVENANCE_INVALID")
        reviewed = _instant(entry["reviewed_at_utc"], "reviewed_at_utc")
        ids.add(cid)
        result.append(ClosureWindow(
            id=cid, symbols=tuple(symbols), start_utc=start, end_utc=end,
            reason=reason.strip(), source=source.strip(), reviewed_at_utc=reviewed,
        ))
    return tuple(result)


def closure_covering(symbol: str, left: datetime, right: datetime,
                     timeframe_seconds: int, *, closures: Iterable[ClosureWindow] | None = None
                     ) -> ClosureWindow | None:
    """Return the single reviewed closure that fully covers this missing interval."""
    canonical = canonical_instrument(symbol) or str(symbol).upper()
    if not canonical or timeframe_seconds <= 0:
        return None
    catalog = tuple(closures) if closures is not None else load_closures()
    for window in catalog:
        if window.covers(canonical, left, right, timeframe_seconds):
            return window
    return None
