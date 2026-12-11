"""Read-only live MT5 financial telemetry, independent of stale SQLite snapshots.

Runs in one daemon worker, never calls trade/order methods. Every value is
timestamped and stale data is deliberately hidden rather than shown as live.
"""
from __future__ import annotations

import math
import threading
import time
from collections import deque
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from forex_ai.config import load_risk_profile, load_runtime_config
from forex_ai.execution.account_mode import account_mode_label
from forex_ai.mt5.client import MT5Client
from forex_ai.journal.equity_samples import record_equity_4h_sample
from forex_ai.risk.account_guard import account_matches

UTC = timezone.utc
MAX_AGE_SECONDS = 25
SESSION_START_TIME = datetime.now(UTC)


def get_session_start_time(db_path: Path | None = None, *, account: dict | None = None) -> datetime:
    """Exact-account persisted explicit reset, otherwise unchanged process fallback.

    Database/schema/JSON failures deliberately propagate to telemetry's error
    state rather than silently reporting financials for the wrong session.
    """
    import sqlite3
    from contextlib import closing
    from forex_ai.mt5.contracts import canonical_fingerprint

    if not account or not all(account.get(k) for k in ("login", "server", "currency")):
        return SESSION_START_TIME
    fingerprint = canonical_fingerprint({"login": int(account["login"]),
        "server": str(account["server"]), "currency": str(account["currency"])})
    db = db_path or load_runtime_config().db_path
    if not db.is_file():
        return SESSION_START_TIME
    with closing(sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True, timeout=2)) as con:
        rows = con.execute(
            "SELECT timestamp_utc,payload_json FROM audit_events WHERE event_type='SESSION_RESET' "
            "ORDER BY epoch_ms DESC,id DESC")
        import json
        for timestamp, encoded in rows:
            payload = json.loads(encoded)
            if payload.get("account_identity_fingerprint") == fingerprint:
                return datetime.fromisoformat(timestamp).astimezone(UTC)
    return SESSION_START_TIME


def _amount(value: Any) -> float | None:
    try:
        if value is None or isinstance(value, bool):
            return None
        x = float(value)
        return round(x, 2) if math.isfinite(x) else None
    except (TypeError, ValueError, OverflowError):
        return None


def resolve_initial_deposit_v0(login: int | None, *, now: datetime, server: str | None = None, currency: str | None = None) -> tuple[float | None, str]:
    """Read audited V0 without writing to the journal from dashboard telemetry."""
    import sqlite3
    from contextlib import closing

    from forex_ai.risk.tiered_compound import resolve_level_baseline
    from forex_ai.runtime.level_reset import recorded_baseline

    if not login:
        return None, "UNAVAILABLE"
    try:
        base = None
        cfg = load_runtime_config()
        if cfg.db_path.is_file():
            with closing(sqlite3.connect(cfg.db_path.resolve().as_uri() + "?mode=ro", uri=True, timeout=3)) as con:
                base = recorded_baseline(con, login=login, server=server, currency=currency, as_of=now)
        value, source = resolve_level_baseline(base, None)
        return (float(value) if value is not None else None), source
    except (OSError, sqlite3.Error, ValueError):
        pass
    return None, "UNAVAILABLE"


def broker_financial_snapshot(client: MT5Client, now: datetime | None = None) -> dict:
    """Authoritative MT5 account and symbol-trade deal PnL, no inferred deposits."""
    # observed_at represents the age of account_info, not the later (possibly
    # slow) history query. Never hide stale equity by stamping completion time.
    start = time.perf_counter()
    info = client.account_info()
    info_end = time.perf_counter()
    observed = (now or datetime.now(UTC)).astimezone(UTC)
    if not isinstance(info, dict) or not account_matches(info):
        raise RuntimeError("BROKER_ACCOUNT_UNBOUND")
    mode = account_mode_label(info)
    balance, equity = _amount(info.get("balance")), _amount(info.get("equity"))
    if balance is None or equity is None:
        raise RuntimeError("BROKER_FINANCIALS_INVALID")
    # Client history_deals uses broker-reported timestamps and identifies
    # actual trade PnL by a nonempty symbol. Balance/credit/deposit events
    # have no symbol and are excluded from trading PnL.
    session_start = get_session_start_time(account=info)
    today = observed.replace(hour=0, minute=0, second=0, microsecond=0)
    deals = client.history_deals(today.timestamp(), observed.timestamp())
    deals_end = time.perf_counter()
    if deals is None:
        raise RuntimeError("BROKER_DEALS_UNAVAILABLE")
    trade_deals = [d for d in deals if d.get("symbol")]
    realized = sum(
        sum((_amount(d.get(k)) or 0) for k in ("profit", "commission", "swap", "fee"))
        for d in trade_deals
    )
    session_realized = None
    if observed >= session_start:
        session_deals = client.history_deals(session_start.timestamp(), observed.timestamp())
        if session_deals is not None:
            session_trade_deals = [d for d in session_deals if d.get("symbol")]
            session_realized = sum(
                sum((_amount(d.get(k)) or 0) for k in ("profit", "commission", "swap", "fee"))
                for d in session_trade_deals
            )
    # Tiered compound Level calculation with V0 initial deposit
    v0, v0_source = resolve_initial_deposit_v0(
        info.get("login"), now=observed, server=info.get("server"), currency=info.get("currency"),
    )
    level = None
    if equity > 0 and v0 is not None and v0 > 0:
        try:
            from decimal import Decimal
            from forex_ai.risk.tiered_compound import TieredCompoundRiskEngine
            tiered = TieredCompoundRiskEngine(Decimal(str(v0)))
            level = tiered.calculate_level(Decimal(str(equity)))
        except Exception:
            level = None
    positions = client.positions()
    positions_end = time.perf_counter()
    if positions is None:
        raise RuntimeError("BROKER_POSITIONS_UNAVAILABLE")
    floating = _amount(info.get("profit"))
    if floating is None:
        floating = sum((_amount(p.get("profit")) or 0) for p in positions)
    open_positions = []
    symbol_metadata = {}
    for p in positions:
        sym = str(p.get("symbol") or "")
        if sym and sym not in symbol_metadata:
            try:
                symbol_metadata[sym] = client.symbol_info(sym) or {}
            except Exception:
                symbol_metadata[sym] = {}
        metadata = symbol_metadata.get(sym, {})
        open_positions.append({
            "ticket": p.get("ticket"),
            "symbol": sym,
            "side": {0: "BUY", 1: "SELL"}.get(p.get("type")),
            "type": p.get("type"),
            "volume": float(p.get("volume") or 0.0),
            "price_open": float(p.get("price_open") or 0.0),
            "price_current": float(p.get("price_current") or 0.0),
            "profit": float(p.get("profit") or 0.0),
            "swap": float(p.get("swap") or 0.0),
            "tick_size": _amount(metadata.get("trade_tick_size")),
            "tick_value_profit": _amount(metadata.get("trade_tick_value_profit")),
            "tick_value_loss": _amount(metadata.get("trade_tick_value_loss")),
        })
    return {
        "source": "MT5_DIRECT", "mode": mode, "bound": True,
        "identity": {key: info.get(key) for key in ("login", "server", "currency")},
        "observed_at": observed.isoformat(), "balance": balance, "equity": equity,
        "latency_ms": {
            "account_info": round((info_end - start) * 1000, 2),
            "history_deals": round((deals_end - info_end) * 1000, 2),
            "positions": round((positions_end - deals_end) * 1000, 2),
            "total": round((positions_end - start) * 1000, 2),
        },
        "floating_pnl": round(floating, 2), "realized_pnl_utc_day": round(realized, 2),
        "realized_pnl_session": round(session_realized, 2) if session_realized is not None else None,
        "session_pnl_state": "AVAILABLE" if session_realized is not None else "UNAVAILABLE",
        "session_pnl_reason": (None if session_realized is not None else
                               "BROKER_SESSION_DEALS_UNAVAILABLE" if observed >= session_start else
                               "SESSION_NOT_STARTED"),
        "base_v0": v0, "base_v0_source": v0_source, "level": level,
        "margin": _amount(info.get("margin")),
        "free_margin": _amount(info.get("margin_free")),
        "currency": str(info.get("currency") or ""),
        "positions": len(positions), "open_positions": open_positions, "trade_deals_utc_day": len(trade_deals),
    }


class LiveAccountCache:
    def __init__(self, *, poll_seconds: float = 8):
        self.poll_seconds = max(3.0, poll_seconds)
        self.lock = threading.Lock()
        self.latest: dict | None = None
        self.latency_samples: deque[dict[str, float]] = deque(maxlen=120)
        self.last_error: str | None = None
        self.last_sampling_error: str | None = None
        self.stop_event = threading.Event()
        self.worker: threading.Thread | None = None

    def start(self) -> None:
        if self.worker and self.worker.is_alive():
            return
        self.stop_event.clear()
        self.worker = threading.Thread(target=self.run, name="read-only-mt5-financials", daemon=True)
        self.worker.start()

    def stop(self) -> None:
        self.stop_event.set()
        if self.worker:
            self.worker.join(timeout=3)

    def run(self) -> None:
        while not self.stop_event.is_set():
            client = None
            try:
                poll_started = time.perf_counter()
                cfg = load_runtime_config()
                client = MT5Client(cfg)
                if not client.connect():
                    raise RuntimeError("BROKER_CONNECT_FAILED")
                connected_at = time.perf_counter()
                data = broker_financial_snapshot(client)
                data["latency_ms"]["connect"] = round((connected_at - poll_started) * 1000, 2)
                data["latency_ms"]["poll_total"] = round((time.perf_counter() - poll_started) * 1000, 2)
                # Reuse this existing read-only broker poll as a fallback when
                # the observer cannot complete its separate market-data sync.
                # Unique account/bucket key prevents duplicate 4-hour points.
                sample_error = None
                try:
                    record_equity_4h_sample(
                        cfg.db_path,
                        {**data["identity"], "balance": data["balance"], "equity": data["equity"]},
                        observed_at_utc=datetime.fromisoformat(data["observed_at"]),
                        source="live_account",
                    )
                except Exception as exc:
                    # Chart persistence must not hide otherwise fresh live financials.
                    # Preserve a non-sensitive error class, never the exception text.
                    sample_error = type(exc).__name__
                with self.lock:
                    self.last_sampling_error = sample_error
                    # Window contains successful polls only; failed/slow polls
                    # still surface through freshness age and last_error.
                    self.latency_samples.append(dict(data["latency_ms"]))
                    samples = tuple(self.latency_samples)
                    summary: dict[str, dict[str, float]] = {}
                    for key in ("connect", "account_info", "history_deals",
                                "positions", "total", "poll_total"):
                        values = sorted(row[key] for row in samples)
                        n = len(values)
                        summary[key] = {
                            "p50": values[(n - 1) // 2],
                            "p95": values[max(0, math.ceil(n * 0.95) - 1)],
                        }
                    data["latency_window_ms"] = {
                        "sample_count": len(samples), **summary,
                    }
                    self.latest = data
                    self.last_error = None
            except Exception as exc:
                with self.lock:
                    self.last_error = type(exc).__name__
            finally:
                try:
                    if client is not None:
                        client.close()
                except Exception:
                    pass
            self.stop_event.wait(self.poll_seconds)

    def snapshot(self) -> dict:
        now = datetime.now(UTC)
        with self.lock:
            current = dict(self.latest) if self.latest else None
            error = self.last_error
        if current is None:
            return {"state": "UNAVAILABLE", "age_seconds": None,
                    "source": "MT5_DIRECT", "reason": error or "WAITING_FOR_BROKER"}
        try:
            age = max(0, (now-datetime.fromisoformat(current["observed_at"])).total_seconds())
        except (ValueError, TypeError):
            age = float("inf")
        if age > MAX_AGE_SECONDS:
            # Never expose stale balances as live; retain only timing metadata
            # so operators can distinguish RPyC latency from a dropped link.
            return {"state": "STALE", "age_seconds": round(age, 1),
                    "source": "MT5_DIRECT", "reason": error or "BROKER_SNAPSHOT_EXPIRED",
                    "latency_ms": current.get("latency_ms"),
                    "latency_window_ms": current.get("latency_window_ms")}
        return {**current, "state": "LIVE", "age_seconds": round(age, 1)}
