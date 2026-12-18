#!/usr/bin/env python3
"""Read-only durable broker-history replay for missed setups."""
from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any

from forex_ai.config import load_runtime_config
from forex_ai.journal.db import log_audit_event
from forex_ai.journal.worker_boot import initialize
from forex_ai.journal.missed_tracker import (
    MissedSetupTracker,
    count_unattributed_active_missed,
    load_active_missed_symbols,
)
from forex_ai.mt5.account_symbols import list_symbol_candidates, resolve_account_symbol
from forex_ai.mt5.client import MT5Client
from forex_ai.risk.account_guard import assert_account_matches
from forex_ai.risk.reservations import derive_account_fingerprint
from forex_ai.runtime.missed_broker_sizing import BrokerMissedValuation
from forex_ai.runtime.quote_replay import fast_forward_missed_cursors, replay_symbol
from forex_ai.runtime.worker_heartbeat import heartbeat

IDLE_SLEEP_SECONDS = 2.0
FORWARD_INTERVAL_SECONDS = 60.0


@dataclass
class ReplayState:
    retry_at: dict[str, float] = field(default_factory=dict)
    unattributed_reported: bool = False


def verify_bound_replay_account(client, *, binding_path=None):
    """No replay may attribute quotes, sizing or PnL to a different MT5 account."""
    account = client.account_info()
    if not isinstance(account, dict):
        raise RuntimeError("BROKER_ACCOUNT_UNAVAILABLE")
    return assert_account_matches(account, path=binding_path, require_binding=True)


def active_replay_symbols(active_symbols, symbols):
    """Broker symbols that still have unresolved candidates; empty means idle."""
    if not active_symbols:
        return []
    wanted = {str(symbol) for symbol in active_symbols}
    return [symbol for symbol in symbols if symbol in wanted]


def resolve_replay_symbols(
    client: Any,
    cfg: Any,
    *,
    account: dict[str, Any] | None = None,
) -> tuple[tuple[str, ...], dict[str, dict[str, Any]]]:
    """Resolve each monitored symbol independently for the bound account.

    An ambiguous or unmapped symbol is recorded in ``unresolved`` without
    guessing suffixes or blocking replay of other verified broker symbols.
    """
    acct = client.account_info() if account is None else account
    if not isinstance(acct, dict) or not acct:
        raise RuntimeError("BROKER_ACCOUNT_UNAVAILABLE")
    monitored = tuple(dict.fromkeys((*getattr(cfg, "symbols", ()), "BTCUSD", "EURUSD")))
    raw_candidates = list(client.symbol_candidates(monitored))
    choices = [{"name": str(row["name"])} for row in raw_candidates if row.get("name")]

    resolved: list[str] = []
    unresolved: dict[str, dict[str, Any]] = {}
    for base in monitored:
        target = resolve_account_symbol(base, choices, acct)
        if target:
            resolved.append(target)
        else:
            unresolved[base] = {
                "reason": "BROKER_TRADING_SYMBOL_UNRESOLVED",
                "candidates": list_symbol_candidates(base, choices),
            }
    return tuple(dict.fromkeys(resolved)), unresolved


def run_replay_pass(
    client: Any,
    cfg: Any,
    tracker: MissedSetupTracker,
    *,
    now_ms: int,
    binding_path=None,
    fast_forward_idle: bool = False,
    resolved_cache: tuple[tuple[str, ...], dict[str, dict[str, Any]]] | None = None,
    last_unresolved_key: tuple[str, ...] | None = None,
    state: ReplayState | None = None,
) -> dict[str, Any]:
    """Execute one isolated replay pass after verifying bound account identity."""
    verify_bound_replay_account(client, binding_path=binding_path)
    acct = client.account_info()
    account_fp = derive_account_fingerprint(
        int(acct["login"]), str(acct["server"]), str(acct["currency"])
    )
    if resolved_cache is None:
        symbols, unresolved = resolve_replay_symbols(client, cfg, account=acct)
    else:
        symbols, unresolved = resolved_cache

    unresolved_key = tuple(sorted(unresolved))
    if unresolved and unresolved_key != last_unresolved_key:
        for base, info in unresolved.items():
            log_audit_event(
                cfg.db_path,
                event_type="MISSED_REPLAY_SYMBOL_UNRESOLVED",
                source="missed_quote_worker",
                symbol=base,
                payload={
                    "reason": info["reason"],
                    "candidates": info["candidates"],
                },
            )

    unattributed = count_unattributed_active_missed(cfg.db_path, policy_hash=tracker.policy_hash)
    if state is None:
        state = ReplayState()
    if unattributed and not state.unattributed_reported:
        log_audit_event(
            cfg.db_path,
            event_type="MISSED_REPLAY_UNATTRIBUTED_SETUPS",
            source="missed_quote_worker",
            symbol=None,
            payload={"count": unattributed, "account_fingerprint": account_fp},
        )

    state.unattributed_reported = bool(unattributed)
    active_symbols = load_active_missed_symbols(
        cfg.db_path, policy_hash=tracker.policy_hash, account_fingerprint=account_fp,
    )
    replayed: list[str] = []
    errors: dict[str, str] = {}
    if not active_symbols:
        if fast_forward_idle and symbols:
            fast_forward_missed_cursors(cfg.db_path, symbols, now_ms, account_fingerprint=account_fp)
    elif symbols:
        matched = active_replay_symbols(active_symbols, symbols)
        for symbol in matched:
            if time.monotonic() < state.retry_at.get(symbol, 0):
                continue
            try:
                count = replay_symbol(client, tracker, symbol, now_ms, account_fingerprint=account_fp)
                if count == 0:
                    state.retry_at[symbol] = time.monotonic() + IDLE_SLEEP_SECONDS
                else:
                    state.retry_at.pop(symbol, None)
                replayed.append(symbol)
            except Exception as exc:
                state.retry_at[symbol] = time.monotonic() + IDLE_SLEEP_SECONDS
                errors[symbol] = type(exc).__name__
                log_audit_event(
                    cfg.db_path,
                    event_type="MISSED_REPLAY_SYMBOL_ERROR",
                    source="missed_quote_worker",
                    symbol=symbol,
                    payload={"error_type": type(exc).__name__},
                )

    return {
        "resolved": symbols,
        "unresolved": unresolved,
        "unresolved_key": unresolved_key,
        "active_symbols": active_symbols,
        "replayed": tuple(replayed),
        "busy": any(s not in state.retry_at for s in replayed),
        "errors": errors,
    }


def main():
    cfg = load_runtime_config()
    initialize(cfg.db_path)
    tracker = MissedSetupTracker(cfg.db_path)
    state = ReplayState()
    reconnect_reported = False
    while True:
        client = MT5Client(cfg)
        try:
            if not client.connect():
                raise RuntimeError("BROKER_UNAVAILABLE")
            verify_bound_replay_account(client)
            valuation = BrokerMissedValuation(client, cfg.db_path)
            tracker.fill_sizing_provider = valuation.fill
            tracker.exit_profit_provider = valuation.exit
            next_resolve_at = 0.0
            next_forward_at = 0.0
            resolved_cache = None
            last_unresolved_key: tuple[str, ...] | None = None
            while True:
                heartbeat(cfg.db_path, "missed")
                now_mono = time.monotonic()
                if resolved_cache is None or now_mono >= next_resolve_at:
                    resolved_cache = resolve_replay_symbols(client, cfg)
                    next_resolve_at = now_mono + FORWARD_INTERVAL_SECONDS
                now_ms = int(time.time() * 1000)
                should_ff = now_mono >= next_forward_at
                res = run_replay_pass(
                    client,
                    cfg,
                    tracker,
                    now_ms=now_ms,
                    fast_forward_idle=should_ff,
                    resolved_cache=resolved_cache,
                    last_unresolved_key=last_unresolved_key,
                    state=state,
                )
                reconnect_reported = False
                last_unresolved_key = res["unresolved_key"]
                if not res["active_symbols"]:
                    if should_ff:
                        next_forward_at = now_mono + FORWARD_INTERVAL_SECONDS
                    time.sleep(IDLE_SLEEP_SECONDS)
                    continue
                time.sleep(0.35 if res["busy"] else IDLE_SLEEP_SECONDS)
        except KeyboardInterrupt:
            return 0
        except Exception as exc:
            if not reconnect_reported:
                log_audit_event(cfg.db_path, event_type="MISSED_REPLAY_RECONNECT",
                                source="missed_quote_worker", payload={"error_type": type(exc).__name__})
                reconnect_reported = True
            time.sleep(2)
        finally:
            client.close()


if __name__ == "__main__":
    raise SystemExit(main())
