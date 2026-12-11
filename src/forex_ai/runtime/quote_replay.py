"""Durable broker tick replay for independent candidate signal tracking.

Reads MT5 history only. Every candidate is already persisted in missed_setups_v1
*before* execution risk gates. This worker makes no broker order requests.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import datetime, timezone
from forex_ai.journal.db import session
from forex_ai.dashboard.ticks import read_tick_history, MAX_BATCH

UTC = timezone.utc
MAX_WINDOW_MS = 5 * 60 * 1000
MAX_WINDOWS_PER_PASS = 4
# Bound broker catch-up, but mark skipped history before moving the cursor.
MAX_LOOKBACK_MS = 6 * 60 * 60 * 1000


def bound_replay_start(end_ms: int, last_ms: int, max_lookback_ms: int = MAX_LOOKBACK_MS) -> int:
    """Clamp a replay start into the recent window; never grind through old history."""
    if type(end_ms) is not int or type(last_ms) is not int or type(max_lookback_ms) is not int:
        raise ValueError("MISSED_REPLAY_WINDOW_INVALID")
    if max_lookback_ms <= 0:
        raise ValueError("MISSED_REPLAY_LOOKBACK_INVALID")
    floor = max(0, end_ms - max_lookback_ms)
    return max(min(last_ms, end_ms), floor)


@dataclass(frozen=True)
class _HistoryGap:
    time_ms: int
    total: int


def _cursor_key(symbol: str, account_fingerprint: str | None = None) -> str:
    return f"{account_fingerprint}:{symbol}" if account_fingerprint else symbol


def _cursor_seed(con, tracker, symbol: str, end_ms: int, *, account_fingerprint: str | None = None) -> int:
    """Start from the oldest unresolved candidate, not the last two seconds."""
    sql = """SELECT MIN(generated_at_utc) FROM missed_setups_v1
             WHERE symbol=? AND status IN ('DETECTED','WAITING_ENTRY','OPEN_SIMULATED')"""
    params: list = [symbol]
    policy_hash = getattr(tracker, "policy_hash", None)
    if policy_hash:
        sql += " AND simulation_policy_hash=?"
        params.append(policy_hash)
    if account_fingerprint is not None:
        sql += " AND json_extract(payload_json, '$.account_identity_fingerprint')=?"
        params.append(account_fingerprint)
    exists = con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='missed_setups_v1'").fetchone()
    earliest = con.execute(sql, params).fetchone()[0] if exists else None
    if earliest:
        instant = datetime.fromisoformat(str(earliest).replace("Z", "+00:00"))
        if instant.tzinfo is None:
            raise ValueError("MISSED_GENERATION_TIMEZONE_REQUIRED")
        return max(0, min(end_ms, int(instant.timestamp() * 1000)))
    return max(0, end_ms - 2000)


def _rewind_unseen_candidates(con, tracker, symbol: str, row, *, account_fingerprint: str | None = None):
    """Revisit a late-persisted candidate exactly once, even with a live cursor.

    The scanner may timestamp a candidate before slow advisory/risk work
    finishes; the independent quote worker can already be ahead. A durable
    seed journal and cursor rewind must be committed atomically.
    """
    exists = con.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='missed_setups_v1'"
    ).fetchone()
    if not exists:
        return row
    con.execute("""CREATE TABLE IF NOT EXISTS missed_replay_seeds_v1(
        candidate_id TEXT NOT NULL, simulation_policy_hash TEXT NOT NULL,
        seed_ms INTEGER NOT NULL, PRIMARY KEY(candidate_id, simulation_policy_hash)
    )""")
    sql = """SELECT m.candidate_id,m.simulation_policy_hash,m.generated_at_utc
             FROM missed_setups_v1 AS m
             LEFT JOIN missed_replay_seeds_v1 AS s
               ON m.candidate_id=s.candidate_id
              AND m.simulation_policy_hash=s.simulation_policy_hash
             WHERE m.symbol=? AND m.status IN ('DETECTED','WAITING_ENTRY','OPEN_SIMULATED')
               AND COALESCE(m.quote_watermark,'')=''
               AND s.candidate_id IS NULL"""
    params: list = [symbol]
    policy = getattr(tracker, "policy_hash", None)
    if policy:
        sql += " AND m.simulation_policy_hash=?"
        params.append(policy)
    if account_fingerprint is not None:
        sql += " AND json_extract(m.payload_json, '$.account_identity_fingerprint')=?"
        params.append(account_fingerprint)
    sql += " ORDER BY m.generated_at_utc LIMIT 100"
    last = int(row["last_ms"])
    rewind = last
    seeded = False
    cursor_key = _cursor_key(symbol, account_fingerprint)
    for candidate_id, policy_hash, generated_at in con.execute(sql, params):
        dt = datetime.fromisoformat(str(generated_at).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            raise ValueError("MISSED_GENERATION_TIMEZONE_REQUIRED")
        at_ms = max(0, int(dt.timestamp()*1000))
        if at_ms > last:
            continue
        inserted = con.execute(
            "INSERT OR IGNORE INTO missed_replay_seeds_v1 VALUES (?,?,?)",
            (candidate_id, policy_hash, at_ms),
        )
        seeded |= inserted.rowcount > 0
        rewind = min(rewind, at_ms)
    if seeded:
        con.execute(
            "UPDATE missed_broker_cursors_v1 SET last_ms=?,boundary_json='[]' WHERE symbol=?",
            (rewind, cursor_key),
        )
        return con.execute(
            "SELECT last_ms,boundary_json FROM missed_broker_cursors_v1 WHERE symbol=?",
            (cursor_key,),
        ).fetchone()
    return row


def fast_forward_missed_cursors(db_path, symbols, end_ms: int, *, account_fingerprint: str | None = None) -> int:
    """Advance idle replay cursors so a future candidate never re-reads closed history.

    Safe only while ``missed_setups_v1`` has no unresolved setup: no simulated
    candidate needs the skipped interval. A late-persisted candidate is still
    rewound by ``_rewind_unseen_candidates`` because its generation time is
    older than the fast-forwarded cursor.
    """
    if not symbols:
        return 0
    if type(end_ms) is not int or end_ms < 0:
        raise ValueError("MISSED_REPLAY_WINDOW_INVALID")
    updated = 0
    with session(db_path) as con:
        con.execute("""CREATE TABLE IF NOT EXISTS missed_broker_cursors_v1(
            symbol TEXT PRIMARY KEY, last_ms INTEGER NOT NULL, boundary_json TEXT NOT NULL)""")
        for symbol in symbols:
            cursor_key = _cursor_key(symbol, account_fingerprint)
            cur = con.execute(
                "UPDATE missed_broker_cursors_v1 SET last_ms=?, boundary_json='[]' "
                "WHERE symbol=? AND last_ms<?",
                (end_ms, cursor_key, end_ms),
            )
            updated += cur.rowcount if cur.rowcount and cur.rowcount > 0 else 0
    return updated


def _checkpoint(db, symbol: str, last_ms: int, seen: set[str]) -> None:
    with session(db) as con:
        con.execute(
            """INSERT INTO missed_broker_cursors_v1(symbol,last_ms,boundary_json)
               VALUES(?,?,?)
               ON CONFLICT(symbol) DO UPDATE SET
                   last_ms=excluded.last_ms,boundary_json=excluded.boundary_json""",
            (symbol, last_ms, json.dumps(sorted(seen))),
        )


def _complete_ticks(client, tracker, symbol: str, start: int, end: int, *, account_fingerprint: str | None = None):
    """Yield the entire closed range, recursively splitting saturated windows.

    read_tick_history returns the *last* MAX_BATCH ticks on overflow; those
    must never be used as if they are a complete historical replay.
    """
    evidence = read_tick_history(client, symbol, start, end)
    total = evidence.get("total")
    rows = evidence.get("ticks")
    if type(total) is not int or total < 0 or not isinstance(rows, (list, tuple)):
        raise RuntimeError("BROKER_HISTORY_MALFORMED")
    if total > MAX_BATCH:
        if end <= start:
            yield _HistoryGap(start, total)
            return
        middle = start + (end - start) // 2
        yield from _complete_ticks(client, tracker, symbol, start, middle, account_fingerprint=account_fingerprint)
        yield from _complete_ticks(client, tracker, symbol, middle + 1, end, account_fingerprint=account_fingerprint)
        return
    if total != len(rows):
        raise RuntimeError("BROKER_HISTORY_TRUNCATED")
    for row in sorted(rows, key=lambda item: int(item[0])):
        if not isinstance(row, (list, tuple)) or len(row) != 4:
            raise RuntimeError("BROKER_HISTORY_MALFORMED_TICK")
        yield row


def replay_symbol(
    client, tracker, symbol: str, end_ms: int, *,
    max_windows: int = MAX_WINDOWS_PER_PASS,
    account_fingerprint: str | None = None,
) -> int:
    """Replay a bounded historic catch-up with durable, idempotent cursors.

    One call advances at most four five-minute windows by default. A worker
    loops continuously, so a multi-hour backlog catches up without one huge
    broker request. Successful historical windows checkpoint even if no tick
    was emitted. The current (live) window retains the last real tick as its
    cursor so a later same-millisecond quote is not skipped.
    """
    if type(end_ms) is not int or end_ms < 0 or type(max_windows) is not int or not 1 <= max_windows <= 1000:
        raise ValueError("MISSED_REPLAY_WINDOW_INVALID")
    db = tracker.db_path
    cursor_key = _cursor_key(symbol, account_fingerprint)
    with session(db) as con:
        con.execute("""CREATE TABLE IF NOT EXISTS missed_broker_cursors_v1(
            symbol TEXT PRIMARY KEY, last_ms INTEGER NOT NULL, boundary_json TEXT NOT NULL)""")
        row = con.execute(
            "SELECT last_ms,boundary_json FROM missed_broker_cursors_v1 WHERE symbol=?", (cursor_key,),
        ).fetchone()
        if row is None:
            first = _cursor_seed(con, tracker, symbol, end_ms, account_fingerprint=account_fingerprint)
            con.execute(
                "INSERT OR IGNORE INTO missed_broker_cursors_v1 VALUES (?, ?, '[]')",
                (cursor_key, first),
            )
            row = con.execute(
                "SELECT last_ms,boundary_json FROM missed_broker_cursors_v1 WHERE symbol=?", (cursor_key,),
            ).fetchone()
        row = _rewind_unseen_candidates(con, tracker, symbol, row, account_fingerprint=account_fingerprint)
    last = int(row["last_ms"])
    bounded = bound_replay_start(end_ms, last)
    if bounded > last:
        # Mark affected setups before advancing. If this fails, never checkpoint the skip.
        gap_kw = {"account_fingerprint": account_fingerprint} if account_fingerprint is not None else {}
        tracker.on_gap(
            symbol, reason="REPLAY_LOOKBACK_CLAMP",
            start_time_utc=datetime.fromtimestamp(last / 1000, UTC),
            end_time_utc=datetime.fromtimestamp(bounded / 1000, UTC),
            evidence={"from_ms": last, "resume_ms": bounded},
            **gap_kw,
        )
    seen: set[str] = set()
    if bounded != last:
        _checkpoint(db, cursor_key, bounded, seen)
        last = bounded
    else:
        try:
            boundary = json.loads(row["boundary_json"])
        except (TypeError, ValueError) as exc:
            raise ValueError("MISSED_REPLAY_BOUNDARY_INVALID") from exc
        if not isinstance(boundary, list) or not all(isinstance(item, str) for item in boundary):
            raise ValueError("MISSED_REPLAY_BOUNDARY_INVALID")
        seen.update(boundary)
    count = 0
    chunk = []
    tick_kw = {"account_fingerprint": account_fingerprint} if account_fingerprint is not None else {}

    def flush():
        if not chunk:
            return
        if hasattr(tracker, "on_ticks"):
            tracker.on_ticks(symbol, chunk, account_fingerprint=account_fingerprint)
        else:
            for bid, ask, instant, key in chunk:
                tracker.on_tick(symbol, bid=bid, ask=ask, time_utc=instant, quote_id=key, **tick_kw)
        chunk.clear()

    checkpoint_state = (last, seen.copy())

    def checkpoint_if_changed():
        nonlocal checkpoint_state
        if checkpoint_state != (last, seen):
            _checkpoint(db, cursor_key, last, seen)
            checkpoint_state = (last, seen.copy())

    next_start = last
    for _ in range(max_windows):
        if next_start > end_ms:
            break
        window_end = min(end_ms, next_start + MAX_WINDOW_MS)
        for item in _complete_ticks(client, tracker, symbol, next_start, window_end, account_fingerprint=account_fingerprint):
            if isinstance(item, _HistoryGap):
                flush()
                if callable(getattr(tracker, 'on_gap', None)):
                    instant = datetime.fromtimestamp(item.time_ms / 1000, UTC)
                    tracker.on_gap(symbol=symbol, reason='BROKER_HISTORY_UNRESOLVED_SATURATION',
                                   start_time_utc=instant, end_time_utc=instant,
                                   evidence={'reported_total': item.total, 'limit': MAX_BATCH}, **tick_kw)
                last, seen = max(last, item.time_ms + 1), set()
                checkpoint_if_changed()
                continue
            ms = int(item[0])
            if ms < last or ms > window_end:
                raise RuntimeError("BROKER_HISTORY_OUT_OF_WINDOW")
            key = hashlib.sha256(json.dumps(list(item), separators=(",", ":")).encode()).hexdigest()
            if ms == last and key in seen:
                continue
            if ms > last:
                seen = set()
                last = ms
            chunk.append((float(item[1]), float(item[2]), datetime.fromtimestamp(ms / 1000, UTC), key))
            seen.add(key)
            count += 1
            # Batch checkpoints reduce replay write amplification. Candidate
            # status CAS/watermarks make any crash-between-checkpoints safe.
            if len(chunk) == 128:
                flush()
                checkpoint_if_changed()
        flush()
        # A completed *historic* window can move its cursor to its end.
        # Keep the live window at the last actual tick, preserving boundary
        # identities across repeated polls.
        if window_end < end_ms:
            if last < window_end:
                last, seen = window_end, set()
            checkpoint_if_changed()
            next_start = window_end + 1
        else:
            checkpoint_if_changed()
            break
    return count
