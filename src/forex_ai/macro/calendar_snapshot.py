"""Calendar Snapshot — Account-independent schedule and deterministic ENTRY blackout evidence.
Wing: macro | Topic: calendar_snapshot | Updated: 2026-12-10 15:05
"""
from __future__ import annotations

import json
import os
from collections import defaultdict
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import NamedTemporaryFile
from zoneinfo import ZoneInfo

import httpx

from forex_ai.macro.economic_calendar import (
    CURRENCY_ASSETS,
    CalendarUnavailable,
    calendar_blackout_minutes,
    canonical_calendar_symbol,
    evaluate_event,
)

SOURCE = "https://nfs.faireconomy.media/ff_calendar_thisweek.json"
MAX_AGE = timedelta(minutes=45)
ASSETS = frozenset(asset for assets in CURRENCY_ASSETS.values() for asset in assets)
SOURCE_ZONE = "America/New_York"
MAX_EVENTS = 1024
MAX_HISTORY_EVENTS = 512
HISTORY_RETENTION = timedelta(days=60)
MAX_BYTES = 512 * 1024


def store_path() -> Path:
    return Path.home() / ".local/share/forex-ai/market-calendar.json"


def history_path_for(path: Path) -> Path:
    return path.with_name(f"{path.stem}-history.json")


def _atomic_write_bytes(path: Path, encoded: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with NamedTemporaryFile(dir=path.parent, delete=False) as temp:
            temporary = Path(temp.name)
            temp.write(encoded)
            temp.flush()
            os.fsync(temp.fileno())
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _time(value: str) -> datetime:
    dt = datetime.fromisoformat(value)
    if dt.utcoffset() is None:
        raise ValueError("CALENDAR_NAIVE_TIMESTAMP")
    return dt.astimezone(UTC)


def _week(now: datetime) -> tuple[datetime, datetime]:
    local = now.astimezone(ZoneInfo(SOURCE_ZONE))
    start = local.replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=(local.weekday() + 1) % 7)
    return start.astimezone(UTC), (start + timedelta(days=7)).astimezone(UTC)


def _next_week_end(start_utc: datetime) -> datetime:
    local_start = start_utc.astimezone(ZoneInfo(SOURCE_ZONE))
    return (local_start + timedelta(days=14)).astimezone(UTC)


def fetch() -> list:
    try:
        with httpx.Client(timeout=10) as client, client.stream("GET", SOURCE) as response:
            response.raise_for_status()
            body = bytearray()
            for chunk in response.iter_bytes():
                if len(body) + len(chunk) > MAX_BYTES:
                    raise CalendarUnavailable("CALENDAR_SOURCE_TOO_LARGE")
                body.extend(chunk)
            return json.loads(body)
    except (httpx.HTTPError, ValueError) as exc:
        raise CalendarUnavailable("CALENDAR_SOURCE_UNAVAILABLE") from exc


def _update_history(path: Path, now: datetime, events: list[dict]) -> None:
    hist_file = history_path_for(path)
    cutoff = now - HISTORY_RETENTION
    retained: dict[tuple[str, str, str], dict] = {}
    try:
        if hist_file.is_file() and not hist_file.is_symlink():
            raw = hist_file.read_bytes()
            if len(raw) <= MAX_BYTES:
                existing = json.loads(raw)
                if isinstance(existing, dict) and isinstance(existing.get("events"), list):
                    for item in existing["events"]:
                        if not isinstance(item, dict):
                            continue
                        at = _time(str(item.get("starts_at_utc") or ""))
                        if at >= cutoff and item.get("blackout_start_utc") and item.get("blackout_end_utc"):
                            key = (at.isoformat(), str(item.get("currency") or ""), str(item.get("name") or ""))
                            retained[key] = item
    except (OSError, ValueError, TypeError, KeyError):
        retained = {}
    for event in events:
        if not event.get("affected_assets") or not event.get("blackout_start_utc") or not event.get("blackout_end_utc"):
            continue
        at = _time(event["starts_at_utc"])
        if at >= cutoff:
            retained[(at.isoformat(), event["currency"], event["name"])] = event
    ordered = [retained[k] for k in sorted(retained)][-MAX_HISTORY_EVENTS:]
    payload = {"schema_version": 1, "updated_at_utc": now.isoformat(), "events": ordered}
    encoded = json.dumps(payload, ensure_ascii=False, allow_nan=False).encode("utf-8")
    if len(encoded) <= MAX_BYTES:
        _atomic_write_bytes(hist_file, encoded)


def refresh(path: Path, now: datetime, rows: list) -> dict:
    start, end = _week(now)
    next_end = _next_week_end(start)
    if not isinstance(rows, list) or not 0 < len(rows) <= MAX_EVENTS:
        raise CalendarUnavailable("CALENDAR_UNVERIFIED_WEEK")
    try:
        pre, post = calendar_blackout_minutes()
        if not (0 <= pre <= 120 and 0 <= post <= 120):
            raise ValueError("CALENDAR_INVALID_WINDOW")
        events = {}
        verified_at = now.isoformat()
        has_current_week = False
        has_next_week = False
        for row in rows:
            at, name, currency, impact = _time(row["date"]), row["title"], row["country"], row.get("impact")
            if (not start <= at < next_end or not isinstance(name, str) or not 0 < len(name.strip()) <= 256
                    or not isinstance(currency, str) or not 0 < len(currency.strip()) <= 8
                    or (impact is not None and (not isinstance(impact, str) or len(impact) > 32))):
                raise ValueError("CALENDAR_UNVERIFIED_EVENT")
            if at < end:
                has_current_week = True
            else:
                has_next_week = True
            currency = currency.strip().upper()
            # Only the structured source and deterministic policy may set windows.
            verdict = evaluate_event(name.strip(), currency, at, None, reported_impact=impact)
            events[at, currency, name.strip()] = {
                "name": name.strip(), "currency": currency, "impact": impact,
                "starts_at_utc": at.isoformat(), "affected_assets": verdict["affected_assets"],
                "blackout_start_utc": (at - timedelta(minutes=pre)).isoformat() if verdict["is_critical"] else None,
                "blackout_end_utc": (at + timedelta(minutes=post)).isoformat() if verdict["is_critical"] else None,
            }
        if has_next_week and not has_current_week:
            # Feed rolled over early before Sunday 00:00 NY: require verified current-week
            # events already on disk so [start, end) is never implicitly treated as empty.
            prior_state, prior_data = _read(now, path)
            if prior_state not in {"FRESH", "COVERAGE_UNVERIFIED"} or _time(prior_data["coverage_start_utc"]) != start:
                raise ValueError("CALENDAR_CURRENT_WEEK_EVIDENCE_REQUIRED")
            # Freshness of the union is bounded by its oldest evidence. A
            # next-week refresh must never renew this week's verification.
            verified_at = prior_data["updated_at_utc"]
            for prior_event in prior_data["events"]:
                prior_at = _time(prior_event["starts_at_utc"])
                if start <= prior_at < end:
                    prior_name = prior_event["name"]
                    prior_curr = prior_event["currency"]
                    prior_impact = prior_event.get("impact")
                    verdict = evaluate_event(prior_name, prior_curr, prior_at, None, reported_impact=prior_impact)
                    events[prior_at, prior_curr, prior_name] = {
                        "name": prior_name, "currency": prior_curr, "impact": prior_impact,
                        "starts_at_utc": prior_at.isoformat(), "affected_assets": verdict["affected_assets"],
                        "blackout_start_utc": (prior_at - timedelta(minutes=pre)).isoformat() if verdict["is_critical"] else None,
                        "blackout_end_utc": (prior_at + timedelta(minutes=post)).isoformat() if verdict["is_critical"] else None,
                    }
        coverage_end = next_end if has_next_week else end
        if len(events) > MAX_EVENTS:
            raise ValueError("CALENDAR_TOO_MANY_EVENTS")
    except (ValueError, KeyError, TypeError, AttributeError) as exc:
        raise CalendarUnavailable("CALENDAR_INVALID_SOURCE_EVENT") from exc
    ordered_events = [events[k] for k in sorted(events)]
    data = {"schema_version": 1, "source": SOURCE, "updated_at_utc": verified_at,
            "coverage_start_utc": start.isoformat(), "coverage_end_utc": coverage_end.isoformat(),
            "pre_minutes": pre, "post_minutes": post, "events": ordered_events}
    encoded = json.dumps(data, ensure_ascii=False, allow_nan=False).encode("utf-8")
    if len(encoded) > MAX_BYTES:
        raise CalendarUnavailable("CALENDAR_SNAPSHOT_TOO_LARGE")
    _atomic_write_bytes(path, encoded)
    _update_history(path, now, ordered_events)
    return data


def _read(now: datetime, path: Path) -> tuple[str, dict]:
    try:
        with path.open("rb") as stream:
            raw = stream.read(MAX_BYTES + 1)
        if len(raw) > MAX_BYTES:
            raise ValueError("CALENDAR_SNAPSHOT_TOO_LARGE")
        data = json.loads(raw)
        if not isinstance(data, dict) or data["schema_version"] != 1 or data["source"] != SOURCE:
            raise ValueError("CALENDAR_SNAPSHOT_SCHEMA")
        updated = _time(data["updated_at_utc"])
        start, end = _time(data["coverage_start_utc"]), _time(data["coverage_end_utc"])
        expected_start, expected_end = _week(updated)
        if start != expected_start or end not in (expected_end, _next_week_end(expected_start)):
            raise ValueError("CALENDAR_SNAPSHOT_COVERAGE")
        pre, post = data["pre_minutes"], data["post_minutes"]
        if not all(type(x) is int and 0 <= x <= 120 for x in (pre, post)):
            raise ValueError("CALENDAR_SNAPSHOT_WINDOW")
        if not isinstance(data["events"], list) or not 0 < len(data["events"]) <= MAX_EVENTS:
            raise ValueError("CALENDAR_SNAPSHOT_EVENTS")
        for event in data["events"]:
            at = _time(event["starts_at_utc"])
            assets = event["affected_assets"]
            if not (start <= at < end and isinstance(assets, list) and set(assets) <= ASSETS
                    and isinstance(event["name"], str) and isinstance(event["currency"], str)):
                raise ValueError("CALENDAR_SNAPSHOT_EVENT")
            bounds = event["blackout_start_utc"], event["blackout_end_utc"]
            if assets:
                if tuple(map(_time, bounds)) != (at - timedelta(minutes=pre), at + timedelta(minutes=post)):
                    raise ValueError("CALENDAR_SNAPSHOT_EVENT_WINDOW")
            elif bounds != (None, None):
                raise ValueError("CALENDAR_SNAPSHOT_EVENT_WINDOW")
    except FileNotFoundError:
        return "MISSING", {}
    except (ValueError, TypeError, KeyError, OSError, AttributeError):
        return "INVALID", {}
    if not timedelta(0) <= now - updated <= MAX_AGE:
        return "STALE", data
    if now - timedelta(minutes=post) < start or now + timedelta(minutes=pre) >= end:
        return "COVERAGE_UNVERIFIED", data
    return "FRESH", data


def read_blackout_windows(path: Path | None = None) -> dict[str, list[tuple[datetime, datetime]]]:
    """Return critical blackout windows keyed by canonical symbol from snapshot & rolling history."""
    target = path or store_path()
    windows: dict[str, set[tuple[datetime, datetime]]] = defaultdict(set)
    for candidate in (history_path_for(target), target):
        try:
            if not candidate.is_file() or candidate.is_symlink():
                continue
            raw = candidate.read_bytes()
            if len(raw) > MAX_BYTES:
                continue
            data = json.loads(raw)
            if not isinstance(data, dict) or not isinstance(data.get("events"), list):
                continue
            for event in data["events"]:
                if not isinstance(event, dict):
                    continue
                b_start, b_end = event.get("blackout_start_utc"), event.get("blackout_end_utc")
                assets = event.get("affected_assets")
                if not b_start or not b_end or not isinstance(assets, list):
                    continue
                impact = str(event.get("impact") or "HIGH").strip().upper()
                if impact in {"LOW", "MEDIUM", "MODERATE", "HOLIDAY", "NON-ECONOMIC"}:
                    continue
                start_dt, end_dt = _time(str(b_start)), _time(str(b_end))
                if start_dt <= end_dt:
                    for asset in assets:
                        sym = canonical_calendar_symbol(str(asset))
                        if sym in ASSETS:
                            windows[sym].add((start_dt, end_dt))
        except (OSError, ValueError, TypeError, KeyError):
            continue
    return {sym: sorted(spans) for sym, spans in windows.items()}


def status(now: datetime, *, path: Path | None = None) -> dict:
    state, data = _read(now, path or store_path())
    upcoming = [e for e in data.get("events", []) if _time(e["starts_at_utc"]) >= now
                or e["blackout_end_utc"] and _time(e["blackout_end_utc"]) >= now][:30]
    return {"state": state, "source": SOURCE, "max_age_minutes": 45, "upcoming": upcoming,
            **{key: data.get(key) for key in ("updated_at_utc", "coverage_end_utc", "pre_minutes", "post_minutes")}}


def entry_guard(symbol: str, now: datetime, *, path: Path | None = None) -> tuple[str | None, dict | None]:
    target = canonical_calendar_symbol(symbol)
    if target not in ASSETS:
        return "ECONOMIC_CALENDAR_SYMBOL_UNSUPPORTED", None
    state, data = _read(now, path or store_path())
    if state != "FRESH":
        return f"ECONOMIC_CALENDAR_{state}", None
    for event in data["events"]:
        if target in event["affected_assets"] and _time(event["blackout_start_utc"]) <= now <= _time(event["blackout_end_utc"]):
            return "MACRO_EVENT_BLACKOUT", event
    return None, None
