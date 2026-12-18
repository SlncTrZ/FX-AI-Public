from __future__ import annotations

import os
import signal
import time
from dataclasses import dataclass
from datetime import datetime, timezone

from forex_ai.config import RuntimeConfig
from forex_ai.journal.db import log_event
from forex_ai.journal.worker_boot import initialize
from forex_ai.journal.deal_audit import audit_mt5_deals
from forex_ai.journal.equity_samples import record_equity_4h_sample
from forex_ai.journal.trade_sync import sync_trades_from_deals
from forex_ai.journal.integration_repository import persist_safety_snapshot
from forex_ai.journal.external_positions import trace_external_positions
from forex_ai.journal.repository import (
    insert_account,
    insert_market_snapshot,
    insert_position_snapshots,
    upsert_mt5_deals,
    upsert_mt5_orders,
)
from forex_ai.mt5.broker_clock import load_broker_clock_state, probe_and_sync_broker_clock
from forex_ai.mt5.client import MT5Client
from forex_ai.dashboard.strategy_controls import record_terminal_readiness
from forex_ai.risk.account_guard import account_fingerprint, account_matches
from forex_ai.runtime.ops import ensure_disk_headroom, prune_database_records
from forex_ai.runtime.resilience import MT5ResyncCoordinator
from forex_ai.strategy.contracts import Candle, MarketSnapshot


@dataclass
class ObserverState:
    stop: bool = False


def _bar_payload(bar: Candle) -> dict:
    return {
        "time": int(bar.time_utc.timestamp()),
        "open": bar.open,
        "high": bar.high,
        "low": bar.low,
        "close": bar.close,
        "tick_volume": bar.volume,
    }


def _market_payload(base_symbol: str, market: MarketSnapshot, health_state: str) -> dict:
    payload: dict = {
        "kind": "validated_market_snapshot",
        "base_symbol": base_symbol,
        "market_snapshot_fingerprint": market.fingerprint,
        "health_state": health_state,
    }
    for name, timeframe in market.timeframes.items():
        rows = [_bar_payload(bar) for bar in timeframe.closed_bars]
        if timeframe.current_bar is not None:
            rows.append(_bar_payload(timeframe.current_bar))
        payload[name] = rows
    return payload


def _persist_broker_outcome(cfg: RuntimeConfig, outcome, *, now: datetime, hwm_status: str | None) -> str | None:
    if outcome.safety is not None:
        persist_safety_snapshot(cfg.db_path, outcome.safety)
    account = outcome.broker_state.account
    if outcome.raw_account:
        insert_account(cfg.db_path, outcome.raw_account, captured_at=account.captured_at_utc)
        # Capture only real bound MT5 financials near 00/04/08/12/16/20 UTC.
        # No deal-close trigger, fabricated backfill or second broker connection.
        record_equity_4h_sample(
            cfg.db_path, outcome.raw_account, observed_at_utc=datetime.now(timezone.utc),
        )
    insert_position_snapshots(cfg.db_path, list(outcome.raw_positions))
    trace_external_positions(cfg.db_path, list(outcome.raw_positions), observed_at_utc=now)
    history_window = getattr(outcome, "history_window", None)
    if history_window is None:
        upsert_mt5_deals(cfg.db_path, list(outcome.raw_deals))
    else:
        upsert_mt5_orders(cfg.db_path, list(outcome.raw_orders),
                          account_identity=(account.login, account.server, account.currency))
        upsert_mt5_deals(
            cfg.db_path, list(outcome.raw_deals),
            account_identity=(account.login, account.server, account.currency),
            history_window=history_window,
        )
    # Establish the HWM checkpoint only on a completed account-
    # scoped history fetch and a reconciled broker snapshot.
    if history_window is not None and outcome.ready and outcome.safety and outcome.safety.reconciled:
        from forex_ai.runtime.risk_context import build_risk_context
        from forex_ai.runtime.cashflow_drawdown import CashflowReconciliationPending
        try:
            risk_context = build_risk_context(
                cfg.db_path, outcome.broker_state, now_utc=datetime.now(timezone.utc))
        except CashflowReconciliationPending as exc:
            log_event(cfg.db_path, "WARN", "observer", "hwm_reconciliation_pending", {"reason": str(exc)})
        else:
            if risk_context.lifetime_hwm_status != hwm_status:
                hwm_status = risk_context.lifetime_hwm_status
                log_event(
                    cfg.db_path,
                    "INFO" if hwm_status == "VERIFIED_SINCE_CHECKPOINT" else "WARN",
                    "observer",
                    "hwm_provenance",
                    {
                        "status": hwm_status,
                        "drawdown": str(risk_context.drawdown_amount),
                        "high_water_mark": (
                            str(risk_context.high_water_mark)
                            if risk_context.high_water_mark is not None else None),
                    },
                )
    audit_mt5_deals(cfg.db_path, list(outcome.raw_deals))
    sync_trades_from_deals(cfg.db_path)
    if history_window is None:
        upsert_mt5_orders(cfg.db_path, list(outcome.raw_orders))
    return hwm_status


def _persist_markets(db_path, outcome, last_written):
    ticks = {tick.symbol: tick for tick in outcome.broker_state.ticks}
    for base, market in outcome.markets.items():
        actual = outcome.symbol_mapping[base]
        bars = {name: frame.closed_bars for name, frame in market.timeframes.items()}
        now = time.monotonic()
        previous = last_written.get(actual)
        if previous and now - previous[0] < 300 and previous[1] == bars:
            continue
        insert_market_snapshot(db_path, actual, ticks[actual].model_dump(mode="json"),
                               _market_payload(base, market, outcome.state.value))
        last_written[actual] = (now, bars)


def _persist_per_symbol_fallback(cfg: RuntimeConfig, *, now: datetime, hwm_status: str | None, last_written=None) -> tuple[bool, str | None]:
    """Keep account/deal/market truth fresh for healthy symbols when one symbol is blocked."""
    persisted_account = False
    for base_symbol in cfg.symbols:
        sym_client = MT5Client(cfg)
        sym_coord = MT5ResyncCoordinator(
            client=sym_client, symbols=(base_symbol,), db_path=cfg.db_path,
            history_lookback_seconds=7 * 86400 + 60, exact_history=True, capture_portfolio=True,
        )
        try:
            sym_outcome = sym_coord.sync_once(now_utc=now)
            if sym_outcome.broker_state is None:
                continue
            if not persisted_account:
                if sym_outcome.raw_account:
                    try:
                        terminal = sym_client.terminal_info() or {}
                    except Exception:
                        terminal = {}
                    record_terminal_readiness(
                        cfg.db_path, terminal, sym_outcome.raw_account,
                        account_bound=account_matches(sym_outcome.raw_account), source="observer",
                    )
                hwm_status = _persist_broker_outcome(cfg, sym_outcome, now=now, hwm_status=hwm_status)
                persisted_account = True
            if sym_outcome.ready:
                _persist_markets(cfg.db_path, sym_outcome, last_written if last_written is not None else {})
        finally:
            sym_coord.close()
    return persisted_account, hwm_status


def run_observer(cfg: RuntimeConfig) -> int:
    """Resilient read-only journal loop; account type and execution state are independent."""

    min_free_bytes = int(os.getenv("FOREX_AI_MIN_FREE_BYTES", str(512 * 1024 * 1024)))
    ensure_disk_headroom(cfg.db_path, min_free_bytes=min_free_bytes)
    initialize(cfg.db_path)
    state = ObserverState()

    def request_stop(signum, _frame):
        state.stop = True
        log_event(cfg.db_path, "INFO", "observer", "stop_requested", {"signal": signum})

    signal.signal(signal.SIGINT, request_stop)
    signal.signal(signal.SIGTERM, request_stop)

    client = MT5Client(cfg)
    coordinator = MT5ResyncCoordinator(client=client, symbols=cfg.symbols, db_path=cfg.db_path,
                                       history_lookback_seconds=7 * 86400 + 60, exact_history=True, capture_portfolio=True)
    failure_attempt = 0
    hwm_status: str | None = None
    sync_warn_key: tuple[str, str] | None = None
    sync_warn_at = 0.0
    healthy_key = None
    healthy_at = 0.0
    last_written = {}
    last_clock_probe_at = 0.0
    log_event(cfg.db_path, "INFO", "observer", "observer_started", {"symbols": cfg.symbols, "resilient": True})
    prune_database_records(cfg.db_path)
    last_prune_epoch = time.time()

    try:
        while not state.stop:
            ensure_disk_headroom(cfg.db_path, min_free_bytes=min_free_bytes)
            if time.time() - last_prune_epoch >= 3600 * 6:
                prune_database_records(cfg.db_path)
                last_prune_epoch = time.time()
            now = datetime.now(timezone.utc)
            outcome = coordinator.sync_once(now_utc=now)
            # Readiness telemetry must not depend on running broker-send workers.
            # Refresh even when market/setup checks block this observation cycle.
            if outcome.raw_account:
                try:
                    fp = account_fingerprint(outcome.raw_account)
                    srv = str(outcome.raw_account.get("server") or "").strip()
                    clk = load_broker_clock_state(account_fingerprint=fp)
                    reason_text = str(outcome.reason or "")
                    need_clock_sync = (
                        clk is None
                        or clk.status != "VERIFIED"
                        or (srv and clk.server != srv)
                        or "CLOCK_DRIFT" in reason_text
                        or "FUTURE_TICK" in reason_text
                        or "STALE_TICK" in reason_text
                    )
                    if need_clock_sync and time.monotonic() - last_clock_probe_at >= 60.0:
                        last_clock_probe_at = time.monotonic()
                        probe_syms = tuple(outcome.symbol_mapping.values()) if getattr(outcome, "symbol_mapping", None) else tuple(cfg.symbols)
                        if probe_syms:
                            reconnected = False
                            try:
                                if not coordinator.connected:
                                    reconnected = bool(client.connect())
                                if coordinator.connected or reconnected:
                                    synced = probe_and_sync_broker_clock(
                                        client.tick,
                                        symbols=probe_syms,
                                        account_fingerprint=fp,
                                        server=srv,
                                    )
                                    log_event(
                                        cfg.db_path,
                                        "INFO" if synced.status == "VERIFIED" else "WARN",
                                        "observer",
                                        "broker_clock_sync",
                                        {
                                            "account_fingerprint": fp,
                                            "server": srv,
                                            "status": synced.status,
                                            "offset_seconds": synced.offset_seconds,
                                            "sample_count": synced.sample_count,
                                            "reason": synced.reason,
                                        },
                                    )
                            finally:
                                if reconnected:
                                    try:
                                        client.close()
                                    except Exception:
                                        pass
                except Exception as exc:
                    log_event(
                        cfg.db_path,
                        "WARN",
                        "observer",
                        "broker_clock_sync_error",
                        {"error": str(exc)},
                    )
                try:
                    terminal = client.terminal_info() or {}
                except Exception:
                    # A failed read is unavailable evidence, never prior success.
                    terminal = {}
                record_terminal_readiness(
                    cfg.db_path, terminal, outcome.raw_account,
                    account_bound=account_matches(outcome.raw_account), source="observer",
                )

            # Broker/account/position truth remains observable even when safety
            # deliberately blocks new entries. Persist and trace that evidence
            # before deciding whether strategy/market processing may continue.
            fallback_persisted = False
            if outcome.broker_state is not None:
                hwm_status = _persist_broker_outcome(cfg, outcome, now=now, hwm_status=hwm_status)
            elif len(cfg.symbols) > 1 and outcome.reason not in ("CONNECTION_FAILED", "ACCOUNT_UNAVAILABLE"):
                # One gapped/closed symbol (e.g. BTCUSD GAP-02 or weekend XAU) must
                # not starve account snapshots and deal coverage for healthy symbols.
                fallback_persisted, hwm_status = _persist_per_symbol_fallback(cfg, now=now, hwm_status=hwm_status, last_written=last_written)

            if not outcome.ready:
                healthy_key = None
                warn_key = (outcome.state.value, str(outcome.reason or ""))
                warn_now = time.monotonic()
                if warn_key != sync_warn_key or warn_now - sync_warn_at >= 600:
                    sync_warn_key, sync_warn_at = warn_key, warn_now
                    log_event(
                        cfg.db_path,
                        "WARN",
                        "observer",
                        "sync_not_ready",
                        {
                            "health_state": outcome.state.value,
                            "reason": outcome.reason,
                            "blocking_reasons": list(outcome.safety.blocking_reasons) if outcome.safety else [],
                        },
                    )
                if fallback_persisted:
                    failure_attempt = 0
                    time.sleep(max(1, cfg.poll_seconds))
                else:
                    delay = coordinator.backoff.delay(failure_attempt)
                    failure_attempt += 1
                    time.sleep(max(0.1, delay))
                continue

            failure_attempt = 0
            sync_warn_key = None
            assert outcome.safety is not None and outcome.broker_state is not None

            _persist_markets(cfg.db_path, outcome, last_written)
            key = (outcome.state.value, dict(outcome.symbol_mapping))
            sampled = time.monotonic()
            if key != healthy_key or sampled - healthy_at >= 600:
                healthy_key, healthy_at = key, sampled
                log_event(cfg.db_path, "INFO", "observer", "sync_healthy", {
                    "health_state": outcome.state.value,
                    "mapping": dict(outcome.symbol_mapping),
                    "safety_fingerprint": outcome.safety.fingerprint,
                })
            time.sleep(max(1, cfg.poll_seconds))

        log_event(cfg.db_path, "INFO", "observer", "observer_stopped", {})
        return 0
    finally:
        coordinator.close()
