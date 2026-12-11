"""Isolated MT5 tick-history collector with bounded in-memory SSE fan-out.

One read-only MT5 session serves every browser. No order API is called and no
per-tick SQLite writes occur. Copy-ticks history (not symbol_info_tick) lets us
recover multiple changes between polls; saturation and lag are explicit gaps.
"""
from __future__ import annotations

import logging
import math
import threading
import time
import uuid
from collections import Counter, deque
from collections.abc import Callable, Mapping
from typing import Any

from forex_ai.config import RuntimeConfig, load_runtime_config
from forex_ai.integration.adapters import broker_utc_offset_seconds
from forex_ai.mt5.client import MT5Client

LOG = logging.getLogger(__name__)
MAX_BATCH = 4000
MAX_RING = 12000
POLL_SECONDS = 0.35
IDLE_SECONDS = 60
HISTORY_ERROR = "BROKER_TICK_HISTORY_UNAVAILABLE"


def read_tick_history(client: MT5Client, symbol: str, start_ms: int, end_ms: int,
                      *, limit: int = MAX_BATCH) -> dict:
    """Query broker tick history; transport only primitive fields over RPyC."""
    if not symbol or limit < 1:
        raise ValueError("invalid symbol/limit")
    offset_ms = broker_utc_offset_seconds() * 1000
    server_start_ms = start_ms + offset_ms
    server_end_ms = end_ms + offset_ms
    start = f"datetime.datetime.fromtimestamp({server_start_ms / 1000!r}, datetime.timezone.utc)"
    end = f"datetime.datetime.fromtimestamp({server_end_ms / 1000!r}, datetime.timezone.utc)"
    code = (
        "(lambda rows: None if rows is None else "
        "{'total':int(len(rows)), 'ticks':[(int(x['time_msc']) - " + str(offset_ms) + ",float(x['bid']),"
        "float(x['ask']),int(x['flags'])) for x in rows[-" + str(limit) + ":]]})"
        # MT5 may return the full boundary seconds. Filter before counting
        # and tail limiting so replay saturation still describes this window.
        "((lambda rows: None if rows is None else "
        f"[x for x in rows if {server_start_ms} <= int(x['time_msc']) <= {server_end_ms}])"
        f"(mt5.copy_ticks_range({symbol!r},{start},{end},mt5.COPY_TICKS_ALL)))"
    )
    history = client._remote_eval(code)
    if history is None:
        raise RuntimeError(HISTORY_ERROR)
    return history


def read_tick_history_bundle(client: MT5Client, queries: Mapping[str, tuple[int, int]],
                             *, limit: int = MAX_BATCH) -> dict[str, dict | None]:
    """A failed symbol returns None; a successful empty query returns an empty batch."""
    if not queries:
        return {}
    if limit < 1:
        raise ValueError("invalid limit")
    offset_ms = broker_utc_offset_seconds() * 1000
    if hasattr(client, "_external_conn") and client._external_conn is not None:
        try:
            code = (
                "(lambda q, limit, offset_ms: {"
                " sym: (lambda rows: None if rows is None else "
                "  {'total': int(len(rows)), 'ticks': [(int(x['time_msc']) - offset_ms, float(x['bid']), float(x['ask']), int(x['flags'])) for x in rows[-limit:]]}"
                " )((lambda rows: None if rows is None else [x for x in rows if (s + offset_ms) <= int(x['time_msc']) <= (e + offset_ms)])"
                "   (mt5.copy_ticks_range(sym, datetime.datetime.fromtimestamp((s + offset_ms) / 1000.0, datetime.timezone.utc), datetime.datetime.fromtimestamp((e + offset_ms) / 1000.0, datetime.timezone.utc), mt5.COPY_TICKS_ALL)))"
                " for sym, (s, e) in q.items()"
                "})"
                f"({dict(queries)!r}, {limit}, {offset_ms})"
            )
            res = client._remote_eval(code)
            if isinstance(res, dict):
                return {symbol: res.get(symbol) for symbol in queries}
        except Exception as exc:
            LOG.debug("bundle remote eval failed, falling back to sequential: %s", type(exc).__name__)
    result = {}
    for symbol, (start, end) in queries.items():
        try:
            result[symbol] = read_tick_history(client, symbol, start, end, limit=limit)
        except Exception as exc:
            LOG.debug("individual tick history read failed: %s", type(exc).__name__)
            result[symbol] = None
    return result


def _resolve_symbols(client: MT5Client, cfg: RuntimeConfig) -> tuple[str, ...]:
    """Prefer actual recent observer-resolved broker symbols, not guessed suffixes."""
    # Monitoring symbols are NOT automatically trading symbols. Preserve
    # the configured execution set, and watch BTC and EURUSD independently.
    monitored = tuple(dict.fromkeys((*cfg.symbols, "BTCUSD", "EURUSD")))
    choices = {
        str(row["name"]) for row in client.symbol_candidates(monitored)
        if row.get("name")
    }
    from forex_ai.mt5.account_symbols import resolve_account_symbol
    account = client.account_info() if hasattr(client, "account_info") else {}
    if not account:
        raise RuntimeError("BROKER_ACCOUNT_UNAVAILABLE")
    resolved: list[str] = []
    for base in monitored:
        target = resolve_account_symbol(base, [{"name": s} for s in choices], account)
        if target:
            resolved.append(target)
        elif base in cfg.symbols:
            raise RuntimeError("BROKER_TRADING_SYMBOL_UNRESOLVED:" + base)
    return tuple(dict.fromkeys(resolved))



class TickHub:
    """In-memory cursor and fan-out. Slow consumers must resync on ring overflow."""
    def __init__(self, *, capacity: int = MAX_RING):
        if capacity < 2:
            raise ValueError("capacity must be >= 2")
        self.condition = threading.Condition()
        self.events: deque[dict[str, Any]] = deque(maxlen=capacity)
        self.seq = 0
        self.stream_epoch = uuid.uuid4().hex
        self.quotes: dict[str, dict] = {}
        self.history_status: dict[str, dict] = {}
        self.health = "CONNECTING"
        self.reason = ""
        self.last_poll_ms: int | None = None
        self.last_error_ms: int | None = None
        self.overflows = 0
        self.latest_received_ms: int | None = None
        self.symbols: tuple[str, ...] = ()
        self._demand_until = float('-inf')

    def request_ticks(self) -> None:
        with self.condition:
            was_idle = not self.has_demand()
            self._demand_until = time.monotonic() + IDLE_SECONDS
            if was_idle:
                self.condition.notify_all()

    def has_demand(self) -> bool:
        with self.condition:
            return time.monotonic() < self._demand_until

    def publish(self, kind: str, payload: dict) -> dict:
        with self.condition:
            self.seq += 1
            event = {"id": self.seq, "type": kind, **payload}
            self.events.append(event)
            if kind == "tick":
                self.quotes[str(payload["symbol"])] = event
                self.latest_received_ms = int(payload["received_ms"])
            elif kind == "gap":
                self.overflows += 1
            self.condition.notify_all()
            return event

    def record_history(self, symbol: str, state: str, *, received_ms: int) -> None:
        with self.condition:
            previous = self.history_status.get(symbol)
            status = {"symbol": symbol, "state": state, "observed_ms": received_ms}
            self.history_status[symbol] = status
            if previous is None or previous["state"] != state:
                self.publish("tick_history", status)

    def set_health(self, state: str, reason: str = "") -> None:
        with self.condition:
            changed = state != self.health or reason != self.reason
            self.health, self.reason = state, reason
        if changed:
            self.publish("health", {"state": state, "reason": reason, "received_ms": int(time.time()*1000)})

    def snapshot(self, *, include_history: bool = False) -> dict:
        with self.condition:
            history = {}
            if include_history:
                for event in reversed(self.events):
                    if event["type"] == "tick":
                        items = history.setdefault(event["symbol"], [])
                        if len(items) < 160:
                            items.append(event)
            recent = sorted((e for items in history.values() for e in items), key=lambda e:e["id"])
            return {
                "stream_epoch": self.stream_epoch,
                "server_now_ms": int(time.time()*1000),
                **({"history": recent} if include_history else {}),
                "stream_state": self.health, "reason": self.reason,
                "last_poll_ms": self.last_poll_ms, "last_error_ms": self.last_error_ms,
                "last_received_ms": self.latest_received_ms, "latest_id": self.seq,
                "overflows": self.overflows, "symbols": list(self.symbols),
                "quotes": list(self.quotes.values()),
                "history_status": list(self.history_status.values()),
                "buffer_size": len(self.events), "capacity": self.events.maxlen,
                "transport": "MT5_COPY_TICKS_RANGE_SSE",
            }

    def after(self, cursor: int, *, limit: int = 200) -> tuple[list[dict], bool]:
        with self.condition:
            oldest = self.events[0]["id"] if self.events else self.seq + 1
            gap = cursor < oldest - 1
            records = [e for e in self.events if e["id"] > cursor]
            # If consumer requests fewer events than available, return oldest
            # first so it can catch up without silently skipping anything.
            return records[:limit], gap

    def wait_after(self, cursor: int, *, timeout: float = 8) -> tuple[list[dict], bool]:
        with self.condition:
            if self.seq <= cursor:
                self.condition.wait(timeout=timeout)
            return self.after(cursor)


class TickCollector:
    def __init__(self, hub: TickHub, *, config: RuntimeConfig | None = None,
                 client_factory: Callable = MT5Client, poll_seconds: float = POLL_SECONDS):
        self.hub = hub
        self.config = config
        self.client_factory = client_factory
        self.poll_seconds = max(0.2, poll_seconds)
        self.stop_event = threading.Event()
        self.thread: threading.Thread | None = None
        self.last_ms: dict[str, int] = {}
        self.seen: dict[str, Counter] = {}
        self.last_poll_event_ms = 0

    def start(self) -> None:
        if self.thread and self.thread.is_alive():
            return
        self.stop_event.clear()
        self.thread = threading.Thread(target=self.run, name="mt5-tick-collector", daemon=True)
        self.thread.start()

    def stop(self) -> None:
        self.stop_event.set()
        with self.hub.condition:
            self.hub.condition.notify_all()
        if self.thread:
            self.thread.join(timeout=3)

    def ingest(self, symbol: str, rows: list | tuple, *, received_ms: int, total: int | None = None) -> int:
        """Dedup the inclusive history boundary while retaining equal-MSC changes."""
        count = 0
        cutoff = self.last_ms.get(symbol, received_ms - 2000)
        seen = self.seen.setdefault(symbol, Counter())
        current_ms = cutoff
        current_seen: Counter = Counter()
        if total is not None and total > MAX_BATCH:
            self.hub.publish("gap", {
                "symbol": symbol, "reason": "HISTORY_BATCH_OVERFLOW",
                "missed_lower_bound": total-MAX_BATCH, "received_ms": received_ms,
            })
        valid: list[tuple[int, float, float, int]] = []
        for record in rows:
            try:
                stamp, raw_bid, raw_ask, raw_flags = record
                ms, bid, ask, flags = int(stamp), float(raw_bid), float(raw_ask), int(raw_flags)
            except (TypeError, ValueError, OverflowError):
                continue
            if 0 < ms <= received_ms + 60_000 and math.isfinite(ask) and 0 < bid <= ask:
                valid.append((ms, bid, ask, flags))
        for ms, bid, ask, flags in sorted(valid, key=lambda tick: tick[0]):
            fingerprint = (bid, ask, flags)
            if ms < cutoff:
                continue
            if ms == cutoff:
                current_seen[fingerprint] += 1
                if current_seen[fingerprint] <= seen[fingerprint]:
                    continue
            else:
                if ms != current_ms:
                    current_seen = Counter()
                    current_ms = ms
                current_seen[fingerprint] += 1
            if ms > cutoff:
                self.last_ms[symbol] = ms
                self.seen[symbol] = Counter()
                cutoff = ms
                seen = self.seen[symbol]
            seen[fingerprint] += 1
            self.hub.publish("tick", {
                "symbol": symbol, "broker_time_ms": ms, "received_ms": received_ms,
                "bid": bid, "ask": ask, "spread": round(ask-bid, 8),
                "flags": flags, "age_at_receive_ms": max(0, received_ms-ms),
            })
            count += 1
        return count

    def poll_once(self, client: MT5Client, symbols: tuple[str, ...]) -> bool:
        received_ms = int(time.time() * 1000)
        queries = {symbol: (max(0, self.last_ms.get(symbol, received_ms - 2000) - 1000), received_ms + 1000)
                   for symbol in symbols}
        histories = read_tick_history_bundle(client, queries)
        observed_ms = int(time.time() * 1000)
        succeeded = False
        for symbol in symbols:
            history = histories.get(symbol)
            rows = history.get("ticks") if isinstance(history, dict) else None
            total = history.get("total") if isinstance(history, dict) else None
            if not isinstance(rows, (list, tuple)) or (total is not None and type(total) is not int):
                state = "READ_ERROR"
            else:
                count = self.ingest(symbol, rows, received_ms=observed_ms, total=total)
                state = "UPDATED" if count else "NO_NEW_TICKS"
                succeeded = True
            self.hub.record_history(symbol, state, received_ms=observed_ms)
        if succeeded:
            with self.hub.condition:
                self.hub.last_poll_ms = observed_ms
            if observed_ms - self.last_poll_event_ms >= 2000:
                self.last_poll_event_ms = observed_ms
                self.hub.publish("poll", {"last_poll_ms": observed_ms})
        return succeeded

    def run(self) -> None:
        retry = 0
        while not self.stop_event.is_set():
            with self.hub.condition:
                if not self.hub.has_demand():
                    self.hub.set_health("IDLE")
                    self.last_ms.clear()
                    self.seen.clear()
                    self.hub.condition.wait_for(lambda: self.stop_event.is_set() or self.hub.has_demand())
                if self.stop_event.is_set():
                    break
            client = None
            try:
                cfg = self.config or load_runtime_config()
                client = self.client_factory(cfg)
                if not client.connect():
                    raise RuntimeError("MT5_BRIDGE_CONNECT_FAILED")
                symbols = _resolve_symbols(client, cfg)
                with self.hub.condition:
                    self.hub.symbols = symbols
                    self.hub.history_status = {symbol: status for symbol, status in self.hub.history_status.items()
                                               if symbol in symbols}
                while not self.stop_event.is_set() and self.hub.has_demand():
                    began = time.monotonic()
                    if not self.poll_once(client, symbols):
                        raise RuntimeError(HISTORY_ERROR)
                    self.hub.set_health("CONNECTED")
                    retry = 0
                    self.stop_event.wait(max(0.02, self.poll_seconds-(time.monotonic()-began)))
            except Exception as exc:
                LOG.warning("tick collector disconnected: %s", type(exc).__name__)
                with self.hub.condition:
                    self.hub.last_error_ms = int(time.time()*1000)
                self.hub.set_health("RECONNECTING", "BROKER_TICK_STREAM_UNAVAILABLE")
                retry = min(retry+1, 6)
                self.stop_event.wait(min(6, 0.5 * 2**(retry-1)))
            finally:
                if client:
                    client.close()
        self.hub.set_health("STOPPED")
